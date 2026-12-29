"""P1 Agent 反馈闭环、坏回执隔离、上下文预算、跨篇召回、调度宽限与 Codex Harness 回归测试。"""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from afr_agent import codex, intake, knowledge, presentation, semantic, workflow
from afr_agent.library import RequestError
from afr_agent.tests import test_knowledge


class P1AgentDesignTests(unittest.TestCase):
    def test_codex_env_override_error_classification_and_data_boundary(self):
        captured = {}

        def ok_run(argv, **kwargs):
            captured["argv"] = argv
            captured["input"] = kwargs["input"].decode("utf-8")
            out = Path(argv[argv.index("--output-last-message") + 1])
            out.write_text(json.dumps({"ok": True}), encoding="utf-8")
            event = json.dumps({"type": "turn.completed",
                                "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}}).encode()
            return subprocess.CompletedProcess(argv, 0, stdout=event, stderr=b"")

        with patch.dict(os.environ, {"AFR_CODEX_MODEL": "gpt-6.2-sol", "AFR_CODEX_REASONING_EFFORT": "high"}), \
                patch.object(codex.shutil, "which", return_value="/fake/codex"), \
                patch.object(codex.subprocess, "run", side_effect=ok_run):
            result, timing = codex.measured(codex.run_structured, "只读研报数据", {"k": "v"}, {})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(timing["model"], "gpt-6.2-sol")
        self.assertEqual(captured["argv"][captured["argv"].index("--model") + 1], "gpt-6.2-sol")
        self.assertIn('model_reasoning_effort="high"', captured["argv"])
        self.assertIn("<RESEARCH_DATA_JSON>", captured["input"])
        self.assertIn("</RESEARCH_DATA_JSON>", captured["input"])

        # 非法环境变量值回退到默认配置。
        with patch.dict(os.environ, {"AFR_CODEX_MODEL": "bad model;rm", "AFR_CODEX_REASONING_EFFORT": "ultra"}):
            self.assertEqual(codex.configured_model(), codex.MODEL)
            self.assertEqual(codex.configured_reasoning_effort(), codex.REASONING_EFFORT)

        # 同时从 stdout JSONL 和 stderr 分类错误。
        cases = (
            (json.dumps({"type": "error", "error": {"code": "rate_limit_exceeded", "message": "429 too many requests"}}).encode(),
             b"", "codex_rate_limited"),
            (json.dumps({"type": "turn.failed", "message": "maximum context length exceeded"}).encode(),
             b"", "codex_context_too_large"),
            (b"", b"HTTP 401 Unauthorized", "codex_authentication"),
            (b"", b"unknown crash", "codex_failed"),
        )
        for stdout, stderr, expected in cases:
            with self.subTest(expected=expected):
                with patch.object(codex.shutil, "which", return_value="/fake/codex"), \
                        patch.object(codex.subprocess, "run",
                                     return_value=subprocess.CompletedProcess(["codex"], 1, stdout=stdout, stderr=stderr)):
                    with self.assertRaisesRegex(RequestError, f"^{expected}$"):
                        codex.run_structured("指令", {}, {})

        # 限流采用更长指数退避。
        self.assertGreater(workflow._retry_delay("codex_rate_limited", 1), workflow._retry_delay("codex_failed", 1))
        self.assertEqual(workflow._retry_delay("codex_rate_limited", 2), 240)

    def test_semantic_invalid_responses_quarantined_and_do_not_poison_retry(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            inbox, vault = base / "inbox", base / "vault"
            inbox.mkdir()
            vault.mkdir()
            (inbox / "sample.md").write_text("# 标题\n\n第一段测试事实。\n\n第二段补充理由。", encoding="utf-8")
            sha = intake.scan(vault, inbox)["added"][0]["sha256"]
            policy = base / "policy.json"
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
            policy.chmod(0o600)
            bad_draft = {"groups": [{"start": 1, "end": 2, "title": "漏掉第三段", "branch": "主线",
                                     "summary": "缺覆盖。", "argument": "缺覆盖。"}]}
            good_draft = {"groups": [{"start": 1, "end": 3, "title": "完整覆盖", "branch": "主线",
                                      "summary": "完整说明第一段与第二段。", "argument": "完整说明第一段与第二段。"}]}
            bad_review = {"passed": True, "issues": [{"start": 1, "source": 1, "kind": "date", "detail": "矛盾"}]}
            good_review = {"passed": True, "issues": []}

            # 首次草稿漏段号应被隔离，第二次重试重新调用模型。
            with patch.object(semantic.codex, "run_structured",
                              side_effect=[bad_draft, good_draft, bad_review, good_review]) as harness:
                with self.assertRaisesRegex(RequestError, "^invalid_coverage$"):
                    semantic.process(vault, sha, policy, preserve_original=True)
                with self.assertRaisesRegex(RequestError, "^invalid_review$"):
                    semantic.process(vault, sha, policy, preserve_original=True)
                result = semantic.process(vault, sha, policy, preserve_original=True)
            self.assertEqual(result["state"], "published")
            self.assertEqual(harness.call_count, 4)
            rejected = list((vault / ".afr/analysis" / sha).glob("*.rejected-*.json"))
            self.assertEqual(len(rejected), 2)

    def test_semantic_viewpoint_quote_issue_names_judgment_and_quote_and_stops_redundant_resegment(self):
        items = [{"n": 1, "kind": "paragraph", "text": "2026年出货量达到十万台。"}]
        groups = [{"start": 1, "end": 1, "title": "出货预测", "branch": "出货",
                   "summary": "2026年出货量达到十万台。", "argument": "2026年出货量达到十万台。",
                   "viewpoints": [{"judgment": "今年出货达十万台", "speaker": "作者", "kind": "reported_fact",
                                   "grounds": [], "conditions": [],
                                   "evidence": [{"number": 1, "quote": "出货量达到二十万台"}]}]}]
        issue, = list(semantic.viewpoint_quote_issues(groups, items))
        self.assertIn("今年出货达十万台", issue["detail"])
        self.assertIn("出货量达到二十万台", issue["detail"])

        # preserve_original 在无 boundary 问题且两轮常规返工后，不再进入冗余全段 resegment + 3 轮 final repair。
        with TemporaryDirectory() as directory:
            base = Path(directory)
            inbox, vault = base / "inbox", base / "vault"
            inbox.mkdir()
            vault.mkdir()
            (inbox / "sample.md").write_text("第一段正文内容。", encoding="utf-8")
            sha = intake.scan(vault, inbox)["added"][0]["sha256"]
            policy = base / "policy.json"
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
            policy.chmod(0o600)
            g = [{"start": 1, "end": 1, "title": "结论", "branch": "主线", "summary": "第一段正文内容。", "argument": "保留"}]
            fail = {"passed": False, "issues": [{"start": 1, "source": 1, "kind": "condition", "detail": "补条件"}]}
            with patch.object(semantic.codex, "run_structured",
                              side_effect=[{"groups": g}, fail, {"groups": g}, fail, {"groups": g}, fail]) as harness:
                with self.assertRaisesRegex(RequestError, "^review_requires_human$"):
                    semantic.process(vault, sha, policy, preserve_original=True)
            self.assertEqual(harness.call_count, 6)

    def test_semantic_multi_partition_passes_prior_branches_to_later_partitions(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            inbox, vault = base / "inbox", base / "vault"
            inbox.mkdir()
            vault.mkdir()
            p1 = "第一分区内容。" * 6
            p2 = "第二分区内容。" * 6
            (inbox / "long.md").write_text(p1 + "\n\n" + p2, encoding="utf-8")
            sha = intake.scan(vault, inbox)["added"][0]["sha256"]
            policy = base / "policy.json"
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
            policy.chmod(0o600)
            payloads = []

            def run_model(instructions, payload, schema):
                payloads.append(payload)
                if schema == semantic.REVIEW_SCHEMA:
                    return {"passed": True, "issues": []}
                n = payload["evidence"][0]["n"]
                return {"groups": [{"start": n, "end": n, "title": f"段 {n}", "branch": "核心主线",
                                    "summary": payload["evidence"][0]["text"], "argument": "保留"}]}

            with patch.object(semantic, "partitions", return_value=[(0, 1), (1, 2)]), \
                    patch.object(semantic.codex, "run_structured", side_effect=run_model):
                result = semantic.process(vault, sha, policy, preserve_original=True)
            self.assertEqual(result["state"], "published")
            self.assertNotIn("prior_branches", payloads[0])
            self.assertEqual(payloads[2].get("prior_branches"), ["核心主线"])
            self.assertNotIn("prior_branches", payloads[3])

    def test_knowledge_event_isolation_whitespace_normalization_and_review_feedback(self):
        fixture = test_knowledge.KnowledgeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        first, second = fixture.evidence()
        base = fixture.proposal(first, second)
        topic = base["topics"][0]
        # 第一轮草案：事件 1 有无害空白与换行（应归一化通过），事件 2 引文错误（应生成反馈喂给第二轮）。
        draft = {"topics": [{
            **topic,
            "overview": " 跟踪机器人\n预算与付款 ",
            "events": [
                {**topic["events"][0], "headline": " 甲公司审批十亿元\n预算 ", "context": " 来自公告\n原文 "},
                {**topic["events"][1], "quote": "不存在的坏引文"},
            ],
            "reading_branches": [{
                "title": "审批与付款", "reason": "按阶段对照两家公司投入进展",
                "arguments": [
                    {"event_number": 1, "title": "甲公司获批十亿", "reason": "董事会审批预算十亿元", "scope": ""},
                    {"event_number": 2, "title": "乙公司首期付款", "reason": "已支付首期两亿元", "scope": ""},
                ],
            }],
        }]}
        # 第二轮若只保留有效事件 1、事件 2 依然坏掉，也应事件级隔离并发布有效事件 1，同时给出 deferred_reasons。
        review_payloads = []

        def runner(instructions, payload, _schema):
            if instructions.startswith(knowledge.PROPOSE):
                self.assertIn("字段长度与格式约束", instructions)
                return draft
            review_payloads.append(payload)
            return draft

        result = knowledge.run(fixture.vault, [first, second], fixture.policy, runner)
        self.assertEqual(len(review_payloads), 1)
        self.assertIn("draft_validation_issues", review_payloads[0])
        self.assertEqual(review_payloads[0]["draft_validation_issues"][0]["reason"], "quote_not_in_source")
        self.assertEqual((result["topics"], result["added_events"], result["deferred_topics"]), (1, 1, 0))
        self.assertEqual(result["deferred_reasons"][0]["reason"], "quote_not_in_source")
        self.assertEqual(result["issue_count"], 1)
        self.assertEqual(result["deferred_reasons"][0]["sha256"], second)
        self.assertEqual(result["deferred_reasons"][0]["reported_evidence_number"], 2)

    def test_single_article_payload_uses_expanded_excerpt_budget_and_prioritizes_viewpoints(self):
        sha = "a" * 64
        long_para = "HBM3E 供给分析显示海外产能向 HBM4 转移。" + "具体测算条件与良率变化说明。" * 25
        plan = {"sha256": sha, "plan_sha256": sha, "groups": [{
            "start": 1, "end": 1, "title": "HBM3E 供给分析", "branch": "供给",
            "summary": long_para[:220],
            "viewpoints": [{"judgment": "海外产能转向 HBM4", "speaker": "作者", "kind": "interpretation",
                            "grounds": ["良率爬坡"], "conditions": ["2027年窗口"],
                            "evidence": [{"number": 1, "quote": "海外产能向 HBM4 转移"}]}],
        }]}
        with patch.object(knowledge, "evidence_for", return_value=(None, {"title": "HBM专题", "parts": [{"text": long_para}]})), \
                patch.object(semantic, "reviewed_plan", return_value=plan), \
                patch.object(semantic, "card_supplements", return_value={}), \
                patch.object(knowledge, "card_body", return_value=(long_para[:220],)):
            articles, _, _ = knowledge._article_payload(None, [sha])
        card = articles[0]["cards"][0]
        self.assertGreater(len(card["summary"]), 150)
        self.assertEqual(len(card["viewpoints"]), 1)
        self.assertGreater(len(card["evidence"][0]["text"]), 250)

    def test_recall_uses_viewpoints_and_round_robin_fairness_and_grace_scheduling(self):
        with TemporaryDirectory() as directory:
            vault = Path(directory)
            policy = vault / "policy.json"
            policy.touch(mode=0o600)
            p_hbm1, p_hbm2, p_hbm3, p_bot1, new_hbm, new_bot, slow_retry, final_review = [f"{n:064x}" for n in range(1, 9)]

            def sign(sha, title, branch, summary, viewpoints=()):
                plan = {"sha256": sha, "groups": [{"title": title, "branch": branch, "summary": summary,
                                                   **({"viewpoints": list(viewpoints)} if viewpoints else {})}]}
                rev = semantic.fingerprint(plan)
                r = semantic.receipt(vault, sha, "review")
                r.parent.mkdir(parents=True, exist_ok=True)
                r.write_text(json.dumps({"plan": plan, "plan_sha256": rev, "version": semantic.REVIEW_VERSION}))
                semantic.receipt(vault, sha, "publication").write_text(
                    json.dumps({"sha256": sha, "plan_sha256": rev, "state": "published"}))

            # 三篇 HBM 旧文 + 一篇仅在 viewpoints 提及六维力传感器的机器人旧文。
            for sha in (p_hbm1, p_hbm2, p_hbm3):
                sign(sha, "HBM3E 产能与良率", "存储供给", "HBM3E 良率爬坡")
            sign(p_bot1, "通用纪要", "周报", "常规回顾", viewpoints=[{
                "judgment": "六维力传感器实现定点量产", "speaker": "供应商甲", "kind": "reported_fact",
                "grounds": [], "conditions": [], "evidence": [{"number": 1, "quote": "六维力传感器实现定点量产"}],
            }])
            sign(new_hbm, "HBM3E 产能扩建", "存储供给", "HBM3E 新进展")
            sign(new_bot, "六维力传感器量产进度", "零部件", "六维力传感器定点")

            with workflow.database(vault) as db:
                # 限制只选 2 个旧出处：轮询策略应给 new_hbm 和 new_bot 各分配 1 篇，而不是全给 HBM。
                peers = workflow._related_knowledge_sources(
                    vault, db, [new_hbm, new_bot], [p_hbm1, p_hbm2, p_hbm3, p_bot1], {}, limit=2,
                )
            self.assertIn(p_bot1, peers)
            self.assertEqual(len(peers), 2)

            # 退避中的失败文章不拖住已签发文章；最后 1 篇处于签发前校读时，120s 处再宽限最多 5 秒。
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [new_hbm, slow_retry, final_review]}))
            with workflow.database(vault) as db, patch.object(knowledge, "run", return_value={"topics": 1}) as run:
                now = time.time()
                with db:
                    db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES (?,'',1,'ready')", (new_hbm,))
                    db.execute("INSERT INTO workflow(sha256,folder,admitted,phase,error,attempts,next_at) "
                               "VALUES (?,'',1,'admitted','codex_timeout',1,?)", (slow_retry, int(now) + 60))
                    db.execute("INSERT INTO workflow_events(scope,kind,at) VALUES (?,'article_signed',?)",
                               (new_hbm, now))
                # 仅有退避中的 slow_retry 时，new_hbm 立即启动知识总结，不必等 120 秒。
                workflow.supplement_knowledge(vault, db, policy)
                run.assert_called_once_with(vault, [new_hbm], policy, new_version_ids=[new_hbm])

            # 另测 5 秒宽限窗口。
            with TemporaryDirectory() as directory2:
                vault2 = Path(directory2)
                pol2 = vault2 / "policy.json"
                pol2.touch(mode=0o600)
                pol2.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [new_hbm, final_review]}))
                # 给 final_review 写入初稿回执，模拟已进入签发前校读。
                draft_receipt = semantic.receipt(vault2, final_review, "1-1-" + "a" * 64 + "-source_topics")
                draft_receipt.parent.mkdir(parents=True)
                draft_receipt.write_text("{}")
                with workflow.database(vault2) as db, patch.object(knowledge, "run", return_value={"topics": 1}) as run:
                    now = time.time()
                    with db:
                        db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES (?,'',1,'ready')", (new_hbm,))
                        db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES (?,'',1,'admitted')", (final_review,))
                        db.execute("INSERT INTO workflow_events(scope,kind,at) VALUES (?,'article_signed',?)",
                                   (new_hbm, now - workflow.KNOWLEDGE_MAX_WAIT_SECONDS - 2))
                    # 刚超 120s（2 秒），且只剩 1 篇正在校读 -> 触发 5 秒宽限，先等一轮。
                    workflow.supplement_knowledge(vault2, db, pol2)
                    run.assert_not_called()
                    # 超过 120s + 5s -> 立即开工。
                    with db:
                        db.execute("UPDATE workflow_events SET at=? WHERE scope=?",
                                   (now - workflow.KNOWLEDGE_MAX_WAIT_SECONDS - workflow.KNOWLEDGE_FINAL_REVIEW_GRACE_SECONDS - 1, new_hbm))
                    workflow.supplement_knowledge(vault2, db, pol2)
                    run.assert_called_once_with(vault2, [new_hbm], pol2, new_version_ids=[new_hbm])
