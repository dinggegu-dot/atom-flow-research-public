import json
import sqlite3
import unittest

from afr_agent import anchor_views, consolidate, curator, dashboard, fast_index, knowledge, mcp, workflow
from afr_agent.tests import test_questions


class AnchorTreeAndGlanceViewsTests(unittest.TestCase):
    def setUp(self):
        fixture = test_questions.QuestionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.vault = fixture.vault
        self.policy = fixture.policy

    def approve(self, *shas, destination="OpenAI Codex"):
        self.policy.write_text(json.dumps({"destination": destination, "sha256": list(shas)}))
        self.policy.chmod(0o600)

    def _seed_articles(self):
        first, _ = self.fixture.article(
            "半导体设备整机国产化纪要",
            "# 半导体设备整机国产化纪要\n\n国内刻蚀与薄膜设备交期拉长背景下国产替代加速推进。",
        )
        second, _ = self.fixture.article(
            "甲材料公司电镀液调研",
            "# 甲材料公司电镀液调研\n\n甲材料公司大马士革与TSV电镀液已实现量产销售，锡银电镀液仍在开发验证。",
        )
        third, _ = self.fixture.article(
            "跨界独立观察样本",
            "# 跨界独立观察样本\n\n某海外足球联盟推出新的市场化转播分成机制以提升青训容量。",
        )
        self.approve(first, second, third)
        db_path = self.vault / ".afr/intake.sqlite"
        with sqlite3.connect(db_path) as db:
            db.executemany(
                "UPDATE source_times SET modified_ns=? WHERE sha=?",
                [
                    (1796000000000000000, first),   # earlier
                    (1797500000000000000, second),  # newer
                    (1797600000000000000, third),   # newest
                ],
            )
        return first, second, third

    def test_anchor_schemas_have_no_empty_enums(self):
        def walk(obj, path=""):
            if isinstance(obj, dict):
                if "enum" in obj and isinstance(obj["enum"], list):
                    self.assertNotIn("", obj["enum"], msg=f"Empty enum at {path}")
                for k, v in obj.items():
                    walk(v, f"{path}.{k}")
            elif isinstance(obj, list):
                for idx, v in enumerate(obj):
                    walk(v, f"{path}[{idx}]")

        walk(curator.ANCHOR_CURATOR_TURN_SCHEMA, "ANCHOR_CURATOR_TURN_SCHEMA")
        walk(curator.ANCHOR_DELTA_REVIEW_SCHEMA, "ANCHOR_DELTA_REVIEW_SCHEMA")

    def test_anchor_mode_projection_frontmatter_protection_and_curator_extension(self):
        first, second, third = self._seed_articles()
        # 1. Seed an anchor-mode ledger with 1 anchor topic + 1 observation + 1 merged alias + 1 legacy archive.
        ledger_path = self.vault / knowledge.STATE / "ledger.json"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        anchor_id = knowledge._topic_id("半导体设备与材料", "国产替代与上游材料")
        obs_id = knowledge._topic_id("足球市场化", "转播分成")
        old_merged_id = "k-" + "1" * 24

        # First publish via legacy knowledge.run on first article, then switch to anchor-tree-v1.
        init_proposal = {
            "topics": [
                {
                    "topic_id": "",
                    "object": "半导体设备与材料",
                    "dimension": "国产替代与上游材料",
                    "category": "semiconductors",
                    "main_judgment": "前道刻蚀与薄膜设备加速国产替代，核心部件与材料成下一卡点。",
                    "overview": "跟踪前道半导体设备整机、核心部件与上游湿电子化学品替代进度。",
                    "follow_up": "跟踪关键零部件与电镀液量产验证公告。",
                    "change_summary": "记录刻蚀与薄膜设备国产替代加速。",
                    "events": [{
                        "sha256": first, "topic_id": 2, "evidence_number": 2,
                        "quote": "国内刻蚀与薄膜设备交期拉长背景下国产替代加速推进。",
                        "origin": "产业调研", "independence": "独立", "stage": "量产",
                        "date": "2026-11", "kind": "事实",
                        "claim": "国内刻蚀与薄膜设备国产替代加速推进。",
                        "supersedes": "", "relation": "新增", "related_event": "",
                        "ref": "", "viewpoint_id": "",
                        "headline": "前道刻蚀与薄膜设备国产替代加速",
                        "context": "海外交期拉长催生本土替代窗口。",
                        "estimate": "", "to_verify": "验证核心客户导入比例。",
                    }],
                    "reading_branches": [],
                },
                {
                    "topic_id": "",
                    "object": "足球市场化",
                    "dimension": "转播分成",
                    "category": "business-model",
                    "main_judgment": "市场化转播分成有助于扩大青训容量。",
                    "overview": "单篇跨界体育改革观察。",
                    "follow_up": "",
                    "change_summary": "记录单篇足球改革个案。",
                    "events": [{
                        "sha256": third, "topic_id": 2, "evidence_number": 2,
                        "quote": "某海外足球联盟推出新的市场化转播分成机制以提升青训容量。",
                        "origin": "体育报道", "independence": "独立", "stage": "其他",
                        "date": "2026-12", "kind": "事实",
                        "claim": "某海外足球联盟推出新的市场化转播分成机制。",
                        "supersedes": "", "relation": "新增", "related_event": "",
                        "ref": "", "viewpoint_id": "",
                        "headline": "海外足球联盟推行市场化转播分成",
                        "context": "", "estimate": "", "to_verify": "",
                    }],
                    "reading_branches": [],
                },
            ]
        }
        knowledge.run(self.vault, [first, third], self.policy, lambda *_: init_proposal)

        state = knowledge._state(ledger_path)
        state["view_mode"] = anchor_views.VIEW_MODE
        state["merged_into"] = {old_merged_id: anchor_id}
        state["archived_topics"] = {
            "k-" + "9" * 24: {
                "title": "半导体扩产如何传导到设备与零部件 · 材料进展",
                "category": "semiconductors",
                "event_count": 3,
                "merged_into": anchor_id,
            }
        }
        state["topics"][anchor_id]["short_title"] = "半导体设备与材料替代"
        state["topics"][anchor_id]["tier"] = "anchor"
        state["topics"][anchor_id]["chain_nodes"] = ["刻蚀与薄膜设备", "核心机械部件", "湿电子化学品与电镀液"]
        state["topics"][obs_id]["short_title"] = "足球市场化转播改革"
        state["topics"][obs_id]["tier"] = "observation"
        # Preserve existing projection tracking for shared root files (INDEX / OVERVIEW) just like real migration.
        state["projections"] = {
            k: v for k, v in state.get("projections", {}).items()
            if k in (knowledge.INDEX, knowledge.OVERVIEW)
        }
        state["markdown_boundaries"] = {
            k: v for k, v in state.get("markdown_boundaries", {}).items()
            if k == knowledge.INDEX
        }
        knowledge._save(ledger_path, state)

        # 2. Refresh views in anchor-tree-v1 mode.
        protected = knowledge.refresh_views(self.vault, force=True)
        self.assertEqual(protected, [])

        anchor_md = self.vault / "知识总结/半导体与存储/半导体设备与材料替代.md"
        anchor_canvas = self.vault / "知识总结/半导体与存储/_白板/半导体设备与材料替代.canvas"
        cat_md = self.vault / "知识总结/半导体与存储/_半导体与存储结论总表.md"
        brief_md = self.vault / "00_知识动态简报.md"
        base_file = self.vault / "知识总结/知识全局看板.base"
        obs_md = self.vault / anchor_views.OBSERVATION_NOTE
        legacy_md = self.vault / anchor_views.LEGACY_ARCHIVE_NOTE

        for expected in (anchor_md, anchor_canvas, cat_md, brief_md, base_file, obs_md, legacy_md):
            self.assertTrue(expected.is_file(), f"Missing expected projection: {expected}")

        # Verify ZERO per-event 论述/*.canvas generated in anchor mode.
        new_arg_canvases = [
            p for p in (self.vault / "知识总结/半导体与存储/_白板").rglob("*.canvas")
            if "/论述/" in p.as_posix()
        ]
        self.assertEqual(new_arg_canvases, [])

        # Verify Frontmatter + 30s decision card + free notes preservation across repeated refresh_views.
        md_text = anchor_md.read_text(encoding="utf-8")
        self.assertTrue(md_text.startswith("---\nafr_type: \"knowledge-topic\"\n"))
        self.assertIn("> [!summary] 30 秒核心研判", md_text)
        self.assertIn("前道刻蚀与薄膜设备加速国产替代", md_text)
        self.assertIn("## 自由笔记", md_text)

        # User appends manual note under ## 自由笔记; re-refresh MUST preserve it cleanly (no conflict!).
        anchor_md.write_text(md_text + "\n我的手工研判：重点盯 2027 订单拐点。\n", encoding="utf-8")
        self.assertEqual(knowledge.refresh_views(self.vault, force=True), [])
        self.assertIn("我的手工研判：重点盯 2027 订单拐点。", anchor_md.read_text(encoding="utf-8"))

        # Verify Obsidian Bases file format.
        base_text = base_file.read_text(encoding="utf-8")
        self.assertIn('file.inFolder("知识总结")', base_text)
        self.assertIn("note.main_judgment:", base_text)
        self.assertIn("🔥 最新动态", base_text)
        self.assertIn("🌱 产业链新延伸", base_text)

        # Verify observation pool holds single-article case and does NOT create category file.
        self.assertIn("足球市场化转播改革", obs_md.read_text(encoding="utf-8"))
        self.assertFalse((self.vault / "知识总结/经营模式与转型/足球市场化转播改革.md").exists())

        # 3. Curator run in anchor mode attaches second article as a 🌱 chain extension onto anchor_id!
        seen_schemas = []

        def mock_curator_runner(instructions, payload, schema):
            seen_schemas.append(schema)
            if schema == curator.ANCHOR_CURATOR_TURN_SCHEMA:
                self.assertIn("母题底座与产业链延伸协议", instructions)
                # Full anchor skeleton must be present in candidate_existing_topics.
                tids = [h["topic_id"] for h in payload["candidate_existing_topics"]]
                self.assertIn(anchor_id, tids)
                return {
                    "action": "commit",
                    "tool_calls": [],
                    "updates": [{
                        "topic_id": anchor_id,
                        "object": "半导体设备与材料",
                        "dimension": "国产替代与上游材料",
                        "category": "semiconductors",
                        "short_title": "半导体设备与材料替代",
                        "tier": "anchor",
                        "parent_topic_id": "",
                        "extension_label": "上游材料延伸：甲材料公司电镀液",
                        "main_judgment": "前道设备替代加速，并向上游电镀液等湿电子化学品延伸放量。",
                        "overview": "跟踪前道半导体设备整机、核心部件与上游湿电子化学品替代进度。",
                        "follow_up": "跟踪甲材料公司锡银电镀液验证转量产进度。",
                        "change_summary": "新增上游材料延伸：甲材料公司 TSV 电镀液量产销售。",
                        "reading_branches": [],
                        "links": [{
                            "viewpoint_id": "",
                            "sha256": second,
                            "card_id": 2,
                            "evidence_number": 2,
                            "quote": "甲材料公司大马士革与TSV电镀液已实现量产销售，锡银电镀液仍在开发验证。",
                            "origin": "甲材料公司调研",
                            "independence": "独立",
                            "stage": "量产",
                            "date": "2026-12",
                            "kind": "事实",
                            "claim": "甲材料公司大马士革与TSV电镀液已实现量产销售，锡银电镀液仍在开发验证。",
                            "supersedes": "",
                            "relation": "新增",
                            "related_event": "",
                            "ref": "",
                            "headline": "甲材料公司TSV电镀液量产，锡银电镀液验证中",
                            "context": "验证前道替代向关键制程耗材延伸。",
                            "estimate": "",
                            "to_verify": "核对正式年报披露的电镀液收入占比。",
                            "extension_label": "上游材料延伸：甲材料公司电镀液",
                        }],
                    }],
                }
            self.assertEqual(schema, curator.ANCHOR_DELTA_REVIEW_SCHEMA)
            return {
                "approved_topic_numbers": [1],
                "dropped_topic_numbers": [],
                "patched_topics": [],
                "added_topics": [],
            }

        res = curator.run(self.vault, [second], self.policy, runner=mock_curator_runner)
        self.assertEqual(res["topics"], 1)
        self.assertEqual(res["added_events"], 1)
        self.assertEqual(res["protected_paths"], [])
        self.assertEqual(seen_schemas, [curator.ANCHOR_CURATOR_TURN_SCHEMA, curator.ANCHOR_DELTA_REVIEW_SCHEMA])

        # Verify updated markdown preserves manual free note, shows 🌱 extension, AND puts newer event FIRST!
        updated_md = anchor_md.read_text(encoding="utf-8")
        self.assertIn("我的手工研判：重点盯 2027 订单拐点。", updated_md)
        self.assertIn("has_extension: true", updated_md)
        self.assertIn("上游材料延伸：甲材料公司电镀液", updated_md)
        self.assertLess(
            updated_md.index("甲材料公司TSV电镀液量产"),
            updated_md.index("前道刻蚀与薄膜设备国产替代加速"),
            "Newer event should appear above older event in reverse chronological view",
        )

        # Verify 00_知识动态简报.md highlights the new chain extension.
        brief_text = brief_md.read_text(encoding="utf-8")
        self.assertIn("既有产业链新延伸", brief_text)
        self.assertIn("上游材料延伸：甲材料公司电镀液", brief_text)

        # 4. Verify MCP merged_into transparent lookup + search_knowledge finds extension company.
        tools = mcp.ResearchTools(self.vault, self.policy, destination="OpenAI Codex")
        resolved = tools.call("read_knowledge_topic", {"topic_id": old_merged_id})
        self.assertEqual(resolved["topic_id"], anchor_id)
        self.assertEqual(resolved["resolved_from"], old_merged_id)
        self.assertEqual(resolved["short_title"], "半导体设备与材料替代")

        hits = tools.call("search_knowledge", {"query": "甲材料公司", "limit": 5})["hits"]
        self.assertEqual([h["topic_id"] for h in hits], [anchor_id])

        # 5. Verify fast_index FTS5 search finds extension company under anchor topic.
        pack = fast_index.build_research_pack(self.vault, frozenset([first, second, third]), "甲材料公司")
        self.assertEqual([t["topic_id"] for t in pack["topics"]], [anchor_id])

        # 6. Verify dashboard canvas renders anchor-mode links cleanly without needing 论述/*.canvas.
        db = workflow.database(self.vault)
        self.addCleanup(db.close)
        with db:
            db.execute(
                "INSERT INTO knowledge_batches(scope,state,result) VALUES('b1','ready',?)",
                (json.dumps({"new_versions": [second], "topic_ids": [anchor_id], "event_ids": res["event_ids"]}),),
            )
            db.execute("INSERT INTO workflow_events(scope,kind,at) VALUES('b1','knowledge_finished',200)")
        dashboard.refresh_canvas(self.vault)
        home_canvas = (self.vault / "AFR 阅读首页.canvas").read_text(encoding="utf-8")
        self.assertIn("00_知识动态简报.md", home_canvas)
        self.assertIn("知识总结/知识全局看板.base", home_canvas)
        self.assertIn("半导体设备与材料替代.md#^", home_canvas)

        # 7. Verify four-part whiteboard cards, newest-month-first order, direct article links & backlink cards.
        canvas_data = json.loads(anchor_canvas.read_text(encoding="utf-8"))
        month_groups = sorted(
            (n for n in canvas_data["nodes"] if n.get("type") == "group" and n["id"].startswith("month-")),
            key=lambda n: n["y"],
        )
        self.assertGreaterEqual(len(month_groups), 2)
        self.assertLess(month_groups[0]["y"], month_groups[1]["y"])
        self.assertGreater(month_groups[0]["label"], month_groups[1]["label"])
        ev_nodes = [n for n in canvas_data["nodes"] if n["id"].startswith("e-")]
        self.assertEqual(len(ev_nodes), 2)
        for en in ev_nodes:
            self.assertIn("固定原文.md#^e", en["text"])
            self.assertIn("文章白板.canvas", en["text"])
            self.assertIn("半导体设备与材料替代.md#^e-", en["text"])
            self.assertIn("⚠️ **边界与待核**", en["text"])

        # Confirm reverse backlink card exists on the article whiteboard and respects manual edits.
        state_after = knowledge._state(ledger_path)
        art_rel = state_after["topics"][anchor_id]["events"][0]["card_path"].partition("#")[0]
        from pathlib import PurePosixPath
        ab_rel = (PurePosixPath(art_rel).parent / "文章白板.canvas").as_posix()
        ab_path = self.vault / ab_rel
        ab_data = json.loads(ab_path.read_text(encoding="utf-8"))
        bl_nodes = [n for n in ab_data["nodes"] if n["id"] == anchor_views.BACKLINKS_NODE_ID]
        self.assertEqual(len(bl_nodes), 1)
        self.assertIn("半导体设备与材料替代", bl_nodes[0]["text"])
        self.assertIn("本文沉淀的知识母题", bl_nodes[0]["text"])
        # Manual edit to backlink node must be preserved on next refresh_views.
        bl_nodes[0]["text"] += "\n\n手工备注：已核对"
        ab_path.write_text(json.dumps(ab_data, ensure_ascii=False, indent=2), encoding="utf-8")
        protected_after = knowledge.refresh_views(self.vault, force=True)
        self.assertIn(ab_rel, protected_after)
        self.assertIn("手工备注：已核对", ab_path.read_text(encoding="utf-8"))

    def test_whiteboard_headline_cleanup_and_sentence_clip(self):
        self.assertEqual(
            anchor_views._clean_claim_headline("《某行业合成纪要(1)》讲述者称，AI应用流水增长快但买量吞噬利润。", knowledge_mod=knowledge),
            "AI应用流水增长快但买量吞噬利润",
        )
        self.assertEqual(
            anchor_views._clean_claim_headline("作者认为设备订单先于零部件兑现", knowledge_mod=knowledge),
            "设备订单先于零部件兑现",
        )
        clipped = anchor_views._sentence_clip("第一句话结论清晰。第二句话补充具体数据口径与限制条件。", limit=16)
        self.assertTrue(clipped.endswith("。"))
        self.assertEqual(clipped, "第一句话结论清晰。")

    def test_check_vault_release_validates_anchor_mode(self):
        import subprocess
        import sys
        from pathlib import Path

        first, second, third = self._seed_articles()
        proposal = {
            "topics": [{
                "topic_id": "", "object": "半导体设备", "dimension": "国产化",
                "category": "semiconductors",
                "main_judgment": "前道设备替代加速推进。",
                "overview": "跟踪前道半导体设备替代进度。",
                "follow_up": "跟踪量产交付数据。",
                "change_summary": "记录刻蚀薄膜替代加速。",
                "reading_branches": [],
                "events": [{
                    "sha256": first, "topic_id": 2, "evidence_number": 2,
                    "quote": "国内刻蚀与薄膜设备交期拉长背景下国产替代加速推进。",
                    "origin": "产业调研", "independence": "独立", "stage": "量产",
                    "date": "2026-11", "kind": "事实",
                    "claim": "国内刻蚀与薄膜设备交期拉长背景下国产替代加速推进。",
                    "supersedes": "", "relation": "新增", "related_event": "",
                    "ref": "", "viewpoint_id": "",
                    "headline": "前道刻蚀薄膜设备国产替代加速",
                    "context": "海外交期拉长打开国产导入窗口。",
                    "estimate": "预计替代份额继续提升。",
                    "to_verify": "验证核心晶圆厂重复采购比例。",
                }],
            }]
        }
        knowledge.run(self.vault, [first], self.policy, lambda *_: proposal)
        ledger_path = self.vault / knowledge.STATE / "ledger.json"
        state = knowledge._state(ledger_path)
        state["view_mode"] = anchor_views.VIEW_MODE
        tid = next(iter(state["topics"]))
        state["topics"][tid]["short_title"] = "半导体设备国产化"
        state["topics"][tid]["tier"] = "anchor"
        state["projections"] = {k: v for k, v in state["projections"].items() if k in (knowledge.INDEX, knowledge.OVERVIEW)}
        state["markdown_boundaries"] = {k: v for k, v in state.get("markdown_boundaries", {}).items() if k == knowledge.INDEX}
        knowledge._save(ledger_path, state)
        import shutil
        shutil.rmtree(self.vault / "知识总结/半导体与存储", ignore_errors=True)
        for p in (self.vault / "知识总结").rglob("*.canvas"):
            if "/论述/" in p.as_posix() or (p.parent.name != "_白板" and p.name != "知识总结总白板.canvas"):
                p.unlink()
        knowledge.refresh_views(self.vault, force=True)
        dashboard.refresh_canvas(self.vault)

        script = Path(__file__).resolve().parents[2] / "scripts" / "check_vault_release.py"
        proc = subprocess.run(
            [sys.executable, "-B", str(script), "--vault", str(self.vault), "--expected-topics", "1", "--expected-events", "1"],
            capture_output=True, text=True, check=False,
        )
        report = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 0, msg=json.dumps(report, ensure_ascii=False))
        self.assertEqual(report["checks_failed"], [])
        self.assertEqual(report["new_link_issues"], [])
        self.assertEqual(report["counts"]["knowledge_events_with_article_link"], 1)
        self.assertEqual(report["counts"]["article_boards_with_backlinks"], 1)

        # Remove article board link from event card -> gate MUST fail!
        board_path = self.vault / "知识总结/半导体与存储/_白板/半导体设备国产化.canvas"
        bdata = json.loads(board_path.read_text(encoding="utf-8"))
        for node in bdata["nodes"]:
            if node["id"].startswith("e-"):
                node["text"] = node["text"].replace("文章白板.canvas", "missing.canvas")
        board_path.write_text(json.dumps(bdata, ensure_ascii=False), encoding="utf-8")
        bad = subprocess.run(
            [sys.executable, "-B", str(script), "--vault", str(self.vault)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(bad.returncode, 1)
        bad_report = json.loads(bad.stdout)
        self.assertTrue(any("未直连文章白板" in err for err in bad_report["checks_failed"]))

    def test_consolidate_lossless_merge_cleanup_and_free_note_migration(self):
        first, second, third = self._seed_articles()
        proposal = {
            "topics": [
                {
                    "topic_id": "", "object": "半导体设备整机", "dimension": "国产化进度",
                    "category": "semiconductors",
                    "main_judgment": "前道刻蚀与薄膜设备加速国产替代。",
                    "overview": "跟踪刻蚀薄膜设备国产替代。", "follow_up": "跟踪设备交付。",
                    "change_summary": "新增刻蚀薄膜国产替代记录。", "reading_branches": [],
                    "events": [{
                        "sha256": first, "topic_id": 2, "evidence_number": 2,
                        "quote": "国内刻蚀与薄膜设备交期拉长背景下国产替代加速推进。",
                        "origin": "调研甲", "independence": "独立", "stage": "量产",
                        "date": "2026-11", "kind": "事实",
                        "claim": "国内刻蚀与薄膜设备国产替代加速推进。",
                        "supersedes": "", "relation": "新增", "related_event": "",
                        "ref": "", "viewpoint_id": "", "headline": "前道设备国产替代加速",
                        "context": "", "estimate": "", "to_verify": "",
                    }],
                },
                {
                    "topic_id": "", "object": "甲材料公司", "dimension": "湿电子化学品与电镀液量产",
                    "category": "semiconductors",
                    "main_judgment": "甲材料公司 TSV 电镀液量产，锡银电镀液验证中。",
                    "overview": "跟踪甲材料公司电镀液产品线。", "follow_up": "跟踪锡银电镀液验证。",
                    "change_summary": "首次记录甲材料公司调研。", "reading_branches": [],
                    "events": [{
                        "sha256": second, "topic_id": 2, "evidence_number": 2,
                        "quote": "甲材料公司大马士革与TSV电镀液已实现量产销售，锡银电镀液仍在开发验证。",
                        "origin": "调研乙", "independence": "独立", "stage": "量产",
                        "date": "2026-12", "kind": "事实",
                        "claim": "甲材料公司大马士革与TSV电镀液已实现量产销售。",
                        "supersedes": "", "relation": "新增", "related_event": "",
                        "ref": "", "viewpoint_id": "", "headline": "甲材料公司TSV电镀液已量产",
                        "context": "", "estimate": "", "to_verify": "",
                    }],
                },
                {
                    "topic_id": "", "object": "足球改革如何展开", "dimension": "材料进展",
                    "category": "business-model",
                    "main_judgment": "海外联盟尝试市场化转播分成。",
                    "overview": "旧迁移壳子。", "follow_up": "", "change_summary": "",
                    "reading_branches": [],
                    "events": [{
                        "sha256": third, "topic_id": 2, "evidence_number": 2,
                        "quote": "某海外足球联盟推出新的市场化转播分成机制以提升青训容量。",
                        "origin": "报道丙", "independence": "独立", "stage": "其他",
                        "date": "2026-12", "kind": "事实",
                        "claim": "某海外足球联盟推出市场化转播分成机制。",
                        "supersedes": "", "relation": "新增", "related_event": "",
                        "ref": "", "viewpoint_id": "", "headline": "足球转播分成机制",
                        "context": "", "estimate": "", "to_verify": "",
                    }],
                },
            ]
        }
        knowledge.run(self.vault, [first, second, third], self.policy, lambda *_: proposal)

        # Write a manual free note into the extension topic before consolidation!
        ledger = knowledge._state(self.vault / knowledge.STATE / "ledger.json")
        t_equip = knowledge._topic_id("半导体设备整机", "国产化进度")
        t_anji = knowledge._topic_id("甲材料公司", "湿电子化学品与电镀液量产")
        t_legacy = knowledge._topic_id("足球改革如何展开", "材料进展")
        old_paths = knowledge._topic_path_map(ledger["topics"])
        anji_old_md = self.vault / knowledge._topic_paths(t_anji, old_paths)[0]
        anji_old_md.write_text(anji_old_md.read_text("utf-8") + "\n手写记录：重点核对年报氧化铈自给率。\n", "utf-8")

        # Confirm old 论述/*.canvas exist before consolidation.
        old_arg_canvases = [p for p in (self.vault / "知识总结").rglob("*.canvas") if "/论述/" in p.as_posix()]
        self.assertGreaterEqual(len(old_arg_canvases), 3)

        plan = {
            "version": 1,
            "anchors": [{
                "key": "semi_equip",
                "primary_topic_id": t_equip,
                "short_title": "半导体设备与材料替代",
                "object": "半导体设备与材料替代",
                "dimension": "前道整机、核心部件与上游湿电子化学品国产化",
                "category": "semiconductors",
                "chain_nodes": ["刻蚀薄膜整机", "核心部件", "湿电子化学品与电镀液"],
                "merge_topic_ids": [],
                "extensions": [{"topic_id": t_anji, "label": "上游材料延伸：甲材料公司电镀液"}],
            }],
            "observations": [],
            "legacy_archive": [{
                "topic_id": t_legacy,
                "merge_into_key": "",
                "disposition": "早期杂糅壳子归档",
            }],
        }
        result = consolidate.run(self.vault, plan, rebuild_outputs=True, refresh_home=False)
        self.assertEqual(result["before_topics"], 3)
        self.assertEqual(result["anchor_topics"], 1)
        self.assertEqual(result["archived_legacy_topics"], 1)
        self.assertEqual(result["total_events_preserved"], 2)
        self.assertEqual(result["restored_free_notes"], 1)
        self.assertEqual(result["protected_paths"], [])

        # Confirm ALL old 论述/*.canvas and old migrated topic file are cleanly removed!
        remaining_arg = [p for p in (self.vault / "知识总结").rglob("*.canvas") if "/论述/" in p.as_posix()]
        self.assertEqual(remaining_arg, [])
        self.assertFalse(anji_old_md.exists())
        self.assertEqual(result["skipped_old_files"], [])

        # Confirm migrated manual free note survived intact and stays protected on re-refresh!
        new_md = self.vault / "知识总结/半导体与存储/半导体设备与材料替代.md"
        txt = new_md.read_text(encoding="utf-8")
        self.assertIn("手写记录：重点核对年报氧化铈自给率。", txt)
        self.assertIn("上游材料延伸：甲材料公司电镀液", txt)
        self.assertEqual(knowledge.refresh_views(self.vault, force=True), [])
        self.assertIn("手写记录：重点核对年报氧化铈自给率。", new_md.read_text(encoding="utf-8"))

