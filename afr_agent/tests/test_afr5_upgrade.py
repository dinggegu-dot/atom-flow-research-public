"""AFR 5.0 全量升级专项单测：五路出箱精准治理、共享词表、PPTX 收录、暖会话与额度容灾、快速预览、人工复核闭环与双向飞轮。"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from afr_agent import (
    antigravity,
    curator,
    dashboard,
    entities,
    fast_index,
    intake,
    knowledge,
    mcp,
    presentation,
    rotation_genre,
    runtime,
    semantic,
    workflow,
)
from afr_agent.library import RequestError


def _make_sample_pptx() -> bytes:
    """构造纯内存合法 PPTX（含 2 页幻灯片、标题、正文、表格与演讲者备注），零外部依赖。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "ppt/presentation.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<p:sldIdLst><p:sldId id="256" r:id="rId1"/><p:sldId id="257" r:id="rId2"/></p:sldIdLst>'
            "</p:presentation>",
        )
        zf.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/slides/slide1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<p:cSld><p:spTree>"
            '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Title"/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>'
            "<p:txBody><a:p><a:r><a:t>势力板块与产业交易图解</a:t></a:r></a:p></p:txBody></p:sp>"
            '<p:sp><p:nvSpPr><p:cNvPr id="3" name="Body"/><p:nvPr/></p:nvSpPr>'
            "<p:txBody><a:p><a:r><a:t>核心主线聚焦特高压电网与行星滚柱丝杠量产爬坡。</a:t></a:r></a:p></p:txBody></p:sp>"
            "</p:spTree></p:cSld></p:sld>",
        )
        zf.writestr(
            "ppt/slides/_rels/slide1.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/notesSlides/notesSlide1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<p:cSld><p:spTree>"
            '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Notes"/><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr>'
            "<p:txBody><a:p><a:r><a:t>演讲者补充：重点跟踪2027Q1招标落地节奏。</a:t></a:r></a:p></p:txBody></p:sp>"
            "</p:spTree></p:cSld></p:notes>",
        )
        zf.writestr(
            "ppt/slides/slide2.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<p:cSld><p:spTree>"
            '<p:graphicFrame><a:graphic><a:graphicData><a:tbl>'
            "<a:tr><a:tc><a:txBody><a:p><a:r><a:t>环节</a:t></a:r></a:p></a:txBody></a:tc>"
            "<a:tc><a:txBody><a:p><a:r><a:t>阶段</a:t></a:r></a:p></a:txBody></a:tc></a:tr>"
            "<a:tr><a:tc><a:txBody><a:p><a:r><a:t>丝杠</a:t></a:r></a:p></a:txBody></a:tc>"
            "<a:tc><a:txBody><a:p><a:r><a:t>L4定点</a:t></a:r></a:p></a:txBody></a:tc></a:tr>"
            "</a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
            "</p:spTree></p:cSld></p:sld>",
        )
    return buf.getvalue()


