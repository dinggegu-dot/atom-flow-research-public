from contextlib import closing
from datetime import date
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from afr_agent import (column_layout, column_views as views, columns, fast_index, knowledge, mcp,
                       reading_notes, reading_search, reality, runtime, storage)
from afr_agent.library import RequestError
from afr_agent.reading_store import BOOKS, NOTES, reader, encode
from afr_agent.tests.reading_fixture import bundle, event, index, ledger, policy, sha, topic


KEY = "col1.c1.01"
PATCH = {"body_text": "原预计18台通过验收，新一批记录只列出12台。", "bullets": ["核对复测条件。"]}


class Books(unittest.TestCase):
    def setUp(self):
        self.sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        self.root = Path(self.sandbox.name)
        self.vault = self.root / "合成 专用"
        self.vault.mkdir()
        env = patch.dict(os.environ, {"AFR_SHARED_TAXONOMY_PATH": str(self.root / "empty")})
        env.start()
        self.addCleanup(env.stop)
        self.first = event()
        self.dissent = event(2, related_event=self.first["id"], relation="分歧", estimate="验收12台",
                             headline="云沚首批只验收12台", claim="同批实际验收12台。")

    def prepare(self, *events):
        self.write(*(events or [self.first]))
        return columns.sync_columns(self.vault)

    def write(self, *events):
        ledger(self.vault, {"k-1": topic(*events)})

    def paragraph(self):
        return views.column(self.vault, "col1")["chapters"][0]["paragraphs"][0]

    def test_dry_run_empty_skeleton_and_100_percent(self):
        self.assertEqual(columns.sync_columns(self.vault, dry_run=True)["columns"], 5)
        self.assertFalse((self.vault / ".afr").exists())
        self.assertFalse(views.bootstrap(self.vault)["ready"])
        self.assertEqual(set(knowledge.CATEGORIES) - {"unclassified"}, column_layout.BY_CATEGORY.keys())
        topics = {f"k-{i}": topic(event(i), category=cat, object=f"测试对象{i}", short_title=f"测试对象{i}")
                  for i, cat in enumerate(knowledge.CATEGORIES)}
        topics["k-pool"] = topic(event(30), tier="observation", category="unclassified")
        topics["k-branch"] = topic(event(31), tier="spinoff", parent_topic_id="k-1")
        ledger(self.vault, topics)
        report = columns.sync_columns(self.vault)
        self.assertEqual(report["topics"], len(topics))
        self.assertEqual(report["L1"] + report["L2"], len(topics))
        self.assertEqual(report["chapters"], 20)
        with reader(self.vault, BOOKS) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("SELECT assigned_by FROM topic_column_map WHERE topic_id='k-pool'").fetchone()[0],
                             "affinity")
        self.assertFalse(columns.sync_columns(self.vault)["changed"])

    def test_duplicate_event_rolls_back(self):
        self.prepare()
        ledger(self.vault, {"k-1": topic(event()), "k-2": topic(event(claim="同号却不是同一项记录"))})
        with self.assertRaisesRegex(RequestError, "duplicate_event"):
            columns.sync_columns(self.vault)
        ledger(self.vault, {"k-1": topic(event(), event())})
        with self.assertRaisesRegex(RequestError, "duplicate_event"):
            columns.sync_columns(self.vault)
        self.assertEqual(views.bootstrap(self.vault)["coverage"]["events"], 1)

    def test_shared_event_one_primary_two_contexts_and_fixed_support(self):
        ev = event(reading_reason={"steps": [{"body": "先查清点单。"}, {"body": "再核编号。"}]})
        ev["support_paths"] = [ev["source_path"].replace("^e3", "^e5"), "../不受管.md#^e1"]
        index(self.vault, [ev])
        other = dict(ev, context="改查付款条件。", relation="佐证", evidence_links=[event(3, id="p-one")])
        ledger(self.vault, {"k-2": topic(other, category="business-model"), "k-1": topic(ev)})
        result = columns.sync_columns(self.vault)
        self.assertEqual((result["events"], result["topics"], result["sources"]), (1, 2, 2))
        another = "col4.c1.01"
        row = views.depth(self.vault, another)["events"][0]
        self.assertEqual((row["context_topic"], row["context"]), ("k-2", other["context"]))
        self.assertEqual(list(reading_search.references(self.vault, "付款条件")), [("事件", sha(1), ev["id"])])
        first = views.evidence(self.vault, [ev["id"]])["items"][0]
        self.assertEqual(first["steps"], ["先查清点单。", "再核编号。"])
        self.assertEqual(first["also"], [{"number": 5, "id": f"a-{sha(1)}-5"}])
        self.assertEqual(views.evidence(self.vault, [first["also"][0]["id"]])["items"][0]["evidence_number"], 5)
        with self.assertRaises(RequestError):
            views.depth(self.vault, another, versions={sha(1)})
        ledger(self.vault, {"k-1": topic(ev), "k-2": topic(other, category="business-model")})
        self.assertFalse(columns.sync_columns(self.vault)["changed"])
        ledger(self.vault, {"k-1": topic(ev)})
        self.assertEqual(columns.sync_columns(self.vault)["topics"], 1)
        with reader(self.vault, BOOKS) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_contexts").fetchone()[0], 0)

    def test_withdrawal_does_not_reassign_an_archived_evidence_reference(self):
        self.prepare()
        note = reading_notes.save(self.vault, {"title": "云沚", "watch_terms": ["云沚"]})
        original = reading_notes.deep_dive(self.vault, note["note_id"])
        self.assertEqual(original["items"][0]["id"], self.first["id"])
        self.write(event(2))
        columns.sync_columns(self.vault)
        saved = reading_notes.dossier(self.vault, note["note_id"])
        self.assertNotIn("id", saved["items"][0])
        self.assertIn("已不在", saved["items"][0]["title"])

    def test_unsigned_cache_entry_and_company_only_term(self):
        index(self.vault, [self.first, self.dissent])
        with closing(storage.connect(self.vault / fast_index.INDEX_PATH)) as db, db:
            db.execute("UPDATE articles SET state='review_pending' WHERE sha256=?", (sha(2),))
        self.assertEqual(self.prepare()["articles"], 1)
        self.assertEqual(list(reading_search.references(self.vault, "000999.BJ")),
                         [("观点", sha(1), self.first["viewpoint_id"])])
        self.assertTrue(all(s == sha(1) for _, s, _ in reading_search.references(self.vault, "云沚")))
        self.assertEqual(views.evidence(self.vault, [f"a-{sha(2)}-3"])["items"], [])

    def test_shared_fts_filters_before_limit_and_never_rewrites_the_index(self):
        index(self.vault, [event(i) for i in range(1, 141)])
        def files():
            return {p.name: (p.stat().st_size, p.stat().st_mtime_ns)
                    for p in (self.vault / ".afr").glob("search-index.sqlite*")}
        before = files()
        result = fast_index.build_research_pack(self.vault, frozenset({sha(140)}), "云沚",
                                                readonly=True, include_finance_feedback=False)
        self.assertEqual({item["sha256"] for item in result["passages"]}, {sha(140)})
        self.assertEqual({item["sha256"] for item in result["viewpoints"]}, {sha(140)})
        self.assertEqual(files(), before)

    def test_corroboration_does_not_rewrite_or_move_watermark(self):
        self.prepare()
        views.watermark(self.vault, "col1", 1)
        before = self.paragraph()
        support = event(3, id="p-add", relation="佐证")
        self.write(dict(self.first, evidence_links=[support]))
        with patch("afr_agent.runtime.runner_for", side_effect=AssertionError):
            report = columns.sync_columns(self.vault, approvals=policy(self.root, [sha(1), sha(3)]))
        self.assertEqual(report["actions"], {"corroborate": 1})
        self.assertEqual((report["global_rev"], report["events"], report["sources"]), (1, 1, 2))
        self.assertEqual(self.paragraph()["text"], before["text"])
        self.assertEqual(self.paragraph()["evidence_count"], 2)
        self.assertFalse(self.paragraph()["is_new"])
        self.assertEqual(len(views.evidence(self.vault, clause=KEY)["items"]), 2)
        self.write(dict(self.first, evidence_links=[support]), event(4, relation="佐证", related_event="e-test-1"))
        self.assertEqual(columns.sync_columns(self.vault)["actions"], {"corroborate": 1})
        self.assertEqual(self.paragraph()["evidence_count"], 3)
        self.assertEqual(self.paragraph()["l2"], 1)
        self.assertFalse(columns.sync_columns(self.vault)["changed"])

    def test_change_sequence_diff_across_multiple_versions_and_late_tabs(self):
        self.prepare()
        views.watermark(self.vault, "col1", 1)
        self.write(self.first, self.dissent)
        with patch("afr_agent.codex.run_structured", return_value=PATCH) as model:
            result = columns.sync_columns(self.vault, policy(self.root, [sha(1), sha(2)]))
        self.assertEqual(result["model"], {"revised": 1})
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.paragraph()["text"], PATCH["body_text"])
        self.assertTrue(self.paragraph()["has_dispute"])
        self.write(self.first, self.dissent, event(9, kind="更正"))
        self.assertEqual(columns.sync_columns(self.vault)["actions"], {"falsify": 1})
        self.assertEqual(self.paragraph()["previous"]["body_text"], topic()["main_judgment"])
        self.assertTrue(self.paragraph()["previous"]["changed"])
        self.assertTrue(self.paragraph()["is_new"])
        views.watermark(self.vault, "col1", 3)
        views.watermark(self.vault, "col1", 2)
        self.assertFalse(self.paragraph()["is_new"])
        with self.assertRaises(RequestError):
            views.watermark(self.vault, None, 4)

    def test_mixed_attached_sources_destination_and_permissions(self):
        self.prepare(dict(self.first, evidence_links=[event(3, id="p-other", relation="佐证")]))
        self.write(dict(self.first, evidence_links=[event(3, id="p-other", relation="佐证")]), self.dissent)
        with patch("afr_agent.codex.run_structured", side_effect=AssertionError):
            result = columns.sync_columns(self.vault, policy(self.root, [sha(1), sha(2)]))
            self.assertEqual(result["model"], {"not_permitted": 1})
            self.assertFalse(self.paragraph()["previous"]["changed"])
            self.assertEqual(self.paragraph()["last_action"], "dispute")
            self.assertIn("12台", self.paragraph()["delta_note"])
            history = [dict(self.first, evidence_links=[event(3, id="p-other", relation="佐证")]), self.dissent]
            for i, (dest, mode) in enumerate([("Google Antigravity", 0o600), ("OpenAI Codex", 0o644),
                                                ("OpenAI Codex", 0o400), ("OpenAI Codex", 0o700)], 5):
                history.append(event(i, relation="进展", stage="量产"))
                self.write(*history)
                result = columns.sync_columns(self.vault, policy(self.root, [sha(j) for j in range(12)], dest, mode))
                self.assertEqual(result["model"], {"not_permitted": 1})
        scope = frozenset({sha(1), sha(2)})
        self.assertEqual(views.bootstrap(self.vault, scope)["columns"], [])
        with self.assertRaises(RequestError):
            views.depth(self.vault, KEY, versions=scope)

    def test_mcp_supplement_is_part_of_summary_scope(self):
        mixed = topic(dict(self.first, evidence_links=[event(7, id="p-extra", relation="佐证")]))
        approved, full = mcp.ResearchTools._authorized_topic_events(mixed, {sha(1)}, {})
        self.assertFalse(full)
        self.assertNotIn("evidence_links", approved[0])
        info = mcp.ResearchTools._knowledge_topic_summary("k-1", mixed, approved, full)
        self.assertNotIn("main_judgment", info)
        self.assertFalse(info["object"])

    def test_style_gate_and_one_repair(self):
        for text in ("不是开工而是投产", "一边是试点，另一边是扩产", "说白了", "换句话说", "综上所述",
                     "值得注意的是", "赋能", "抓手", "范式跃迁", "共振重构", "附件.PdF", "路径.docx", "材料转写"):
            self.assertTrue(columns.lint_research_prose(text), text)
        self.assertEqual(columns.lint_research_prose(PATCH["body_text"]), [])
        self.prepare()
        self.write(self.first, self.dissent)
        bad = dict(PATCH, body_text="值得注意的是，试验尚未结束。")
        with patch("afr_agent.codex.run_structured", side_effect=[bad, bad]) as model:
            result = columns.sync_columns(self.vault, policy(self.root, [sha(1), sha(2)]))
        self.assertEqual(model.call_count, 2)
        self.assertEqual(model.call_args.args[1]["repair"][0]["position"], 1)
        self.assertEqual(result["model"], {"prose_rejected": 1})
        self.assertEqual(self.paragraph()["text"], topic()["main_judgment"])

    def test_revocation_before_repair_and_antigravity_destination(self):
        self.prepare()
        self.write(self.first, self.dissent)
        file = policy(self.root, [sha(1), sha(2)], "Google Antigravity")
        def revoke(*_):
            file.chmod(0o644)
            return dict(PATCH, body_text="说白了")
        with patch("afr_agent.antigravity.run_structured", side_effect=revoke) as model:
            config = runtime.RuntimeConfig(runtime.Route(runtime.ANTIGRAVITY))
            self.assertEqual(columns.sync_columns(self.vault, file, config)["model"], {"not_permitted": 1})
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.paragraph()["text"], topic()["main_judgment"])

    def test_three_patch_limit_quantitative_and_phase_changes(self):
        topics = {f"k-{i}": topic(event(i)) for i in range(1, 5)}
        ledger(self.vault, topics)
        columns.sync_columns(self.vault)
        for i, t in enumerate(topics.values(), 1):
            t["events"].append(event(i + 10, relation="佐证", related_event=f"e-test-{i}",
                                     stage="量产" if i < 3 else "试点", estimate="验收18台" if i < 3 else "验收25台"))
        ledger(self.vault, topics)
        with patch("afr_agent.codex.run_structured", return_value=PATCH) as model:
            report = columns.sync_columns(self.vault, policy(self.root, [sha(k) for k in range(15)]))
        self.assertEqual(report["actions"], {"advance": 2, "dispute": 2})
        self.assertEqual(model.call_count, 3)
        self.assertEqual(report["pending_clauses"], 1)
        for call in model.call_args_list:
            self.assertEqual(len(call.args[1]["events"]), 1)
            self.assertNotIn("source_path", encode(call.args[1]))

    def test_watch_then_explicit_revision_consumes_only_eligible_changes_once(self):
        self.prepare()
        self.write(self.first, self.dissent)
        with patch("afr_agent.runtime.runner_for", side_effect=AssertionError):
            columns.sync_if_enabled(self.vault)
            denied = columns.sync_columns(self.vault, policy(self.root, [sha(1)]))
        self.assertEqual(denied["model"], {"not_permitted": 1})
        self.assertEqual((denied["global_rev"], denied["pending_clauses"]), (2, 1))
        views.watermark(self.vault, "col1", 2)
        permit = policy(self.root, [sha(1), sha(2)])
        with patch("afr_agent.codex.run_structured", return_value=PATCH) as model:
            accepted = columns.sync_columns(self.vault, permit)
            self.assertEqual((accepted["global_rev"], accepted["pending_clauses"]), (3, 0))
            self.assertEqual(self.paragraph()["text"], PATCH["body_text"])
            self.assertTrue(self.paragraph()["is_new"])
            self.assertFalse(columns.sync_columns(self.vault, permit)["changed"])
            model.assert_called_once()

    def test_revoked_during_model_does_not_commit_text_or_lose_pending(self):
        self.prepare()
        self.write(self.first, self.dissent)
        permit = policy(self.root, [sha(1), sha(2)])
        def revoke(*_):
            permit.chmod(0o644)
            return PATCH
        with patch("afr_agent.codex.run_structured", side_effect=revoke):
            result = columns.sync_columns(self.vault, permit)
        self.assertEqual(result["model"], {"not_permitted": 1})
        self.assertEqual((self.paragraph()["text"], result["pending_clauses"]), (topic()["main_judgment"], 1))

    def test_import_roundtrip_and_no_overwrite(self):
        b = bundle()
        folder = self.root / "out"
        with patch("afr_agent.runtime.runner_for", side_effect=AssertionError):
            columns.import_bundle(self.vault, b, dry_run=True)
            self.assertFalse((self.vault / ".afr").exists())
            r = columns.import_bundle(self.vault, b)
            self.assertEqual((r["global_rev"], r["tables"], r["events"]), (1, 6, 5))
            self.assertFalse(columns.import_bundle(self.vault, b)["changed"])
            self.assertEqual(self.paragraph()["text"], "保留基线正文1。")
            self.assertEqual(self.paragraph()["cross_links"][0]["target_clause_id"], "col4.c1.01")
            self.assertEqual(columns.export_markdown(self.vault, folder)["exported"], 6)
        self.assertEqual(len(list(folder.glob("*.md"))), 6)
        self.assertEqual((folder / "01-专栏.md").read_text().count("| 分组 | 数量 |"), 2)
        b["columns"][0]["title"] = "不能覆盖"
        with self.assertRaises(RequestError):
            columns.import_bundle(self.vault, b)
        with self.assertRaises(RequestError):
            columns.export_markdown(self.vault, self.vault / "out")
        with self.assertRaises(RequestError):
            columns.export_markdown(self.vault, folder)

    def test_import_augments_from_ledger(self):
        b = bundle()
        b["meta"]["approved_events_total"] = 8
        self.assertEqual(columns.import_bundle(self.vault, b, dry_run=True)["unavailable"], 3)
        ts = {f"k-{i}": topic(event(i)) for i in range(1, 6)}
        ts["k-2"]["events"].extend([event(i) for i in range(6, 9)])
        ledger(self.vault, ts)
        result = columns.import_bundle(self.vault, b)
        self.assertEqual((result["L1"], result["L2"], result["unavailable"]), (5, 3, 0))
        self.assertEqual(views.column(self.vault, "col2")["chapters"][0]["paragraphs"][0]["l2"], 3)

    def test_depth_real_anchors_company_and_no_file_escape(self):
        index(self.vault, [self.first, self.dissent])
        self.prepare(self.first, self.dissent)
        data = views.depth(self.vault, KEY, limit=1)
        self.assertEqual(data["next"], 1)
        self.assertEqual(data["companies"][0]["stage_level"], "L4")
        self.assertEqual(data["companies"][0]["pfboec"], "B")
        result = views.evidence(self.vault, [self.first["id"]])["items"][0]
        self.assertEqual([x["number"] for x in result["passage_window"]], [1, 2, 3, 4, 5])
        self.assertTrue(result["passage_window"][2]["is_anchor"])
        self.assertTrue(result["obsidian_uri"].endswith("%23%5Ee3"))
        self.assertIn("%20", result["obsidian_uri"])
        file = self.vault / self.first["source_path"].split("#")[0]
        other = self.root / "outside"
        file.rename(other)
        file.symlink_to(other)
        with self.assertRaises(RequestError):
            views.evidence(self.vault, [self.first["id"]])

    def test_rotation_never_projected_as_company(self):
        e = event(1, article_title="大盘市场节奏与板块轮动周报",
                  quote="大盘箱体震荡，量能缩小，板块轮动，高低切，持仓纪律，右侧信号。")
        index(self.vault, [e])
        self.prepare(e)
        self.assertEqual(views.depth(self.vault, KEY)["companies"], [])

    def test_separate_notes_dossier_full_page_and_stale_edit(self):
        events = [event(i) for i in range(1, 32)]
        index(self.vault, events)
        self.prepare(*events)
        note = reading_notes.save(self.vault, dict(title="交付了吗", watch_terms=["云沚"], body="个人批注",
                                                    target_clause_id=KEY))
        self.assertEqual(reading_notes.notes(self.vault)["items"][0], note)
        with patch("afr_agent.runtime.runner_for", side_effect=AssertionError):
            result = reading_notes.deep_dive(self.vault, note["note_id"])
        self.assertEqual(result["counts"], {"事件": 31, "观点": 31, "原文": 31})
        pages = list(result["items"])
        while result["next"]:
            result = reading_notes.dossier(self.vault, note["note_id"], offset=result["next"])
            pages.extend(result["items"])
        self.assertEqual({item["sha256"] for item in pages}, {sha(i) for i in range(1, 32)})
        self.assertEqual(len(pages), 93)
        self.assertEqual(len(reading_search.search(self.vault, "云沚", versions={sha(1)})["items"]), 3)
        changed = reading_notes.save(self.vault, dict(note, status="archived"))
        with self.assertRaisesRegex(RequestError, "note_changed"):
            reading_notes.save(self.vault, note)
        self.assertTrue(changed["has_dossier"])
        self.assertEqual((self.vault / NOTES).stat().st_mode & 0o777, 0o600)

    def test_matching_new_viewpoints_then_dissent_and_synthesis(self):
        self.prepare()
        n = reading_notes.save(self.vault, dict(title="试验？", body="仅本机手记", watch_terms=["云沚"]))
        index(self.vault, [event(8)])
        self.assertEqual(columns.sync_columns(self.vault)["hits"], 1)
        self.write(self.first, self.dissent)
        result = columns.sync_columns(self.vault)
        self.assertEqual(result["hits"], 1)
        self.assertEqual(views.daily(self.vault)["sections"][0]["heading"], "直击你在盯的悬念")
        self.assertEqual(views.daily(self.vault)["hits"][0]["action"], "dispute")
        gate = columns.Permission(policy(self.root, [sha(1), sha(2)]))
        with patch("afr_agent.codex.run_structured", return_value=PATCH) as model:
            run = reading_notes.deep_dive(self.vault, n["note_id"], permission=gate, synthesize=True)
            self.assertEqual(run["model"], "not_permitted")
            model.assert_not_called()
            policy(self.root, [sha(1), sha(2), sha(8)])
            run = reading_notes.deep_dive(self.vault, n["note_id"], permission=gate, synthesize=True)
            self.assertEqual(run["model"], "revised")
            self.assertNotIn("仅本机手记", encode(model.call_args.args[1]))

    def test_symlink_database_and_sqlite_sidecars_refused(self):
        other = self.root / "outside"
        other.write_bytes(b"unchanged")
        (self.vault / ".afr").mkdir()
        for suffix in ("", "-wal", "-shm", "-journal"):
            link = self.vault / (BOOKS + suffix)
            link.symlink_to(other)
            with self.assertRaises(RequestError):
                columns.sync_columns(self.vault)
            link.unlink()
            self.assertEqual(other.read_bytes(), b"unchanged")

    def test_vanishing_sidecar_is_rechecked_without_trusting_replacement(self):
        main = self.vault / BOOKS
        main.parent.mkdir()
        with closing(storage.connect(main)) as db:
            db.execute("CREATE TABLE sample(id INTEGER)")
        wal = Path(str(main) + "-wal")
        wal.touch()
        values = list(wal.lstat())
        values[3] = 0  # macOS 上刚被 SQLite unlink 的目录项。
        wal.unlink()
        normal = Path.lstat
        for replace in (False, True):
            checked = []

            def changing(path):
                if path == wal and not checked:
                    checked.append(True)
                    if replace:
                        wal.symlink_to(main)
                    return os.stat_result(values)
                return normal(path)

            with patch.object(Path, "lstat", new=changing):
                if replace:
                    with self.assertRaisesRegex(RequestError, "invalid_path"), reader(self.vault, BOOKS):
                        self.fail("第二次检查不得放过新出现的链接")
                else:
                    with reader(self.vault, BOOKS) as db:
                        self.assertEqual(db.execute("SELECT count(*) FROM sample").fetchone()[0], 0)
                self.assertEqual(checked, [True])

    def test_empty_wal_cannot_create_shm_and_live_wal_returns_committed_rows(self):
        feedback = self.vault / fast_index.FEEDBACK_DB_PATH
        feedback.parent.mkdir()
        wal, shm = (Path(str(feedback) + suffix) for suffix in ("-wal", "-shm"))
        with closing(storage.connect(feedback)) as db, db:
            db.execute("CREATE TABLE sample(value INTEGER)")
        wal.touch()
        self.assertFalse(shm.exists())

        def read():
            with reader(self.vault, fast_index.FEEDBACK_DB_PATH) as db:
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("DELETE FROM sample")
                return [row[0] for row in db.execute("SELECT value FROM sample")]

        self.assertEqual(read(), [])
        self.assertFalse(shm.exists())
        with closing(storage.connect(feedback)) as db:
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("INSERT INTO sample VALUES(7)")
            db.commit()
            db.execute("INSERT INTO sample VALUES(8)")
            self.assertGreater(wal.stat().st_size, 0)
            self.assertEqual(read(), [7])
            db.rollback()
            copy = self.vault / fast_index.CLAIMS_OUTBOX_PATH
            copy.write_bytes(feedback.read_bytes())
            Path(str(copy) + "-wal").write_bytes(wal.read_bytes())
            with self.assertRaisesRegex(RequestError, "incomplete_wal_snapshot"):
                with reader(self.vault, fast_index.CLAIMS_OUTBOX_PATH):
                    self.fail("缺少共享索引的离线 WAL 不能写回原目录")
            self.assertFalse(Path(str(copy) + "-shm").exists())

    def test_reality_read_only_with_feedback_and_snapshot(self):
        self.prepare()
        feedback = self.vault / fast_index.FEEDBACK_DB_PATH
        claims = self.vault / fast_index.CLAIMS_OUTBOX_PATH
        rotation = self.vault / fast_index.ROTATION_OUTBOX_PATH
        with closing(storage.connect(feedback)) as db, db:
            db.executescript("""CREATE TABLE source_feedback(source_org,total_scored,hit_count,partial_count,
                miss_count,invalidated_count,hit_rate_pct,updated_at);
                INSERT INTO source_feedback VALUES ('虚构云沚检测站',6,3,1,1,1,50,'2026-12-01');
                CREATE TABLE scored_claims_log(claim_id,verify_status,verify_note);
                INSERT INTO scored_claims_log VALUES('x','invalidated','验收口径已更正');""")
        with closing(storage.connect(claims)) as db, db:
            fast_index._init_claims_outbox_schema(db)
            for cid, due in [("x", "2026-11-01"), ("y", "2026-12-01"), ("z", "2027-01-05")]:
                db.execute("INSERT INTO verifiable_claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (cid, sha(1), "合成", self.first["origin"], "", "", "", "", "合成核验", "验收单",
                            due, "", "", "[]", self.first["source_path"], 3, ""))
        with closing(storage.connect(rotation)) as db, db:
            fast_index._init_rotation_outbox_schema(db)
            db.execute("INSERT INTO rotation_signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("r", sha(2), sha(2), "2026-11-01", "合成", "", "箱体观察", "", "", "[]", "[]",
                        '["跌破下沿"]', "", 14, "2026-11-15", ""))
        before = {f: (f.stat().st_mtime_ns, f.read_bytes()) for f in (feedback, claims, rotation)}
        snap = {"metric_key": "test", "label": "验收", "latest_value": 18, "unit": "台",
                "asof_date": "2026-11-12", "source": "合成快照"}
        self.assertEqual(reality.import_snapshot(self.vault, [snap])["imported"], 1)
        self.assertEqual(reality.import_snapshot(self.vault, [dict(snap, asof_date="2025-01-01")])["imported"], 0)
        result = reality.calendar(self.vault, today=date(2026, 12, 15))
        self.assertEqual([i["status"] for i in result["items"]], ["证伪", "已过观察期", "逾期待验", "即将到期"])
        self.assertEqual(len(result["metrics"]), 1)
        self.assertEqual(self.paragraph()["reminder"]["status"], "证伪")
        self.assertEqual(views.evidence(self.vault, ["e-test-1"])["items"][0]["scorecard"]["rate"], 50)
        self.assertEqual(before, {f: (f.stat().st_mtime_ns, f.read_bytes()) for f in before})
