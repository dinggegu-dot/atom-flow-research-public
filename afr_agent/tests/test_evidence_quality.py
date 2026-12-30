"""确定性反例与模拟校读。所有数值和机构均为合成。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from afr_agent import consolidate, curator, evidence_quality as quality, intake, knowledge, semantic
from afr_agent.library import RequestError


TEXT = "试验组本期故障率同比变动为−8%；另有2台因仪器故障剔除。"


def card(claim, quote):
    return {
        "title": "试验组故障率", "branch": "质量", "start": 1, "end": 1,
        "summary": claim, "argument": claim,
        "viewpoints": [{"speaker": "虚构实验室", "kind": "reported_fact", "judgment": claim,
                        "grounds": [], "conditions": [], "evidence": [{"number": 1, "quote": quote}]}],
    }


def event(claim, sha="a" * 64, **extra):
    return dict(sha256=sha, topic_id=1, evidence_number=1, quote=claim, claim=claim,
                origin="虚构实验室", independence="独立", stage="试点", kind="事实",
                date="2026-06", supersedes="", **extra)


def validated(value):
    pointer = value["sha256"], value["topic_id"], value["evidence_number"]
    return knowledge._validated_event(value, {pointer: ("合成实验记录", value["quote"])}, set())


class Numbers(unittest.TestCase):
    def test_quote_must_preserve_the_entire_quantity_in_at_least_one_occurrence(self):
        for source, fragment in (
            ("同比变动为−8%", "8%"), ("全组同比为 - 8 ％", "8 ％"), ("均值12.5%", "5%"),
            ("当月12.5%", "当月12"), ("样本120台", "20台"), ("组内不足18万元", "组内不足18万"),
            ("折合１，８００台", "８００台"), ("达到≤3.5‰", "3.5‰"), ("总量12亿元", "总量12"),
        ):
            with self.subTest(source=source):
                self.assertFalse(quality.whole_quote(source, fragment))
                self.assertTrue(quality.whole_quote(source, source))
        self.assertTrue(quality.whole_quote("旧值−8%，新值8%。", "8%"))
        self.assertTrue(quality.whole_quote("本月合格率=90%", "90%"))
        self.assertTrue(quality.whole_quote("试验期5%-8%", "8%"))
        self.assertFalse(quality.whole_quote("错段", "8%"))

    def test_excerpts_are_contiguous_and_do_not_leave_a_dangling_sign_or_unit(self):
        for source, limit in (("本期变动为−12.50%，还需复核", 9), ("合计采用20,000万元计算", 11),
                              ("采购规模为4．8万亿元，占比上升", 10)):
            snippet = quality.excerpt(source, limit)
            self.assertLessEqual(len(snippet), limit)
            self.assertTrue(quality.whole_quote(source, snippet))
            self.assertNotIn("−", snippet)
        source = "仅供核对。" * 100 + "故障率同比−8%。" + "说明文字。" * 55
        self.assertIn("−8%", quality.excerpt(source, 120, focus="抽检故障率同比−8%。"))
        self.assertEqual(quality.excerpt(source, 120, focus="故障率同比−8%。"), "故障率同比−8%。")

    def test_calendar_validation_only_on_new_reviews(self):
        sample = card(TEXT, TEXT)
        for day, valid in (("2026-02-29", False), ("2024-02-29", True), ("2026-04-31", False),
                           ("2026", True), ("2026-02", True), ("", True)):
            sample["viewpoints"][0]["event_date"] = day
            semantic.validate_viewpoints(sample)
            issues = quality.audit_numbers([sample], [{"n": 1, "text": TEXT}])[1]
            self.assertEqual(not issues, valid)

    def test_no_substring_match_and_no_majority_rule_for_omissions(self):
        hints, issues = quality.audit_numbers([card("100台中有12台，比例12%。", "100台")],
                                             [{"n": 1, "text": "100台中有12台，比例12%，另有2台待验。"}])
        self.assertEqual(issues, [])
        self.assertEqual(hints, [{"start": 1, "source_numbers_missing_from_card": ["2台"]}])

    def test_direction_is_strict_only_for_unambiguous_explicit_signs(self):
        bad = card("同比上升8%，需要复核基数。", TEXT)
        hints, issues = quality.audit_numbers([bad], [{"n": 1, "text": TEXT}])
        self.assertIn("-8%", hints[0]["source_numbers_missing_from_card"])
        self.assertIn("8%", hints[0]["card_numbers_to_verify"])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["source"], 1)
        for source, claim in (
            (TEXT, "同比下降 8%。"), (TEXT, "本月未增长8%。"), (TEXT, "下降幅度相当于8%。"),
            ("本期-8%，上期+8%。", "上期上升8%。"), ("允许误差为5%-8%。", "上限增加8%。"),
            ("一号线共2亿元。", "折合20,000万元。"),
            ("甲厂故障率同比-8%，乙厂同口径故障率同比增长百分之八", "乙厂同口径故障率同比增长8%，甲厂同比则为-8%。"),
            ("甲组用量-8%，乙组增长80‰。", "乙组增长8%，甲组下降8%。"),
            ("甲厂同比-8%；乙厂故障率从0.5%升到0.54%。", "乙厂故障率相较上期增长8%。"),
            ("甲厂同比-8%；乙厂故障率为上期的1.08倍。", "乙厂故障率相较上期增长8%。"),
            ("主厂收入变动-8亿元，分厂收入增长80,000万元。", "分厂收入增长8亿元。"),
            ("两次复测分别为−8.0%和+8%。", "后一组增长8.0%。"),
        ):
            with self.subTest(claim=claim):
                self.assertEqual(quality.audit_numbers([card(claim, source)], [{"n": 1, "text": source}])[1], [])
        source = "甲厂同比-8%；乙厂故障率为上期的1.08倍。"
        _, errors = quality.audit_numbers([card("甲厂同比增长8%。", source)], [{"n": 1, "text": source}])
        self.assertEqual(len(errors), 1)


class ArticleReview(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.vault, inbox, self.policy = (root / name for name in ("vault", "inbox", "policy"))
        self.vault.mkdir()
        inbox.mkdir()
        (inbox / "合成记录.md").write_text(TEXT)
        self.sha = intake.scan(self.vault, inbox)["added"][0]["sha256"]
        self.policy.touch(mode=0o600)
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [self.sha]}))
        self.bad = card("试验组同比增加8%，另有2台剔除。", "8%")
        self.good = card("试验组同比下降8%，另有2台剔除。", "故障率同比变动为−8%")
        self.passed = {"passed": True, "issues": []}

    def test_green_reviewer_alone_cannot_publish_a_wrong_direction(self):
        replies = [{"groups": [self.bad]}, self.passed, {"groups": [self.good]}, self.passed]
        with patch.object(semantic.codex, "run_structured", side_effect=replies) as model:
            result = semantic.process(self.vault, self.sha, self.policy, preserve_original=True)
        self.assertEqual(result["state"], "published")
        issues = model.call_args_list[2].args[1]["issues"]
        self.assertEqual({issue["kind"] for issue in issues}, {"unsupported"})
        self.assertTrue(any("截断" in i["detail"] for i in issues))
        self.assertTrue(any("相反" in i["detail"] for i in issues))
        self.assertEqual(model.call_count, 4)
        plan = semantic.reviewed_plan(self.vault, self.sha)
        self.assertEqual(plan["groups"][0]["viewpoints"], self.good["viewpoints"])
        with patch.object(semantic.codex, "run_structured", side_effect=AssertionError):
            replay = semantic.process(self.vault, self.sha, self.policy)
        self.assertEqual(replay["state"], "already_published")

    def test_local_failure_remains_visible_after_retry_exhaustion(self):
        with patch.object(semantic.codex, "run_structured",
                          side_effect=[{"groups": [self.bad]}, self.passed] * 3):
            with self.assertRaisesRegex(RequestError, "^review_requires_human$"):
                semantic.process(self.vault, self.sha, self.policy, preserve_original=True)
        info = semantic.inspect_human_review(self.vault, self.sha)
        self.assertTrue(any("截断" in i["detail"] for i in info["issues"]))
        self.assertFalse(semantic.receipt(self.vault, self.sha, "publication").exists())


class FactIdentity(unittest.TestCase):
    def test_distinct_in_same_paragraph_during_consolidation_and_across_sources(self):
        for left, right in (("+8%", "-8%"), ("-1.2%", "-12%"), ("8%", "8‰"), ("<8%", ">8%"),
                            ("1/2", "12"), ("5~8台", "58台"), ("8", "-8")):
            with self.subTest(left=left, right=right):
                a, b = [event(f"试验同比变动为{x}") for x in (left, right)]
                pointers = {(a["sha256"], 1, 1): ("合成数据", a["quote"] + "；" + b["quote"])}
                items = knowledge._related_events([a, b], pointers, {})
                self.assertEqual(len({item["id"] for item in items}), 2)
                self.assertEqual(len(consolidate._dedupe_events(items)), 2)
                other = validated({**b, "sha256": "b" * 64})
                history, new, links = knowledge._merge_events(items[:1], [other], {items[0]["id"]}, "today")
                self.assertEqual((len(history), new, links), (2, [other["id"]], []))
        self.assertNotEqual(quality.fact_key("10² J"), quality.fact_key("102 J"))
        self.assertEqual(quality.fact_key("同比 −８．２％。"), quality.fact_key("同比-8.2%"))
        self.assertEqual(quality.fact_key("同比≥8%"), quality.fact_key("同比>=8%"))
        self.assertEqual(quality.fact_key("合计1,200万元"), quality.fact_key("合计1200万元"))

    def test_alternate_exact_quotes_preserve_one_event_and_one_source(self):
        left = validated(event("样本共900台"))
        right = validated({**event("样本共900台"), "quote": "共有900台在保设备"})
        self.assertEqual(left["id"], right["id"])
        merged, = consolidate._dedupe_events([left, right, right])
        self.assertEqual(merged["quote"], "样本共900台")
        self.assertIn("共有900台在保设备", "".join(knowledge.same_passage_quotes(merged)))
        self.assertEqual(merged["additional_quotes"], [{"quote": "共有900台在保设备", "origin": right["origin"]}])
        history, new, proofs = knowledge._merge_events([left], [right, right], set(), "today")
        self.assertEqual((history, new, proofs), ([merged], [], []))
        self.assertEqual(consolidate._dedupe_events([merged, left, right]), [merged])

    def test_legacy_event_replays_in_place_without_overwriting_old_id(self):
        same = validated(event("同比变动为−8%"))
        previous = {**same, "id": "e-" + semantic.fingerprint([
            same["sha256"], 1, 1, same["stage"], same["kind"], same["date"], knowledge._normalized(same["claim"])
        ])[:24]}
        incoming = validated(event("同比变动为8"))
        history, new, _ = knowledge._merge_events([previous], [same, incoming], {previous["id"]}, "today")
        self.assertEqual(history[0], previous)
        self.assertEqual(len(history), 2)
        self.assertEqual(new, [incoming["id"]])
        self.assertEqual(knowledge._merge_events(history, [same, incoming], set(), "later")[1:], ([], []))

    def test_reworded_support_still_cannot_reverse_the_same_rate(self):
        for left, right in (("上涨+8%", "下降-8%"), ("甲厂产量同比上涨8%", "甲厂产量同比下降8.0%")):
            original = validated(event(left))
            other = event(right, "b"*64, relation="佐证", related_event=original["id"])
            other["origin"] = "虚构复算小组"
            pointers = {(other["sha256"], 1, 1): ("合成数据", right)}
            accepted, issues = knowledge._related_events_isolated([other], pointers, {original["id"]: original})
            self.assertFalse(accepted)
            self.assertEqual(issues[0]["reason"], "conflicting_numeric_evidence")
        self.assertFalse(quality.opposing_values("甲厂良率上升8%", "甲厂成本下降8%"))
        self.assertFalse(quality.opposing_values("三月上涨8%", "四月下降8%"))
        self.assertFalse(quality.opposing_values("甲厂同比下降8%，乙厂同比增长8%", "乙厂同比增长8%"))

    def test_explicit_support_with_reversed_sign_is_deferred(self):
        original = validated(event("试验同比变动为+8%"))
        bad = event("试验同比变动为-8%", "b"*64, relation="佐证", related_event=original["id"])
        bad["origin"] = "虚构复算小组"
        pointers = {(bad["sha256"], 1, 1): ("合成数据", bad["quote"])}
        accepted, issues = knowledge._related_events_isolated([bad], pointers, {original["id"]: original})
        self.assertFalse(accepted)
        self.assertEqual(issues[0]["reason"], "conflicting_numeric_evidence")


class SignedSourceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.vault, inbox, self.policy = (root / name for name in ("vault", "inbox", "policy"))
        self.vault.mkdir()
        inbox.mkdir()
        text = "虚构实验室预计2026年6月仅一号线开始试点。"
        (inbox / "合成实验.md").write_text(text)
        self.sha = intake.scan(self.vault, inbox)["added"][0]["sha256"]
        self.policy.touch(mode=0o600)
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [self.sha]}))
        group = card(text, text)
        group["viewpoints"][0].update(kind="forecast", stage="试点", event_date="2026-06")
        with patch.object(semantic.codex, "run_structured",
                          side_effect=[{"groups": [group]}, {"passed": True, "issues": []}]):
            semantic.process(self.vault, self.sha, self.policy, preserve_original=True)
        _, self.vps, self.pointers, _ = curator._build_source_manifest(self.vault, [self.sha])
        self.link = {"viewpoint_id": next(iter(self.vps)), "evidence_number": 0, "relation": "新增",
                     "independence": "独立", "kind": "预期", "stage": "试点"}
        self.topic = {"object": "合成设备", "dimension": "试点进度", "category": "other",
                      "links": [self.link]}

    def test_revoking_an_old_source_invalidates_in_flight_and_saved_drafts(self):
        initial = self.policy.read_text()
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [self.sha, "b" * 64]}))
        calls = []

        def reply(_instructions, payload, schema):
            if schema == curator.CURATOR_TURN_SCHEMA:
                calls.append("propose")
                self.policy.write_text(initial)
                return {"action": "commit", "tool_calls": [], "updates": [self.topic]}
            calls.append("review")
            return {"approved_topic_numbers": [1], "dropped_topic_numbers": [], "patched_topics": [],
                    "added_topics": []}

        with self.assertRaisesRegex(RequestError, "local_only"):
            curator.run(self.vault, [self.sha], self.policy, reply)
        self.assertEqual(calls, ["propose"])
        self.assertFalse(knowledge._state(self.vault / knowledge.STATE / "ledger.json")["topics"])
        result = curator.run(self.vault, [self.sha], self.policy, reply)
        self.assertEqual(calls, ["propose", "propose", "review"])
        self.assertEqual(result["added_events"], 1)
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [self.sha, "c" * 64]}))
        curator.run(self.vault, [self.sha], self.policy, lambda *_: self.fail("已发布的批次无需重发"))

    def test_reconcile_detects_amended_and_merged_topics_without_recounting(self):
        review = {"topics": [{"topic_id": "k-example"}]}
        original = {"k-example": {"events": [{"id": "e-1", "claim": "仅一号线试点"}]}}
        changed = {"k-example": {"events": [{"id": "e-1", "claim": "仅二号线试点"}]}}
        for current in (changed, {}):
            self.assertEqual(set(curator._find_commit_conflicts(review, original, current)), {"k-example"})
        self.assertFalse(curator._find_commit_conflicts(review, original, dict(original)))

    def test_signatures_and_explicit_pointers_survive_draft_and_review(self):
        for changes, error in (
            ({"date": "2025-06"}, "viewpoint_date_mismatch"),
            ({"kind": "事实"}, "viewpoint_kind_mismatch"),
            ({"headline": "2025年6月预计试点"}, "viewpoint_headline_mismatch"),
            ({"headline": "两条线已经正式投产"}, "viewpoint_headline_mismatch"),
            ({"headline": "甲厂两条线均已开始试点"}, "viewpoint_headline_mismatch"),
            ({"headline": "预计两条线试点"}, "viewpoint_headline_mismatch"),
            ({"headline": "预计2026年6月仅二号线开始试点"}, "viewpoint_headline_mismatch"),
            ({"headline": "预计１号线与２号生产线同时试点"}, "viewpoint_headline_mismatch"),
            ({"headline": "计划三条生产线开始试点"}, "viewpoint_headline_mismatch"),
            ({"headline": "一号线已开始试点"}, "viewpoint_headline_mismatch"),
            ({"headline": "甲厂已于2026年6月交付"}, "viewpoint_headline_mismatch"),
            ({"stage": "投产"}, "viewpoint_stage_mismatch"),
            ({"origin": "另一实验室"}, "viewpoint_origin_mismatch"),
            ({"claim": "已投产两条线"}, "viewpoint_claim_mismatch"),
            ({"evidence_number": 94}, "invalid_source_pointer"),
            ({"card_id": 12}, "invalid_source_pointer"),
            ({"sha256": "b" * 64}, "invalid_source_pointer"),
            ({"viewpoint_id": "v-" + "e" * 24}, "viewpoint_quote_mismatch"),
        ):
            with self.subTest(changes=changes):
                hydrated = curator._hydrate_updates([self.topic], self.vps, {})
                item = hydrated["topics"][0]["events"][0]
                self.assertEqual(item["date"], "2026-06")
                self.assertEqual(item["evidence_number"], 1)
                copied = {**item, **changes}
                if "card_id" in copied:
                    copied["topic_id"] = copied.pop("card_id")
                self.assertEqual(knowledge._validated_event_with_reason(copied, self.pointers, {})[1], error)
                if "viewpoint_id" not in changes:
                    draft = curator._hydrate_updates([{**self.topic, "links": [{**self.link, **changes}]}],
                                                     self.vps, {})
                    entry, = draft["topics"][0]["events"]
                    self.assertEqual(knowledge._validated_event_with_reason(entry, self.pointers, {})[1], error)

    def test_curator_rejects_a_completed_headline_even_if_review_approves(self):
        self._reject_headline("甲厂两条线已于2025年6月正式投产")

    def test_curator_rejects_substituting_a_different_line_at_the_same_stage(self):
        self._reject_headline("虚构实验室预计2026年6月仅二号线开始试点。")

    def _reject_headline(self, headline):
        self.link["headline"] = headline

        def reply(_instructions, payload, schema):
            if schema == curator.CURATOR_TURN_SCHEMA:
                return {"action": "commit", "tool_calls": [], "updates": [self.topic]}
            self.assertEqual(payload["draft_validation_issues"][0]["reason"], "viewpoint_headline_mismatch")
            return {"approved_topic_numbers": [1], "dropped_topic_numbers": [], "patched_topics": [],
                    "added_topics": []}

        result = curator.run(self.vault, [self.sha], self.policy, reply)
        self.assertEqual((result["added_events"], result["deferred_topics"]), (0, 1))
        self.assertFalse(knowledge._state(self.vault / knowledge.STATE / "ledger.json")["topics"])

    def test_allowed_shorter_headlines_and_same_metric_opposite_direction(self):
        signed = next(iter(self.vps.values()))
        for headline in ("一号线预计2026年试点", "2026年6月试点，尚未正式投产", "一号线能否投产仍待核",
                         "１号生产线预计试点，不含二号线", "1号线预计试点，与2号线无关",
                         "一号线预计试点，不意味着全线投产"):
            self.assertIsNone(quality.display_mismatch({"headline": headline}, signed))
        later = {**signed, "judgment": "仅十一号生产线预计试点，不涉及二十号线。"}
        self.assertIsNone(quality.display_mismatch({"headline": "11号线预计试点"}, later))
        self.assertEqual(quality.display_mismatch({"headline": "20号线预计试点"}, later),
                         "viewpoint_headline_mismatch")
        subset = {**signed, "kind": "reported_fact", "judgment": "仅甲厂一号线试验组的5台设备逐台完成首轮试点。"}
        self.assertIsNone(quality.display_mismatch({"headline": "甲厂一号线试验组5台设备全部完成首轮试点"}, subset))
        self.assertEqual(quality.display_mismatch({"headline": "甲厂全厂设备全部完成首轮试点"}, subset),
                         "viewpoint_headline_mismatch")
        for field in ("headline", "context", "estimate"):
            self.assertEqual(quality.display_mismatch({field: "故障率同比上升8%"}, {**signed, "judgment": "故障率同比下降8%"}),
                             f"viewpoint_{field}_mismatch")

    def test_two_verified_quotes_from_one_passage_survive_curator_publication_and_replay(self):
        first, second = "样本共900台", "共有900台在保设备"
        inbox = self.vault.parent / "inbox"
        (inbox / "合成引句.md").write_text(f"{first}，复核时{second}。")
        sha = intake.scan(self.vault, inbox)["added"][0]["sha256"]
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
        group = card(first, first)
        group["viewpoints"][0]["evidence"].append({"number": 1, "quote": second})
        with patch.object(semantic.codex, "run_structured",
                          side_effect=[{"groups": [group]}, {"passed": True, "issues": []}]):
            semantic.process(self.vault, sha, self.policy, preserve_original=True)
        _, vps, _, _ = curator._build_source_manifest(self.vault, [sha])
        vid, = vps
        links = [{**self.link, "quote": quote, "viewpoint_id": vid, "kind": "事实"} for quote in (first, second)]

        def reply(_instructions, payload, schema):
            if schema == curator.CURATOR_TURN_SCHEMA:
                return {"action": "commit", "tool_calls": [], "updates": [{**self.topic, "links": links}]}
            self.assertFalse(payload.get("draft_validation_issues"))
            return {"approved_topic_numbers": [1], "dropped_topic_numbers": [], "patched_topics": [],
                    "added_topics": []}

        result = curator.run(self.vault, [sha], self.policy, reply)
        self.assertEqual((result["added_events"], result["deferred_topics"]), (1, 0))
        ledger = self.vault / knowledge.STATE / "ledger.json"
        topics = knowledge._state(ledger)["topics"]
        tid, = topics
        record, = topics[tid]["events"]
        self.assertEqual(record["quote"], first)
        self.assertEqual([q["quote"] for q in record["additional_quotes"]], [second])
        self.assertNotIn("evidence_links", record)
        path, _ = knowledge._topic_paths(tid, knowledge._topic_path_map(topics))
        self.assertIn(second, (self.vault / path).read_text())
        curator.run(self.vault, [sha], self.policy, lambda *_: self.fail("重放不应调用模型"))
        self.assertEqual(knowledge._state(ledger)["topics"], topics)

    def test_numbered_second_long_quote_can_be_inherited_without_clipping_units(self):
        first = "本次抽检采用统一的分母。"
        focus = "合成试验组故障率同比为−8.5%。"
        second = "已核对序号和批次。" * 37 + focus + "完整抽样表另附。"
        inbox = self.vault.parent / "inbox"
        (inbox / "合成长引文.md").write_text(first + "\n\n" + second)
        sha = intake.scan(self.vault, inbox)["added"][0]["sha256"]
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
        group = card(focus, first)
        group["end"] = 2
        group["viewpoints"][0]["evidence"].append({"number": 2, "quote": second})
        with patch.object(semantic.codex, "run_structured",
                          side_effect=[{"groups": [group]}, {"passed": True, "issues": []}]):
            semantic.process(self.vault, sha, self.policy, preserve_original=True)
        link = {**self.link, "evidence_number": 2, "kind": "事实"}

        def reply(_instructions, payload, schema):
            vp, = payload["new_articles"][0]["viewpoints"]
            self.assertEqual(vp["evidence_previews"][1], {"number": 2, "quote": focus})
            if schema == curator.CURATOR_TURN_SCHEMA:
                link["viewpoint_id"] = vp["id"]
                return {"action": "commit", "tool_calls": [], "updates": [{**self.topic, "links": [link]}]}
            self.assertNotIn("draft_validation_issues", payload)
            suggestion, = payload["draft"]["topics"][0]["events"]
            self.assertEqual((suggestion["quote"], suggestion["evidence_number"]), (focus, 2))
            return {"approved_topic_numbers": [1], "dropped_topic_numbers": [], "patched_topics": [],
                    "added_topics": []}

        result = curator.run(self.vault, [sha], self.policy, reply)
        self.assertEqual((result["added_events"], result["deferred_topics"]), (1, 0))
        topic, = knowledge._state(self.vault / knowledge.STATE / "ledger.json")["topics"].values()
        item, = topic["events"]
        self.assertEqual(item["quote"], focus)
        self.assertTrue(item["source_path"].endswith("#^e2"))

    def test_wrong_paragraph_cannot_fall_back_to_first_or_enter_ledger(self):
        self.link["evidence_number"] = 94

        def reply(_instructions, payload, schema):
            if schema == curator.CURATOR_TURN_SCHEMA:
                return {"action": "commit", "tool_calls": [], "updates": [self.topic]}
            self.assertEqual(payload["draft_validation_issues"][0]["reason"], "invalid_source_pointer")
            return {"approved_topic_numbers": [1], "dropped_topic_numbers": [], "patched_topics": [],
                    "added_topics": []}

        result = curator.run(self.vault, [self.sha], self.policy, reply)
        self.assertEqual((result["added_events"], result["deferred_topics"]), (0, 1))
        self.assertFalse(knowledge._state(self.vault / knowledge.STATE / "ledger.json")["topics"])

    def test_delta_reviewer_cannot_relabel_forecast_as_actual_by_dropping_id(self):
        def reply(_instructions, payload, schema):
            if schema == curator.CURATOR_TURN_SCHEMA:
                return {"action": "commit", "tool_calls": [], "updates": [self.topic]}
            self.assertNotIn("draft_validation_issues", payload)
            topic = payload["draft"]["topics"][0].copy()
            topic.pop("topic_number")
            topic["events"][0].update(viewpoint_id="", kind="事实", claim="已经投产两条线")
            return {"approved_topic_numbers": [], "dropped_topic_numbers": [], "added_topics": [],
                    "patched_topics": [{"topic_number": 1, "topic": topic}]}

        result = curator.run(self.vault, [self.sha], self.policy, reply)
        self.assertEqual(result["added_events"], 0)
        self.assertEqual(result["deferred_reasons"][0]["reason"], "viewpoint_kind_mismatch")
