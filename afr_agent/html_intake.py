"""离线网页剪藏。只收录正文与表格，不执行脚本，不读取外部资源。"""
from __future__ import annotations

from html.parser import HTMLParser
import re

from .material_tables import MAX_GRID_CELLS, row_label, table_text
from .material_text import decode_text


# 限制的是合并格展开后的工作量。超限时原始单元格仍按顺序保留。
MAX_COLUMNS = 256
MAX_REPEATED_CHARS = 128_000
_SECTIONS = {"thead", "tbody", "tfoot"}
_CELLS = {"td", "th"}
_SCRIPT_CHARS = {
    "sup": str.maketrans("0123456789+-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾"),
    "sub": str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎"),
}


def _span(raw, *, allow_zero=False):
    raw = str(raw).strip()
    if not re.fullmatch(r"[0-9]{1,5}", raw):
        raise ValueError("合并范围无效")
    value = int(raw)
    if not allow_zero and value == 0:
        raise ValueError("合并范围无效")
    return value


def _expand(rows):
    """HTML 行组各自维护占位。合并标签向下延续，横向占位留空，避免重复计算合计。"""
    grid, spans = [], []
    width = repeated = 0
    occupied = {}
    last_group = None
    for r, (group, cells) in enumerate(rows):
        if group != last_group:
            occupied.clear()
            last_group = group
        occupied = {column: (end, text) for column, (end, text) in occupied.items() if end > r}
        values = {column: text for column, (_, text) in occupied.items()}
        repeated += sum(map(len, values.values()))
        if repeated > MAX_REPEATED_CHARS:
            raise ValueError("合并内容过长")
        col = 0
        for text, down, across, heading in cells:
            while col in values:
                col += 1
            rowspan, colspan = _span(down, allow_zero=True), _span(across)
            if col + colspan > MAX_COLUMNS or rowspan > 65534:
                raise ValueError("合并范围过大")
            if rowspan != 1 or colspan != 1:
                spans.append({"row": r + 1, "column": col + 1, "rowspan": rowspan, "colspan": colspan})
            for position in range(col, col + colspan):
                if position in values:
                    raise ValueError("合并格位置重叠")
                values[position] = text if position == col else ""
                if rowspan != 1:
                    # rowspan=0 只延续至本行组末尾。非表头数值只在原位置记录一次。
                    label = position == col and (heading or col == 0 and row_label(text))
                    occupied[position] = (r + rowspan if rowspan else len(rows), text if label else "")
            col += colspan
        cols = max(values, default=-1) + 1
        width = max(width, cols)
        if width * len(rows) > MAX_GRID_CELLS:
            raise ValueError("表格展开过大")
        grid.append([values.get(column, "") for column in range(cols)])
    return table_text(grid), spans


class _Table:
    def __init__(self):
        self.rows = []
        self.row = None
        self.group = 0
        self.cell = None
        self.caption = []
        self.in_caption = False
        self.raw = []
        self.depth = 1
        self.problem = ""

    def end_cell(self):
        if self.cell is not None:
            buf, down, across, heading = self.cell
            self.row.append((" ".join("".join(buf).split()), down, across, heading))
            self.cell = None

    def end_row(self):
        self.end_cell()
        if self.row is not None:
            self.rows.append((self.group, self.row))
            self.row = None

    def start(self, tag, attrs):
        if tag == "table":
            self.depth += 1
            self.problem = "嵌套表格"
        if tag in _CELLS or tag in _SECTIONS or tag in {"caption", "tr", "br", "p", "div"}:
            self.raw.append("\n" if tag == "tr" else " ")
        if self.depth > 1:
            return
        if tag in _SECTIONS or tag == "tr":
            self.end_row()
            self.in_caption = False
            if tag == "tr":
                self.row = []
            else:
                self.group += 1
        elif tag == "caption":
            self.in_caption = True
        elif tag in _CELLS:
            self.end_cell()
            self.in_caption = False
            if self.row is None:
                self.row = []
            attrs = dict(attrs)
            self.cell = [], attrs.get("rowspan", 1), attrs.get("colspan", 1), tag == "th"
        elif self.cell is not None and tag in {"br", "p", "div", "li"}:
            self.cell[0].append(" ")

    def end(self, tag):
        if tag == "table":
            self.depth -= 1
            return
        if self.depth > 1:
            return
        if tag in _CELLS:
            self.end_cell()
        elif tag == "tr" or tag in _SECTIONS:
            self.end_row()
            if tag in _SECTIONS:
                self.group += 1
        elif tag == "caption":
            self.in_caption = False

    def text(self, data):
        self.raw.append(data)
        if self.depth > 1:
            return
        if self.in_caption:
            self.caption.append(data)
        elif self.cell is not None:
            self.cell[0].append(data)
        elif data.strip():
            self.problem = "文字位于单元格之外"

    def finish(self):
        self.end_row()
        if not self.problem:
            try:
                body, spans = _expand(self.rows)
                caption = " ".join("".join(self.caption).split())
                return "\n".join(filter(None, [caption, body])), spans, ""
            except ValueError as exc:
                self.problem = str(exc)
        lines = [" ".join(line.split()) for line in "".join(self.raw).splitlines()]
        return "\n".join(filter(None, lines)), [], self.problem


