"""大量历史原件只解析一次相同的排除名单，每次授权仍读取当前文件和目录。"""
from contextlib import closing
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from afr_agent import baseline, intake, semantic, workflow
from afr_agent.library import RequestError


class BaselineReadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.vault, self.inbox, self.policy = (self.root / name for name in ("vault", "inbox", "policy"))
        self.vault.mkdir()
        self.inbox.mkdir()
        self.policy.touch(mode=0o600)
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "allow_new_articles": True}))
        for i in range(24):
            (self.inbox / f"{i}.md").write_text(f"合成样本 {i}")
        workflow.seed_baseline(self.vault, self.inbox)
        self.path = self.vault / ".afr/automatic-baseline.json"
        self.history = baseline.read(self.path)
        self.sha = "a" * 64
        self.gate = semantic.WatchApprovals(
            self.policy, self.history.versions | {self.sha}, self.history.versions,
            self.path, self.history.binding, previous=self.history,
        )

    def test_same_bytes_skip_only_parsing_and_never_reuse_permission(self):
        read = baseline.private_bytes
        with (patch.object(baseline, "private_bytes", wraps=read) as opened,
              patch.object(baseline, "approved_hashes", side_effect=AssertionError)):
            self.assertEqual(semantic.approved_versions(self.gate), {self.sha})
            self.assertFalse(semantic.approved_versions(self.gate, destination="Google Antigravity"))
            self.policy.chmod(0o640)
            self.assertFalse(semantic.approved_versions(self.gate))
            self.policy.chmod(0o600)
            self.policy.write_text(json.dumps({"destination": "Google Antigravity", "sha256": [self.sha]}))
            self.assertFalse(semantic.approved_versions(self.gate))
            self.assertEqual(semantic.approved_versions(self.gate, destination="Google Antigravity"), {self.sha})
            self.path.chmod(0o644)
            self.assertFalse(semantic.approved_versions(self.gate, destination="Google Antigravity"))
            self.assertEqual(opened.call_count, 6)

    def test_baseline_same_mtime_same_size_but_different_history_stops_inflight_work(self):
        before = self.path.stat()
        old = next(iter(self.history.versions))
        self.path.write_bytes(self.history.raw.replace(old.encode(), self.sha.encode()))
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(before.st_size, self.path.stat().st_size)
        self.assertFalse(semantic.approved_versions(self.gate))
        self.assertNotEqual(baseline.read(self.path, self.history), self.history)
        self.path.write_bytes(self.history.raw)
        self.inbox.rename(self.root / "old")
        self.inbox.mkdir()
        self.assertFalse(semantic.approved_versions(self.gate))

    def test_approval_path_replaced_while_open_is_denied(self):
        stat = os.stat
        saved = self.root / "new-policy"
        saved.touch(mode=0o600)
        saved.write_text("{}")
        hit = []

        def replace(path, *args, **kwargs):
            if path == self.policy and not hit:
                hit.append(True)
                os.replace(saved, self.policy)
            return stat(path, *args, **kwargs)

        with patch.object(intake.os, "stat", side_effect=replace):
            self.assertFalse(semantic.approved_versions(self.gate))
        self.assertTrue(hit)

    def test_policy_change_dispatches_new_version_without_reopening_archives(self):
        self.policy.write_text("{}")
        jobs = self.enterContext(workflow.WatchJobs())

        def cycle():
            return workflow.cycle(self.vault, self.inbox, self.policy, jobs=jobs, new_articles=True,
                                  settle_seconds=0, compact=True)

        (self.inbox / "今日.md").write_text("刚投放的一份样本。")
        sha = intake.digest((self.inbox / "今日.md").read_bytes())
        self.assertEqual(cycle()["collected"], 25)
        cycle()
        first = jobs.baseline
        launched = Event()

        def article(vault, version, *args, **kwargs):
            self.assertEqual(version, sha)
            launched.set()
            raise RequestError("local_only")

        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "allow_new_articles": True}))
        with (patch.object(intake, "initial_state", wraps=intake.initial_state) as opened,
              patch.object(workflow, "process_article", side_effect=article) as process,
              patch.object(baseline, "approved_hashes", side_effect=AssertionError)):
            self.assertEqual(cycle()["collected"], 0)
            self.assertTrue(launched.wait(2))
            self.assertIs(jobs.baseline, first)
            self.assertLessEqual(opened.call_count, 2)
            self.policy.chmod(0o644)
            cycle()
            self.assertEqual(process.call_count, 1)
        with closing(workflow.database(self.vault)) as db:
            self.assertEqual({row[0] for row in db.execute("SELECT sha256 FROM automatic_admission")}, {sha})
            self.assertEqual(db.execute("SELECT count(*) FROM workflow").fetchone()[0], 25)

    def test_bad_baselines_reject_instead_of_weakening_the_exclusions(self):
        for changes in ({"version": True}, {"inbox": [str(self.inbox), 1, False]},
                        {"sha256": ["bad"]}, {"sha256": [self.sha, self.sha]}):
            self.path.write_text(json.dumps({**json.loads(self.history.raw), **changes}))
            with self.assertRaisesRegex(workflow.BaselineError, "invalid_baseline"):
                workflow.read_baseline(self.path)
            self.assertFalse(semantic.approved_versions(self.gate))
