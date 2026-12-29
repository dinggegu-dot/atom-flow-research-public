"""合成高密度长文、超限差量校读、分段中断与重放。"""
import json
import unittest
from unittest.mock import patch

from afr_agent import curator, curator_context, dashboard, intake, knowledge, semantic
from afr_agent.library import RequestError
from afr_agent.tests import test_questions


def accept(payload):
    return {"approved_topic_numbers": payload["expected_topic_numbers"], "dropped_topic_numbers": [],
            "patched_topics": [], "added_topics": []}


def update(vid, dimension="散热试验", tid=""):
    return {
        "topic_id": tid, "object": "机柜样本", "dimension": dimension, "category": "computing",
        "links": [{"viewpoint_id": vid, "kind": "事实", "independence": "独立", "relation": "新增"}],
    }


class CuratorContextTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_questions.QuestionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.vault = self.fixture.vault
        self.policy = self.fixture.policy

    def test_split_article_covers_every_signed_claim_once_and_resumes_after_interrupt(self):
        paragraphs = [f"机柜样本第{i}批散热试验完成，实测温度为{i + 10}摄氏度。" for i in range(1, 26)]
        sha, _ = self.fixture.article("机柜样本散热试验", "\n\n".join(paragraphs), viewpoints=True)
        briefs, _, _, _ = curator._build_source_manifest(self.vault, [sha])
        signed = briefs[0]["viewpoints"]
        self.assertEqual(len(signed), len(paragraphs))
        proposed, reviewed, completed = [], [], []
        limit = 4200

        def reply(_instructions, payload, schema):
            self.assertLessEqual(knowledge._payload_size(payload), limit)
            entry, = payload["new_articles"]
            claims = [vp["id"] for vp in entry["viewpoints"]]
            if schema == curator.CURATOR_TURN_SCHEMA:
                proposed.extend(claims)
                tid = "" if entry["article_part"] == 1 else knowledge._topic_id("机柜样本", "散热试验")
                return {"action": "commit", "tool_calls": [], "updates": [update(claims[-1], tid=tid)]}
            reviewed.append(entry["article_part"])
            if len(reviewed) == 2:
                raise OSError("synthetic review interruption")
            completed.append(claims[-1])
            return accept(payload)

        with patch.object(curator, "MAX_PAYLOAD_CHARS", limit):
            with self.assertRaisesRegex(OSError, "interruption"):
                curator.run(self.vault, [sha], self.policy, reply)
            self.assertEqual(len(completed), 1)
            resumed = curator.run(self.vault, [sha], self.policy, reply)
            replay = curator.run(self.vault, [sha], self.policy, lambda *_: self.fail("已签发片段不能重发"))
        self.assertEqual(proposed, [vp["id"] for vp in signed])
        self.assertEqual(reviewed[:3], [1, 2, 2])
        self.assertEqual(resumed["added_events"], len(completed) - 1)
        self.assertEqual(replay["added_events"], 0)
        self.assertEqual(replay["event_ids"], resumed["event_ids"])
        self.assertEqual(len(resumed["model_receipts"]), len(completed))
        self.assertIn(f"{len(completed)} 段整理与校读", dashboard._receipt_line(self.vault, resumed))
        topic, = knowledge._state(self.vault / knowledge.STATE / "ledger.json")["topics"].values()
        self.assertEqual([e["viewpoint_id"] for e in topic["events"]], completed)
        self.assertEqual(topic["events"][-1]["quote"], paragraphs[-1])

    def test_delta_review_reuses_finished_segment_and_covers_all_topics(self):
        sha, _ = self.fixture.article("机柜样本", "机柜样本散热试验完成，样本温度为32摄氏度。", viewpoints=True)
        proposed, completed, reviewed = [], [], []
        dimensions = [f"试验口径{i}" for i in range(8)]
        limit = 3600

        def reply(_instructions, payload, schema):
            self.assertLessEqual(knowledge._payload_size(payload), limit)
            if schema == curator.CURATOR_TURN_SCHEMA:
                proposed.append(True)
                vid = payload["new_articles"][0]["viewpoints"][0]["id"]
                return {"action": "commit", "tool_calls": [], "updates": [update(vid, d) for d in dimensions]}
            rows = payload["draft"]["topics"]
            self.assertEqual(payload["expected_topic_numbers"], list(range(1, len(rows) + 1)))
            self.assertEqual(payload["review_scope"]["total"], 8)
            reviewed.append(rows[0]["dimension"])
            if len(reviewed) == 2:
                raise OSError("synthetic segment interruption")
            completed.extend(row["dimension"] for row in rows)
            return accept(payload)

        with patch.object(curator, "MAX_PAYLOAD_CHARS", limit):
            with self.assertRaisesRegex(OSError, "interruption"):
                curator.run(self.vault, [sha], self.policy, reply)
            self.assertFalse(knowledge._state(self.vault / knowledge.STATE / "ledger.json")["topics"])
            result = curator.run(self.vault, [sha], self.policy, reply)
        self.assertEqual(len(proposed), 1)
        self.assertEqual(reviewed[1], reviewed[2])
        self.assertEqual(completed, dimensions)
        self.assertEqual(result["topics"], len(dimensions))

    def test_single_large_topic_is_assembled_once_and_reuses_checked_events_after_interrupt(self):
        sha, _ = self.fixture.article("机柜样本", "机柜散热试验在同一时段完成，实测温度为32摄氏度。", viewpoints=True)
        proposed, calls, approved = [], [], []
        limit = 5100

        def reply(_instructions, payload, schema):
            self.assertLessEqual(knowledge._payload_size(payload), limit)
            if schema == curator.CURATOR_TURN_SCHEMA:
                proposed.append(True)
                vid = payload["new_articles"][0]["viewpoints"][0]["id"]
                topic = update(vid)
                link, = topic["links"]
                topic["links"] = [{**link, "ref": f"r-{i}", "context": "试验记录" * 60} for i in range(10)]
                return {"action": "commit", "tool_calls": [], "updates": [topic]}
            item, = payload["draft"]["topics"]
            offset = payload["event_scope"]["offset"]
            self.assertEqual(payload["event_scope"]["total"], 10)
            self.assertEqual(item["events"][0]["ref"], f"r-{offset}")
            calls.append(offset)
            if len(calls) == 2:
                raise OSError("synthetic single-topic interruption")
            approved.extend(row["ref"] for row in item["events"])
            return accept(payload)

        with patch.object(curator, "MAX_PAYLOAD_CHARS", limit):
            with self.assertRaisesRegex(OSError, "interruption"):
                curator.run(self.vault, [sha], self.policy, reply)
            self.assertFalse(knowledge._state(self.vault / knowledge.STATE / "ledger.json")["topics"])
            result = curator.run(self.vault, [sha], self.policy, reply)
            self.assertEqual(len(proposed), 1)
            self.assertEqual(calls[1], calls[2])
            self.assertEqual(approved, [f"r-{i}" for i in range(10)])
            self.assertEqual((result["topics"], result["added_events"], result["deferred_topics"]), (1, 1, 0))

    def test_event_groups_preserve_local_references_issues_and_branch_offsets(self):
        events = [{"sha256": "a" * 64, "topic_id": 1, "evidence_number": i + 1,
                   "viewpoint_id": f"v-{i}", "claim": "材料" * 240,
                   "ref": f"r-{i}", "related_event": "r-2" if i == 3 else ""} for i in range(6)]
        arguments = [{"event_number": i+1, "title": f"论点{i}"} for i in range(6)]
        draft = {"topics": [{"object": "材料", "dimension": "应用", "topic_id": "", "category": "other",
                             "events": events, "main_judgment": "整组的判断",
                             "reading_branches": [{"title": "分支", "reason": "口径", "arguments": arguments}]}]}
        issues = [{"topic_index": 1, "event_index": 4, "reason": "invalid_source_pointer"}]
        pages = curator_context.review_pages(draft, [], issues, lambda _: [], (), 2400)
        self.assertGreater(len(pages), 1)
        for section, payload in pages:
            refs = {e["ref"] for e in section["topics"][0]["events"]}
            if "r-3" in refs:
                self.assertIn("r-2", refs)
                issue, = payload["draft_validation_issues"]
                self.assertEqual(issue["event_index"] + payload["event_scope"]["offset"], 4)
            else:
                self.assertFalse(payload.get("draft_validation_issues"))
        approved = [section for section, _ in pages]
        self.assertEqual(curator_context.reviewed_topics(pages, approved), draft)
        with self.assertRaisesRegex(RequestError, "invalid_knowledge_summary"):
            curator_context.validate_segment(approved[0]["topics"][0], approved[-1]["topics"])
        first = approved[0]["topics"][0]
        for replacement in ({"evidence_number": 5}, {"viewpoint_id": "v-5"}):
            changed = [{**first, "events": [{**first["events"][0], **replacement}]}]
            with self.assertRaisesRegex(RequestError, "invalid_knowledge_summary"):
                curator_context.validate_segment(first, changed)
        shorter = {"topics": [{**first, "events": first["events"][1:]}]}
        reduced, = curator_context.reviewed_topics(pages, [shorter, *approved[1:]])["topics"]
        self.assertNotIn("main_judgment", reduced)
        args = reduced["reading_branches"][0]["arguments"]
        self.assertEqual([(a["title"], a["event_number"]) for a in args],
                         [(f"论点{i}", i) for i in range(1, 6)])
        last = approved[-1]["topics"][0]
        revised = [*last["events"][:-1], {**last["events"][-1], "claim": "校读后保留的修正"}]
        approved[-1] = {"topics": [{**last, "events": revised}]}
        approved[0] = {"topics": []}
        kept, = curator_context.reviewed_topics(pages, approved)["topics"]
        self.assertNotIn("main_judgment", kept)
        self.assertEqual(kept["events"][-1]["claim"], "校读后保留的修正")
        self.assertEqual(kept["reading_branches"][0]["arguments"][0]["event_number"], 1)

    def test_dense_signed_events_at_default_limit_are_all_checked_and_published(self):
        count = knowledge.MAX_EVENTS
        sample = "合成测量仅覆盖机柜热循环试验，环境控制与负载相同，各阶段有独立复核记录。"
        paragraphs = [f"机柜第{i}组。" + (sample * 14)[:459] for i in range(1, count + 1)]
        (self.fixture.inbox / "密集测量.md").write_text("\n\n".join(paragraphs))
        sha = intake.scan(self.vault, self.fixture.inbox)["added"][0]["sha256"]
        self.policy.touch(mode=0o600)
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))

        def sign(_instructions, payload, schema):
            if schema == semantic.REVIEW_SCHEMA:
                return {"passed": True, "issues": []}
            groups = []
            for part in payload["evidence"]:
                n, text = part["n"], part["text"]
                vp = {"judgment": text, "speaker": "虚构记录人", "kind": "reported_fact",
                      "grounds": [text[j:j+140] for j in range(0, 320, 80)],
                      "conditions": [text[j:j+120] for j in range(0, 320, 80)],
                      "evidence": [{"number": n, "quote": text[:210]}, {"number": n, "quote": text[-210:]}]}
                groups.append({"start": n, "end": n, "title": f"测量组{n}", "branch": "合成样本",
                               "summary": text, "argument": text, "viewpoints": [vp]})
            return {"groups": groups}

        with patch.object(semantic.codex, "run_structured", side_effect=sign):
            self.assertEqual(semantic.process(self.vault, sha, self.policy)["state"], "published")
        proposed, checked, requests = [], [], []

        def reply(_instructions, payload, schema):
            self.assertLessEqual(knowledge._payload_size(payload), curator.MAX_PAYLOAD_CHARS)
            if schema == curator.CURATOR_TURN_SCHEMA:
                views = payload["new_articles"][0]["viewpoints"]
                self.assertEqual(len(views), count)
                proposed.extend(vp["id"] for vp in views)
                topic = update(proposed[0])
                topic["links"] = [{**update(vid)["links"][0], "estimate": sample * 8,
                                   "to_verify": sample * 6, "extension_label": "样本边界" * 20} for vid in proposed]
                topic["links"][0]["ref"] = "r-first"
                for link in topic["links"][1:]:
                    link.update(relation="进展", related_event="r-first")
                topic["reading_branches"] = [
                    {"title": f"试验分组{i}", "reason": f"分组范围{i}",
                     "arguments": [{"event_number": j, "title": f"样本{j}", "reason": sample * 6,
                                    "scope": sample * 4} for j in range(i, i + 6)]}
                    for i in range(1, count, 6)]
                return {"action": "commit", "tool_calls": [], "updates": [topic]}
            requests.append(payload["event_scope"]["offset"])
            self.assertFalse(payload.get("draft_validation_issues"))
            if requests[-1]:
                dependency, = payload["linked_draft_events"]
                self.assertEqual(dependency["viewpoint_id"], proposed[0])
                self.assertEqual(dependency["ref"], "r-first")
            shown = {vp["id"] for article in payload["new_articles"] for vp in article["viewpoints"]}
            ids = [e["viewpoint_id"] for e in payload["draft"]["topics"][0]["events"]]
            self.assertTrue(set(ids) <= shown)
            checked.extend(ids)
            return accept(payload)

        result = curator.run(self.vault, [sha], self.policy, reply)
        self.assertGreater(len(requests), 1)
        self.assertEqual(proposed, checked)
        self.assertEqual((result["topics"], result["added_events"], result["deferred_topics"]), (1, count, 0))
        topic, = knowledge._state(self.vault / knowledge.STATE / "ledger.json")["topics"].values()
        self.assertEqual([e["claim"] for e in topic["events"]], paragraphs)
        self.assertEqual([e["evidence_number"] for e in topic["events"]], list(range(1, count + 1)))
        self.assertEqual({e["related_event"] for e in topic["events"][1:]}, {topic["events"][0]["id"]})

    def test_oversized_query_prefers_latest_and_keeps_evidence_intact(self):
        briefs = [{"viewpoints": [{"id": "v-signed", "quote_preview": "样本同比变动为−8.5%。"}]}]
        headers = [{"topic_id": i, "object": "示例" * 32} for i in range(100)]
        preloads = [{"id": i, "quote": "历史" * 70} for i in range(10)]
        history = [{"round": i, "results": ["查询" * 270]} for i in range(3)]
        payload = curator_context.proposal(briefs, headers, len(headers), preloads, history, 0, 1300)
        self.assertLessEqual(knowledge._payload_size(payload), 1300)
        self.assertEqual(payload["new_articles"], briefs)
        self.assertEqual(payload["tool_history"], history[-1:])
        self.assertEqual(payload["omitted_tool_rounds"], [0, 1])
        self.assertEqual(len(history), 3)
        self.assertEqual(payload["candidate_existing_topics"][0], headers[0])
        self.assertEqual(payload["preloaded_topics"][0], preloads[0])
        with self.assertRaisesRegex(RequestError, "knowledge_scope_too_large"):
            curator_context.source_pages([{"viewpoints": [{"quote": "硬上限" * 80}]}], 160)

    def test_six_figure_input_preserves_card_order_and_limits(self):
        cards = [{"id": i, "evidence": [{"number": i, "text": "原文" * 450}]} for i in range(260)]
        source = {"title": "样本", "reading_limits": {"missing_pages": [6]}, "fallback_cards": cards}
        pages = curator_context.source_pages([source], 68000)
        self.assertGreaterEqual(len(pages), 4)
        self.assertEqual([row for page in pages for row in page[0]["fallback_cards"]], cards)
        for page in pages:
            self.assertLessEqual(knowledge._payload_size(page), 68000)
            self.assertEqual(page[0]["reading_limits"], source["reading_limits"])
