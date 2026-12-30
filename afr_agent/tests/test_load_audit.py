"""低负载路径的签发回执、出箱与重启恢复回归。"""
from contextlib import closing
import fcntl
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from afr_agent import fast_index, intake, knowledge, presentation, rotation_genre, semantic, storage, workflow
from afr_agent.tests import test_fast_index


class ArticleOutputTests(unittest.TestCase):
    def test_quarters_and_publication_days(self):
        for quarter, end in enumerate(("03-31", "06-30", "09-30", "12-31"), 1):
            numeral = "一二三四"[quarter - 1]
            for label in (f"年{numeral}季度", f"年第{numeral}季度", f"年{quarter}季度", f"Q{quarter}"):
                with self.subTest(label=label):
                    due = fast_index._infer_claim_due_date(f"预计2027{label}交付", "2026-01-10")
                    self.assertEqual(due, f"2027-{end}")
        resolve = fast_index._resolve_article_published_date
        self.assertEqual(resolve("2024年6月15亿元订单", "", "2024-01-10"), "2024-01-10")
        self.assertEqual(resolve("2024年6月15 亿元订单", "", "2024-01-10"), "2024-01-10")
        self.assertEqual(resolve("2024年6月15日订单", ""), "2024-06-15")
        self.assertEqual(resolve("2099-01-10 展望", "2024-02-30", "2099-01-01"), "")

    def test_signed_scope_shrink_retry_restore_and_cold_rebuild(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            vault, inbox = root / "vault", root / "inbox"
            vault.mkdir()
            inbox.mkdir()
            claim = "预计2027年一季度大盘回踩5日线后市场涨幅突破15%。"
            text = "今天大盘放量反弹，昨天银行下跌为硬科技与算力让路。当前仍是底部反弹阶段，半仓滚动高低切，跌破5日线控制风险。" + claim
            group = dict(title="大盘节奏与板块轮动", branch="大盘节奏", start=1, end=1,
                         summary=text, argument=text, viewpoints=[
                             dict(speaker="虚构观测组", kind="forecast", judgment=claim, grounds=[],
                                  conditions=[], evidence=[dict(number=1, quote=claim)])])
            (inbox / "2024-12-01大盘节奏与板块轮动.md").write_text(text)
            entry, = intake.scan(vault, inbox)["added"]
            sha = entry["sha256"]
            policy = root / "policy.json"
            policy.touch(mode=0o600)
            policy.write_text(json.dumps(dict(destination="OpenAI Codex", sha256=[sha])))
            with patch.object(semantic.codex, "run_structured", side_effect=[
                {"groups": [group]}, {"passed": True, "issues": []},
            ]):
                semantic.process(vault, sha, policy, preserve_original=True)

            direct = rotation_genre.extract_rotation_signal("直接录入", "大盘回踩，控制仓位。", asof_date="2024-12-01")
            rotation_genre.write_rotation_signal_outbox(vault, direct)
            signed, empty = frozenset([sha]), frozenset()

            def check(versions):
                stamp = fast_index.refresh_all_outputs(vault, versions)
                expected = len(versions)
                for path, table, count in (
                    (fast_index.ROTATION_OUTBOX_PATH, "rotation_signals", expected + 1),
                    (fast_index.CLAIMS_OUTBOX_PATH, "verifiable_claims", expected),
                    (fast_index.TECH_OUTBOX_PATH, "tech_insights", expected),
                    (fast_index.EVENTS_OUTBOX_PATH, "finance_events", 2 * expected + 1),
                ):
                    with closing(storage.connect(vault / path, readonly=True)) as db:
                        self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], count, table)
                        self.assertEqual(stamp[table], count, table)
                        if table == "rotation_signals":
                            self.assertIn((direct["signal_id"], ""), db.execute(
                                "SELECT signal_id,source_sha256 FROM rotation_signals").fetchall())
                        if table == "verifiable_claims" and expected:
                            self.assertEqual(db.execute("SELECT due_date FROM verifiable_claims").fetchone()[0],
                                             "2027-03-31")

            check(signed)
            with patch.object(fast_index, "sync_finance_events", side_effect=sqlite3.OperationalError):
                with self.assertRaises(sqlite3.OperationalError):
                    fast_index.refresh_all_outputs(vault, empty)
            check(signed)
            check(empty)
            check(empty)
            check(signed)
            (vault / fast_index.INDEX_PATH).rename(vault / "old-index")
            check(empty)


class OutputRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.sample = test_fast_index.FastIndexTests()
        self.sample.setUp()
        self.addCleanup(self.sample.tearDown)
        self.vault = self.sample.vault.resolve()
        self.inbox = self.sample.inbox.resolve()
        self.sha = self.sample.pub_sha
        (self.vault / ".afr/legacy-import-manifest.json").unlink(missing_ok=True)
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES(?, '', 1, 'ready')", (self.sha,))
            db.execute("INSERT INTO domain_navigation_verified VALUES (?)", (self.sha,))

    def article_state(self):
        with closing(storage.connect(self.vault / fast_index.INDEX_PATH, readonly=True)) as db:
            return db.execute("SELECT state FROM articles WHERE sha256=?", (self.sha,)).fetchone()[0]

    def test_legacy_stamp_is_upgraded_once_without_changing_schema(self):
        prev = fast_index.refresh_all_outputs(self.vault)
        del prev["article_scope_tracked"]
        (self.vault / fast_index.OUTPUTS_STAMP_PATH).write_text(json.dumps(prev))
        errors = []
        with closing(workflow.database(self.vault)) as db:
            result = workflow._maybe_refresh_fast_outputs(self.vault, db, errors)
            self.assertEqual(result["schema"], prev["schema"])
            self.assertTrue(result["article_scope_tracked"])
            self.assertIsNone(workflow._maybe_refresh_fast_outputs(self.vault, db, errors))
        self.assertEqual(errors, [])

    def test_watch_refreshes_when_last_ready_article_is_removed(self):
        self.assertEqual(fast_index.refresh_all_outputs(self.vault)["signed_articles"], 1)
        errors = []
        with closing(workflow.database(self.vault)) as db:
            with db:
                db.execute("DELETE FROM workflow WHERE sha256=?", (self.sha,))
            result = workflow._maybe_refresh_fast_outputs(self.vault, db, errors)
            self.assertEqual(errors, [])
            self.assertEqual(result["signed_articles"], 0)
            self.assertIsNone(workflow._maybe_refresh_fast_outputs(self.vault, db, errors))
        self.assertEqual(self.article_state(), "reviewed")

    def test_warm_index_revalidates_changed_review_and_recovers_on_repair(self):
        fast_index.refresh_all_outputs(self.vault)
        self.assertEqual(self.article_state(), "reviewed")
        receipt = next((self.vault / ".afr" / "analysis" / self.sha).glob("*-reviewer.json"))
        original = receipt.read_bytes()
        receipt.write_bytes(b"{}")
        fast_index.refresh_all_outputs(self.vault)
        self.assertEqual(self.article_state(), "review_pending")
        self.assertEqual(fast_index.list_verifiable_claims(self.vault, frozenset([self.sha]))["count"], 0)
        receipt.write_bytes(original)
        fast_index.refresh_all_outputs(self.vault)
        self.assertEqual(self.article_state(), "reviewed")

    def test_watch_repairs_missing_logic_output_and_drains_external_index_wal(self):
        with workflow.WatchJobs() as jobs:
            workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)
            logic_path = self.vault / fast_index.OUTBOX_PATH
            self.assertTrue(logic_path.is_file())
            workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)
            self.assertIsNotNone(jobs.idle)
            logic_path.unlink()
            workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)
            self.assertTrue(logic_path.is_file())

            with closing(storage.connect(self.vault / fast_index.INDEX_PATH)) as writer:
                with writer:
                    writer.execute("INSERT OR REPLACE INTO output_dirty(sha256) VALUES(?)", (self.sha,))
                workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)
                self.assertEqual(writer.execute("SELECT count(*) FROM output_dirty").fetchone()[0], 0)

    def test_incomplete_projection_source_does_not_interrupt_intake_or_rewrite_ledger(self):
        path = self.vault / knowledge.STATE / "ledger.json"
        before = path.read_bytes()
        (self.inbox / "增量.md").write_text("精简旧记录不应打断其余材料收录。")
        with workflow.WatchJobs() as jobs:
            result = workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)
            self.assertEqual(result["collected"], 1)
            self.assertIn("invalid_knowledge_state", {item["error"] for item in result["errors"]})
            self.assertEqual(path.read_bytes(), before)
            workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)
            with patch.object(knowledge, "refresh_views", side_effect=AssertionError):
                cached = workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)
            self.assertIn("invalid_knowledge_state", {item["error"] for item in cached["errors"]})
            # 隔离的合成夹具恢复成可用空账本后，下一轮即应解除这一错误。
            replacement = path.with_name("empty.json")
            empty = knowledge._state(replacement)
            with self.assertRaisesRegex(knowledge.RequestError, "user_edit_conflict"):
                knowledge._save(path, empty)
            self.assertEqual(path.read_bytes(), before)
            knowledge._save(replacement, empty)
            replacement.replace(path)
            repaired = workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)
            self.assertNotIn("invalid_knowledge_state", {item["error"] for item in repaired["errors"]})

    def test_source_outbox_read_error_preserves_pending_work(self):
        source = self.vault / fast_index.OUTBOX_PATH
        real_connect = storage.connect

        def connect(path, **options):
            if path == source and options.get("readonly"):
                raise sqlite3.OperationalError("synthetic locked source")
            return real_connect(path, **options)

        with patch.object(storage, "connect", side_effect=connect):
            with self.assertRaises(sqlite3.OperationalError):
                fast_index.refresh_all_outputs(self.vault)
        with closing(storage.connect(self.vault / fast_index.INDEX_PATH, readonly=True)) as db:
            self.assertEqual(db.execute("SELECT sha256 FROM output_dirty").fetchall(), [(self.sha,)])
        self.assertGreater(fast_index.refresh_all_outputs(self.vault)["finance_events"], 0)

    def test_failed_preview_flush_leaves_no_temporary_file(self):
        folder, _ = presentation.evidence_for(self.vault, self.sample.priv_sha)
        original = set(folder.iterdir())
        with patch("os.fsync", side_effect=OSError("synthetic flush failure")):
            self.assertIsNone(presentation.write_fast_preview(self.vault, self.sample.priv_sha))
        self.assertEqual(set(folder.iterdir()), original)


