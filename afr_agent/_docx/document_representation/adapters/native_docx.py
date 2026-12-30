"""按 Word 原有段落和布局网格读取。不推测 Word 分页。"""
from importlib.metadata import version

from ....material_tables import MAX_GRID_CELLS, row_label, table_text
from ..domain import DocumentRepresentation, DocumentCoverage, identity
from .native import element


def _offset(row, before):
    attr = "grid_cols_before" if before else "grid_cols_after"
    value = getattr(row, attr, None)
    if value is None:
        # 兼容较早的 python-docx，它未公开缺列属性。
        node = "gridBefore" if before else "gridAfter"
        values = row._tr.xpath(f"./w:trPr/w:{node}/@w:val")
        value = int(values[0]) if values else 0
    if not 0 <= value <= 1024:
        raise ValueError("invalid_grid_offset")
    return value


def _grid(table):
    """每个物理单元格只读取一次，按列跟踪竖向合并的起点。"""
    from docx.table import _Cell

    rows, cells = [], []
    above = {}
    width = 0
    for index, row in enumerate(table.rows):
        values = [""] * _offset(row, True)
        current = {}
        for tc in row._tr.tc_lst:
            column = len(values)
            span = tc.grid_span
            if not 1 <= span <= 1024 or column + span > 1024:
                raise ValueError("invalid_grid_span")
            text = _Cell(tc, table).text
            if tc.vMerge == "continue":
                origin = above.get(column)
                if not origin or span != origin["column_span"] or text.strip():
                    raise ValueError("invalid_vertical_merge")
                origin["row_span"] += 1
                current[column] = origin
                text = origin["text"] if column == 0 and row_label(origin["text"]) else ""
            else:
                cell = dict(row=index, column=column, text=text, row_span=1, column_span=span)
                cells.append(cell)
                if tc.vMerge == "restart":
                    current[column] = cell
            values.append(text)
            values.extend([""] * (span - 1))
        values.extend([""] * _offset(row, False))
        width = max(width, len(values))
        if width * (index + 1) > MAX_GRID_CELLS:
            raise ValueError("large_word_grid")
        rows.append(values)
        above = current
    return table_text(rows), {"rows": len(rows), "columns": width, "cells": cells}


def _table_element(table, number, rep, source, order, warnings):
    from docx.oxml.exceptions import InvalidXmlError
    from docx.table import _Cell

    try:
        content, payload = _grid(table)
    except (ValueError, InvalidXmlError):
        # 无法确认列位时仍保留逐行可读文字，绝不猜测合并值。
        warnings.append(f"第 {number} 张 Word 表格未能还原列位，请核对原件")
        lines = [" | ".join(_Cell(tc, table).text for tc in row._tr.tc_lst) for row in table.rows]
        return element(rep, source, order, "paragraph", "\n".join(lines), table=number)
    return element(rep, source, order, "table", content, table=number, payload=payload)


class NativeDocxAdapter:
    parser_id = "native-docx"
    parser_version = version("python-docx") + "+grid-v2"

    def supports(self, source):
        return source.source_type == "docx"

    def parse(self, source, options):
        from docx.table import Table
        from ...docx_adapter import open_docx

        document, checks = open_docx(source.original_bytes)
        rep = identity()
        items, warnings = [], []
        paragraph = table = 0
        for body in document.iter_inner_content():
            if isinstance(body, Table):
                table += 1
                items.append(_table_element(body, table, rep, source, len(items), warnings))
                continue
            paragraph += 1
            text = body.text
            if text.strip():
                style = body.style.name if body.style else ""
                kind = "paragraph"
                if style == "Title":
                    kind = "title"
                elif style.startswith("Heading"):
                    kind = "heading"
                elif style.startswith("List"):
                    kind = "list"
                items.append(element(rep, source, len(items), kind, text, paragraph=paragraph,
                                     text_start=0, text_end=len(text)))
            for _ in body._p.xpath(".//w:drawing | .//w:pict"):
                items.append(element(rep, source, len(items), "figure", "", paragraph=paragraph,
                                     semantic="not_parsed", payload={"kind": "embedded_docx_visual"}))
        if checks.get("unsupported_structures"):
            warnings.append("unsupported_docx_content")
            warnings.extend("docx_unparsed:" + part for part in checks["unsupported_structures"])
        figures = sum(e.type == "figure" for e in items)
        if figures:
            warnings.append("figure_content_not_parsed")
        if checks.get("embedded_image_count", 0) > figures:
            warnings.append("additional_embedded_media_unlocated")
        coverage = DocumentCoverage(tables_detected=table, tables_parsed=sum(e.type == "table" for e in items),
                                    figures_detected=figures, warnings=warnings)
        return DocumentRepresentation(
            id=rep, source_id=source.source_id, snapshot_id=source.snapshot_id, parser_id=self.parser_id,
            parser_version=self.parser_version, status="partial" if warnings else "ready", elements=items,
            coverage=coverage, warnings=warnings,
        )