class _Parser(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "object"}
    HEADINGS = {f"h{i}": i for i in range(1, 7)}
    BLOCKS = {"p", "li", "blockquote", "pre", "dt", "dd", "div", "section", "article",
              "header", "aside", "figcaption", "footer", "hr", "main"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = []
        self.in_title = False
        self.title = []
        self.heading = 0
        self.table = None
        self.table_no = 0
        self.script_style = []
        self.graphic_no = 0
        self.block = []
        self.parts = []
        self.gaps = []

    def emit(self, kind, text, **locator):
        if text:
            self.parts.append(dict(kind=kind, text=text, locator={"html_block": len(self.parts) + 1, **locator}))

    def flush(self):
        if self.block:
            lines = [" ".join(line.split()) for line in "".join(self.block).splitlines()]
            text = "\n".join(filter(None, lines))
            if self.heading and text:
                self.emit("heading", f"{'#' * self.heading} {text}")
            else:
                self.emit("paragraph", text)
            self.block.clear()
        self.heading = 0

    def emit_table(self):
        text, spans, problem = self.table.finish()
        if problem:
            self.gaps.append(f"第 {self.table_no} 张表{problem}，已按顺序保留文字，请核对原件列位")
        locator = {"html_table": self.table_no}
        if spans:
            locator["spans"] = spans
        self.emit("paragraph" if problem else "table", text, **locator)
        self.table = None

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            if tag in {"svg", "object", "iframe"} and not self.skip:
                self.graphic_no += 1
                self.gaps.append(f"第 {self.graphic_no} 个嵌入对象未读取，请核对原件")
            self.skip.append(tag)
        elif self.skip:
            return
        elif tag in _SCRIPT_CHARS:
            self.script_style.append(tag)
        elif self.table is not None:
            self.table.start(tag, attrs)
        elif tag == "title":
            self.in_title = True
        elif tag == "table":
            self.flush()
            self.table_no += 1
            self.table = _Table()
        elif tag in self.HEADINGS or tag in self.BLOCKS:
            self.flush()
            self.heading = self.HEADINGS.get(tag, 0)
        elif tag == "br":
            self.block.append("\n")

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
        elif tag in _SCRIPT_CHARS:
            if self.script_style and self.script_style[-1] == tag:
                self.script_style.pop()
        elif self.table is not None:
            self.table.end(tag)
            if not self.table.depth:
                self.emit_table()
        elif tag == "title":
            self.in_title = False
        elif tag in self.HEADINGS or tag in self.BLOCKS:
            self.flush()

    def handle_data(self, data):
        if self.skip or not data:
            return
        if self.script_style:
            data = data.translate(_SCRIPT_CHARS[self.script_style[-1]])
        if self.in_title:
            self.title.append(data)
        elif self.table is not None:
            self.table.text(data)
        else:
            self.block.append(data)

    def finish(self):
        if self.table is not None:
            self.table.problem = "未闭合"
            self.emit_table()
        self.flush()
        title = " ".join("".join(self.title).split())
        if title and not any(p["kind"] == "heading" and p["text"].startswith("# ") for p in self.parts[:3]):
            self.parts.insert(0, dict(kind="heading", text=f"# {title}", locator={"html_block": 0}))
        return self.parts, self.gaps


def extract_html(data):
    source, gaps = decode_text(data)
    parser = _Parser()
    parser.feed(source)
    parser.close()
    parts, warnings = parser.finish()
    return parts, gaps + warnings
