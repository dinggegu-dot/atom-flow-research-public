"""材料收录必须能回到原件，异常仅影响对应材料。所有输入由本测例生成。"""
from contextlib import nullcontext
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile, BadZipFile

from afr_agent import (curator, html_intake, intake, knowledge, material_quality, material_text,
                       pdf_intake, presentation, progress, semantic)


class TableTests(unittest.TestCase):
    def test_row_groups_optional_end_tags_and_single_row_notes(self):
        parts, gaps = html_intake.extract_html("""
            <title>合成抽检</title><script>跳过</script><style>跳过</style>
            <table><caption>口径（%）</caption><thead><tr><th>厂商<th>时期<th>故障率
            <tbody><tr><td rowspan="0">甲厂<td>一季度<td>−8%
                   <tr><td>二季度<td>9%
            <tbody><tr><td>乙厂<td>一季度<td>11%
                   <tr><td colspan="2">合计<td>10%</table>
            <table><tr><td>分母仅含 900 台</table><p>未计退货。</p>
        """.encode())
        self.assertEqual(gaps, [])
        self.assertEqual([p["kind"] for p in parts], ["heading", "table", "table", "paragraph"])
        table = parts[1]
        self.assertEqual(table["text"].splitlines(), [
            "口径（%）", "| 厂商 | 时期 | 故障率 |", "| --- | --- | --- |",
            "| 甲厂 | 一季度 | −8% |", "| 甲厂 | 二季度 | 9% |",
            "| 乙厂 | 一季度 | 11% |", "| 合计 |  | 10% |"])
        self.assertEqual(table["locator"]["spans"][0]["rowspan"], 0)
        self.assertEqual(parts[2]["text"], "分母仅含 900 台")
        self.assertNotIn("跳过", str(parts))

    def test_numeric_row_label_exponents_and_unread_graphics(self):
        parts, gaps = html_intake.extract_html("""
            <table><tr><td rowspan=2>甲厂1号线<td>10<sup>2</sup> J<tr><td>CO<sub>2</sub></table>
            <svg><text>本图不可直接解析</text></svg><p>其他内容</p>""".encode())
        self.assertEqual(parts[0]["text"].count("甲厂1号线"), 2)
        self.assertIn("10² J", parts[0]["text"])
        self.assertIn("CO₂", parts[0]["text"])
        self.assertIn("第 1 个嵌入对象", gaps[0])

    def test_merged_data_is_not_duplicated_as_another_observation(self):
        parts, gaps = html_intake.extract_html(
            "<table><tr><td>甲厂<td rowspan=2 colspan=2>−8%<td>第一批<tr><td>乙厂<td>第二批</table>".encode())
        self.assertEqual(gaps, [])
        self.assertEqual(parts[0]["text"].count("−8%"), 1)
        self.assertIn("| 乙厂 |  |  | 第二批 |", parts[0]["text"])

    def test_unrepresentable_grid_keeps_text_in_order_with_warning(self):
        for sample in (
            "<tr><td>甲厂<table><tr><td>9%</table>未计退货",
            "<tr><td colspan=1000000000>甲厂<td>9%<td>未计退货",
            "<tr><td>甲厂<td rowspan=2>9%<tr><td colspan=2>未计退货",
        ):
            with self.subTest(body=sample):
                parts, gaps = html_intake.extract_html(f"<table>{sample}</table><p>后文</p>".encode())
                self.assertIn("第 1 张表", gaps[0])
                self.assertEqual(parts[0]["kind"], "paragraph")
                self.assertEqual("".join(parts[0]["text"].split()), "甲厂9%未计退货")
                self.assertEqual(parts[-1]["text"], "后文")

    def test_pdf_block_adding_a_footnote_to_a_table_is_retained(self):
        self.assertFalse(pdf_intake._inside_any_bbox([1, 0, 100, 122], [(0, 0, 100, 100)]))
        self.assertTrue(pdf_intake._inside_any_bbox([1, 10, 80, 20], [(0, 0, 100, 100)]))

    def test_pdf_damage_is_page_specific_and_does_not_consume_other_pages(self):
        class Pages(list):
            needs_pass = False
        first, second, third = Mock(), Mock(), Mock()
        first.find_tables.side_effect = RuntimeError
        first.get_text.return_value = [(1, 2, 34, 56, "仍有文字", 0, 0)]
        second.find_tables.return_value = SimpleNamespace(tables=[])
        second.get_text.side_effect = RuntimeError
        third.find_tables.return_value = SimpleNamespace(tables=[Mock(extract=Mock(side_effect=ValueError))])
        third.get_text.return_value = [(1, 2, 34, 56, "第三页", 0, 0)]
        with patch("pymupdf.open", return_value=nullcontext(Pages([first, second, third]))):
            parts, gaps = pdf_intake.extract_pdf(b"synthetic")
        self.assertEqual([(p["locator"]["page"], p["text"]) for p in parts], [(1, "仍有文字"), (3, "第三页")])
        for issue in ("第 1 页表格识别失败", "第 2 页文字层提取失败", "第 2 页需要 OCR", "第 3 页第 1 张表"):
            self.assertTrue(any(issue in message for message in gaps))

    def test_pptx_single_row_and_damaged_notes_are_visible(self):
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr("ppt/slides/slide1.xml", """
                <p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
                    xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
                <p:spTree><p:sp><p:nvSpPr><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>
                <p:txBody><a:p><a:r><a:t>合成标题</a:t></a:r><a:br/>
                <a:r><a:t>仅覆盖北区</a:t></a:r></a:p></p:txBody></p:sp>
                <p:graphicFrame><a:tbl><a:tr>
                <a:tc><a:p><a:r><a:t>不含退货</a:t></a:r></a:p></a:tc>
                </a:tr></a:tbl></p:graphicFrame></p:spTree></p:sld>""")
            archive.writestr("ppt/slides/_rels/slide1.xml.rels", """
                <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
                <Relationship Type="notesSlide" Target="../notesSlides/notesSlide1.xml" /></Relationships>""")
            archive.writestr("ppt/notesSlides/notesSlide1.xml", "<broken>")
        parts, gaps = intake._extract_pptx_parts(output.getvalue())
        self.assertEqual(parts[1]["text"], "仅覆盖北区")
        self.assertEqual(parts[2]["text"], "不含退货")
        self.assertIn("第 1 页演讲备注解析失败", gaps)


