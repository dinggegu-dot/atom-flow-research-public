"""AFR 4.0 核心能力专项单测：HTML 网页剪藏收录、重启 APFS st_dev 自愈、四路出箱与 MCP 新工具授权边界。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from afr_agent import fast_index, intake, mcp, semantic, workflow


class Afr4MaterialHubTests(unittest.TestCase):
    def test_html_intake_strips_style_script_and_preserves_headings_and_tables(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            inbox, vault = root / "inbox", root / "vault"
            inbox.mkdir()
            vault.mkdir()
            html_content = """<!doctype html>
<html><head><title>固态电池与机器人协同评估</title>
<style>body{color:red;}</style><script>alert("xss")</script></head>
<body>
  <h1>固态电池与机器人协同评估</h1>
  <p>预计 2027Q2 全固态电池在人形机器人端开启小批量定点交付。</p>
  <table>
    <tr><th>公司</th><th>阶段</th></tr>
    <tr><td>样本电池厂</td><td>L3 客户认证</td></tr>
  </table>
</body></html>"""
            (inbox / "固态电池评估.html").write_text(html_content, encoding="utf-8")
            res = intake.scan(vault, inbox, settle_seconds=0)
            self.assertEqual(res["unsupported"], [])
            self.assertEqual(res["errors"], [])
            self.assertEqual(len(res["added"]), 1)
            sha = res["added"][0]["sha256"]
            folder, ev = fast_index.evidence_for(vault, sha)
            texts = [p["text"] for p in ev["parts"]]
            joined = "\n".join(texts)
            self.assertIn("固态电池与机器人协同评估", joined)
            self.assertIn("2027Q2", joined)
            self.assertIn("样本电池厂", joined)
            self.assertNotIn("alert(", joined)
            self.assertNotIn("color:red", joined)
            self.assertTrue(any(p["kind"] == "table" for p in ev["parts"]))

    def test_auto_rebind_device_heals_only_device_change_and_blocks_inode_change(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            inbox, vault = root / "inbox", root / "vault"
            inbox.mkdir()
            vault.mkdir()
            (inbox / "旧研报.md").write_text("历史文章", encoding="utf-8")
            workflow.seed_baseline(vault, inbox)
            bpath = vault / ".afr/automatic-baseline.json"
            policy = root / "approval.json"
            policy.touch(mode=0o600)
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "allow_new_articles": True}))

            # 1. 仅改变 st_dev（模拟 macOS 重启）：启用 auto_rebind_device=True 应安全自愈
            data = json.loads(bpath.read_text(encoding="utf-8"))
            real_dev = data["inbox"][1]
            data["inbox"][1] = real_dev + 99
            bpath.write_text(json.dumps(data), encoding="utf-8")
            binding, _ = workflow.load_baseline(vault, inbox, policy, auto_rebind_device=True)
            self.assertEqual(binding[1], real_dev)
            self.assertEqual(json.loads(bpath.read_text(encoding="utf-8"))["inbox"][1], real_dev)

            # 2. 篡改 inode：即使 auto_rebind_device=True 也必须严格阻断
            data = json.loads(bpath.read_text(encoding="utf-8"))
            data["inbox"][2] = data["inbox"][2] + 7
            bpath.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(workflow.BaselineError):
                workflow.load_baseline(vault, inbox, policy, auto_rebind_device=True)

    def test_rotation_and_claims_outbox_with_strict_mcp_authorization(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            (vault / ".afr").mkdir(parents=True)
            sha_ok = "a" * 64
            sha_secret = "b" * 64

            # 在 search-index.sqlite 中构造 2 篇文章（1 篇轮动 + 1 篇含可核验时间窗观点）
            idx_path = vault / fast_index.INDEX_PATH
            with sqlite3.connect(str(idx_path)) as conn:
                fast_index._init_index_schema(conn)
                conn.execute(
                    "INSERT INTO articles(sha256, title, rel_folder, source_path, board_path, is_legacy, state) VALUES (?,?,?,?,?,?,?)",
                    (sha_ok, "策略周报261204", "资料档案/策略", "资料档案/策略/固定原文.md", "资料档案/策略/白板.canvas", 0, "reviewed"),
                )
                conn.execute(
                    "INSERT INTO passages(sha256, evidence_number, text, source_path, is_legacy) VALUES (?,?,?,?,0)",
                    (sha_ok, 1, "今日大盘震荡轮动与高低切，算力光模块高位分歧减仓，大消费与银行红利逆势抗跌，半仓应对、跌破5日线防守。", "资料档案/策略/固定原文.md#^e1"),
                )
                conn.execute(
                    """INSERT INTO viewpoints(sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                       grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sha_ok, 1, "vp-ok-1",
                        "预计2027Q1人形机器人滚柱丝杠头部厂商实现小批量定点交付且毛利率维持35%以上",
                        "华泰研究", "forecast", "定点", "2026-12-04",
                        "[]", json.dumps(["主机厂产线良率突破85%"], ensure_ascii=False),
                        json.dumps(["行星滚柱丝杠", "人形机器人"], ensure_ascii=False),
                        json.dumps([{"number": 1}]), "丝杠", "[]",
                    ),
                )
                # 未授权文章
                conn.execute(
                    "INSERT INTO articles(sha256, title, rel_folder, source_path, board_path, is_legacy, state) VALUES (?,?,?,?,?,?,?)",
                    (sha_secret, "未授权策略周报261204", "资料档案/私密", "资料档案/私密/固定原文.md", "资料档案/私密/白板.canvas", 0, "reviewed"),
                )
                conn.execute(
                    "INSERT INTO passages(sha256, evidence_number, text, source_path, is_legacy) VALUES (?,?,?,?,0)",
                    (sha_secret, 1, "今日大盘轮动高低切，银行大涨，半仓防守。", "资料档案/私密/固定原文.md#^e1"),
                )
                conn.execute(
                    """INSERT INTO viewpoints(sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                       grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sha_secret, 1, "vp-sec-1",
                        "预计2027Q2某私密标的实现量产且净利增长50%",
                        "私密机构", "forecast", "量产", "2026-12-04",
                        "[]", "[]", json.dumps(["私密标的"]), json.dumps([{"number": 1}]), "私密", "[]",
                    ),
                )
                conn.commit()

            rot_n = fast_index.sync_rotation_signals(vault)
            clm_n = fast_index.sync_verifiable_claims(vault)
            self.assertEqual(rot_n, 2)
            self.assertEqual(clm_n, 2)

            # 仅授权 sha_ok：MCP 必须严格过滤掉 sha_secret，零旁路泄漏
            policy = root / "policy.json"
            policy.touch(mode=0o600)
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha_ok]}))
            tools = mcp.ResearchTools(vault, policy)
            r_res = tools.call("list_rotation_signals", {"limit": 10})
            self.assertEqual(r_res["count"], 1)
            self.assertEqual(r_res["signals"][0]["title"], "策略周报261204")

            c_res = tools.call("list_verifiable_claims", {"limit": 10})
            self.assertEqual(c_res["count"], 1)
            self.assertEqual(c_res["claims"][0]["source_org"], "华泰研究")
            self.assertEqual(c_res["claims"][0]["due_date"], "2027-03-31")
            self.assertEqual(c_res["claims"][0]["theme"], "具身智能/机器人")

    def test_tech_insights_outbox_filters_metaphor_and_enforces_consent(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault = root / "vault"
            (vault / ".afr").mkdir(parents=True)
            sha_ok = "c" * 64
            sha_secret = "d" * 64
            idx_path = vault / fast_index.INDEX_PATH
            with sqlite3.connect(str(idx_path)) as conn:
                fast_index._init_index_schema(conn)
                conn.execute(
                    "INSERT INTO articles(sha256, title, rel_folder, source_path, board_path, is_legacy, state) VALUES (?,?,?,?,?,?,?)",
                    (sha_ok, "Mistery技术复盘261204", "资料档案/策略", "资料档案/策略/固定原文.md", "资料档案/策略/白板.canvas", 0, "reviewed"),
                )
                conn.execute(
                    """INSERT INTO viewpoints(sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                       grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sha_ok, 1, "vp-tech-ok",
                        "布林带收口带宽小于18%后放量突破上轨且站在20日均线上方，是高赔率右侧启动点",
                        "Mistery", "method", "", "2026-12-04",
                        "[]", json.dumps(["成交额较20日均量放大1.3倍以上"], ensure_ascii=False),
                        "[]", json.dumps([{"number": 2}]), "", "[]",
                    ),
                )
                # 比喻性非交易“筹码”必须被过滤
                conn.execute(
                    """INSERT INTO viewpoints(sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                       grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sha_ok, 2, "vp-meta-noise",
                        "西方政商借旋转门在政治博弈中完成高位筹码换手并输出通胀",
                        "社科评论员", "view", "", "2026-12-04",
                        "[]", "[]", "[]", json.dumps([{"number": 3}]), "", "[]",
                    ),
                )
                # 未授权文章的技术观点
                conn.execute(
                    "INSERT INTO articles(sha256, title, rel_folder, source_path, board_path, is_legacy, state) VALUES (?,?,?,?,?,?,?)",
                    (sha_secret, "私密技术策略", "资料档案/私密", "资料档案/私密/固定原文.md", "资料档案/私密/白板.canvas", 0, "reviewed"),
                )
                conn.execute(
                    """INSERT INTO viewpoints(sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                       grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sha_secret, 1, "vp-tech-sec",
                        "MACD(21,89,13)水上二次金叉配合缩量回踩5日线",
                        "私密作者", "method", "", "2026-12-04",
                        "[]", "[]", "[]", json.dumps([{"number": 1}]), "", "[]",
                    ),
                )
                conn.commit()

            n_tech = fast_index.sync_tech_insights(vault)
            self.assertEqual(n_tech, 2)  # 比喻性筹码已过滤，仅保留两条真实技术假设

            policy = root / "policy.json"
            policy.touch(mode=0o600)
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha_ok]}))
            tools = mcp.ResearchTools(vault, policy)
            t_res = tools.call("list_tech_insights", {"limit": 10})
            self.assertEqual(t_res["count"], 1)
            self.assertEqual(t_res["insights"][0]["preset_id"], "boll_squeeze_breakout")
            self.assertIn("布林带收口", t_res["insights"][0]["hypothesis"])


if __name__ == "__main__":
    unittest.main()
