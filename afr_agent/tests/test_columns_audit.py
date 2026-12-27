from contextlib import closing
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from afr_agent import column_views as views, columns, fast_index, mcp, reading_notes, reading_search, reality, storage
from afr_agent.intake import inbox_identity
from afr_agent.library import RequestError
from afr_agent.tests.reading_fixture import bundle, event, index, ledger, policy, sha, topic


PARAGRAPH = "col1.c1.01"
MODEL_PATCH = {"body_text": "复测结果有待补齐。", "bullets": []}
PRIVATE = "合成私有附录甲丁"
TID = "k-" + "1" * 24


class ColumnsAudit(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.vault = self.root / "synthetic"
        self.vault.mkdir()
        self.first = event()
        self.dissent = event(6, related_event=self.first["id"], relation="分歧")

    def imported(self, data=None):
        data = data or bundle()
        topics = {f"k-{i}": topic(data["evidence_store"][f"e-test-{i}"]) for i in range(1, 6)}
        ledger(self.vault, topics)
        columns.import_bundle(self.vault, data)
        return topics

    def test_imported_paragraph_accounts_for_uncited_bundle_sources(self):
        data = bundle()
        data["columns"][0]["chapters"][0]["paragraphs"][0]["text"] += PRIVATE
        data["evidence_store"]["e-test-2"]["quote"] = PRIVATE
        topics = self.imported(data)
        topics["k-1"]["events"].append(self.dissent)
        ledger(self.vault, topics)
        file = policy(self.root, [sha(1), sha(6)])
        with patch("afr_agent.codex.run_structured", return_value=MODEL_PATCH) as model:
            result = columns.sync_columns(self.vault, file)
            self.assertEqual(result["model"], {"not_permitted": 1})
            model.assert_not_called()
            file = policy(self.root, [sha(i) for i in range(1, 7)])
            result = columns.sync_columns(self.vault, file)
            self.assertEqual(result["model"], {"revised": 1})
            model.assert_called_once()

    def test_later_article_cannot_fill_a_missing_original_version(self):
        data = bundle()
        data["meta"]["authorized_articles"] = 6
        data["columns"][0]["chapters"][0]["paragraphs"][0]["text"] += PRIVATE
        topics = self.imported(data)
        versions = {sha(i) for i in range(1, 7)}
        self.assertEqual(views.bootstrap(self.vault, versions)["columns"], [])
        topics["k-1"]["events"].append(self.dissent)
        ledger(self.vault, topics)
        with patch("afr_agent.codex.run_structured", return_value=MODEL_PATCH) as model:
            result = columns.sync_columns(self.vault, policy(self.root, versions))
            model.assert_not_called()
            self.assertEqual(result["model"], {"incomplete_scope": 1})
            self.assertFalse(result["baseline_sources_complete"])
        self.assertEqual(views.bootstrap(self.vault, versions)["columns"], [])
        self.assertNotIn(PRIVATE, json.dumps(reading_search.search(self.vault, PRIVATE, versions=versions),
                                            ensure_ascii=False))
        self.assertIn(PRIVATE, views.column(self.vault, "col1")["chapters"][0]["paragraphs"][0]["text"])
        note = reading_notes.save(self.vault, {"title": "云沚"})
        with patch("afr_agent.codex.run_structured", return_value=MODEL_PATCH) as model:
            dossier = reading_notes.deep_dive(self.vault, note["note_id"], synthesize=True,
                                              permission=columns.Permission(policy(self.root, versions)))
            model.assert_not_called()
            self.assertEqual(dossier["model"], "not_permitted")

    def test_complete_import_can_withdraw_below_original_coverage(self):
        topics = self.imported()
        removed = topics.pop("k-5")["events"][0]
        ledger(self.vault, topics)
        result = columns.sync_columns(self.vault)
        self.assertEqual((result["topics"], result["events"], result["unavailable"]), (4, 4, 0))
        self.assertEqual(result["actions"], {"falsify": 1})
        with self.assertRaisesRegex(RequestError, "not_found"):
            views.evidence(self.vault, [removed["id"]])
        daily = views.daily(self.vault)
        self.assertTrue(daily["sections"])
        text = json.dumps(daily["sections"], ensure_ascii=False)
        self.assertIn("撤回", text)
        self.assertNotIn(removed["id"], text)
        self.assertFalse(columns.sync_columns(self.vault)["changed"])

    def test_one_stable_support_can_belong_to_two_distinct_events(self):
        support = event(8, id="p-shared-proof", relation="佐证")
        first = dict(self.first, evidence_links=[support])
        other = event(2, evidence_links=[dict(support, relation="转载")])
        topics = {"k-1": topic(first), "k-2": topic(other, category="business-model")}
        ledger(self.vault, topics)
        result = columns.sync_columns(self.vault)
        self.assertEqual((result["events"], result["sources"], result["topics"]), (2, 3, 2))
        second = "col4.c1.01"
        for clause, ev, relation in ((PARAGRAPH, first, "佐证"), (second, other, "转载")):
            self.assertEqual({item["id"] for item in views.evidence(self.vault, clause=clause)["items"]},
                             {ev["id"], support["id"]})
            row = next(item for item in views.depth(self.vault, clause)["events"] if item["id"] == support["id"])
            self.assertEqual((row["parent"], row["relation"]), (ev["id"], relation))
        self.assertFalse(columns.sync_columns(self.vault)["changed"])
        topics.pop("k-1")
        ledger(self.vault, topics)
        self.assertEqual(columns.sync_columns(self.vault)["sources"], 2)
        self.assertEqual(views.evidence(self.vault, clause=PARAGRAPH)["items"], [])
        self.assertEqual({item["id"] for item in views.evidence(self.vault, clause=second)["items"]},
                         {other["id"], support["id"]})

    def test_mcp_only_returns_fixed_excerpt_for_mixed_event_text(self):
        private = event(2, quote=PRIVATE)
        comparison = dict(self.first, headline=PRIVATE, claim=PRIVATE, context=PRIVATE, estimate=PRIVATE,
                          to_verify=PRIVATE, relation="分歧", related_event=private["id"])
        ledger(self.vault, {TID: topic(comparison, private, main_judgment=PRIVATE)})
        gate = mcp.ResearchTools(self.vault, policy(self.root, [sha(1)]))
        read = gate.call("read_knowledge_topic", {"topic_id": TID})
        self.assertTrue(read["partial_scope"])
        self.assertNotIn(PRIVATE, json.dumps(read, ensure_ascii=False))
        self.assertEqual(read["events"][0]["claim"], comparison["quote"])
        self.assertEqual(gate.call("search_knowledge", {"query": PRIVATE, "limit": 25})["hits"], [])

    def test_reading_atomic_search_and_evidence_redact_mixed_prose(self):
        disputed = dict(self.first, headline=PRIVATE, claim=PRIVATE, context=PRIVATE, to_verify=PRIVATE)
        ledger(self.vault, {TID: topic(disputed, event(2))})
        columns.sync_columns(self.vault)
        result = views.evidence(self.vault, [disputed["id"]], versions={sha(1)})["items"][0]
        self.assertEqual(result["claim"], disputed["quote"])
        self.assertNotIn(PRIVATE, json.dumps(result, ensure_ascii=False))
        self.assertEqual(reading_search.search(self.vault, PRIVATE, versions={sha(1)})["items"], [])
        results = reading_search.search(self.vault, "云沚", versions={sha(1)})["items"]
        self.assertEqual({item["text"] for item in results}, {disputed["quote"]})
        self.assertEqual(views.evidence(self.vault, [disputed["id"]])["items"][0]["claim"], PRIVATE)

    def test_partial_index_pack_does_not_search_or_return_unapproved_comparison(self):
        index(self.vault, [self.first, event(2)])
        first = {**self.first, "linked_sources": [sha(2)], "claim": PRIVATE, "headline": PRIVATE,
                 "origin": "", "source_date": "2026-11-02", "to_verify": PRIVATE}
        with closing(storage.connect(self.vault / fast_index.INDEX_PATH)) as db, db:
            db.execute("INSERT INTO topics_cache VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                TID, "云沚", "对照", "computing", "算力", PRIVATE, "", "", "", json.dumps([first])))
        scoped = fast_index.build_research_pack(self.vault, {sha(1)}, "云沚", readonly=True)
        self.assertEqual(len(scoped["topics"]), 1)
        self.assertNotIn(PRIVATE, json.dumps(scoped, ensure_ascii=False))
        self.assertTrue(scoped["topics"][0]["partial_scope"])
        self.assertEqual(scoped["topics"][0]["recent_events"][0]["claim"], self.first["quote"])
        denied = fast_index.build_research_pack(self.vault, {sha(1)}, PRIVATE, readonly=True)
        self.assertEqual(denied["topics"], [])

    def test_dynamic_mcp_requires_both_gates_and_the_bound_inbox(self):
        intake = self.root / "inbox"
        intake.mkdir()
        binding = inbox_identity(intake)
        metadata = self.vault / ".afr"
        metadata.mkdir()
        baseline = metadata / "automatic-baseline.json"
        baseline.write_text(json.dumps({"version": 1, "inbox": binding, "sha256": [sha(1)]}))
        baseline.chmod(0o600)
        with closing(storage.connect(metadata / "workflow.sqlite")) as db, db:
            db.execute("CREATE TABLE automatic_admission(sha256,inbox_path,inbox_inode)")
            db.executemany("INSERT INTO automatic_admission VALUES(?,?,?)", [(sha(i), binding[0], binding[2]) for i in (1, 2)])
            db.execute("CREATE TABLE workflow(sha256,phase)")
            db.execute("INSERT INTO workflow VALUES(?, 'ready')", (sha(3),))
        file = policy(self.root, [sha(4)])
        file.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha(4)],
                                    "allow_new_articles": True, "allow_signed_articles": True}))
        self.assertEqual(mcp.ResearchTools(self.vault, file)._authorized_versions(), {sha(4)})
        gate = mcp.ResearchTools(self.vault, file, allow_new=True, allow_signed=True)
        self.assertEqual(gate._authorized_versions(), {sha(2), sha(3), sha(4)})
        intake.rename(self.root / "original-inbox")
        intake.mkdir()
        self.assertEqual(gate._authorized_versions(), {sha(3), sha(4)})
        file.chmod(0o640)
        self.assertEqual(gate._authorized_versions(), set())

    def test_local_summary_sources_cannot_outlive_permission(self):
        index(self.vault, [self.first])
        ledger(self.vault, {"k-1": topic(self.first)})
        columns.sync_columns(self.vault)
        # 索引可以先于专栏发布下一批签发文章。主题汇总可能命中，原子页仍为空。
        other = event(2)
        index(self.vault, [other])
        indexed = dict(other, linked_sources=[], source_date="2026-11-03")
        with closing(storage.connect(self.vault / fast_index.INDEX_PATH)) as db, db:
            db.execute("INSERT INTO topics_cache VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                TID, "青矶", "对照", "computing", "算力", PRIVATE, "", "", "", json.dumps([indexed])))
        note = reading_notes.save(self.vault, {"title": "青矶", "watch_terms": ["青矶"]})
        summary = reading_notes.deep_dive(self.vault, note["note_id"])
        self.assertEqual(summary["total"], 0)
        self.assertEqual(summary["topics"][0]["main_judgment"], PRIVATE)
        with views.books(self.vault) as db:
            self.assertTrue(views.full_scope(db, {sha(1)}))
        with self.assertRaisesRegex(RequestError, "forbidden"):
            reading_notes.dossier(self.vault, note["note_id"], versions={sha(1)})

    def test_reality_keeps_claim_when_one_legacy_rotation_date_is_incomplete(self):
        (self.vault / ".afr").mkdir()
        target = self.vault / fast_index.ROTATION_OUTBOX_PATH
        with closing(storage.connect(target)) as db, db:
            fast_index._init_rotation_outbox_schema(db)
            db.executemany("INSERT INTO rotation_signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
                (f"r-{i}", sha(i), sha(i), asof, "合成", "", "箱体观察", "", "", "[]", "[]", "[]", "", 14, "", "")
                for i, asof in ((1, "2026-12"), (2, "2026-12-11"))])
        before = (target.stat().st_mtime_ns, target.read_bytes())
        result = reality.calendar(self.vault, today=date(2026, 12, 12))
        self.assertEqual([(item["id"], item["status"]) for item in result["items"]],
                         [("r-2", "观察中"), ("r-1", "日期待核")])
        self.assertEqual((target.stat().st_mtime_ns, target.read_bytes()), before)