class NewMaterials(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.vault, self.inbox, self.policy = (root / name for name in ("vault", "inbox", "policy"))
        self.vault.mkdir()
        self.inbox.mkdir()

    def test_pdf_shared_block_does_not_repeat_the_observation_or_drop_the_footnote(self):
        import pymupdf
        with pymupdf.open() as doc:
            for baseline in (75, 78, 88):
                page = doc.new_page(width=500, height=300)
                for x in (35, 230, 435):
                    page.draw_line((x, 28), (x, 73))
                for y in (28, 49, 73):
                    page.draw_line((35, y), (435, y))
                for x, y, text in ((40, 42, "Plant A measures"), (235, 42, "Failure ratio"),
                                   (40, 68, "H1"), (235, 68, "9.7%"), (235, baseline, "Denominator excludes cleared lots.")):
                    page.insert_text((x, y), text)
            (self.inbox / "表注.pdf").write_bytes(doc.tobytes())
        entry, = intake.scan(self.vault, self.inbox)["added"]
        folder, evidence = presentation.evidence_for(self.vault, entry["sha256"])
        self.assertEqual([part["kind"] for part in evidence["parts"]], ["table", "paragraph"] * 3)
        for part in evidence["parts"]:
            if part["kind"] == "table":
                self.assertIn("9.7%", part["text"])
                self.assertNotIn("Denominator", part["text"])
            else:
                self.assertEqual(part["text"], "Denominator excludes cleared lots.")
        text = (folder / "固定原文.md").read_text()
        self.assertEqual(text.count("9.7%"), 3)
        self.assertEqual(text.count("Denominator excludes cleared lots."), 3)

    def test_pptx_numeric_sample_is_preserved_and_slide_number_ignored(self):
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr("ppt/slides/slide1.xml", "<root/>")
            archive.writestr("ppt/slides/_rels/slide1.xml.rels", """
                <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
                <Relationship Type="notesSlide" Target="../notesSlides/notesSlide1.xml" /></Relationships>""")
            archive.writestr("ppt/notesSlides/notesSlide1.xml", """
                <p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
                         xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
                <p:spTree><p:sp><p:txBody><a:p><a:r><a:t>有效样本</a:t></a:r></a:p>
                <a:p><a:r><a:t>759</a:t></a:r></a:p></p:txBody></p:sp>
                <p:sp><p:nvSpPr><p:nvPr><p:ph type="sldNum"/></p:nvPr></p:nvSpPr>
                <p:txBody><a:p><a:r><a:t>999</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:notes>""")
        (self.inbox / "带备注.pptx").write_bytes(output.getvalue())
        entry, = intake.scan(self.vault, self.inbox)["added"]
        folder, _ = presentation.evidence_for(self.vault, entry["sha256"])
        text = (folder / "固定原文.md").read_text()
        self.assertIn("有效样本\n759", text)
        self.assertNotIn("\n999", text)

    def test_actual_pdf_blank_page_points_back_to_the_original(self):
        import pymupdf
        with pymupdf.open() as doc:
            doc.new_page().insert_text((30, 45), "First page -8%")
            doc.new_page()
            doc.new_page().insert_text((30, 45), "Third page 9%")
            (self.inbox / "三页.pdf").write_bytes(doc.tobytes())
        added, = intake.scan(self.vault, self.inbox, previews=True)["added"]
        folder, evidence = presentation.evidence_for(self.vault, added["sha256"])
        for name in ("固定原文.md", "快速预览.md"):
            self.assertIn("原件.pdf#page=2|核对第 2 页]]", (folder / name).read_text())
        old = dict(evidence)
        old.pop("pdf_page_links")
        restored = intake.initial_files(old, b"")["固定原文.md"].decode()
        self.assertNotIn("#page=2", restored)
        self.assertIn("读取范围　第 2 页需要 OCR、仅提取 PDF 文字", restored)
        self.assertEqual([p["locator"]["page"] for p in evidence["parts"]], [1, 3])
        self.assertIn("原件.pdf#page=3", (folder / "固定原文.md").read_text())
        report = progress.summary(self.vault, attention=True)
        self.assertEqual(report["intake"]["ocr_pages"], 1)
        self.assertEqual(report["attention"]["materials"]["items"][0]["ocr_pages"], [2])
        sha = added["sha256"]
        self.policy.touch(mode=0o600)
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
        group = dict(start=1, end=2, title="可读部分", branch="抽样",
                     argument="只覆盖第一和第三页。", summary="只覆盖第一和第三页。")
        with patch.object(semantic.codex, "run_structured",
                          side_effect=[{"groups": [group]}, {"passed": True, "issues": []}]) as model:
            semantic.process(self.vault, sha, self.policy, preserve_original=True)
        for call in model.call_args_list:
            self.assertEqual(call.args[1]["reading_limits"]["ocr_pages"], [2])
        self.assertEqual(curator._build_source_manifest(self.vault, [sha])[0][0]["reading_limits"]["pages"], [2])
        self.assertEqual(knowledge._article_payload(self.vault, [sha])[0][0]["reading_limits"]["pages"], [2])

    def test_legacy_parser_messages_are_not_forwarded(self):
        gaps = ["旧日志包含私人内容和路径"] + [f"第 {i} 页需要 OCR" for i in range(1, 500)]
        limits = material_quality.reading_limits({"gaps": gaps})
        self.assertNotIn("私人内容", str(limits))
        self.assertEqual(len(limits["ocr_pages"]), 32)
        self.assertTrue(limits["more_pages"])

    def test_docx_ragged_and_merged_cells_preserve_real_grid_and_totals(self):
        from docx import Document
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        doc = Document()

        def table(rows):
            item = doc.add_table(rows=len(rows), cols=len(rows[0]))
            for tr, values in zip(item.rows, rows):
                for cell, value in zip(tr.cells, values):
                    cell.text = value
            return item

        merged = table([["批次", "退款率", "备注"], ["甲批", "", "包括第一批"], ["乙批", "", "包括第二批"]])
        merged.cell(1, 1).merge(merged.cell(2, 1)).text = "两批合计9.7%"
        ragged = table([["一期口径", "二期口径", "三期口径"], ["", "23.5%", "38.7%"]])
        tr = ragged.rows[1]._tr
        tr.remove(tr.tc_lst[0])
        before = OxmlElement("w:gridBefore")
        before.set(qn("w:val"), "1")
        tr.get_or_add_trPr().append(before)
        doc.save(self.inbox / "合成.docx")
        entry, = intake.scan(self.vault, self.inbox)["added"]
        _, evidence = presentation.evidence_for(self.vault, entry["sha256"])
        first, second = evidence["parts"]
        self.assertEqual(first["text"].count("9.7%"), 1)
        self.assertEqual(first["locator"]["spans"], [{"row": 2, "column": 2, "rowspan": 2, "colspan": 1}])
        self.assertIn("|  | 23.5% | 38.7% |", second["text"])
        self.assertEqual(evidence["gaps"], [])

    def test_chinese_encodings_and_bad_bytes_are_not_silent(self):
        for suffix, encoding in (("txt", "gb18030"), ("md", "utf-16"), ("html", "gb18030")):
            path = self.inbox / f"编码.{suffix}"
            path.write_bytes(f"第一个句子，格式为{suffix}。".encode(encoding))
        (self.inbox / "异常.txt").write_bytes(b"body\xff")
        report = intake.scan(self.vault, self.inbox)
        self.assertFalse(report["errors"])
        self.assertEqual(len(report["added"]), 4)
        for entry in report["added"]:
            _, doc = presentation.evidence_for(self.vault, entry["sha256"])
            if doc["gaps"]:
                self.assertIn("无法解码", doc["gaps"][0])
                self.assertIn("body", doc["parts"][0]["text"])
            else:
                self.assertTrue(doc["parts"][0]["text"].startswith("第一个句子"))
        self.assertEqual(progress.summary(self.vault)["intake"]["with_warnings"], 1)

    def test_zip_failure_does_not_block_a_good_copy(self):
        (self.inbox / "异常.pptx").write_bytes(b"bad")
        (self.inbox / "稿件.md").write_text("新稿")
        with patch.object(intake, "_extract_pptx_parts", side_effect=BadZipFile):
            result = intake.scan(self.vault, self.inbox)
        self.assertEqual(len(result["added"]), 1)
        self.assertEqual(result["errors"], [{"file": "异常.pptx", "error": "unsupported_file"}])

    def test_legacy_representation_is_not_renumbered(self):
        body = "合成" * 50_000
        legacy = dict(elements=[dict(type="paragraph", content=body, locator={"page": 3}, id="old-1")],
                      warnings=[], source_id="old", snapshot_id="old")
        with patch.object(intake, "frozen", return_value=legacy):
            parts, *_ = intake.units(Path("合成.md"), b"", "unused", None)
        self.assertEqual(parts, [dict(kind="paragraph", text=body, locator={"page": 3}, element="old-1")])

    def test_oversized_paragraph_round_trip_and_independent_partition_reviews(self):
        raw = "# 统一口径\r\n" + "本批按实际签收数量计，样本包括两家试验厂。" * 5500 + "最后一组同比−8.5%。"
        (self.inbox / "长稿.md").write_bytes(raw.encode())
        entry, = intake.scan(self.vault, self.inbox)["added"]
        sha = entry["sha256"]
        folder, doc = presentation.evidence_for(self.vault, sha)
        parts = doc["parts"]
        self.assertGreaterEqual(len(parts), 4)
        fragments = parts[1:]
        self.assertEqual("".join(p["text"] for p in fragments), raw.split("\r\n", 1)[1])
        for n, part in enumerate(fragments, 1):
            loc = part["locator"]
            self.assertEqual((loc["fragment"], loc["fragments"]), (n, len(fragments)))
            self.assertEqual(raw[loc["offset"]:loc["offset"] + len(part["text"])], part["text"])
            self.assertTrue(part["text"].endswith("。"))
            self.assertIn(f"^e{n + 1}", (folder / "固定原文.md").read_text())
        self.assertEqual(progress.summary(self.vault)["intake"]["fragments"], len(fragments))
        ranges = list(semantic.partitions(parts))
        self.assertGreaterEqual(len(ranges), 3)
        self.assertGreaterEqual(ranges[0][1], 2)
        self.assertTrue(all(len(p["text"]) > 10_000 for p in fragments))
        replies = []
        for start, end in ranges:
            text = parts[start]["text"][:18]
            group = dict(start=start + 1, end=end, title=f"试验口径{end}", branch="签收", summary=text, argument=text)
            replies.extend([{"groups": [group]}, {"passed": True, "issues": []}])
        self.policy.touch(mode=0o600)
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
        with patch.object(semantic.codex, "run_structured", side_effect=replies) as calls:
            result = semantic.process(self.vault, sha, self.policy, preserve_original=True)
        self.assertEqual(result["state"], "published")
        self.assertEqual(calls.call_count, 2 * len(ranges))
        self.assertIn("最后一组同比", (folder / "完整阅读.md").read_text())

    def test_continued_table_headers_reach_both_roles_without_becoming_source_text(self):
        header = "净退款率（只排除保内）"
        rows = "".join(f"<tr><td>批次{n}，按整批计<br>核对原始登记，含其他费用<td>500台<td>27%</tr>"
                       for n in range(2000))
        raw = f"<table><caption>东区样本</caption><tr><th>口径<th>分母<th>{header}</tr>{rows}</table>"
        (self.inbox / "超长表.html").write_text(raw)
        entry, = intake.scan(self.vault, self.inbox)["added"]
        sha = entry["sha256"]
        folder, doc = presentation.evidence_for(self.vault, sha)
        self.assertEqual(progress.summary(self.vault)["intake"]["tables"], 1)
        self.assertEqual((folder / "固定原文.md").read_text().count(header), 1)
        parts = doc["parts"]
        self.assertGreaterEqual(len(parts), 2)
        self.assertEqual(sum(p["text"].count("500台") for p in parts), 2000)
        self.assertTrue(all(p["text"].endswith("\n") for p in parts[:-1]))
        self.policy.touch(mode=0o600)
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
        calls = []

        def fake(instructions, payload, _schema):
            item, = payload["evidence"]
            n = item["n"]
            calls.append((n, "groups" in payload, item["source_context"]))
            context = item["source_context"]
            self.assertIn("source_context", instructions)
            self.assertEqual(context["first_number"], 1)
            self.assertEqual(context["fragment"], n)
            self.assertIn(header, context["table_header"])
            self.assertIn("东区样本", context["table_header"])
            self.assertNotIn("500台", context["table_header"])
            self.assertEqual(item["text"], parts[n-1]["text"])
            if n > 1:
                self.assertNotIn(header, item["text"])
                self.assertTrue(context["before"])
                bogus = dict(start=n, end=n, viewpoints=[{"evidence": [{"number": n, "quote": header}]}])
                self.assertTrue(semantic.viewpoint_quote_issues([bogus], [item]))
            if "groups" in payload:
                return {"passed": True, "issues": []}
            return {"groups": [dict(start=n, end=n, title="试验口径", branch="样本",
                                    argument="本次试验每批500台。", summary="本次试验每批500台。")]}

        with patch.object(semantic.codex, "run_structured", side_effect=fake):
            semantic.process(self.vault, sha, self.policy, preserve_original=True)
        self.assertEqual(len(calls), len(parts) * 2)
        self.assertEqual([row[1] for row in calls], [False, True] * len(parts))
        self.assertEqual([row[2] for row in calls[::2]], [row[2] for row in calls[1::2]])
        self.assertEqual(len(semantic.reviewed_plan(self.vault, sha)["groups"]), len(parts))

    def test_no_punctuation_cut_does_not_bisect_a_signed_amount(self):
        source = "文" * 30_000 + "−12.5%" + "文" * 30_000
        parts = material_text.split_long_parts([dict(kind="paragraph", text=source, locator={"page": 2})])
        self.assertEqual("".join(p["text"] for p in parts), source)
        self.assertTrue(any("−12.5%" in p["text"] for p in parts))
        self.assertEqual([p["locator"]["page"] for p in parts], [2, 2])