class Afr5UpgradeTests(unittest.TestCase):
    def test_pptx_intake_extracts_titles_body_tables_and_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            inbox, vault = root / "inbox", root / "vault"
            inbox.mkdir()
            vault.mkdir()
            (inbox / "产业交易图解.pptx").write_bytes(_make_sample_pptx())
            res = intake.scan(vault, inbox, settle_seconds=0)
            self.assertEqual(res["unsupported"], [])
            self.assertEqual(res["errors"], [])
            self.assertEqual(len(res["added"]), 1)
            sha = res["added"][0]["sha256"]
            _, ev = presentation.evidence_for(vault, sha)
            joined = "\n".join(p["text"] for p in ev["parts"])
            self.assertIn("势力板块与产业交易图解", joined)
            self.assertIn("特高压电网", joined)
            self.assertIn("【演讲备注】演讲者补充：重点跟踪2027Q1招标落地节奏。", joined)
            self.assertTrue(any(p["kind"] == "table" and "丝杠" in p["text"] for p in ev["parts"]))

    def test_outbox_bugfixes_tech_claims_signals_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            (vault / ".afr").mkdir(parents=True)
            sha = "1" * 64
            idx_path = vault / fast_index.INDEX_PATH
            with sqlite3.connect(str(idx_path)) as conn:
                fast_index._init_index_schema(conn)
                conn.execute(
                    "INSERT INTO articles(sha256, title, rel_folder, source_path, board_path, is_legacy, state) VALUES (?,?,?,?,?,?,?)",
                    (sha, "2026-12-08 综合研报与盘面观察", "资料档案/策略", "资料档案/策略/固定原文.md", "资料档案/策略/白板.canvas", 0, "reviewed"),
                )
                # 1) 产业“机器人放量”必须被 tech_insights 拒绝（不是股票量价放量）
                conn.execute(
                    """INSERT INTO viewpoints(sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                       grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sha, 1, "vp-ind-vol",
                        "2027年人形机器人产业放量将带动精密丝杠产能爬坡，良率突破85%后毛利率回升",
                        "产业研究员", "forecast", "量产", "2027-06-30",
                        "[]", "[]", json.dumps(["人形机器人"]), json.dumps([{"number": 1}]), "机器人", "[]",
                    ),
                )
                # 2) 真实盘面技术假设必须保留
                conn.execute(
                    """INSERT INTO viewpoints(sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                       grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sha, 2, "vp-real-tech",
                        "大盘缩量回踩20日线企稳后放量突破上轨，MACD水上金叉确认右侧买点",
                        "Mistery", "recommendation", "", "2026-12-08",
                        "[]", "[]", "[]", json.dumps([{"number": 2}]), "", "[]",
                    ),
                )
                # 3) 未来路标日 2026-12-19 不能被误写为 published_date 再加 90 天
                conn.execute(
                    """INSERT INTO viewpoints(sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                       grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sha, 3, "vp-due-check",
                        "预计在2026年12月19日前上证指数突破3950点且成交额放大15%",
                        "某策略团队", "forecast", "", "2026-12-19",
                        "[]", "[]", json.dumps(["上证指数"]), json.dumps([{"number": 3}]), "", "[]",
                    ),
                )
                conn.commit()

            # Tech insights: 仅保留真实技术假设，零产业放量误报
            n_tech = fast_index.sync_tech_insights(vault)
            self.assertEqual(n_tech, 1)
            with sqlite3.connect(str(vault / fast_index.TECH_OUTBOX_PATH)) as tcon:
                hyps = [r[0] for r in tcon.execute("SELECT hypothesis FROM tech_insights")]
            self.assertEqual(len(hyps), 1)
            self.assertIn("缩量回踩20日线", hyps[0])

            # Verifiable claims: published_date 为文章日期 2026-12-08，due_date 精确为 2026-12-19（绝非 2027-03-19）
            n_claims = fast_index.sync_verifiable_claims(vault)
            self.assertGreaterEqual(n_claims, 2)
            with sqlite3.connect(str(vault / fast_index.CLAIMS_OUTBOX_PATH)) as ccon:
                row = ccon.execute(
                    "SELECT published_date, due_date FROM verifiable_claims WHERE thesis LIKE '%3950%'"
                ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "2026-12-08")
            self.assertEqual(row[1], "2026-12-19")

            # Signals outbox: 精确状态机 + 真实日期 + 按 topic_id 去重
            ledger_dir = vault / knowledge.STATE
            ledger_dir.mkdir(parents=True, exist_ok=True)
            state = {
                "contract": "knowledge-summary-v1",
                "projections": {},
                "batches": {},
                "topics": {
                    "k-111111111111111111111111": {
                        "object": "特高压电网",
                        "dimension": "招标进度",
                        "category": "energy-grid",
                        "events": [
                            {"id": "e-" + "1" * 24, "sha256": sha, "topic_id": 1, "evidence_number": 1,
                             "date": "2026-12-08", "relation": "新增", "kind": "事实", "origin": "研报",
                             "headline": "特高压立项启动", "claim": "特高压新批次立项", "quote": "q",
                             "source_path": "资料档案/策略/固定原文.md#^e1"},
                            {"id": "e-" + "2" * 24, "sha256": sha, "topic_id": 1, "evidence_number": 2,
                             "date": "2026-12-09", "relation": "分歧", "kind": "观点", "origin": "研报",
                             "headline": "交货节奏存分歧", "claim": "市场对交货节奏存分歧", "quote": "q2",
                             "source_path": "资料档案/策略/固定原文.md#^e2"},
                        ],
                    }
                },
            }
            (ledger_dir / "ledger.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            fast_index.sync_signals_from_ledger(vault)
            # 再写入同一 topic 的更新事件，必须覆盖同 topic_id 旧记录不产生重复行
            state["topics"]["k-111111111111111111111111"]["events"].append({
                "id": "e-" + "3" * 24, "sha256": sha, "topic_id": 1, "evidence_number": 3,
                "date": "2026-12-10", "relation": "更正", "supersedes": "e-" + "2" * 24,
                "kind": "事实", "origin": "公告", "headline": "原预期推迟证伪",
                "claim": "原交货预期证伪撤回", "quote": "q3",
                "source_path": "资料档案/策略/固定原文.md#^e3",
            })
            fast_index.emit_topic_signals(vault, state, ["k-111111111111111111111111"])
            with sqlite3.connect(str(vault / fast_index.OUTBOX_PATH)) as scon:
                srows = scon.execute("SELECT topic_id, event_type, source_date FROM signals_outbox").fetchall()
            self.assertEqual(len(srows), 1)
            self.assertEqual(srows[0][1], "invalidated")
            self.assertEqual(srows[0][2], "2026-12-10")
            self.assertNotIn("待核", srows[0][2])

            # Rotation genre: 过滤“没有风险知道吗”口语碎片和 2008 年买房历史轶事
            rot = rotation_genre.extract_rotation_signal(
                "2026-12-08 市场节奏与高低切复盘",
                "没有风险知道吗。\n2008年当年买房的时候地产和基建一路主升大涨。\n"
                "今天大盘震荡高低切，算力光模块高位兑现减仓，银行红利逆势抗跌，跌破5日线坚决止损。",
                asof_date="2026-12-08",
            )
            self.assertFalse(any("没有风险" in inv for inv in rot["invalidations"]))
            self.assertTrue(any("跌破5日线" in inv for inv in rot["invalidations"]))
            sec_roles = {s["sector"]: s["role"] for s in rot["sectors"]}
            self.assertNotIn("基建/建材/地下管网", sec_roles)
            self.assertEqual(sec_roles.get("算力/光模块/AI硬件"), "diverging")

    def test_shared_taxonomy_dynamic_lookup_and_company_claims(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tax_path = Path(tmp) / "shared-taxonomy.json"
            tax_path.write_text(json.dumps({
                "schema": "afr-finance-taxonomy-v1",
                "archetypes": [{"id": "agri_cycle", "short_label": "农林牧渔", "keywords": ["生猪", "能繁母猪", "猪周期"]}],
                "sectors": [{"sector_id": "brand_global", "name": "品牌出海", "keywords": ["白电出海", "自主品牌"]}],
                "alias_groups": [["猪周期", "能繁母猪", "生猪养殖"]],
                "stock_name_to_code": {"三花智控": "002050.SZ", "牧原股份": "002714.SZ"},
            }, ensure_ascii=False), encoding="utf-8")
            with patch.dict(os.environ, {"AFR_SHARED_TAXONOMY_PATH": str(tax_path)}):
                entities.load_shared_taxonomy(force=True)
                self.assertIn("能繁母猪", entities.synonyms_for("猪周期"))
                self.assertEqual(entities.lookup_stock_code("三花智控"), "002050.SZ")
                claims = entities.extract_company_claims("牧原股份与三花智控均在扩产", ["三花智控"])
                codes = {c.get("ts_code") for c in claims}
                self.assertEqual(codes, {"002050.SZ", "002714.SZ"})
                self.assertEqual(entities.match_chain_node("关注白电出海与自主品牌溢价"), "品牌出海")
            entities.load_shared_taxonomy(force=True)

    def test_usage_parser_and_route_fallback_failover(self) -> None:
        sample_usage = (
            "Quota:\n"
            "Gemini Models          Weekly Limit Remaining     32%   2026-12-13 13:45 CST\n"
            "Gemini Models          Five Hour Limit Remaining  6%    2026-12-09 15:31 CST\n"
            "Claude and GPT models  Weekly Limit Remaining     100%\n"
            "Claude and GPT models  Five Hour Limit Remaining  100%\n"
        )
        parsed = antigravity._parse_usage_output(sample_usage)
        self.assertEqual(parsed["gemini"]["five_hour_pct"], 6)
        self.assertEqual(parsed["claude_gpt"]["five_hour_pct"], 100)
        self.assertTrue(antigravity.should_failover_model("gemini-4-hydrogen", min_five_hour_pct=10, snapshot=parsed))
        self.assertFalse(antigravity.should_failover_model("claude-sonnet-5-5", min_five_hour_pct=10, snapshot=parsed))

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "model-config.json"
            cfg_path.write_text(json.dumps({
                "version": 1,
                "default": {
                    "runtime": "antigravity",
                    "model": "gemini-4-hydrogen",
                    "effort": "medium",
                    "fallback": {"runtime": "antigravity", "model": "claude-sonnet-5-5", "effort": "medium"},
                },
            }), encoding="utf-8")
            cfg_path.chmod(0o600)
            cfg = runtime.load(cfg_path)
            with patch.object(antigravity, "usage_snapshot", return_value=parsed):
                resolved = cfg.resolve_for_role("article_reader")
            self.assertEqual(resolved.resolved_model, "claude-sonnet-5-5")

    def test_fast_preview_atomic_upgrade_and_human_review_closed_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            inbox, vault = root / "inbox", root / "vault"
            inbox.mkdir()
            vault.mkdir()
            (inbox / "测试长研报.md").write_text(
                "# 电网与算力协同研究\n\n特高压与算电协同进入招标加速期，预计2027年投资增长25%。\n\n"
                "头部变压器企业海外订单毛利率维持32%以上。\n",
                encoding="utf-8",
            )
            added = intake.scan(vault, inbox, settle_seconds=0)["added"]
            sha = added[0]["sha256"]
            folder, _ = presentation.evidence_for(vault, sha)

            # 1. 快速预览在签发前立即可读
            preview_rel = presentation.write_fast_preview(vault, sha)
            self.assertIsNotNone(preview_rel)
            self.assertTrue((folder / presentation.PREVIEW_FILENAME).is_file())
            self.assertIn("快速预览（未校读草稿", (folder / presentation.PREVIEW_FILENAME).read_text(encoding="utf-8"))

            # 2. 模拟卡在 review_requires_human 的文章，核验列表 + 显式确认门禁 + 带风险徽章签发 + 预览原子清理
            policy = root / "approvals.json"
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}), encoding="utf-8")
            policy.chmod(0o600)
            draft_group = {
                "start": 1, "end": 3, "title": "特高压与算电协同", "branch": "电网投资",
                "summary": "特高压与算电协同进入招标加速期，预计2027年投资增长25%。",
                "argument": presentation.ORIGINAL_ARGUMENT,
                "viewpoints": [{
                    "judgment": "特高压与算电协同进入招标加速期",
                    "speaker": "作者", "kind": "forecast",
                    "grounds": ["预计2027年投资增长25%"], "conditions": [],
                    "evidence": [{"number": 2, "quote": "特高压与算电协同进入招标加速期"}],
                }],
            }
            reject_verdict = {
                "passed": False,
                "issues": [{"start": 1, "source": 3, "kind": "coverage", "detail": "请补充海外订单毛利率32%条件"}],
            }
            with patch.object(
                semantic.codex, "run_structured",
                side_effect=[
                    {"domain": "科技与产业", "groups": [draft_group]},
                    reject_verdict,
                    {"groups": [draft_group]},
                    reject_verdict,
                    {"groups": [draft_group]},
                    reject_verdict,
                ],
            ):
                with self.assertRaises(RequestError) as cm:
                    semantic.process(vault, sha, policy, preserve_original=True)
            self.assertEqual(str(cm.exception), "review_requires_human")

            with workflow.database(vault) as db, db:
                db.execute(
                    "INSERT INTO workflow(sha256, folder, admitted, phase, error, attempts) VALUES (?,?,100,'admitted','review_requires_human',1)",
                    (sha, folder.relative_to(vault).as_posix()),
                )

            # list_human_reviews 与 dashboard 均能看到具体 issues
            hr = workflow.list_human_reviews(vault)
            self.assertEqual(hr["count"], 1)
            self.assertEqual(hr["items"][0]["issue_count"], 1)
            self.assertIn("毛利率32%", hr["items"][0]["issues"][0]["detail"])

            # 未传 confirm=True 必须拒绝签发
            with self.assertRaises(RequestError) as cm2:
                workflow.approve_human(vault, sha, confirm=False)
            self.assertEqual(str(cm2.exception), "confirmation_required")

            # 显式 confirm=True 后签发成功，带风险徽章，并原子移除快速预览草稿
            pub = workflow.approve_human(vault, sha, confirm=True, note="已核对原件无实质偏差")
            self.assertEqual(pub["state"], "published")
            self.assertEqual(pub["review"], "human_approved")
            self.assertFalse((folder / presentation.PREVIEW_FILENAME).exists())
            self.assertIn("人工确认签发", (folder / "完整阅读.md").read_text(encoding="utf-8"))
            self.assertTrue(semantic.reviewed_plan(vault, sha)["human_approved"])

    def test_bidirectional_feedback_and_finance_context_in_research_pack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            fin_dir = root / "finance_data"
            (vault / ".afr").mkdir(parents=True)
            fin_dir.mkdir(parents=True)

            sha = "2" * 64
            with sqlite3.connect(str(vault / fast_index.INDEX_PATH)) as conn:
                fast_index._init_index_schema(conn)
                conn.execute(
                    "INSERT INTO articles(sha256, title, rel_folder, source_path, board_path, is_legacy, state) VALUES (?,?,?,?,?,?,?)",
                    (sha, "2026-12-08 机器人丝杠专题", "资料档案/科技", "资料档案/科技/固定原文.md", "资料档案/科技/白板.canvas", 0, "reviewed"),
                )
                conn.execute(
                    "INSERT INTO passages(sha256, evidence_number, text, source_path, is_legacy) VALUES (?,?,?,?,0)",
                    (sha, 1, "行星滚柱丝杠进入定点验证。", "资料档案/科技/固定原文.md#^e1"),
                )
                conn.execute("INSERT INTO fts_passages(tokens, sha256, passage_id, is_legacy) VALUES (?,?,1,0)",
                             (fast_index._tokenize_for_fts("机器人丝杠 行星滚柱丝杠 定点"), sha))
                conn.execute(
                    """INSERT INTO viewpoints(sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                       grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sha, 1, "vp-fb-1", "行星滚柱丝杠进入小批量定点，预计年底交付",
                        "华泰研究", "forecast", "定点", "2026-12-08",
                        "[]", "[]", json.dumps(["行星滚柱丝杠"]), json.dumps([{"number": 1}]), "机器人", "[]",
                    ),
                )
                conn.execute("INSERT INTO fts_viewpoints(tokens, sha256, vp_id) VALUES (?,?,1)",
                             (fast_index._tokenize_for_fts("行星滚柱丝杠 小批量定点"), sha))
                conn.commit()

            # 模拟下游金融研究中枢回写到 .afr/finance-feedback.sqlite（TOPS 来源胜率 + ★我的研判 + 历史证伪警示）
            with sqlite3.connect(str(vault / fast_index.FEEDBACK_DB_PATH)) as fb:
                fb.executescript("""
                    CREATE TABLE source_feedback (
                        source_org TEXT PRIMARY KEY, total_scored INT, hit_count INT, partial_count INT,
                        miss_count INT, invalidated_count INT, hit_rate_pct REAL, avg_excess_pct REAL, updated_at TEXT
                    );
                    CREATE TABLE verified_syntheses (
                        view_id TEXT PRIMARY KEY, asof_date TEXT, title TEXT, speaker TEXT, market_stance TEXT,
                        position_bias TEXT, sectors_json TEXT, key_takeaways_json TEXT, parent_view_id TEXT, updated_at TEXT
                    );
                    CREATE TABLE scored_claims_log (
                        claim_id TEXT PRIMARY KEY, source_org TEXT, theme TEXT, debate_topic TEXT, thesis TEXT,
                        verify_status TEXT, realized_excess_pct REAL, verify_note TEXT, due_date TEXT, verified_at TEXT
                    );
                """)
                fb.execute("INSERT INTO source_feedback VALUES ('华泰研究', 5, 4, 0, 1, 0, 80.0, 6.5, '2026-12-08')")
                fb.execute(
                    "INSERT INTO verified_syntheses VALUES ('syn-1', '2026-12-08', '机器人丝杠回踩低吸定稿', '我的研判', '震荡轮动/高低切', '半仓滚动', ?, ?, '', '2026-12-08')",
                    (json.dumps([{"sector": "机器人/具身智能", "role": "pullback"}], ensure_ascii=False),
                     json.dumps(["优先关注已过 L4 定点的丝杠龙头"], ensure_ascii=False)),
                )
                fb.execute(
                    "INSERT INTO scored_claims_log VALUES ('c-miss-1', '某小作文', '具身智能/机器人', '丝杠量产', '某无名厂商丝杠已百万套量产', 'verified_miss', -12.0, '公告否认供货', '2026-11-30', '2026-12-01')"
                )
                fb.commit()

            # 模拟下游金融研究中枢黑板数据
            with sqlite3.connect(str(fin_dir / "v05-chains-blackboard.sqlite3")) as bb:
                bb.executescript("""
                    CREATE TABLE sector_chains (sector_id TEXT PRIMARY KEY, name TEXT, summary TEXT, primary_contradiction TEXT, afr_query TEXT);
                    CREATE TABLE living_theses (thesis_id TEXT PRIMARY KEY, sector_id TEXT, title TEXT, status TEXT, updated_at TEXT);
                    CREATE TABLE dual_track_stocks (id TEXT PRIMARY KEY, sector_id TEXT, track TEXT);
                """)
                bb.execute("INSERT INTO sector_chains VALUES ('embodied_ai', '具身智能与机器人', '核心硬件', '丝杠产能瓶颈', '机器人 丝杠')")
                bb.execute("INSERT INTO living_theses VALUES ('th-1', 'embodied_ai', '滚柱丝杠国产替代提速', 'strengthened', '2026-12-08')")
                bb.execute("INSERT INTO dual_track_stocks VALUES ('s-1', 'embodied_ai', 'core_a')")
                bb.commit()

            # 同步 6 路出箱（含 events-outbox.sqlite）
            stamp = fast_index.refresh_all_outputs(vault, frozenset({sha}))
            self.assertEqual(stamp["schema"], "afr50-outputs-v4")
            self.assertTrue((vault / fast_index.EVENTS_OUTBOX_PATH).is_file())

            # build_research_pack 必须返回来源胜率徽章、分区 ★我的研判、证伪警示与下游行业上下文
            pack = fast_index.build_research_pack(
                vault, frozenset({sha}), "行星滚柱丝杠",
                include_finance_context=True, finance_dir=fin_dir,
            )
            self.assertEqual(len(pack["viewpoints"]), 1)
            self.assertEqual(pack["viewpoints"][0]["source_track_record"]["hit_rate_pct"], 80.0)
            self.assertEqual(pack["viewpoints"][0]["pfboec_stage"], "O")
            self.assertEqual(len(pack["my_verified_synthesis"]), 1)
            self.assertEqual(pack["my_verified_synthesis"][0]["view_id"], "syn-1")
            self.assertEqual(len(pack["falsified_pitfalls"]), 1)
            self.assertTrue(pack["finance_context"]["available"])
            self.assertEqual(pack["finance_context"]["sectors"][0]["sector_id"], "embodied_ai")

    def test_warm_session_curator_multi_turn_uses_structured_result_dict(self) -> None:
        from afr_agent import codex
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            inbox, vault = root / "inbox", root / "vault"
            inbox.mkdir()
            vault.mkdir()
            (inbox / "暖会话测试研报.md").write_text(
                "# 暖会话测试\n\n特高压直流工程 2026 年招标提速，换流阀产能紧张。\n",
                encoding="utf-8",
            )
            sha = intake.scan(vault, inbox, settle_seconds=0)["added"][0]["sha256"]
            policy = root / "approvals.json"
            policy.write_text(json.dumps({"destination": "Google Antigravity", "sha256": [sha]}), encoding="utf-8")
            policy.chmod(0o600)
            group = {
                "start": 1, "end": 2, "title": "特高压换流阀产能紧张", "branch": "特高压",
                "summary": "特高压直流工程 2026 年招标提速，换流阀产能紧张。",
                "argument": presentation.ORIGINAL_ARGUMENT,
                "viewpoints": [{
                    "judgment": "特高压直流工程 2026 年招标提速，换流阀产能紧张",
                    "speaker": "研报", "kind": "reported_fact",
                    "grounds": ["招标提速"], "conditions": [],
                    "entities": ["特高压", "换流阀"], "event_date": "2026", "stage": "实际建设",
                    "evidence": [{"number": 2, "quote": "特高压直流工程 2026 年招标提速，换流阀产能紧张。"}],
                }],
            }
            cfg = runtime.RuntimeConfig(default=runtime.Route(runtime="antigravity", model="gemini-4-hydrogen", effort="medium"))
            with patch.object(
                antigravity, "run_structured",
                side_effect=[
                    codex.StructuredResult({"domain": "科技与产业", "groups": [group]}, None, model="gemini-4-hydrogen", harness="antigravity_cli", effort="medium"),
                    codex.StructuredResult({"passed": True, "issues": []}, None, model="gemini-4-neon", harness="antigravity_cli", effort="low"),
                ],
            ):
                semantic.process(vault, sha, policy, preserve_original=True, runtime_config=cfg)

            turns_sent = []
            vp_id = semantic.article_viewpoints(semantic.reviewed_plan(vault, sha))[0]["id"]

            class _FakeWarmSession:
                def __init__(self, schema, **kwargs):
                    self.schema = schema
                def __enter__(self):
                    return self
                def __exit__(self, *exc):
                    return False
                def send_turn(self, prompt_text):
                    turns_sent.append(prompt_text)
                    if len(turns_sent) == 1:
                        return codex.StructuredResult(
                            {"action": "tool_calls", "tool_calls": [{"tool": "list_knowledge_topics", "query": "", "topic_id": "", "article_sha": "", "card_id": 0, "start": 0, "limit": 5, "category": ""}], "updates": []},
                            {"input_tokens": 2000, "output_tokens": 100, "cached_input_tokens": 0},
                            model="gemini-4-hydrogen", harness="antigravity_cli", effort="medium",
                        )
                    return codex.StructuredResult(
                        {
                            "action": "commit", "tool_calls": [],
                            "updates": [{
                                "topic_id": "", "object": "特高压直流换流阀", "dimension": "招标与产能",
                                "category": "energy-grid", "main_judgment": "特高压招标提速带动换流阀紧缺",
                                "overview": "换流阀产能紧张。", "follow_up": "跟踪招标落地", "change_summary": "新建主题",
                                "reading_branches": [],
                                "links": [{
                                    "viewpoint_id": vp_id, "sha256": "", "card_id": 0, "evidence_number": 0,
                                    "quote": "", "origin": "", "independence": "独立", "stage": "实际建设",
                                    "date": "2026", "kind": "事实", "claim": "", "supersedes": "",
                                    "relation": "新增", "related_event": "", "ref": "",
                                    "headline": "换流阀产能紧张", "context": "", "estimate": "", "to_verify": "",
                                }],
                            }],
                        },
                        {"input_tokens": 2200, "output_tokens": 180, "cached_input_tokens": 1800},
                        model="gemini-4-hydrogen", harness="antigravity_cli", effort="medium",
                    )

            reviews = []

            def fake_adapter(instructions, payload, schema, **kwargs):
                self.assertIn(schema, (curator.DELTA_REVIEW_SCHEMA, curator.ANCHOR_DELTA_REVIEW_SCHEMA))
                reviews.append(payload["draft"])
                return codex.StructuredResult(
                    {"approved_topic_numbers": [1], "dropped_topic_numbers": [], "patched_topics": [], "added_topics": []},
                    None, model="gemini-4-neon", harness="antigravity_cli", effort="low",
                )

            # 只模拟适配器特征，不按路由查询次数分发函数，任何调用顺序都不允许落到真实 CLI。
            fake_adapter._afr_real_antigravity = True
            fake_adapter._afr_runtime_adapter = True
            with (patch.object(antigravity, "AntigravitySession", _FakeWarmSession),
                  patch.object(antigravity, "run_structured", fake_adapter),
                  patch.dict(os.environ, {"AFR_DISABLE_WARM_SESSION": "0"})):
                res = curator.run(vault, [sha], policy, runtime_config=cfg)
            self.assertEqual(len(reviews), 1)
            self.assertEqual(len(reviews[0]["topics"]), 1)
            self.assertEqual(res["topics"], 1)
            self.assertEqual(len(turns_sent), 2)
            self.assertIn("<TOOL_RESULTS_JSON>", turns_sent[1])

    def test_audit_p0_multi_ref_signal_mcp_gates_and_pptx_zip_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            (vault / ".afr").mkdir(parents=True)
            sha_ok = "a" * 64
            sha_secret = "b" * 64

            # 1) 7 条事件的主题：最早第 1 条为未授权 sha_secret，后 6 条为 sha_ok -> 必须被 list_logic_signals 与 events-outbox 拦截
            events = [
                {
                    "id": "e-" + "0" * 24, "sha256": sha_secret, "topic_id": 1, "evidence_number": 1,
                    "date": "2026-12-01", "relation": "新增", "kind": "事实", "origin": "私密源",
                    "headline": "私密初始结论", "claim": "私密初始结论", "quote": "q0",
                    "source_path": "资料档案/私密/固定原文.md#^e1",
                }
            ]
            for i in range(1, 7):
                events.append({
                    "id": "e-" + str(i) * 24, "sha256": sha_ok, "topic_id": 1, "evidence_number": i,
                    "date": f"2026-12-0{i + 1}", "relation": "补充", "kind": "事实", "origin": "公开源",
                    "headline": f"公开进展{i}", "claim": f"公开进展{i}", "quote": f"q{i}",
                    "source_path": f"资料档案/公开/固定原文.md#^e{i}",
                })
            state = {
                "contract": "knowledge-summary-v1", "projections": {}, "batches": {},
                "topics": {
                    "k-multi7": {
                        "object": "特种变压器", "dimension": "出海进度", "category": "energy-grid",
                        "events": events,
                    }
                },
            }
            ledger_dir = vault / knowledge.STATE
            ledger_dir.mkdir(parents=True, exist_ok=True)
            (ledger_dir / "ledger.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            fast_index.sync_signals_from_ledger(vault)
            fast_index.sync_finance_events(vault)

            # 仅授权 sha_ok 时，绝不能透出含 sha_secret 历史事件的主题信号
            self.assertEqual(fast_index.list_logic_signals(vault, frozenset({sha_ok}))["count"], 0)
            self.assertEqual(fast_index.list_logic_signals(vault, frozenset({sha_ok, sha_secret}))["count"], 1)
            with sqlite3.connect(str(vault / fast_index.EVENTS_OUTBOX_PATH)) as econ:
                req_json = econ.execute(
                    "SELECT required_shas_json FROM finance_events WHERE event_kind='chain_evidence'"
                ).fetchone()[0]
            self.assertEqual(set(json.loads(req_json)), {sha_ok, sha_secret})

            # 2) list_human_reviews 只读零建库 + MCP 绝不凭 allow_signed 旁路泄密 + approve_human 状态守卫
            empty_vault = root / "empty_vault"
            empty_vault.mkdir()
            self.assertEqual(workflow.list_human_reviews(empty_vault)["count"], 0)
            self.assertFalse((empty_vault / ".afr/workflow.sqlite").exists())

            with workflow.database(vault) as db, db:
                db.execute(
                    "INSERT INTO workflow(sha256, folder, admitted, phase, error, attempts) VALUES (?,?,100,'admitted','review_requires_human',1)",
                    (sha_secret, "资料档案/私密"),
                )
                db.execute(
                    "INSERT INTO workflow(sha256, folder, admitted, phase, error, attempts) VALUES (?,?,101,'admitted','local_only',0)",
                    (sha_ok, "资料档案/公开"),
                )
            # 非 review_requires_human 状态的文档严禁通过 approve_human 绕过校读
            with self.assertRaises(RequestError) as cm_state:
                workflow.approve_human(vault, sha_ok, confirm=True, note="尝试越权")
            self.assertEqual(str(cm_state.exception), "not_human_review")

            policy = root / "mcp-policy.json"
            policy.write_text(json.dumps({
                "destination": "OpenAI Codex",
                "allow_signed_articles": True,
                "sha256": [sha_ok],
            }), encoding="utf-8")
            policy.chmod(0o600)
            tools = mcp.ResearchTools(vault, policy, allow_signed=True)
            hr_res = tools.call("list_human_reviews", {})
            self.assertEqual(hr_res["count"], 0)

            # 3) MCP build_research_pack 默认不泄露私密 finance-feedback 或 finance_context
            with sqlite3.connect(str(vault / fast_index.FEEDBACK_DB_PATH)) as fb:
                fb.executescript("""
                    CREATE TABLE verified_syntheses (
                        view_id TEXT PRIMARY KEY, asof_date TEXT, title TEXT, speaker TEXT, market_stance TEXT,
                        position_bias TEXT, sectors_json TEXT, key_takeaways_json TEXT, parent_view_id TEXT, updated_at TEXT
                    );
                    CREATE TABLE scored_claims_log (
                        claim_id TEXT PRIMARY KEY, source_org TEXT, theme TEXT, debate_topic TEXT, thesis TEXT,
                        verify_status TEXT, realized_excess_pct REAL, verify_note TEXT, due_date TEXT, verified_at TEXT,
                        source_sha256 TEXT
                    );
                """)
                fb.execute(
                    "INSERT INTO verified_syntheses VALUES ('s-priv', '2026-12-08', '特高压私密定稿', '我的研判', '谨慎', '轻仓', '[]', '[]', '', '2026-12-08')"
                )
                fb.execute(
                    "INSERT INTO scored_claims_log VALUES ('c-sec', '私密券商', '特高压', '特高压', '特高压预期证伪', 'verified_miss', -10.0, '误判', '2026-12-01', '2026-12-02', ?)",
                    (sha_secret,),
                )
                fb.commit()
            pack_mcp = tools.call("build_research_pack", {"query": "特高压", "include_finance_context": True})
            self.assertEqual(pack_mcp["my_verified_synthesis"], [])
            self.assertEqual(pack_mcp["falsified_pitfalls"], [])
            self.assertNotIn("finance_context", pack_mcp)

            # 即使开启 include_finance_feedback=True，来源为未授权 sha_secret 的证伪警示也不得透出
            pack_direct = fast_index.build_research_pack(
                vault, frozenset({sha_ok}), "特高压", include_finance_feedback=True,
            )
            self.assertEqual(len(pack_direct["my_verified_synthesis"]), 1)
            self.assertEqual(pack_direct["falsified_pitfalls"], [])

            # 4) PPTX ZIP 炸弹与路径穿越防护
            bomb_buf = io.BytesIO()
            with zipfile.ZipFile(bomb_buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("ppt/slides/slide1.xml", "<a/>" + (" " * (intake._PPTX_MAX_ENTRY_BYTES + 1024)))
            with self.assertRaises(RequestError) as cm_bomb:
                intake._extract_pptx_parts(bomb_buf.getvalue())
            self.assertEqual(str(cm_bomb.exception), "unsupported_file")
            self.assertIsNone(intake._pptx_safe_target("ppt/slides", "../../etc/passwd"))

            # 5) 日期正则防误匹配 + 纯历史年份过滤 + 确定性 claim_id
            self.assertEqual(
                fast_index._infer_claim_due_date("2026年6月15亿元订单，2025年3月15日已签约，预计2027Q2交付", "2026-12-08"),
                "2027-06-30",
            )
            self.assertEqual(semantic._normalize_date_str("2026年2月31日"), "2026年2月31日")
            self.assertEqual(semantic._normalize_date_str("2026年2月28日"), "2026-02-28")

            # 6) entities 显式路径不污染默认快照且股票简称不膨胀 cjk_aliases
            tax_a = root / "tax_a.json"
            tax_b = root / "tax_b.json"
            tax_a.write_text(json.dumps({"stock_name_to_code": {"甲公司测试": "600001.SH"}}, ensure_ascii=False), encoding="utf-8")
            tax_b.write_text(json.dumps({"stock_name_to_code": {"乙公司测试": "600002.SZ"}}, ensure_ascii=False), encoding="utf-8")
            with patch.dict(os.environ, {"AFR_SHARED_TAXONOMY_PATH": str(tax_a)}):
                self.assertEqual(entities.lookup_stock_code("甲公司测试"), "600001.SH")
                self.assertEqual(entities.lookup_stock_code("乙公司测试", path=tax_b), "600002.SZ")
                # 默认路径缓存未被 tax_b 污染
                self.assertEqual(entities.lookup_stock_code("甲公司测试"), "600001.SH")
                self.assertEqual(entities.lookup_stock_code("乙公司测试"), "")


if __name__ == "__main__":
    unittest.main()
