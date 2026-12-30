"""低负载路径的签发回执、出箱与重启恢复回归。"""
from contextlib import closing
import fcntl
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from afr_agent import fast_index, knowledge, presentation, storage, workflow
from afr_agent.tests import test_fast_index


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
