"""AFR 3.0 FTS5 毫秒检索引擎、build_research_pack 与脱敏信号出箱单元测试。"""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from afr_agent import fast_index, intake, knowledge, mcp, presentation, semantic
from afr_agent.library import RequestError


PRIVATE_SECRET = "TOP_SECRET_ALPHA_DO_NOT_LEAK_9981"


class FastIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = self.root / "Vault"
        self.vault.mkdir()
        self.inbox = self.root / "Inbox"
        self.inbox.mkdir()
        self.policy = self.root / "approvals.json"

        # 1. 一篇获准文章（含产业链观点与分歧）
        (self.inbox / "具身智能丝杠与电池研究.md").write_text(
            "# 具身智能与丝杠工艺\n\n"
            "行星滚柱丝杠是人形机器人线性执行器最核心的产能瓶颈，头部企业正在推进小批量定点验证。\n\n"
            "全固态电池能量密度提升但量产时间表仍存在不确定性，短期以高倍率半固态方案为主。\n",
            encoding="utf-8",
        )
        # 2. 一篇未获准的私密文章（绝不能被泄露）
        (self.inbox / "私密草稿.md").write_text(
            f"# {PRIVATE_SECRET}\n\n"
            f"丝杠和具身智能的内部测算包含 {PRIVATE_SECRET} 机密数字。\n",
            encoding="utf-8",
        )
        added = intake.scan(self.vault, self.inbox)["added"]
        self.pub_sha = next(item["sha256"] for item in added if "丝杠" in item["folder"])
        self.priv_sha = next(item["sha256"] for item in added if item["sha256"] != self.pub_sha)

        # 为获准文章发布校读计划（包含可选 chain_node 与 company_claims）
        viewpoints = [
            {
                "judgment": "行星滚柱丝杠当前受制于磨床效率与热处理良率，头部厂商进入小批量定点阶段",
                "speaker": "产业调研",
                "kind": "reported_fact",
                "grounds": ["国产磨床节拍与海外存在差距", "头部送样反馈通过初步耐久性测试"],
                "conditions": ["若人形机器人2027年放量至十万台级别"],
                "entities": ["行星滚柱丝杠", "人形机器人", "某精密制造厂"],
                "event_date": "2026-11-20",
                "stage": "定点",
                "chain_node": "L4_关键零部件_丝杠",
                "company_claims": [{"company": "某精密制造厂", "product": "行星滚柱丝杠", "stage": "L4"}],
                "evidence": [
                    {
                        "number": 2,
                        "quote": "行星滚柱丝杠是人形机器人线性执行器最核心的产能瓶颈",
                    }
                ],
            },
            {
                "judgment": "全固态电池量产节奏仍具不确定性",
                "speaker": "电池专家",
                "kind": "uncertainty",
                "grounds": ["界面阻抗与成本尚未跨越临界点"],
                "conditions": ["除非硫化物电解质良率明显提升"],
                "entities": ["全固态电池", "半固态电池"],
                "event_date": "2026-11-22",
                "stage": "样件",
                "evidence": [
                    {
                        "number": 3,
                        "quote": "全固态电池能量密度提升但量产时间表仍存在不确定性",
                    }
                ],
            },
        ]
        group = {
            "start": 1,
            "end": 3,
            "title": "丝杠瓶颈与电池路线",
            "branch": "核心瓶颈",
            "summary": "丝杠进入定点验证，全固态电池时间表存不确定性。",
            "argument": "梳理具身智能线性执行器与动力电源两大瓶颈。",
            "viewpoints": viewpoints,
        }
        # 写入仅批准 pub_sha 的 0600 策略（先于 semantic.process，使其获准校读并签发）
        self.policy.write_text(
            json.dumps(
                {
                    "destination": "OpenAI Codex",
                    "sha256": [self.pub_sha],
                    "allow_signed_articles": True,
                }
            ),
            encoding="utf-8",
        )
        self.policy.chmod(0o600)

        with patch.object(
            semantic.codex,
            "run_structured",
            side_effect=[{"groups": [group]}, {"passed": True, "issues": []}],
        ):
            semantic.process(self.vault, self.pub_sha, self.policy, preserve_original=True)

        # 写入一条混合来源知识主题 + 一条全获准知识主题
        folder, _ = presentation.evidence_for(self.vault, self.pub_sha)
        pub_source = f"{folder.relative_to(self.vault).as_posix()}/固定原文.md#^e2"
        priv_folder, _ = presentation.evidence_for(self.vault, self.priv_sha)
        priv_source = f"{priv_folder.relative_to(self.vault).as_posix()}/固定原文.md#^e2"

        ledger_dir = self.vault / knowledge.STATE
        ledger_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_state = {
            "contract": "knowledge-summary-v1",
            "projections": {},
            "topics": {
                "k-aaaaaaaaaaaaaaaaaaaaaaaa": {
                    "object": "人形机器人丝杠",
                    "dimension": "产能瓶颈与国产突破",
                    "category": "robot-components",
                    "color_index": 0,
                    "main_judgment": "行星滚柱丝杠进入小批量定点，设备与良率是核心约束。",
                    "overview": "线性执行器价值量占比高。",
                    "events": [
                        {
                            "id": "e-" + "a" * 24,
                            "sha256": self.pub_sha,
                            "topic_id": 1,
                            "evidence_number": 2,
                            "date": "2026-11-20",
                            "source_date": "2026-11-20",
                            "stage": "定点",
                            "kind": "reported_fact",
                            "origin": "产业调研",
                            "independence": "independent",
                            "headline": "丝杠进入小批量定点",
                            "claim": "行星滚柱丝杠是人形机器人线性执行器最核心的产能瓶颈",
                            "quote": "行星滚柱丝杠是人形机器人线性执行器最核心的产能瓶颈",
                            "source_path": pub_source,
                        }
                    ],
                },
                "k-bbbbbbbbbbbbbbbbbbbbbbbb": {
                    "object": "混合授权主题",
                    "dimension": "电池验证",
                    "category": "robot-components",
                    "color_index": 1,
                    "main_judgment": f"综合结论包含 {PRIVATE_SECRET}",
                    "overview": f"概览包含 {PRIVATE_SECRET}",
                    "events": [
                        {
                            "id": "e-" + "b" * 24,
                            "sha256": self.pub_sha,
                            "topic_id": 1,
                            "evidence_number": 3,
                            "date": "2026-11-22",
                            "source_date": "2026-11-22",
                            "stage": "样件",
                            "kind": "uncertainty",
                            "origin": "电池专家",
                            "independence": "independent",
                            "headline": "固态电池节奏存不确定性",
                            "claim": "全固态电池量产时间表存在不确定性",
                            "quote": "全固态电池能量密度提升但量产时间表仍存在不确定性",
                            "source_path": pub_source.replace("#^e2", "#^e3"),
                            "to_verify": "需核验 2027 年装机验证进度",
                        },
                        {
                            "id": "e-" + "c" * 24,
                            "sha256": self.priv_sha,
                            "topic_id": 1,
                            "evidence_number": 2,
                            "date": "2026-11-23",
                            "source_date": "2026-11-23",
                            "stage": "研发",
                            "kind": "reported_fact",
                            "origin": "机密",
                            "independence": "independent",
                            "headline": PRIVATE_SECRET,
                            "claim": PRIVATE_SECRET,
                            "quote": PRIVATE_SECRET,
                            "source_path": priv_source,
                        },
                    ],
                },
            },
            "batches": {},
        }
        (ledger_dir / "ledger.json").write_text(
            json.dumps(self.ledger_state, ensure_ascii=False), encoding="utf-8"
        )

        # 准备一份历史迁移固定原文（仅在 allow_signed=True 时可见）
        legacy_dir = self.vault / "资料档案" / "综合研究" / "历史丝杠样本 · 01234567"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        legacy_rel = "资料档案/综合研究/历史丝杠样本 · 01234567/固定原文.md"
        (self.vault / legacy_rel).write_text(
            "# 历史丝杠与管网样本\n\n## e1\n\n地下管网与无开挖修复管道在城市更新中需求提升。\n\n^e1\n\n"
            "## 第 2 段\n\n历史调研也提到精密滚柱丝杠的热处理工艺壁垒。\n\n^e2\n",
            encoding="utf-8",
        )
        manifest = [
            {
                "title": "历史丝杠与管网样本",
                "source": legacy_rel,
                "source_id": str(uuid4()),
                "snapshot": str(uuid4()),
                "version": str(uuid4()),
            }
        ]
        (self.vault / ".afr").mkdir(exist_ok=True)
        manifest_path = self.vault / ".afr" / "legacy-import-manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
        manifest_path.chmod(0o600)

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_research_pack_cjk_alias_and_strict_consent(self):
        tools = mcp.ResearchTools(self.vault, self.policy, allow_signed=True)
        # 第一次查询（冷建索引）
        pack1 = tools.call("build_research_pack", {"query": "物理AI 丝杠 固态电池"})
        self.assertGreaterEqual(len(pack1["topics"]), 1)
        self.assertGreaterEqual(len(pack1["viewpoints"]), 1)
        self.assertGreaterEqual(len(pack1["passages"]), 1)
        self.assertGreaterEqual(len(pack1["contested_and_risks"]), 1)
        self.assertFalse(pack1["indexed_scope"]["cache_hit"])

        # 绝对不能出现未授权文章的机密标记（包括 partial_scope 主题的 main_judgment/overview）
        dumped = json.dumps(pack1, ensure_ascii=False)
        self.assertNotIn(PRIVATE_SECRET, dumped)

        # 历史迁移样本应通过 allow_signed 被一并搜到（测试地下管网）
        pipe_pack = tools.call("build_research_pack", {"query": "地下管网"})
        self.assertTrue(pipe_pack["indexed_scope"]["cache_hit"])
        self.assertTrue(any(p["legacy"] for p in pipe_pack["passages"]))
        self.assertLess(pipe_pack["latency_ms"], 200)

        # 检查实体汇总含 L4 阶段映射
        entities_by_name = {item["entity"]: item for item in pack1["entity_summary"]}
        self.assertIn("行星滚柱丝杠", entities_by_name)
        self.assertIn("L4", entities_by_name["行星滚柱丝杠"]["stages"])

    def test_signals_outbox_sanitized_and_filtered(self):
        emitted = fast_index.sync_signals_from_ledger(self.vault)
        self.assertEqual(emitted, 2)

        tools = mcp.ResearchTools(self.vault, self.policy, allow_signed=False)
        res = tools.call("list_logic_signals", {"limit": 20})
        # 仅全获准的主题 k-aaa... 允许透出；混合未授权的主题 k-bbb... 必须被拦截
        self.assertEqual(res["count"], 1)
        sig = res["signals"][0]
        self.assertEqual(sig["topic_id"], "k-aaaaaaaaaaaaaaaaaaaaaaaa")
        self.assertTrue(sig["sanitized_keywords"])
        self.assertNotIn(PRIVATE_SECRET, json.dumps(res, ensure_ascii=False))
        # 不包含任何原始正文引文字段
        self.assertNotIn("quote", sig)

    def test_extra_optional_viewpoint_fields_validation(self):
        bad_group = {
            "start": 1,
            "end": 1,
            "title": "标题",
            "branch": "主线",
            "summary": "摘要",
            "argument": "论述",
            "viewpoints": [
                {
                    "judgment": "测试",
                    "speaker": "作者",
                    "kind": "reported_fact",
                    "grounds": [],
                    "conditions": [],
                    "company_claims": [{"company": ""}],
                    "evidence": [{"number": 1, "quote": "测试"}],
                }
            ],
        }
        with self.assertRaises(RequestError):
            semantic.validate_viewpoints(bad_group)


if __name__ == "__main__":
    unittest.main()
