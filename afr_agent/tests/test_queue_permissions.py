"""候选选取、额度查询、授权变更和实际执行之间的隔离测试。"""
from contextlib import closing
import json
import unittest
from unittest.mock import patch

from afr_agent import antigravity, curator, runtime, semantic, workflow
from afr_agent.library import RequestError
from afr_agent.tests import test_questions


class PermissionWindowTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_questions.QuestionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.vault, self.policy = self.fixture.vault, self.fixture.policy
        self.route = runtime.Route(runtime=runtime.ANTIGRAVITY, model="gemini-4-neon")
        self.config = runtime.RuntimeConfig(default=self.route)
        self.pools = runtime.RuntimeConfig(default=runtime.Route(
            runtime=runtime.ANTIGRAVITY, model="gemini-4-neon", fallback_model="claude-sonnet-5-5"))
        self.quota = self.enterContext(patch.object(antigravity, "usage_snapshot", return_value={}))
        self.submit = self.enterContext(patch.object(antigravity, "run_structured", side_effect=AssertionError))

    def permit(self, sha):
        self.policy.write_text(json.dumps({"destination": self.route.destination, "sha256": [sha]}))
        self.policy.chmod(0o600)

    def test_revoke_while_selecting_or_checking_quota(self):
        sha = "f" * 64
        self.permit(sha)
        with closing(workflow.database(self.vault)) as db, workflow.WatchJobs() as jobs, \
                patch.object(jobs._article_pool, "submit") as dispatch:
            with db:
                db.execute("INSERT INTO workflow(sha256,folder,admitted) VALUES(?,'sample',1)", (sha,))

            def revoke_on_selection(sql):
                if "FROM workflow WHERE phase!=" in sql and sql.startswith("SELECT"):
                    self.policy.chmod(0o644)

            db.set_trace_callback(revoke_on_selection)
            jobs.schedule_articles(self.vault, db, self.policy, True, runtime_config=self.config)
            db.set_trace_callback(None)
            self.assertEqual(self.policy.stat().st_mode & 0o777, 0o644)
            self.quota.assert_not_called()
            dispatch.assert_not_called()
            self.permit(sha)
            self.quota.side_effect = lambda: self.policy.chmod(0o644) or {}
            jobs.schedule_articles(self.vault, db, self.policy, True, runtime_config=self.config)
            self.quota.assert_called_once()
            dispatch.assert_not_called()
            self.assertFalse(db.execute("SELECT 1 FROM workflow_events WHERE kind='article_started'").fetchone())

    def test_revoke_after_reading_prevents_even_the_review_quota_probe(self):
        text = "合成机柜工程验收如期完成。"
        sha, _ = self.fixture.article("撤销许可", text, publish=False)
        self.permit(sha)

        def read(*args, **kwargs):
            self.policy.chmod(0o644)
            return {"groups": [{"start": 1, "end": 1, "title": "验收", "branch": "工程",
                                "summary": text, "argument": text}]}

        self.submit.side_effect = read
        with self.assertRaisesRegex(RequestError, "local_only"):
            semantic.process(self.vault, sha, self.policy, runtime_config=self.pools)
        self.submit.assert_called_once()
        self.quota.assert_called_once()

    def test_permission_pause_across_restart_preserves_retry_deadline_and_error_class(self):
        sha = "a" * 64
        self.permit(sha)
        self.policy.chmod(0o644)
        with closing(workflow.database(self.vault)) as db, workflow.WatchJobs() as jobs:
            with db:
                db.execute("INSERT INTO workflow(sha256,folder,admitted,error,attempts,next_at) "
                           "VALUES(?,'sample',1,'codex_timeout',3,1600)", (sha,))
            jobs.schedule_articles(self.vault, db, self.policy, True, runtime_config=self.config)
            jobs.schedule_articles(self.vault, db, self.policy, True, runtime_config=self.config)
            self.assertEqual(tuple(db.execute(
                "SELECT error,paused_error,attempts,next_at FROM workflow").fetchone()),
                ("local_only", "codex_timeout", 3, 1600))
        self.permit(sha)
        with closing(workflow.database(self.vault)) as db, workflow.WatchJobs() as jobs, \
                patch.object(jobs._article_pool, "submit") as dispatch:
            with patch.object(workflow.time, "time", return_value=1000):
                jobs.schedule_articles(self.vault, db, self.policy, True, runtime_config=self.config)
            self.assertEqual(jobs._next_retry, 1600)
            self.assertEqual(tuple(db.execute(
                "SELECT error,paused_error,attempts,next_at FROM workflow").fetchone()),
                ("codex_timeout", None, 3, 1600))
            self.quota.assert_not_called()
            dispatch.assert_not_called()
            with patch.object(workflow.time, "time", return_value=1600):
                jobs.schedule_articles(self.vault, db, self.policy, True, runtime_config=self.config)
            self.quota.assert_called_once()
            dispatch.assert_called_once()
            self.assertEqual(dispatch.call_args.args[2], sha)

    def test_legacy_paused_error_uses_matching_event_and_exhaustion_survives_reactivation(self):
        sha = "b" * 64
        self.permit(sha)
        with closing(workflow.database(self.vault)) as db, workflow.WatchJobs() as jobs, \
                patch.object(jobs._article_pool, "submit") as dispatch:
            with db:
                db.execute("INSERT INTO workflow(sha256,folder,admitted,error,attempts,next_at) "
                           "VALUES(?,'sample',1,'local_only',3,500)", (sha,))
                workflow._event(db, sha, "article_failed", "invalid_request", 500)
                workflow._event(db, sha, "article_failed", "codex_timeout", 450)
            jobs.schedule_articles(self.vault, db, self.policy, True, runtime_config=self.config)
            self.assertEqual(tuple(db.execute("SELECT error,attempts FROM workflow").fetchone()),
                             ("invalid_request", 3))
            self.policy.chmod(0o644)
            jobs.schedule_articles(self.vault, db, self.policy, True, runtime_config=self.config)
            self.permit(sha)
            jobs.schedule_articles(self.vault, db, self.policy, True, runtime_config=self.config)
            self.quota.assert_not_called()
            dispatch.assert_not_called()

    def test_no_curator_probe_after_manifest_or_during_replay(self):
        sha, _ = self.fixture.article("临时试验", "机柜样本散热试验结束。", viewpoints=True)
        self.permit(sha)
        build = curator._build_source_manifest

        def withdraw(*args):
            result = build(*args)
            self.policy.chmod(0o644)
            return result

        with patch.object(curator, "_build_source_manifest", side_effect=withdraw), \
                self.assertRaisesRegex(RequestError, "local_only"):
            curator.run(self.vault, [sha], self.policy, runtime_config=self.pools)
        self.quota.assert_not_called()
        self.submit.assert_not_called()
        self.permit(sha)

        def deliver(*args, **kwargs):
            if "new_articles" in args[1] and "draft" not in args[1]:
                return {"action": "commit", "tool_calls": [], "updates": []}
            return {"approved_topic_numbers": [], "dropped_topic_numbers": [], "patched_topics": [], "added_topics": []}

        self.submit.side_effect = deliver
        curator.run(self.vault, [sha], self.policy, runtime_config=self.pools)
        self.assertEqual(self.quota.call_count, 2)
        self.assertEqual(self.submit.call_count, 2)
        self.quota.reset_mock()
        self.submit.reset_mock()
        curator.run(self.vault, [sha], self.policy, runtime_config=self.pools)
        self.quota.assert_not_called()
        self.submit.assert_not_called()
