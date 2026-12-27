"""同一套合成材料贯通 FTS、悬念特刊、原文定位和下游只读接口。"""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pymupdf

from afr_agent import column_views, columns, fast_index, intake, reading_search, storage
from afr_agent.tests.reading_fixture import event, index, ledger, topic


class GenreReading(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name).resolve() / "合成库"
        self.vault.mkdir()

    def test_existing_index_separates_three_genres_on_all_read_surfaces(self):
        market = event(1, article_title="合成大盘节奏与板块轮动",
                       quote="大盘高低切，仓位按回踩分配，跌破五日线则减仓。")
        book = event(2, article_title="合成交易哲学与完整方法论",
                     quote="第一部分说明交易体系。")
        industry = event(3)
        items = [market, book, industry]
        index(self.vault, items)
        ledger(self.vault, {"k-synthetic": topic(*items)})
        columns.sync_columns(self.vault)
        allowed = frozenset(e["sha256"] for e in items)
        pack = fast_index.build_research_pack(self.vault, allowed, "云沚", readonly=True)
        results = {row["sha256"]: row for row in pack["viewpoints"]}
        self.assertEqual(set(results), allowed)
        for e in (market, book):
            row = results[e["sha256"]]
            self.assertEqual((row["stage_level"], row["pfboec_stage"], row["chain_node"], row["company_claims"]),
                             ("", "", "", []))
            self.assertTrue(row["source_path"].endswith("#^e3"))
        self.assertEqual(results[industry["sha256"]]["pfboec_stage"], "B")
        self.assertEqual({r["sha256"] for r in reading_search.search(self.vault, "云沚")["items"]
                          if r.get("companies")}, {industry["sha256"]})
        self.assertEqual([r[1] for r in reading_search.references(self.vault, "000999.BJ")], [industry["sha256"]])
        self.assertEqual([r["evidence_id"] for r in column_views.depth(self.vault, "col1.c1.01")["companies"]],
                         [industry["id"]])
        with closing(storage.connect(self.vault / fast_index.INDEX_PATH, readonly=True)) as db:
            fast_index.sync_verifiable_claims(self.vault, db)
            fast_index.sync_rotation_signals(self.vault, db)
        with closing(storage.connect(self.vault / fast_index.ROTATION_OUTBOX_PATH, readonly=True)) as db:
            self.assertEqual(db.execute("SELECT source_sha256 FROM rotation_signals").fetchall(), [(market["sha256"],)])
        with closing(storage.connect(self.vault / fast_index.CLAIMS_OUTBOX_PATH, readonly=True)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM verifiable_claims WHERE source_sha256=? OR "
                                        "(source_sha256=? AND stage_level!='')", (book["sha256"], market["sha256"])).fetchone())

    def test_real_pdf_page_locator_survives_fts_and_fixed_evidence(self):
        inbox = self.vault.parent / "收录"
        inbox.mkdir()
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((60, 70), "First synthetic principle.")
            pdf.new_page().insert_text((60, 70), "Archived rule: DeltaMarker")
            pdf.save(inbox / "合成交易哲学与完整方法论.pdf")
        sha = intake.scan(self.vault, inbox)["added"][0]["sha256"]
        # 仅替代签发决定。收录、PDF 提取、索引、搜索和固定原文均用实际入口。
        with patch.object(fast_index, "reviewed_plan", return_value={"sha256": sha, "groups": []}):
            with closing(fast_index.ensure_index(self.vault, frozenset([sha]))[0]) as db:
                self.assertEqual(db.execute("SELECT state FROM articles").fetchone()[0], "reviewed")
        hit, = reading_search.search(self.vault, "DeltaMarker")["items"]
        self.assertEqual(hit["page"], 2)
        self.assertEqual(hit["genre"], "theory_canon")
        ev, = column_views.evidence(self.vault, [hit["id"]])["items"]
        self.assertEqual(ev["page"], 2)
        self.assertTrue(ev["obsidian_uri"].endswith("%23%5Ee2"))
        pack = fast_index.build_research_pack(self.vault, frozenset([sha]), "DeltaMarker", readonly=True)
        self.assertEqual(pack["passages"][0]["page"], 2)
