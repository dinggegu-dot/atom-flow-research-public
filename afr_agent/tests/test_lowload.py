"""监听与签发的热路径测试。精确耗时另见 scripts/benchmark_lowload.py。"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from afr_agent import dashboard, fast_index, intake, knowledge, semantic, storage, workflow
from afr_agent.tests import test_fast_index


class WatchIdleTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.vault, self.inbox, self.policy = (Path(root.name).resolve() / p for p in ("vault", "inbox", "policy"))
        self.vault.mkdir()
        self.inbox.mkdir()
        self.policy.touch(mode=0o600)
        self.policy.write_text("{}")
        self.jobs = self.enterContext(workflow.WatchJobs())

    def cycle(self, settle=0):
        return workflow.cycle(self.vault, self.inbox, self.policy, jobs=self.jobs, settle_seconds=settle)

    def test_sqlite_connection_schema_cache_and_parallel_reader(self):
        with patch.object(workflow, "_create_schema", wraps=workflow._create_schema) as create, (
            closing(workflow.database(self.vault))
        ) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(writer.execute("PRAGMA synchronous").fetchone()[0], 1)
            self.assertEqual(writer.execute("PRAGMA temp_store").fetchone()[0], 2)
            with closing(workflow.database(self.vault)):
                pass
            self.assertEqual(create.call_count, 1)
            # 修改表结构后，不能继续沿用旧的进程内命中。
            writer.execute("DROP TABLE domain_navigation")
            with closing(workflow.database(self.vault)) as check:
                check.execute("SELECT * FROM domain_navigation").fetchall()
            self.assertEqual(create.call_count, 2)
            with closing(storage.connect(self.vault / ".afr/workflow.sqlite", readonly=True)) as reader:
                writer.execute("INSERT INTO domain_navigation VALUES ('demo')")
                self.assertEqual(reader.execute("SELECT count(*) FROM domain_navigation").fetchone()[0], 0)
                with self.assertRaises(sqlite3.OperationalError):
                    reader.execute("DELETE FROM domain_navigation")
                writer.commit()
                self.assertEqual(reader.execute("SELECT count(*) FROM domain_navigation").fetchone()[0], 1)

    def test_no_open_or_scan_when_idle_nested_addition_and_in_place_rewrite(self):
        nested = self.inbox / "一组"
        nested.mkdir()
        self.cycle()
        with patch.object(storage, "connect", side_effect=AssertionError), \
                patch.object(workflow, "scan", side_effect=AssertionError):
            for _ in range(10):
                self.assertEqual(self.cycle()["collected"], 0)
        path = nested / "样本.md"
        path.write_text("合成样本甲")
        self.assertEqual(self.cycle(3600)["settling"], 1)
        self.assertEqual(self.cycle(3600)["settling"], 1)
        self.assertEqual(self.cycle()["collected"], 1)
        self.cycle()
        path.write_text("合成样本乙")
        self.assertEqual(self.cycle()["collected"], 1)
        self.cycle()
        self.assertIsNotNone(self.jobs.idle)
        with patch.object(workflow, "scan", wraps=intake.scan) as scan:
            self.policy.write_text('{"sha256":[]}')
            self.cycle()
            self.assertTrue(scan.called)
        workflow._enqueue_control_request(self.vault, {"action": "retry", "all_failed": True})
        self.cycle()
        self.assertFalse(list((self.vault / workflow.CONTROL_QUEUE_DIR).glob("*.json")))

    def test_pending_retry_wakes_on_clock_and_external_writes(self):
        sha = "d" * 64
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
        self.cycle()
        future = int(time.time()) + 600
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("INSERT INTO workflow(sha256,folder,admitted,error,next_at) VALUES(?, '', 1, 'io', ?)",
                       (sha, future))
        with patch.object(workflow, "process_article", return_value=1) as process:
            self.cycle()
            self.assertEqual(self.jobs.idle["wake"], future)
            process.assert_not_called()
            with patch.object(workflow.time, "time", return_value=future + 1):
                self.cycle()
                self.jobs.wait(0.1)
                process.assert_called_once()

    def test_startup_signature_dirty_and_projection_stability(self):
        state = knowledge._state(self.vault / "none")
        path = self.vault / knowledge.STATE / "ledger.json"
        path.parent.mkdir(parents=True)
        knowledge._save(path, state)
        knowledge.refresh_on_startup(self.vault)
        with patch.object(knowledge, "refresh_views", wraps=knowledge.refresh_views) as refresh:
            knowledge.refresh_on_startup(self.vault)
            refresh.assert_not_called()
            (path.parent / "views.dirty").touch()
            knowledge.refresh_on_startup(self.vault)
            refresh.assert_called_once()
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("INSERT INTO workflow(sha256,folder,admitted) VALUES(?, '待处理', 1)", ("e"*64,))
        dashboard.refresh(self.vault)
        home = self.vault / dashboard.HOME
        prev = home.stat().st_mtime_ns
        with patch.object(dashboard.time, "time", return_value=time.time()+180):
            dashboard.refresh(self.vault)
        self.assertEqual(home.stat().st_mtime_ns, prev)


class IndexDeltaTests(unittest.TestCase):
    def setUp(self):
        self.sample = test_fast_index.FastIndexTests()
        self.sample.setUp()
        self.addCleanup(self.sample.tearDown)
        self.vault = self.sample.vault
        self.sha = self.sample.pub_sha

    def test_only_new_sha_opens_json_and_receipts_are_rechecked_after_change(self):
        with patch.object(fast_index, "reviewed_plan", side_effect=AssertionError):
            fast_index.refresh_all_outputs(self.vault, frozenset([self.sha]))
        with patch.object(fast_index, "evidence_for", wraps=fast_index.evidence_for) as access:
            fast_index.refresh_all_outputs(self.vault, frozenset([self.sha, self.sample.priv_sha]))
            self.assertEqual([call.args[1] for call in access.call_args_list], [self.sample.priv_sha])
        with closing(storage.connect(self.vault / fast_index.INDEX_PATH, readonly=True)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM output_dirty").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM viewpoints WHERE sha256=?", (self.sha,)).fetchone()[0], 2)

    def test_tampered_receipt_cannot_use_verified_handoff(self):
        semantic.receipt(self.vault, self.sha, "review").write_text("{}")
        conn, _ = fast_index.ensure_index(self.vault, frozenset([self.sha]))
        with closing(conn):
            self.assertEqual(conn.execute("SELECT state FROM articles").fetchone()[0], "review_pending")
            self.assertEqual(conn.execute("SELECT count(*) FROM viewpoints").fetchone()[0], 0)

    def test_failed_output_is_retried_even_if_index_is_warm(self):
        versions = frozenset([self.sha])
        with patch.object(fast_index, "sync_finance_events", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                fast_index.refresh_all_outputs(self.vault, versions)
        with closing(storage.connect(self.vault / fast_index.INDEX_PATH, readonly=True)) as db:
            self.assertEqual(db.execute("SELECT sha256 FROM output_dirty").fetchone()[0], self.sha)
        fast_index.refresh_all_outputs(self.vault, versions)
        with closing(storage.connect(self.vault / fast_index.INDEX_PATH, readonly=True)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM output_dirty").fetchone())