class ViewRecoveryTests(unittest.TestCase):
    def test_live_watch_replays_dirty_view_and_clears_marker(self):
        with TemporaryDirectory() as root, workflow.WatchJobs() as jobs:
            vault, inbox = (Path(root).resolve() / name for name in ("vault", "inbox"))
            vault.mkdir()
            inbox.mkdir()
            ledger = vault / knowledge.STATE / "ledger.json"
            ledger.parent.mkdir(parents=True)
            knowledge._save(ledger, knowledge._state(ledger))
            knowledge.refresh_on_startup(vault)
            workflow.cycle(vault, inbox, jobs=jobs)
            self.assertIsNotNone(jobs.idle)
            self.assertTrue(ledger.with_name("views.signature").is_file())
            marker = ledger.with_name("views.dirty")
            marker.touch()
            with patch.object(knowledge, "refresh_views", wraps=knowledge.refresh_views) as refresh:
                workflow.cycle(vault, inbox, jobs=jobs)
                refresh.assert_called_once()
            self.assertFalse(marker.exists())

    def test_view_failure_and_busy_lock_do_not_swallow_next_retry(self):
        with TemporaryDirectory() as root, workflow.WatchJobs() as jobs:
            vault, inbox = (Path(root).resolve() / name for name in ("vault", "inbox"))
            vault.mkdir()
            inbox.mkdir()
            ledger = vault / knowledge.STATE / "ledger.json"
            ledger.parent.mkdir(parents=True)
            knowledge._save(ledger, knowledge._state(ledger))
            with patch.object(knowledge, "_save", side_effect=OSError("synthetic disk failure")):
                with self.assertRaises(OSError):
                    knowledge.refresh_views(vault, force=True)
            marker = vault / knowledge.VIEWS_DIRTY
            self.assertTrue(marker.is_file())
            with ledger.with_name("lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                workflow.cycle(vault, inbox, jobs=jobs)
                self.assertIsNone(jobs.idle)
                self.assertTrue(marker.is_file())
            workflow.cycle(vault, inbox, jobs=jobs)
            self.assertFalse(marker.exists())

    def test_completed_knowledge_task_wakes_wait_and_workers_are_joined(self):
        with workflow.WatchJobs() as jobs:
            jobs._knowledge = jobs._knowledge_pool.submit(lambda: "done")
            self.assertEqual(jobs._knowledge.result(timeout=1), "done")
            workers = set(jobs._knowledge_pool._threads)
            self.assertTrue(workers)
            with patch.object(workflow.time, "sleep", side_effect=AssertionError("missed completion")):
                jobs.wait(60)
        self.assertTrue(all(not worker.is_alive() for worker in workers))
