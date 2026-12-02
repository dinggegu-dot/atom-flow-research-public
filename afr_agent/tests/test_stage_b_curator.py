import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from afr_agent import antigravity, codex, curator, dashboard, entities, intake, knowledge, mcp, runtime, semantic, workflow


def _write_private_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    path.chmod(0o600)
    return path


class StageBUnitTests(unittest.TestCase):
    def test_pdf_table_markdown_and_dual_column_ordering(self):
        md = intake._format_markdown_table([
            ["厂商", "2026 产能(万片)", "备注|口径"],
            ["甲厂", "12.5", "含新建线"],
            ["乙厂", "8.0", "仅已投产"],
        ])
        self.assertIn("| 厂商 | 2026 产能(万片) | 备注｜口径 |", md)
        self.assertIn("| --- | --- | --- |", md)
        self.assertIn("| 甲厂 | 12.5 | 含新建线 |", md)
        self.assertEqual(intake._format_markdown_table([["单行"]]), "")

        # Two-column layout with full-width header at y=20, left col at x=40..260, right col at x=320..560.
        items = [
            (40, 20, 560, 50, "paragraph", "SPAN_HEADER", {"page": 1}),
            (320, 100, 560, 140, "paragraph", "RIGHT_1", {"page": 1}),
            (40, 100, 260, 140, "paragraph", "LEFT_1", {"page": 1}),
            (320, 180, 560, 220, "paragraph", "RIGHT_2", {"page": 1}),
            (40, 180, 260, 220, "paragraph", "LEFT_2", {"page": 1}),
        ]
        ordered = intake._order_pdf_blocks(items, 600)
        self.assertEqual([it[5] for it in ordered], ["SPAN_HEADER", "LEFT_1", "LEFT_2", "RIGHT_1", "RIGHT_2"])

    def test_entity_alias_expansion_and_mcp_cross_language_search(self):
        expanded = entities.expand_terms({"英伟达", "cowos"})
        self.assertIn("nvidia", expanded)
        self.assertIn("nvda", expanded)
        self.assertIn("先进封装", expanded)

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            inbox = root / "inbox"
            vault.mkdir()
            inbox.mkdir()
            body = "NVIDIA B200 demand is constrained by TSMC CoWoS-L packaging yields in 2026."
            (inbox / "2026-06-01-nvda.md").write_text(body, encoding="utf-8")
            sha = intake.scan(vault, inbox, settle_seconds=0)["versions"][0]["sha256"]
            policy = _write_private_json(root / "agy.json", {
                "destination": "Google Antigravity", "sha256": [sha],
            })
            # Seed a signed ledger topic using English labels only.
            ledger_dir = vault / knowledge.STATE
            ledger_dir.mkdir(parents=True, exist_ok=True)
            (ledger_dir / "ledger.json").write_text(json.dumps({
                "contract": knowledge.CONTRACT,
                "view_revision": knowledge.VIEW_REVISION,
                "batches": {},
                "projections": {},
                "topics": {
                    "k-0123456789abcdef01234567": {
                        "object": "NVIDIA B200",
                        "dimension": "CoWoS-L 封装产能",
                        "category": "semiconductors",
                        "color_index": 0,
                        "main_judgment": "TSMC CoWoS-L 良率限制 NVIDIA 2026 出货",
                        "events": [{
                            "id": "e-0123456789abcdef01234567",
                            "sha256": sha,
                            "topic_id": 1,
                            "evidence_number": 1,
                            "date": "2026",
                            "stage": "量产",
                            "kind": "事实",
                            "origin": "供应链调研",
                            "independence": "独立",
                            "headline": "TSMC CoWoS-L 限制 B200 交付",
                            "claim": "TSMC CoWoS-L 良率限制 NVIDIA B200 2026 交付",
                            "quote": body,
                            "source_path": f"资料档案/科技与产业/2026-06-01-nvda · {sha[:16]}/固定原文.md#^e1",
                            "card_path": f"资料档案/科技与产业/2026-06-01-nvda · {sha[:16]}/文章白板.canvas",
                            "article_title": "nvda",
                            "published_at": "",
                            "admitted_at": "",
                            "recorded_at": "2026-06-01",
                            "supersedes": "",
                            "relation": "新增",
                            "related_event": "",
                            "evidence_links": [],
                        }],
                    }
                },
            }, ensure_ascii=False), encoding="utf-8")

            tools = mcp.ResearchTools(vault, policy, destination="Google Antigravity")
            hits = tools.call("search_knowledge", {"query": "英伟达 先进封装", "limit": 5})["hits"]
            self.assertEqual([h["topic_id"] for h in hits], ["k-0123456789abcdef01234567"])

    def test_quote_snapping_numeric_hints_and_locked_card_local_rereview(self):
        items = [
            {"n": 1, "kind": "paragraph", "text": "某厂预计2026年资本开支达到120亿元，良率提升至35%，处于扩产爬坡期。"},
            {"n": 2, "kind": "paragraph", "text": "全球 HBM 市场需求保持高景气。"},
        ]
        # Outer quote marks and half-width comma should snap cleanly to verbatim source text.
        groups = [{
            "start": 1, "end": 1, "title": "扩产判断", "branch": "产能",
            "summary": "某厂扩产处于爬坡期。", "argument": "保留固定原文",
            "viewpoints": [{
                "judgment": "某厂2026年扩产爬坡", "speaker": "研报作者", "kind": "forecast",
                "grounds": [], "conditions": [],
                "evidence": [{"number": 1, "quote": "「某厂预计2026年资本开支达到120亿元,良率提升至35%...」"}],
            }],
        }, {
            "start": 2, "end": 2, "title": "市场需求", "branch": "需求",
            "summary": "全球 HBM 市场需求保持高景气。", "argument": "保留固定原文",
            "viewpoints": [{
                "judgment": "全球 HBM 市场高景气", "speaker": "作者", "kind": "reported_fact",
                "grounds": [], "conditions": [],
                "evidence": [{"number": 2, "quote": "全球HBM市场需求"}],  # Missing spaces must NOT snap!
            }],
        }]
        snapped = semantic.snap_viewpoint_quotes(groups, items)
        self.assertEqual(
            snapped[0]["viewpoints"][0]["evidence"][0]["quote"],
            "某厂预计2026年资本开支达到120亿元，良率提升至35%",
        )
        # Missing word spacing must remain unsnapped so quote policy stays strict.
        self.assertEqual(snapped[1]["viewpoints"][0]["evidence"][0]["quote"], "全球HBM市场需求")

        # Numeric audit hints must catch dropped 120亿元 and 35%.
        hints = semantic.numeric_coverage_hints(snapped, items)
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0]["start"], 1)
        self.assertIn("120亿元", hints[0]["source_numbers_missing_from_card"])
        self.assertIn("35%", hints[0]["source_numbers_missing_from_card"])

        # Locked-card local re-review on a 6-card partition: only card 1 fails -> reviewer_after_repair only sees cards 1 & 2.
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            inbox = root / "inbox"
            vault.mkdir()
            inbox.mkdir()
            paragraphs = [f"第{i}段明确指出工厂产线第{i}期设备已完成调试，样本覆盖10家客户。" for i in range(1, 7)]
            (inbox / "2026-06-02-六段样报.md").write_text("\n\n".join(paragraphs), encoding="utf-8")
            sha = intake.scan(vault, inbox, settle_seconds=0)["versions"][0]["sha256"]
            policy = _write_private_json(root / "policy.json", {"destination": "OpenAI Codex", "sha256": [sha]})

            six_cards = [{
                "start": i, "end": i, "title": f"产线第{i}期调试完成", "branch": "产线进展",
                "summary": f"第{i}期设备已完成调试，覆盖10家样本客户。", "argument": "保留固定原文",
                "viewpoints": [{
                    "judgment": f"第{i}期设备完成调试", "speaker": "作者", "kind": "reported_fact",
                    "grounds": ["现场调试完成"], "conditions": ["样本覆盖10家客户"],
                    "evidence": [{"number": i, "quote": paragraphs[i - 1]}],
                    "entities": [f"第{i}期产线"], "event_date": "2026-06", "stage": "投产",
                }],
            } for i in range(1, 7)]
            fixed_card1 = {**six_cards[0], "summary": "第1期设备已完成调试，且已覆盖全部10家样本客户。"}

            review_payloads = []

            def fake_model(instructions, payload, schema):
                if schema == semantic.EXTRACTION_SCHEMA:
                    return {"domain": "科技与产业", "groups": six_cards}
                if schema == semantic.REVIEW_SCHEMA:
                    review_payloads.append(payload)
                    if len(review_payloads) == 1:
                        return {"passed": False, "issues": [{
                            "start": 1, "source": 1, "kind": "coverage", "detail": "补充全部10家样本口径",
                        }]}
                    return {"passed": True, "issues": []}
                return {"groups": [fixed_card1]}

            with patch.object(semantic.codex, "run_structured", side_effect=fake_model):
                res = semantic.process(vault, sha, policy, preserve_original=True)
            self.assertEqual(res["state"], "published")
            self.assertEqual(len(review_payloads), 2)
            # First review saw all 6 cards; follow-up re-review ONLY saw card 1 + neighbor card 2, locking 3..6!
            self.assertEqual([g["start"] for g in review_payloads[0]["groups"]], [1, 2, 3, 4, 5, 6])
            self.assertEqual([g["start"] for g in review_payloads[1]["groups"]], [1, 2])
            self.assertEqual(review_payloads[1]["locked_card_starts"], [3, 4, 5, 6])
            # Signed plan receipt integrity still passes 100%!
            self.assertEqual(len(semantic.reviewed_plan(vault, sha)["groups"]), 6)

    def test_long_report_outline_first_parallel_partitioning_and_suggested_domain(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            inbox = root / "inbox"
            vault.mkdir()
            inbox.mkdir()
            # 26 paragraphs triggers outline-first parallel partitioning when split into 2 partitions.
            lines = [f"第{i}段讨论海外晶圆厂与封装产能扩建节奏及资本开支指引。" for i in range(1, 27)]
            (inbox / "2026-06-03-超长样报.md").write_text("\n\n".join(lines), encoding="utf-8")
            sha = intake.scan(vault, inbox, settle_seconds=0)["versions"][0]["sha256"]
            policy = _write_private_json(root / "policy.json", {"destination": "OpenAI Codex", "sha256": [sha]})

            seen_outline = []
            seen_prior_branches = []

            def fake_model(instructions, payload, schema):
                if schema == semantic.OUTLINE_SCHEMA:
                    seen_outline.append(payload)
                    return {"canonical_branches": ["晶圆产能", "先进封装"]}
                if schema == semantic.EXTRACTION_SCHEMA:
                    seen_prior_branches.append(payload.get("prior_branches"))
                    items = payload["evidence"]
                    first_n, last_n = items[0]["n"], items[-1]["n"]
                    return {
                        "domain": "科技与产业",
                        "groups": [{
                            "start": first_n, "end": last_n,
                            "title": f"第{first_n}至{last_n}段产能进展",
                            "branch": "晶圆产能" if first_n == 1 else "先进封装",
                            "summary": f"本分区涵盖第{first_n}至{last_n}段海外晶圆与封装扩产进展。",
                            "argument": "保留固定原文",
                            "viewpoints": [{
                                "judgment": f"第{first_n}段确认扩产节奏", "speaker": "研报作者", "kind": "reported_fact",
                                "grounds": ["资本开支指引上调"], "conditions": ["海外产线"],
                                "evidence": [{"number": first_n, "quote": items[0]["text"]}],
                                "entities": ["晶圆厂"], "event_date": "2026", "stage": "实际建设",
                            }],
                        }],
                    }
                return {"passed": True, "issues": []}

            with patch.object(semantic, "partitions", return_value=[(0, 13), (13, 26)]), \
                    patch.object(semantic.codex, "run_structured", side_effect=fake_model):
                res = semantic.process(vault, sha, policy, preserve_original=True)

            self.assertEqual(res["state"], "published")
            self.assertEqual(len(seen_outline), 1)
            self.assertEqual(seen_prior_branches, [["晶圆产能", "先进封装"], ["晶圆产能", "先进封装"]])
            review_meta = semantic.read_json(semantic.receipt(vault, sha, "review"))
            self.assertEqual(review_meta["suggested_domain"], "科技与产业")


class StageBCuratorEndToEndTests(unittest.TestCase):
    def test_tool_using_curator_and_delta_verifier_end_to_end_on_hydrogen_high(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            inbox = root / "inbox"
            vault.mkdir()
            inbox.mkdir()

            old_text = "NVIDIA B200 量产受限于台积电 CoWoS-L 封装良率，预计 2026 年上半年逐步改善。"
            secret_text = "内部绝密未授权材料：某未公开项目的保密测试数据。"
            new_text = "供应链最新调研显示，台积电 CoWoS-L 良率已于 2026 年 6 月突破 80%，带动英伟达 B200 出货显著提速。"

            (inbox / "2026-03-01-旧研报.md").write_text(old_text, encoding="utf-8")
            (inbox / "2026-03-02-保密材料.md").write_text(secret_text, encoding="utf-8")
            (inbox / "2026-06-05-新研报.md").write_text(new_text, encoding="utf-8")
            intake.scan(vault, inbox, settle_seconds=0)

            old_sha = intake.digest(old_text.encode("utf-8"))
            secret_sha = intake.digest(secret_text.encode("utf-8"))
            new_sha = intake.digest(new_text.encode("utf-8"))

            # Approve ONLY old_sha and new_sha for Google Antigravity (secret_sha is NOT approved!).
            agy_policy = _write_private_json(root / "agy-policy.json", {
                "destination": "Google Antigravity",
                "sha256": [old_sha, new_sha],
            })
            hydrogen_cfg = runtime.load(runtime="antigravity", model="gemini-4-hydrogen", effort="high")

            # Seed an existing authorized topic (from old_sha) and an unauthorized secret topic (from secret_sha).
            old_folder = intake.scan(vault, inbox, settle_seconds=0)["versions"]
            old_rel = next(v["folder"] for v in old_folder if v["sha256"] == old_sha)
            secret_rel = next(v["folder"] for v in old_folder if v["sha256"] == secret_sha)
            existing_tid = "k-111111111111111111111111"
            existing_eid = "e-111111111111111111111111"
            secret_tid = "k-999999999999999999999999"

            ledger_dir = vault / knowledge.STATE
            ledger_dir.mkdir(parents=True, exist_ok=True)
            (ledger_dir / "ledger.json").write_text(json.dumps({
                "contract": knowledge.CONTRACT,
                "view_revision": knowledge.VIEW_REVISION,
                "batches": {},
                "projections": {},
                "topics": {
                    existing_tid: {
                        "object": "NVIDIA B200",
                        "dimension": "CoWoS-L 封装良率与出货",
                        "category": "semiconductors",
                        "color_index": 0,
                        "main_judgment": "2026 上半年 CoWoS-L 良率制约 B200 出货",
                        "overview": "跟踪台积电 CoWoS-L 良率与英伟达 B200 出货进度。",
                        "events": [{
                            "id": existing_eid,
                            "sha256": old_sha,
                            "topic_id": 1,
                            "evidence_number": 1,
                            "date": "2026-03",
                            "stage": "量产",
                            "kind": "事实",
                            "origin": "早期研报",
                            "independence": "独立",
                            "headline": "CoWoS-L 良率制约 B200 量产",
                            "claim": "台积电 CoWoS-L 封装良率在 2026 年初制约 NVIDIA B200 量产",
                            "quote": old_text,
                            "source_path": f"{old_rel}/固定原文.md#^e1",
                            "card_path": f"{old_rel}/文章白板.canvas",
                            "article_title": "旧研报",
                            "published_at": "2026-03-01",
                            "admitted_at": "2026-03-01",
                            "recorded_at": "2026-03-01",
                            "supersedes": "",
                            "relation": "新增",
                            "related_event": "",
                            "evidence_links": [],
                        }],
                    },
                    secret_tid: {
                        "object": "绝密项目",
                        "dimension": "内部测试",
                        "category": "unclassified",
                        "color_index": 1,
                        "main_judgment": "绝密内容不可泄露",
                        "events": [{
                            "id": "e-999999999999999999999999",
                            "sha256": secret_sha,
                            "topic_id": 1,
                            "evidence_number": 1,
                            "date": "2026-03",
                            "stage": "试点",
                            "kind": "事实",
                            "origin": "内部",
                            "independence": "独立",
                            "headline": "绝密",
                            "claim": "绝密数据",
                            "quote": secret_text,
                            "source_path": f"{secret_rel}/固定原文.md#^e1",
                            "card_path": f"{secret_rel}/文章白板.canvas",
                            "article_title": "保密材料",
                            "published_at": "",
                            "admitted_at": "",
                            "recorded_at": "2026-03-02",
                            "supersedes": "",
                            "relation": "新增",
                            "related_event": "",
                            "evidence_links": [],
                        }],
                    },
                },
            }, ensure_ascii=False), encoding="utf-8")

            # Create stub article boards for the pre-seeded historical articles & initial topic projections.
            for rel in (old_rel, secret_rel):
                (vault / rel / "文章白板.canvas").write_text('{"nodes":[],"edges":[]}', encoding="utf-8")
            knowledge.refresh_views(vault, force=True)

            # Mark old_sha as already signed & in knowledge_sources so workflow focuses on new_sha!
            with workflow.database(vault) as db, db:
                db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES (?,?,?,?)",
                           (old_sha, old_rel, 1000, "ready"))
                db.execute("INSERT INTO knowledge_sources(sha256,scope) VALUES (?,?)", (old_sha, "prior-scope"))

            curator_turns = []
            delta_reviews = []
            models_seen = []

            def fake_hydrogen(instructions, payload, schema, *, timeout=600, stopping=None, model=None, effort=None):
                models_seen.append((model, effort))
                usage = {"input_tokens": 900, "output_tokens": 250, "cached_input_tokens": 0, "reasoning_output_tokens": 120}
                if schema == semantic.EXTRACTION_SCHEMA:
                    quote = payload["evidence"][0]["text"]
                    out = {
                        "domain": "科技与产业",
                        "groups": [{
                            "start": 1, "end": 1,
                            "title": "CoWoS-L 良率突破 80% 带动 B200 提速",
                            "branch": "先进封装良率",
                            "summary": "供应链调研显示台积电 CoWoS-L 良率在 2026 年 6 月突破 80%，带动英伟达 B200 出货显著提速。",
                            "argument": "保留固定原文",
                            "viewpoints": [{
                                "judgment": "台积电 CoWoS-L 良率突破 80% 带动英伟达 B200 出货提速",
                                "speaker": "供应链调研",
                                "kind": "reported_fact",
                                "grounds": ["2026 年 6 月良率突破 80%"],
                                "conditions": ["台积电 CoWoS-L 产线"],
                                "evidence": [{"number": 1, "quote": quote}],
                                "entities": ["台积电", "英伟达", "CoWoS-L", "B200"],
                                "event_date": "2026-06",
                                "stage": "量产",
                            }],
                        }],
                    }
                elif schema == semantic.REVIEW_SCHEMA:
                    out = {"passed": True, "issues": []}
                elif schema == curator.CURATOR_TURN_SCHEMA:
                    curator_turns.append(payload)
                    # Unauthorized secret topic MUST NOT appear in candidate headers!
                    header_ids = [h["topic_id"] for h in payload["candidate_existing_topics"]]
                    self.assertNotIn(secret_tid, header_ids)
                    self.assertIn(existing_tid, header_ids)
                    if len(curator_turns) == 1:
                        # Turn 1: actively invoke read-only local tools (including trying unauthorized secret_tid!).
                        out = {
                            "action": "tool_calls",
                            "tool_calls": [
                                {"tool": "search_knowledge", "query": "英伟达 先进封装", "topic_id": "",
                                 "article_sha": "", "card_id": 0, "start": 0, "limit": 5, "category": ""},
                                {"tool": "read_knowledge_topic", "query": "", "topic_id": existing_tid,
                                 "article_sha": "", "card_id": 0, "start": 0, "limit": 10, "category": ""},
                                {"tool": "read_knowledge_topic", "query": "", "topic_id": secret_tid,
                                 "article_sha": "", "card_id": 0, "start": 0, "limit": 10, "category": ""},
                            ],
                            "updates": [],
                        }
                    else:
                        # Verify Turn 2 received tool results: existing_eid visible, secret_tid blocked as local_only!
                        tool_res = payload["tool_history"][0]["results"]
                        self.assertEqual(tool_res[0]["result"]["hits"][0]["topic_id"], existing_tid)
                        self.assertEqual(tool_res[1]["result"]["events"][0]["id"], existing_eid)
                        self.assertEqual(tool_res[2]["error"], "local_only")
                        # Commit referencing ONLY viewpoint_id — leave quote/sha256/card_id/evidence_number/claim empty!
                        vid = payload["new_articles"][0]["viewpoints"][0]["id"]
                        out = {
                            "action": "commit",
                            "tool_calls": [],
                            "updates": [{
                                "topic_id": existing_tid,
                                "object": "NVIDIA B200",
                                "dimension": "CoWoS-L 封装良率与出货",
                                "category": "semiconductors",
                                "main_judgment": "台积电 CoWoS-L 良率突破 80%，英伟达 B200 出货显著提速",
                                "overview": "跟踪台积电 CoWoS-L 良率爬坡与英伟达 B200 量产出货进度。",
                                "follow_up": "继续跟踪三季度 B200 机柜交付节奏。",
                                "change_summary": "新增 2026 年 6 月 CoWoS-L 良率突破 80% 的量产进展。",
                                "reading_branches": [],
                                "links": [{
                                    "viewpoint_id": vid,
                                    "sha256": "",
                                    "card_id": 0,
                                    "evidence_number": 0,
                                    "quote": "",
                                    "origin": "",
                                    "independence": "独立",
                                    "stage": "量产",
                                    "date": "",
                                    "kind": "事实",
                                    "claim": "",
                                    "supersedes": "",
                                    "relation": "进展",
                                    "related_event": existing_eid,
                                    "ref": "",
                                    "headline": "CoWoS-L 良率突破 80% 带动 B200 提速",
                                    "context": "",
                                    "estimate": "",
                                    "to_verify": "",
                                }],
                            }],
                        }
                elif schema == curator.DELTA_REVIEW_SCHEMA:
                    delta_reviews.append(payload)
                    # Verify deterministic hydration filled exact verbatim quote and sha256!
                    ev = payload["draft"]["topics"][0]["events"][0]
                    self.assertEqual(ev["sha256"], new_sha)
                    self.assertEqual(ev["quote"], new_text)
                    self.assertEqual(ev["date"], "2026-06")
                    # Approve Topic #1 as-is with ZERO full-JSON rewriting!
                    out = {
                        "approved_topic_numbers": [1],
                        "dropped_topic_numbers": [],
                        "patched_topics": [],
                        "added_topics": [],
                    }
                else:
                    raise AssertionError(f"Unexpected schema: {schema}")
                return codex.StructuredResult(out, usage, model=model, harness="antigravity_cli", effort=effort)

            fake_hydrogen._afr_runtime_adapter = True

            with patch.object(antigravity, "run_structured", side_effect=fake_hydrogen), \
                    patch.object(semantic.codex, "run_structured", side_effect=AssertionError("codex must not run")):
                result = workflow.cycle(
                    vault, inbox, agy_policy, settle_seconds=0,
                    preserve_original=True, runtime_config=hydrogen_cfg,
                    knowledge_mode="curator",
                )

            self.assertEqual(result["knowledge_summary"]["state"], "ready")
            self.assertEqual(result["knowledge_summary"]["result"]["mode"], "curator")
            self.assertEqual(result["knowledge_summary"]["result"]["topics"], 1)
            self.assertEqual(len(curator_turns), 2)
            self.assertEqual(len(delta_reviews), 1)
            self.assertTrue(all(m == ("gemini-4-hydrogen", "high") for m in models_seen))

            # Verify ledger appended the new event linked to existing_eid with exact verbatim quote!
            ledger = json.loads((vault / knowledge.STATE / "ledger.json").read_text(encoding="utf-8"))
            events = ledger["topics"][existing_tid]["events"]
            self.assertEqual(len(events), 2)
            added_ev = next(e for e in events if e["sha256"] == new_sha)
            self.assertEqual(added_ev["quote"], new_text)
            self.assertEqual(added_ev["relation"], "进展")
            self.assertEqual(added_ev["related_event"], existing_eid)
            self.assertTrue(added_ev["viewpoint_id"].startswith("v-"))

            # Verify replay triggers ZERO model calls!
            with patch.object(antigravity, "run_structured", side_effect=AssertionError("unexpected replay call")):
                replay = workflow.cycle(
                    vault, inbox, agy_policy, settle_seconds=0,
                    preserve_original=True, runtime_config=hydrogen_cfg,
                    knowledge_mode="curator",
                )
            self.assertEqual(replay["knowledge_summary"]["state"], "ready")

            # Verify dashboard shows gemini-4-hydrogen and token totals cleanly, and canvas release check passes!
            dashboard.refresh_canvas(vault)
            with workflow.database(vault) as db:
                home_md = dashboard.render(vault, db).decode("utf-8")
            self.assertIn("gemini-4-hydrogen", home_md)
            self.assertIn("3,450", home_md)  # 3 calls (2 curator turns + 1 delta review) * (900 + 250)

            checker = Path(__file__).resolve().parents[2] / "scripts/check_vault_release.py"
            check = subprocess.run(
                [sys.executable, str(checker), "--vault", str(vault)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(check.returncode, 0, msg=check.stdout + check.stderr)

    def test_curator_mode_supersedes_interrupted_legacy_batch_and_prioritizes_newest(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            vault.mkdir()
            shas = [f"{i:064x}" for i in range(1, 6)]
            with workflow.database(vault) as db, db:
                for idx, sha in enumerate(shas, 1):
                    db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES (?,?,?,?)",
                               (sha, f"资料档案/科技与产业/文章{idx} · {sha[:16]}", 1000 + idx * 10, "ready"))
                # Insert an interrupted old batch-mode working row (no "mode": "curator").
                db.execute(
                    "INSERT INTO knowledge_batches(scope,state,result) VALUES ('old-batch','working',?)",
                    (json.dumps({"versions": shas[:3], "new_versions": shas[:3]}),),
                )
                db.executemany("INSERT INTO knowledge_sources(sha256,scope) VALUES (?,?)",
                               ((sha, "old-batch") for sha in shas[:3]))
            with workflow.database(vault) as db:
                folders = {sha: f"资料档案/科技与产业/文章 · {sha[:16]}" for sha in shas}
                row, manifest = workflow._knowledge_batch(vault, db, shas, folders, allow_new=True, mode="curator")
                old_state = db.execute("SELECT state FROM knowledge_batches WHERE scope='old-batch'").fetchone()[0]
            self.assertEqual(old_state, "superseded")
            self.assertEqual(manifest["mode"], "curator")
            # Newest admitted sha (shas[-1]) MUST be prioritized first!
            self.assertIn(shas[-1], manifest["new_versions"])
            self.assertLessEqual(len(manifest["new_versions"]), curator.MAX_CURATOR_BATCH)

    def test_dashboard_live_progress_labels(self):
        with TemporaryDirectory() as tmp:
            vault = Path(tmp).resolve()
            sha = "b" * 64
            semantic._write_progress(vault, sha, role="reviewer", partition=2, total_partitions=3)
            curator._write_curator_progress(vault, phase="delta_review", round_number=1, articles=1,
                                             detail="差量校读 2 个候选主题")
            self.assertEqual(dashboard._article_progress_detail(vault, sha), "第 2/3 分区 · 独立校读")
            self.assertEqual(dashboard._knowledge_progress_detail(vault), "差量校读 2 个候选主题")
            semantic._clear_progress(vault, sha)
            curator._clear_curator_progress(vault)
            self.assertEqual(dashboard._article_progress_detail(vault, sha), "")
            self.assertEqual(dashboard._knowledge_progress_detail(vault), "")

    def test_no_empty_strings_in_any_schema_enum_and_stage_normalization(self):
        def walk_enums(obj, path=""):
            if isinstance(obj, dict):
                if "enum" in obj and isinstance(obj["enum"], list):
                    self.assertNotIn("", obj["enum"], msg=f"Empty string enum at {path}: {obj['enum']}")
                for k, v in obj.items():
                    walk_enums(v, f"{path}.{k}")
            elif isinstance(obj, list):
                for idx, v in enumerate(obj):
                    walk_enums(v, f"{path}[{idx}]")

        for name, sch in (
            ("semantic.SCHEMA", semantic.SCHEMA),
            ("semantic.EXTRACTION_SCHEMA", semantic.EXTRACTION_SCHEMA),
            ("semantic.REVIEW_SCHEMA", semantic.REVIEW_SCHEMA),
            ("semantic.OUTLINE_SCHEMA", semantic.OUTLINE_SCHEMA),
            ("curator.CURATOR_TURN_SCHEMA", curator.CURATOR_TURN_SCHEMA),
            ("curator.DELTA_REVIEW_SCHEMA", curator.DELTA_REVIEW_SCHEMA),
            ("knowledge.SCHEMA", knowledge.SCHEMA),
        ):
            walk_enums(sch, name)

        # Both "不适用" (new Gemini-compatible enum) and "" (legacy) validate cleanly.
        for stage_val in ("不适用", "", "量产"):
            semantic.validate_viewpoints({
                "start": 1, "end": 1,
                "viewpoints": [{
                    "judgment": "测试判断", "speaker": "作者", "kind": "reported_fact",
                    "grounds": [], "conditions": [], "entities": ["测试"], "event_date": "",
                    "stage": stage_val, "evidence": [{"number": 1, "quote": "原文"}],
                }],
            })

        # Hydration maps "不适用" to valid knowledge stage "其他".
        vp_index = {
            "v-test": {
                "id": "v-test", "sha256": "a" * 64, "card_id": 1,
                "evidence_number": 1, "quote": "原文", "evidence": [{"number": 1, "quote": "原文"}],
                "judgment": "判断", "speaker": "作者", "kind": "reported_fact",
                "grounds": [], "conditions": [], "entities": [], "event_date": "",
                "stage": "不适用", "article_title": "文", "published_at": "",
            }
        }
        hydrated = curator._hydrate_updates([{
            "topic_id": "", "object": "甲", "dimension": "乙", "category": "macro_policy",
            "main_judgment": "主判断", "overview": "概述", "follow_up": "", "change_summary": "",
            "reading_branches": [],
            "links": [{"viewpoint_id": "v-test", "stage": "", "independence": "独立", "kind": "事实", "relation": "新增"}],
        }], vp_index, {})
        self.assertEqual(hydrated["topics"][0]["events"][0]["stage"], "其他")

        # Delta merge cleanly deduplicates overlap where patched overrides approved.
        draft = {"topics": [{"topic_id": "", "object": "A"}, {"topic_id": "", "object": "B"}]}
        merged = curator._merge_delta_review(draft, {
            "approved_topic_numbers": [1, 2],
            "dropped_topic_numbers": [],
            "patched_topics": [{"topic_number": 2, "topic": {"topic_id": "", "object": "B2"}}],
            "added_topics": [],
        })
        self.assertEqual([t["object"] for t in merged["topics"]], ["A", "B2"])

    def test_configurable_article_workers(self):
        self.assertEqual(workflow.resolve_article_workers(None), workflow.ARTICLE_WORKERS)
        self.assertEqual(workflow.resolve_article_workers(6), 6)
        with self.assertRaises(workflow.RequestError):
            workflow.resolve_article_workers(0)
        with self.assertRaises(workflow.RequestError):
            workflow.resolve_article_workers(99)
        self.assertEqual(workflow.resolve_knowledge_workers(None), workflow.KNOWLEDGE_WORKERS)
        self.assertEqual(workflow.resolve_knowledge_workers(3), 3)
        with self.assertRaises(workflow.RequestError):
            workflow.resolve_knowledge_workers(0)
        with self.assertRaises(workflow.RequestError):
            workflow.resolve_knowledge_workers(9)
        with workflow.WatchJobs(article_workers=6, knowledge_workers=3) as jobs:
            self.assertEqual(jobs.article_workers, 6)
            self.assertEqual(jobs.knowledge_workers, 3)

    def test_parallel_curator_lock_free_inference_conflict_reconcile_and_preload(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        # 1. Unit-test conflict detection across mutation, exact derived ID, semantic overlap, and disjointness.
        snap = {"k-111111111111111111111111": {"object": "甲", "dimension": "产能", "events": [{"id": "e-1"}]}}
        curr = {
            "k-111111111111111111111111": {"object": "甲", "dimension": "产能", "events": [{"id": "e-1"}, {"id": "e-2"}]},
            knowledge._topic_id("英伟达 B200", "CoWoS 良率"): {
                "object": "英伟达 B200", "dimension": "CoWoS 良率", "events": [{"id": "e-3"}],
            },
        }
        self.assertEqual(
            curator._find_commit_conflicts({"topics": [{"topic_id": "k-111111111111111111111111"}]}, snap, curr),
            ["k-111111111111111111111111"],
        )
        self.assertEqual(
            curator._find_commit_conflicts({"topics": [{"topic_id": "", "object": "NVIDIA B200", "dimension": "CoWoS 良率"}]}, snap, curr),
            [knowledge._topic_id("英伟达 B200", "CoWoS 良率")],
        )
        self.assertEqual(
            curator._find_commit_conflicts({"topics": [{"topic_id": "", "object": "光伏组件", "dimension": "硅料价格"}]}, snap, curr),
            [],
        )

        # 2. Multi-lane dashboard progress aggregation.
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            inbox = root / "inbox"
            vault.mkdir()
            inbox.mkdir()
            curator._write_curator_progress(vault, phase="investigating", round_number=1, articles=2,
                                             detail="第 1 轮策展", batch_key="aaaa111122223333")
            curator._write_curator_progress(vault, phase="delta_review", round_number=1, articles=1,
                                             detail="差量校读 3 个候选主题", batch_key="bbbb444455556666")
            label = dashboard._knowledge_progress_detail(vault)
            self.assertIn("2 路策展并行", label)
            self.assertIn("第 1 轮策展", label)
            self.assertIn("差量校读 3 个候选主题", label)
            curator._clear_curator_progress(vault, batch_key="aaaa111122223333")
            curator._clear_curator_progress(vault, batch_key="bbbb444455556666")
            self.assertEqual(dashboard._knowledge_progress_detail(vault), "")

            # 3. True concurrent lock-free curator.run() using Barrier(2) + Top-3 preload + conflict reconcile!
            t_nvda = "2026年6月台积电CoWoS良率升至82%，英伟达B200机柜交付提速。"
            t_solar = "2026年6月多晶硅N型致密料报价降至每吨3.8万元，行业进入去库存阶段。"
            t_nvda2 = "2026年7月台积电CoWoS产能扩至月产7万片，英伟达B200四季度放量。"
            (inbox / "2026-06-01-nvda.md").write_text(t_nvda, encoding="utf-8")
            (inbox / "2026-06-02-solar.md").write_text(t_solar, encoding="utf-8")
            (inbox / "2026-07-01-nvda2.md").write_text(t_nvda2, encoding="utf-8")
            scanned = intake.scan(vault, inbox, settle_seconds=0)
            by_name = {Path(v["folder"]).name.split(" · ")[0]: v["sha256"] for v in scanned["versions"]}
            sha_nvda = by_name["2026-06-01-nvda"]
            sha_solar = by_name["2026-06-02-solar"]
            sha_nvda2 = by_name["2026-07-01-nvda2"]
            policy = _write_private_json(root / "policy.json", {
                "destination": "OpenAI Codex",
                "sha256": [sha_nvda, sha_solar, sha_nvda2],
            })

            def seed_signed(sha, title, text, branch, ents, ev_date):
                groups = [{
                    "start": 1, "end": 1, "title": title, "branch": branch,
                    "summary": text, "argument": "保留固定原文",
                    "viewpoints": [{
                        "judgment": text, "speaker": "行业调研", "kind": "reported_fact",
                        "grounds": [], "conditions": [], "entities": ents,
                        "event_date": ev_date, "stage": "量产",
                        "evidence": [{"number": 1, "quote": text}],
                    }],
                }]
                def fake_article_runner(instructions, payload, schema, **kwargs):
                    if schema == semantic.EXTRACTION_SCHEMA:
                        return codex.StructuredResult({"domain": "科技与产业", "groups": groups}, None, model="test")
                    return codex.StructuredResult({"passed": True, "issues": []}, None, model="test")
                with patch.object(semantic.codex, "run_structured", side_effect=fake_article_runner):
                    semantic.process(vault, sha, policy, preserve_original=True)

            seed_signed(sha_nvda, "英伟达B200封装进展", t_nvda, "封装", ["英伟达", "CoWoS"], "2026-06")
            seed_signed(sha_solar, "多晶硅价格走势", t_solar, "硅料", ["多晶硅", "光伏"], "2026-06")
            seed_signed(sha_nvda2, "英伟达B200扩产进展", t_nvda2, "封装", ["英伟达", "CoWoS"], "2026-07")

            # Verify two disjoint lanes truly execute propose_runner concurrently (Barrier(2) proves lock is NOT held!).
            barrier = threading.Barrier(2, timeout=5)
            def concurrent_runner(instructions, payload, schema, **kwargs):
                if schema == curator.CURATOR_TURN_SCHEMA:
                    barrier.wait()
                    art = payload["new_articles"][0]
                    vp = art["viewpoints"][0]
                    is_nvda = art["sha256"] == sha_nvda
                    return codex.StructuredResult({
                        "action": "commit",
                        "tool_calls": [],
                        "updates": [{
                            "topic_id": "",
                            "object": "英伟达 B200" if is_nvda else "光伏多晶硅",
                            "dimension": "CoWoS 封装良率" if is_nvda else "硅料价格周期",
                            "category": "semiconductors" if is_nvda else "energy_transition",
                            "main_judgment": vp["judgment"],
                            "overview": vp["judgment"],
                            "follow_up": "持续跟踪",
                            "change_summary": "新增",
                            "reading_branches": [],
                            "links": [{
                                "viewpoint_id": vp["id"], "sha256": "", "card_id": 0, "evidence_number": 0,
                                "quote": "", "origin": "", "independence": "独立", "stage": "量产",
                                "date": "", "kind": "事实", "claim": "", "supersedes": "",
                                "relation": "新增", "related_event": "", "ref": "",
                                "headline": vp["judgment"][:30], "context": "", "estimate": "", "to_verify": "",
                            }],
                        }],
                    }, None, model="test")
                return codex.StructuredResult({
                    "approved_topic_numbers": [1], "dropped_topic_numbers": [],
                    "patched_topics": [], "added_topics": [],
                }, None, model="test")

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(curator.run, vault, [sha_nvda], policy, concurrent_runner)
                f2 = pool.submit(curator.run, vault, [sha_solar], policy, concurrent_runner)
                r1, r2 = f1.result(timeout=15), f2.result(timeout=15)
            self.assertEqual(r1["topics"], 1)
            self.assertEqual(r2["topics"], 1)
            ledger = json.loads((vault / knowledge.STATE / "ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(len(ledger["topics"]), 2)

            # Verify Top-3 preloaded_topics is delivered to Round 1 for sha_nvda2!
            preloaded_seen = []
            def preload_runner(instructions, payload, schema, **kwargs):
                if schema == curator.CURATOR_TURN_SCHEMA:
                    preloaded_seen.append(payload.get("preloaded_topics", []))
                    existing = payload["preloaded_topics"][0]
                    vp = payload["new_articles"][0]["viewpoints"][0]
                    return codex.StructuredResult({
                        "action": "commit", "tool_calls": [],
                        "updates": [{
                            "topic_id": existing["topic_id"],
                            "object": existing["object"],
                            "dimension": existing["dimension"],
                            "category": existing["category"],
                            "main_judgment": vp["judgment"],
                            "overview": vp["judgment"],
                            "follow_up": "持续跟踪",
                            "change_summary": "扩产进展",
                            "reading_branches": [],
                            "links": [{
                                "viewpoint_id": vp["id"], "sha256": "", "card_id": 0, "evidence_number": 0,
                                "quote": "", "origin": "", "independence": "独立", "stage": "量产",
                                "date": "", "kind": "事实", "claim": "", "supersedes": "",
                                "relation": "进展", "related_event": existing["events"][0]["id"], "ref": "",
                                "headline": "产能扩至7万片", "context": "", "estimate": "", "to_verify": "",
                            }],
                        }],
                    }, None, model="test")
                return codex.StructuredResult({
                    "approved_topic_numbers": [1], "dropped_topic_numbers": [],
                    "patched_topics": [], "added_topics": [],
                }, None, model="test")

            r3 = curator.run(vault, [sha_nvda2], policy, preload_runner)
            self.assertEqual(r3["topics"], 1)
            self.assertEqual(len(preloaded_seen), 1)
            self.assertGreaterEqual(len(preloaded_seen[0]), 1)
            self.assertEqual(preloaded_seen[0][0]["object"], "英伟达 B200")

            # Verify disjoint-lane WatchJobs scheduler launches 2 parallel lanes for disjoint articles
            # and does NOT run overlapping NVIDIA articles concurrently!
            with workflow.database(vault) as db, db:
                for idx, (sha, dom) in enumerate((
                    (sha_nvda, "资料档案/科技与产业/英伟达1 · " + sha_nvda[:16]),
                    (sha_nvda2, "资料档案/科技与产业/英伟达2 · " + sha_nvda2[:16]),
                    (sha_solar, "资料档案/宏观与金融/多晶硅 · " + sha_solar[:16]),
                ), 1):
                    db.execute("INSERT OR REPLACE INTO workflow(sha256,folder,admitted,phase) VALUES (?,?,?,?)",
                               (sha, dom, 1000 + idx, "ready"))

            started_lanes = []
            gate = threading.Event()
            def fake_lane(v, manifest, app, rt):
                started_lanes.append(tuple(manifest["new_versions"]))
                gate.wait(timeout=3)
                return {"mode": "curator", "topics": 0, "topic_ids": [], "deferred_topics": 0}

            with workflow.WatchJobs(knowledge_workers=3) as jobs, \
                    patch.object(workflow, "_run_curator_lane", side_effect=fake_lane):
                with workflow.database(vault) as db:
                    jobs.schedule_knowledge(vault, policy, knowledge_mode="curator", db=db)
                self.assertEqual(len(jobs._knowledge_lanes), 2)
                gate.set()
                jobs.wait(3)
                with workflow.database(vault) as db:
                    jobs.complete_knowledge(db)
            self.assertEqual(len(started_lanes), 2)
            # One lane has the solar article, the other has the NVIDIA article(s) — never split NVIDIA across 2 parallel lanes!
            flat_sets = [set(lane) for lane in started_lanes]
            self.assertTrue(any(s == {sha_solar} for s in flat_sets))

    def test_mcp_search_articles_and_signed_scope_double_lock_consent(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            inbox = root / "inbox"
            vault.mkdir()
            inbox.mkdir()
            signed_body = "NVIDIA B200 relies on TSMC CoWoS-L packaging yields reaching 85% in Q3 2026."
            unsigned_body = "Secret unsigned NVIDIA draft that must NEVER leak before signing."
            (inbox / "2026-07-01-signed.md").write_text(signed_body, encoding="utf-8")
            (inbox / "2026-07-02-unsigned.md").write_text(unsigned_body, encoding="utf-8")
            scanned = intake.scan(vault, inbox, settle_seconds=0)
            by_name = {Path(v["folder"]).name.split(" · ")[0]: v for v in scanned["versions"]}
            signed_v = by_name["2026-07-01-signed"]
            unsigned_v = by_name["2026-07-02-unsigned"]

            seed_policy = _write_private_json(root / "seed.json", {
                "destination": "OpenAI Codex", "sha256": [signed_v["sha256"]],
            })
            groups = [{
                "start": 1, "end": 1, "title": "B200 CoWoS-L 良率", "branch": "先进封装",
                "summary": "TSMC CoWoS-L 良率达到 85% 支撑 NVIDIA B200 出货。", "argument": "保留固定原文",
                "viewpoints": [{
                    "judgment": "NVIDIA B200 封装良率在 2026Q3 达 85%", "speaker": "供应链", "kind": "reported_fact",
                    "grounds": ["TSMC CoWoS-L 良率爬坡"], "conditions": ["2026Q3"], "entities": ["NVIDIA", "TSMC", "CoWoS-L"],
                    "event_date": "2026-07", "stage": "量产",
                    "evidence": [{"number": 1, "quote": signed_body}],
                }],
            }]
            def fake_runner(instructions, payload, schema, **kwargs):
                if schema == semantic.EXTRACTION_SCHEMA:
                    return codex.StructuredResult({"domain": "科技与产业", "groups": groups}, None, model="test")
                return codex.StructuredResult({"passed": True, "issues": []}, None, model="test")
            with patch.object(semantic.codex, "run_structured", side_effect=fake_runner):
                semantic.process(vault, signed_v["sha256"], seed_policy, preserve_original=True)

            with workflow.database(vault) as db, db:
                db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES (?,?,?,?)",
                           (signed_v["sha256"], signed_v["folder"], 1000, "ready"))
                db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES (?,?,?,?)",
                           (unsigned_v["sha256"], unsigned_v["folder"], 1001, "admitted"))

            # Policy authorizes BOTH Antigravity and Codex for signed articles.
            dual_policy = _write_private_json(root / "mcp-dual.json", {
                "destinations": ["Google Antigravity", "OpenAI Codex"],
                "allow_signed_articles": True,
            })
            agy_only_policy = _write_private_json(root / "mcp-agy-only.json", {
                "destination": "Google Antigravity",
                "allow_signed_articles": True,
            })

            # 1. Without allow_signed=True, explicit-only mode exposes 0 articles.
            strict_tools = mcp.ResearchTools(vault, dual_policy, destination="Google Antigravity")
            self.assertEqual(strict_tools.call("search_articles", {"query": "英伟达"})["hits"], [])

            # 2. Wrong destination is strictly rejected even with allow_signed=True.
            wrong_dest = mcp.ResearchTools(vault, agy_only_policy, destination="OpenAI Codex", allow_signed=True)
            self.assertEqual(wrong_dest.call("search_articles", {"query": "英伟达"})["hits"], [])

            # 3. Both Antigravity and Codex find the signed article via CN aliases ("英伟达 先进封装") and NEVER leak unsigned!
            for dest in ("Google Antigravity", "OpenAI Codex"):
                tools = mcp.ResearchTools(vault, dual_policy, destination=dest, allow_signed=True)
                res = tools.call("search_articles", {"query": "英伟达 先进封装", "limit": 5})
                self.assertEqual(res["searched_articles"], 1)
                self.assertEqual(len(res["hits"]), 1)
                hit = res["hits"][0]
                self.assertEqual(hit["sha256"], signed_v["sha256"])
                self.assertTrue(hit["obsidian_uri"].startswith("obsidian://open?vault="))
                self.assertTrue(hit["matched_viewpoints"])
                self.assertTrue(hit["matched_sources"])
                # Unsigned article is strictly blocked even on direct read_article!
                with self.assertRaises(workflow.RequestError):
                    tools.call("read_article", {"article_sha": unsigned_v["sha256"], "start": 1, "limit": 1})
                st = tools.call("get_workflow_status", {})
                self.assertEqual(st["authorized_articles"], 1)
                self.assertEqual(st["workflow_phases"].get("ready"), 1)
                self.assertEqual(st["workflow_phases"].get("admitted"), 1)


if __name__ == "__main__":
    unittest.main()
