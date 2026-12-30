"""状态查询只读、可分页，保持兼容旧库和正在写入的 WAL。"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from afr_agent import progress, storage, workflow
from afr_agent.library import RequestError


class ProgressTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.vault, self.inbox = (Path(root.name).resolve() / name for name in ("vault", "inbox"))
        self.vault.mkdir()
        self.inbox.mkdir()

    def status(self, *args, code=0):
        cmd = [sys.executable, "-B", "-m", "afr_agent", "status", "--vault", str(self.vault), *args]
        run = subprocess.run(cmd, text=True, capture_output=True, timeout=10)
        self.assertEqual(run.returncode, code, msg=run.stdout + run.stderr)
        return json.loads(run.stdout)

    def test_empty_view_is_read_only_and_cli_checks_pagination(self):
        self.assertEqual(self.status()["articles"], [])
        self.assertEqual(self.status("--summary")["intake"]["versions"], 0)
        self.assertFalse(self.status("--attention")["attention"]["articles"]["items"])
        for args in (("--summary", "--attention"), ("--limit", "3"), ("--attention", "--offset", "-1"), ("--attention", "--limit", "101")):
            self.assertEqual(self.status(*args, code=2)["error"], "invalid_request")
        self.assertEqual(list(self.vault.iterdir()), [])

    def test_no_title_or_identifier_in_summary_and_actionable_pages(self):
        for idx in range(4):
            (self.inbox / f"虚构月度检验{idx}.md").write_text(f"试验组{idx}。" if idx else "")
        result = workflow.cycle(self.vault, self.inbox, settle_seconds=0)
        before = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.vault.rglob("*") if p.is_file()}
        counts = self.status("--summary")
        self.assertEqual(counts["articles"]["local_only"], 3)
        self.assertEqual(counts["articles"]["source_required"], 1)
        self.assertEqual(counts["intake"]["with_warnings"], 1)
        self.assertEqual(counts["intake"]["measured"], 4)
        blob = json.dumps(counts, ensure_ascii=False)
        self.assertNotIn("虚构月度", blob)
        self.assertNotIn(result["articles"][0]["sha256"], blob)
        first = self.status("--attention", "--limit", "2")["attention"]
        second = self.status("--attention", "--limit", "2", "--offset", "2")["attention"]
        self.assertTrue(first["articles"]["has_more"])
        self.assertFalse(second["articles"]["has_more"])
        self.assertEqual(first["articles"]["items"][0]["reason"], "source_required")
        rows = first["articles"]["items"] + second["articles"]["items"]
        self.assertEqual({item["sha256"] for item in rows}, {item["sha256"] for item in result["articles"]})
        self.assertTrue(all((self.vault / item["source_path"]).is_file() for item in rows))
        self.assertEqual(before, {p: (p.stat().st_mtime_ns, p.stat().st_size)
                                  for p in self.vault.rglob("*") if p.is_file()})

    def test_interrupted_intake_is_visible_and_original_replay_is_idempotent(self):
        scan = workflow.scan

        def interrupted(*args, **kwargs):
            scan(*args, **kwargs)
            raise KeyboardInterrupt

        for bound in (False, True):
            with self.subTest(bound=bound), TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                vault, inbox = root / "vault", root / "inbox"
                vault.mkdir()
                inbox.mkdir()
                if bound:
                    workflow.seed_baseline(vault, inbox)
                options = dict(new_articles=bound, settle_seconds=0, approvals=root / "absent.json")
                for n in range(3):
                    (inbox / f"{n}.md").write_text(f"合成中断恢复样本{n}。")
                with patch.object(workflow, "scan", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
                    workflow.cycle(vault, inbox, **options)
                for original in inbox.iterdir():
                    original.rename(root / original.name)
                self.assertEqual(workflow.cycle(vault, inbox, **options)["articles"], [])

                def pending(offset=0):
                    return progress.summary(vault, attention=True, limit=2, offset=offset)["attention"]["not_queued"]

                first, last = pending(), pending(2)
                self.assertTrue(first["has_more"])
                self.assertFalse(last["has_more"])
                rows = first["items"] + last["items"]
                self.assertEqual(len({item["sha256"] for item in rows}), 3)
                self.assertTrue(all((vault / item["source_path"]).is_file() for item in rows))
                self.assertEqual(workflow.status(vault)["articles"], [])
                for original in root.glob("*.md"):
                    original.rename(inbox / original.name)
                for _ in range(2):
                    result = workflow.cycle(vault, inbox, **options)
                    self.assertEqual(len(result["articles"]), 3)
                    self.assertEqual({item["sha256"] for item in result["articles"]}, {item["sha256"] for item in rows})
                    self.assertFalse(pending()["items"])

    def test_partial_legacy_db_is_reported_without_migrating(self):
        (self.vault / ".afr").mkdir()
        path = self.vault / ".afr/intake.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE receipts (sha TEXT PRIMARY KEY,readable INTEGER)")
            db.execute("INSERT INTO receipts VALUES('old',1)")
        before = path.read_bytes()
        with patch.object(storage, "initialize", side_effect=AssertionError):
            stats = progress.summary(self.vault)
        self.assertEqual(stats["intake"]["unmeasured"], 1)
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_active_writer_sees_only_committed_states_and_real_retry_limits(self):
        with closing(workflow.database(self.vault)) as db:
            rows = [
                ("ready", None, 0, 0), ("ready", None, 0, 0), ("admitted", None, 0, 0),
                ("admitted", "review_requires_human", 1, 0), ("admitted", "codex_failed", 3, 120),
                ("admitted", "codex_timeout", 3, 200), ("admitted", "codex_timeout", 6, 230),
            ]
            with db:
                db.executemany("INSERT INTO workflow (sha256,folder,admitted,phase,error,attempts,next_at) "
                               "VALUES (?,'合成',1,?,?,?,?)", ((f"{i:064x}", *row) for i, row in enumerate(rows)))
                db.execute("INSERT INTO domain_navigation_verified VALUES (?)", ("0" * 64,))
                db.execute("INSERT INTO knowledge_sources VALUES (?,'increment')", ("0" * 64,))
                db.executemany("INSERT INTO knowledge_batches(scope,state,result) VALUES(?,?,?)", [
                    ("ok", "no_common_topic", "{}"), ("missing", "needs_retry", "{}"),
                    ("increment", "ready", '{"added_events":1}'), ("zero", "ready", '{"topics":1}'),
                    ("later", "ready", '{"deferred_topics":1}'), ("marked", "ready", '{"protected_paths":["a"]}'),
                ])
                db.execute("INSERT INTO knowledge_batches(scope,state,result,error,attempts,next_at) "
                           "VALUES('busy','pending','{}','codex_timeout',1,150)")
            db.execute("UPDATE workflow SET phase='ready'")
            report = progress.summary(self.vault, attention=True)
            db.rollback()

        self.assertEqual(report["articles"]["ready"], 2)
        self.assertEqual(report["articles"]["index_pending"], 1)
        self.assertEqual(report["articles"]["retry_exhausted"], 2)
        self.assertEqual(report["articles"]["retry"], 1)
        self.assertEqual(report["articles"]["human_review"], 1)
        self.assertEqual(report["knowledge"]["unassigned_ready"], 1)
        self.assertEqual(report["knowledge"]["outcomes"], {
            "with_increment": 1, "protected": 1, "no_common_topic": 1, "deferred": 1, "no_recorded_increment": 1,
        })
        self.assertEqual(report["next_retry_at"], 150)
        self.assertEqual({row["reason"] for row in report["attention"]["knowledge"]["items"]},
                         {"protected", "needs_retry", "retry", "deferred"})

    def test_partly_published_evidence_keeps_a_local_action_and_source_without_bad_anchor(self):
        sha = "a" * 64
        result = {"topics": 1, "added_events": 1, "deferred_topics": 0, "issue_count": 2,
                  "deferred_reasons": [{"topic_index": 1, "event_index": 2, "sha256": sha,
                                        "reported_evidence_number": 99, "reason": "invalid_source_pointer",
                                        "quote": "不要把这段正文作为诊断输出"}]}
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES(?, '样例', 1, 'ready')", (sha,))
            db.execute("INSERT INTO knowledge_batches(scope,state,result) VALUES('partial','ready',?)",
                       (json.dumps(result),))
        report = self.status("--attention")
        self.assertNotIn("不要把这段正文", json.dumps(report, ensure_ascii=False))
        self.assertEqual(report["knowledge"]["batches_with_issues"], 1)
        record, = report["attention"]["knowledge"]["items"]
        self.assertEqual((record["reason"], record["added_events"], record["issue_count"]), ("deferred", 1, 2))
        issue, = record["issues"]
        self.assertEqual((issue["source_path"], issue["reported_evidence_number"]), ("样例/固定原文.md", 99))
        self.assertIn("段号", issue["message"])

    def test_rejects_sidecar_symlinks(self):
        with closing(workflow.database(self.vault)):
            pass
        outside = self.inbox / "outside"
        outside.write_text("不应打开")
        (self.vault / ".afr/workflow.sqlite-shm").symlink_to(outside)
        with self.assertRaisesRegex(RequestError, "invalid_path"):
            progress.summary(self.vault)
        self.assertEqual(outside.read_text(), "不应打开")
