"""持续监听遇到投放挂载变化时，从命令入口核对停顿和恢复。"""
from concurrent.futures import Future
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from afr_agent import __main__, reading_canvas, runtime, workflow


class WatchInboxRecoveryTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.vault, self.inbox, self.offline = (root / name for name in ("vault", "inbox", "offline"))
        self.vault.mkdir()
        self.inbox.mkdir()
        self.approvals = root / "no-outbound-approval.json"
        self.enterContext(patch.object(runtime, "runner_for", side_effect=AssertionError("no model calls")))

    def watch(self, *options):
        stream = io.StringIO()
        argv = ["afr_agent", "watch", "--vault", str(self.vault), "--inbox", str(self.inbox),
                "--settle-seconds", "0", "--summary", *options]
        with patch.object(sys, "argv", argv), redirect_stdout(stream):
            exit_code = __main__.main()
        return exit_code, [json.loads(line) for line in stream.getvalue().splitlines()]

    def test_unbound_watch_recovers_when_the_same_inbox_returns(self):
        def disconnect_or_stop(jobs, interval):
            if self.offline.exists() or (self.inbox / "after.md").exists():
                raise KeyboardInterrupt
            self.inbox.rename(self.offline)

        def reconnect(interval):
            self.assertIn("投放目录暂时不可用", (self.vault / reading_canvas.HOME).read_text())
            self.offline.rename(self.inbox)
            (self.inbox / "after.md").write_text("合成恢复后新稿。", encoding="utf-8")

        with (
            patch.object(workflow.WatchJobs, "wait", new=disconnect_or_stop),
            patch.object(__main__.time, "sleep", new=reconnect),
        ):
            exit_code, rows = self.watch()

        self.assertEqual(exit_code, 130)
        self.assertNotIn("投放目录暂时不可用", (self.vault / reading_canvas.HOME).read_text())
        self.assertEqual([(row["collected"], row["total"], row.get("warning")) for row in rows],
                         [(0, 0, None), (0, 0, "inbox_unavailable"), (1, 1, None)])

    def test_bound_watch_rejects_a_substitute_and_resumes_on_restoring_the_original(self):
        workflow.seed_baseline(self.vault, self.inbox)

        def disconnect_or_stop(jobs, interval):
            if (self.inbox / "after.md").exists():
                raise KeyboardInterrupt
            self.inbox.rename(self.offline)

        def alternate_then_restore(interval):
            if not self.inbox.exists():
                self.inbox.mkdir()
                (self.inbox / "substitute.md").write_text("合成替代目录新稿。", encoding="utf-8")
            else:
                self.inbox.rename(self.inbox.with_name("substitute"))
                self.offline.rename(self.inbox)
                (self.inbox / "after.md").write_text("合成恢复后新稿。", encoding="utf-8")

        with (
            patch.object(workflow.WatchJobs, "wait", new=disconnect_or_stop),
            patch.object(__main__.time, "sleep", new=alternate_then_restore),
        ):
            exit_code, rows = self.watch("--new-articles", "--approvals", str(self.approvals))

        self.assertEqual(exit_code, 130)
        self.assertEqual([(row["collected"], row["total"], row.get("warning")) for row in rows],
                         [(0, 0, None), (0, 0, "inbox_unavailable"), (1, 0, "invalid_baseline"), (1, 1, None)])

    def test_invalid_directory_on_startup_still_returns_an_error(self):
        self.inbox.rmdir()
        for options in ((), ("--once",), ("--new-articles", "--approvals", str(self.approvals))):
            with self.subTest(options=options):
                exit_code, rows = self.watch(*options)
                self.assertEqual(exit_code, 2)
                self.assertEqual(rows, [{"version": 1, "ok": False, "error": "invalid_path"}])

    def test_running_single_knowledge_worker_keeps_polling_for_new_intake(self):
        with workflow.WatchJobs(knowledge_workers=1) as jobs:
            jobs._knowledge = Future()
            with patch.object(workflow, "wait") as wait:
                jobs.wait(3600)
            self.assertEqual(wait.call_args.args[0], [jobs._knowledge])
            self.assertEqual(wait.call_args.kwargs["timeout"], 3)
