"""本地投放、证据冻结与可重试的首次发布。"""
import contextlib
from collections import defaultdict
import ctypes
from datetime import date, datetime
import errno
import hashlib
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import posixpath
import re
import sqlite3
import stat
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from zoneinfo import ZoneInfo

from .library import RequestError
from .filing import classify_article, is_generic_title
from . import locations, material_quality, storage

SUPPORTED = {".docx", ".pdf", ".md", ".txt", ".html", ".htm", ".pptx"}
MAX_BYTES = 100 * 1024 * 1024
SHANGHAI = ZoneInfo("Asia/Shanghai")
_DATED_STEM = re.compile(r"(\d{8}|\d{4}-\d{2}-\d{2}|\d{4}年\d{2}月\d{2}日)"
                         r"(?:-(\d{2,})|[（(](\d+)[）)])?")


def source_day(modified_ns):
    return datetime.fromtimestamp(modified_ns // 1_000_000_000, SHANGHAI).date()


def digest(data):
    return hashlib.sha256(data).hexdigest()


@contextlib.contextmanager
def _stable_file(path, dir_fd):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags, dir_fd=dir_fd), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_BYTES:
            raise RequestError("unsupported_file")
        yield stream, before.st_size
        after = os.fstat(stream.fileno())
        if stream.tell() != before.st_size or _file_stamp(before) != _file_stamp(after):
            raise RequestError("file_in_progress")


def source_bytes(path, *, dir_fd=None):
    with _stable_file(path, dir_fd) as (stream, size):
        return stream.read(size + 1)


def source_digest(path, *, dir_fd=None):
    """只需核验字节时逐块读取。即使文件持续变大也不读过初始长度加一。"""
    with _stable_file(path, dir_fd) as (stream, size):
        result = hashlib.sha256()
        remaining = size + 1
        while remaining and (chunk := stream.read(min(remaining, 256 * 1024))):
            result.update(chunk)
            remaining -= len(chunk)
        return result.hexdigest()


def private_json(path, limit, *, mode=None):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o077
                or (mode is not None and stat.S_IMODE(metadata.st_mode) != mode)):
            raise ValueError("private_file_required")
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("file_too_large")
        return json.loads(raw)


def frozen(db, sha):
    if not db:
        return None
    # 只接受指向同一字节版本原件的旧解析记录。
    with contextlib.closing(storage.connect(db, readonly=True)) as conn:
        row = conn.execute("""
            SELECT r.payload_json FROM document_representations r
            JOIN evidence_snapshots s ON s.id=r.snapshot_id AND s.source_id=r.source_id
            WHERE EXISTS (SELECT 1 FROM json_each(s.artifact_manifest_json) a
              WHERE json_extract(a.value,'$.object_sha256')=?)
            ORDER BY r.created_at DESC LIMIT 1""", (sha,)).fetchone()
    return json.loads(row[0]) if row else None


def _format_markdown_table(rows):
    cleaned = []
    for row in rows or ():
        if not isinstance(row, (list, tuple)):
            continue
        cells = [" ".join((str(cell) if cell is not None else "").replace("|", "｜").split()) for cell in row]
        if any(cells):
            cleaned.append(cells)
    if len(cleaned) < 2:
        return ""
    width = max(len(row) for row in cleaned)
    if width < 2:
        return ""
    normalized = [row + [""] * (width - len(row)) for row in cleaned]
    header = "| " + " | ".join(normalized[0]) + " |"
    divider = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = ["| " + " | ".join(row) + " |" for row in normalized[1:]]
    return "\n".join([header, divider, *body])


def _inside_any_bbox(bbox, boxes):
    cx = (bbox[0] + bbox[2]) / 2.0
    cy = (bbox[1] + bbox[3]) / 2.0
    for bx0, by0, bx1, by1 in boxes:
        if bx0 - 2 <= cx <= bx1 + 2 and by0 - 2 <= cy <= by1 + 2:
            return True
    return False


def _order_pdf_blocks(items, page_width):
    """双栏 PDF 按先左栏再右栏排序，跨栏标题与表格按纵向位置作为分带锚点。"""
    if len(items) < 4 or not page_width or page_width <= 0:
        return sorted(items, key=lambda item: (round(item[1], 1), round(item[0], 1)))
    mid = page_width / 2.0
    left_limit = page_width * 0.53
    right_limit = page_width * 0.47
    left_count = sum(1 for item in items if item[2] <= left_limit)
    right_count = sum(1 for item in items if item[0] >= right_limit)
    if left_count < 2 or right_count < 2 or (left_count + right_count) < len(items) * 0.6:
        return sorted(items, key=lambda item: (round(item[1], 1), round(item[0], 1)))

    spanning = sorted(
        [item for item in items if item[2] > left_limit and item[0] < right_limit],
        key=lambda item: (round(item[1], 1), round(item[0], 1)),
    )
    columnar = [item for item in items if item[2] <= left_limit or item[0] >= right_limit]

    def sort_band(band):
        left = sorted([it for it in band if (it[0] + it[2]) / 2.0 < mid],
                      key=lambda item: (round(item[1], 1), round(item[0], 1)))
        right = sorted([it for it in band if (it[0] + it[2]) / 2.0 >= mid],
                       key=lambda item: (round(item[1], 1), round(item[0], 1)))
        return [*left, *right]

    ordered = []
    lower_y = float("-inf")
    for span in spanning:
        band = [it for it in columnar if lower_y <= it[1] < span[1]]
        ordered.extend(sort_band(band))
        ordered.append(span)
        lower_y = span[1]
    tail = [it for it in columnar if it[1] >= lower_y]
    ordered.extend(sort_band(tail))
    return ordered


class _HtmlUnitParser(HTMLParser):
    """纯标准库 HTML 文本与表格提取器：剔除脚本样式，保留标题、段落与 Markdown 表格。"""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "iframe", "object"})
    _HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
    _BLOCK_TAGS = frozenset({"p", "li", "blockquote", "pre", "dt", "dd", "div", "section", "article", "header", "aside", "figcaption"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.in_title = False
        self.title_buf = []
        self.heading_level = 0
        self.heading_buf = []
        self.in_table = False
        self.table_rows = []
        self.current_row = None
        self.current_cell = None
        self.block_buf = []
        self.parts = []
        self._seq = 0

    def _clean(self, buf):
        return re.sub(r"[ \t\r\f\v]+", " ", "".join(buf)).strip()

    def _flush_block(self):
        if not self.block_buf:
            return
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in "".join(self.block_buf).splitlines()]
        text = "\n".join(ln for ln in lines if ln).strip()
        self.block_buf.clear()
        if text:
            self._seq += 1
            self.parts.append(dict(kind="paragraph", text=text, locator={"html_block": self._seq}))

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if t == "title":
            self.in_title = True
            return
        if t in self._HEADING_TAGS and not self.in_table:
            self._flush_block()
            self.heading_level = self._HEADING_TAGS[t]
            self.heading_buf.clear()
            return
        if t == "table":
            self._flush_block()
            self.in_table = True
            self.table_rows = []
            return
        if self.in_table:
            if t == "tr":
                self.current_row = []
            elif t in ("td", "th"):
                if self.current_row is None:
                    self.current_row = []
                self.current_cell = []
            elif t == "br" and self.current_cell is not None:
                self.current_cell.append(" ")
            return
        if t == "br":
            self.block_buf.append("\n")
        elif t in self._BLOCK_TAGS:
            self._flush_block()

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if t == "title":
            self.in_title = False
            return
        if t in self._HEADING_TAGS and self.heading_level and not self.in_table:
            txt = self._clean(self.heading_buf)
            lvl = self.heading_level
            self.heading_level = 0
            self.heading_buf.clear()
            if txt:
                self._seq += 1
                self.parts.append(dict(kind="heading", text=f"{'#' * lvl} {txt}", locator={"html_block": self._seq}))
            return
        if self.in_table:
            if t in ("td", "th") and self.current_cell is not None:
                if self.current_row is not None:
                    self.current_row.append(self._clean(self.current_cell))
                self.current_cell = None
            elif t == "tr" and self.current_row is not None:
                if any(c for c in self.current_row):
                    self.table_rows.append(self.current_row)
                self.current_row = None
            elif t == "table":
                self.in_table = False
                md = _format_markdown_table(self.table_rows)
                self.table_rows = []
                if md:
                    self._seq += 1
                    self.parts.append(dict(kind="table", text=md, locator={"html_block": self._seq}))
            return
        if t in self._BLOCK_TAGS:
            self._flush_block()

    def handle_data(self, data):
        if self.skip_depth or not data:
            return
        if self.in_title:
            self.title_buf.append(data)
        elif self.heading_level:
            self.heading_buf.append(data)
        elif self.in_table and self.current_cell is not None:
            self.current_cell.append(data)
        elif not self.in_table:
            self.block_buf.append(data)

    def finalize(self):
        self._flush_block()
        title = self._clean(self.title_buf)
        if title:
            has_top_h1 = any(p["kind"] == "heading" and p["text"].startswith("# ") for p in self.parts[:3])
            if not has_top_h1:
                self.parts.insert(0, dict(kind="heading", text=f"# {title}", locator={"html_block": 0}))
        return self.parts


def _extract_html_parts(data):
    for enc in ("utf-8-sig", "gb18030"):
        try:
            html_text = data.decode(enc)
            break
        except UnicodeDecodeError:
            html_text = None
    if html_text is None:
        html_text = data.decode("utf-8", errors="replace")
    parser = _HtmlUnitParser()
    parser.feed(html_text)
    parser.close()
    return parser.finalize()


_PPTX_NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_PPTX_MAX_XML_BYTES = 25 * 1024 * 1024
_PPTX_MAX_ENTRY_BYTES = 4 * 1024 * 1024
_PPTX_MAX_SLIDES = 500


def _pptx_safe_target(base_dir, target):
    """规范化 PPTX 关系目标路径并严格限制在 ppt/ 包内，防路径穿越。"""
    raw = str(target or "").replace("\\", "/").strip()
    if not raw or raw.startswith(("http://", "https://", "file:", "//")):
        return None
    joined = raw.lstrip("/") if raw.startswith("/") else f"{base_dir.rstrip('/')}/{raw}"
    norm = posixpath.normpath(joined)
    if norm.startswith("/") or norm.startswith("..") or not norm.startswith("ppt/"):
        return None
    return norm


def _pptx_read_xml_bounded(archive, name, budget):
    """有界读取 PPTX 内单个 XML 条目，防御 ZIP 压缩炸弹与伪造解压长度。"""
    try:
        info = archive.getinfo(name)
    except KeyError:
        raise RequestError("unsupported_file") from None
    cap = min(_PPTX_MAX_ENTRY_BYTES, budget[0])
    if info.file_size > _PPTX_MAX_ENTRY_BYTES or info.file_size > budget[0] or cap <= 0:
        raise RequestError("unsupported_file")
    with archive.open(info, "r") as stream:
        raw = stream.read(cap + 1)
    if len(raw) > cap:
        raise RequestError("unsupported_file")
    budget[0] -= len(raw)
    return raw


def _pptx_slide_order(archive, names, budget):
    """依据 presentation.xml 及其关系文件恢复真实幻灯片顺序，缺失时按 slide 编号兜底。"""
    ordered = []
    if "ppt/presentation.xml" in names and "ppt/_rels/presentation.xml.rels" in names:
        try:
            rels_root = ET.fromstring(_pptx_read_xml_bounded(archive, "ppt/_rels/presentation.xml.rels", budget))
            rel_map = {}
            for rel in rels_root.findall(f"{{{_REL_NS}}}Relationship"):
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    norm = _pptx_safe_target("ppt", target)
                    if norm:
                        rel_map[rid] = norm
            pres_root = ET.fromstring(_pptx_read_xml_bounded(archive, "ppt/presentation.xml", budget))
            rid_attr = f"{{{_PPTX_NS['r']}}}id"
            for sld in pres_root.findall(".//p:sldIdLst/p:sldId", _PPTX_NS):
                target = rel_map.get(sld.attrib.get(rid_attr, ""))
                if target in names and target not in ordered:
                    ordered.append(target)
        except (ET.ParseError, KeyError, ValueError):
            ordered = []
    if not ordered:
        slides = [n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
        slides.sort(key=lambda n: int(re.search(r"slide(\d+)\.xml$", n).group(1)))
        ordered = slides
    if len(ordered) > _PPTX_MAX_SLIDES:
        raise RequestError("unsupported_file")
    return ordered


def _pptx_notes_target(archive, slide_name, names, budget):
    base = Path(slide_name).name
    rels_name = f"ppt/slides/_rels/{base}.rels"
    if rels_name not in names:
        return None
    try:
        root = ET.fromstring(_pptx_read_xml_bounded(archive, rels_name, budget))
    except (ET.ParseError, KeyError):
        return None
    for rel in root.findall(f"{{{_REL_NS}}}Relationship"):
        if "notesSlide" in (rel.attrib.get("Type") or ""):
            resolved = _pptx_safe_target("ppt/slides", rel.attrib.get("Target") or "")
            if resolved and resolved in names:
                return resolved
    return None


def _pptx_paragraph_text(p_elem):
    chunks = []
    for elem in p_elem.iter():
        tag = elem.tag
        if tag.endswith("}t") and elem.text:
            chunks.append(elem.text)
        elif tag.endswith("}br"):
            chunks.append("\n")
        elif tag.endswith("}tab"):
            chunks.append(" ")
    text = "".join(chunks)
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _extract_pptx_parts(data):
    """纯标准库解析 PPTX：按展示顺序提取每页标题、文本框段落、Markdown 表格及演讲者备注。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError):
        raise RequestError("unsupported_file") from None
    parts, gaps = [], []
    with zf as archive:
        names = set(archive.namelist())
        budget = [_PPTX_MAX_XML_BYTES]
        slides = _pptx_slide_order(archive, names, budget)
        if not slides:
            raise RequestError("unsupported_file")
        for slide_idx, slide_name in enumerate(slides, 1):
            try:
                root = ET.fromstring(_pptx_read_xml_bounded(archive, slide_name, budget))
            except (ET.ParseError, KeyError):
                gaps.append(f"第 {slide_idx} 页 XML 解析失败")
                continue
            slide_parts = []
            block_seq = 0
            # 1. 遍历页面内普通形状（标题与文本）和图形框架（表格）
            for node in root.findall(".//p:spTree/*", _PPTX_NS):
                local = node.tag.rsplit("}", 1)[-1]
                if local == "sp":
                    ph = node.find(".//p:nvSpPr/p:nvPr/p:ph", _PPTX_NS)
                    ph_type = (ph.attrib.get("type") or "").lower() if ph is not None else ""
                    if ph_type in {"sldnum", "dt", "ftr", "hdr"}:
                        continue
                    paras = [
                        txt for txt in (_pptx_paragraph_text(p) for p in node.findall(".//p:txBody/a:p", _PPTX_NS))
                        if txt
                    ]
                    if not paras:
                        continue
                    joined = "\n".join(paras)
                    block_seq += 1
                    if ph_type in {"title", "ctrtitle"}:
                        slide_parts.append(dict(
                            kind="heading",
                            text=f"## 第 {slide_idx} 页：{joined.splitlines()[0]}",
                            locator={"slide": slide_idx, "block": block_seq},
                        ))
                        if len(paras) > 1:
                            block_seq += 1
                            slide_parts.append(dict(
                                kind="paragraph",
                                text="\n".join(paras[1:]),
                                locator={"slide": slide_idx, "block": block_seq},
                            ))
                    else:
                        slide_parts.append(dict(
                            kind="paragraph",
                            text=joined,
                            locator={"slide": slide_idx, "block": block_seq},
                        ))
                elif local == "graphicFrame":
                    for tbl in node.findall(".//a:tbl", _PPTX_NS):
                        rows = []
                        for tr in tbl.findall("./a:tr", _PPTX_NS):
                            cells = []
                            for tc in tr.findall("./a:tc", _PPTX_NS):
                                cell_lines = [
                                    txt for txt in (_pptx_paragraph_text(p) for p in tc.findall(".//a:p", _PPTX_NS))
                                    if txt
                                ]
                                cells.append(" ".join(cell_lines))
                            if any(cells):
                                rows.append(cells)
                        md = _format_markdown_table(rows)
                        if md:
                            block_seq += 1
                            slide_parts.append(dict(
                                kind="table",
                                text=md,
                                locator={"slide": slide_idx, "block": block_seq},
                            ))
                elif local == "grpSp":
                    # 组合图形中的文字（常见于流程图与产业结构图解）
                    grp_lines = []
                    for p in node.findall(".//a:p", _PPTX_NS):
                        txt = _pptx_paragraph_text(p)
                        if txt and txt not in grp_lines:
                            grp_lines.append(txt)
                    if grp_lines:
                        block_seq += 1
                        slide_parts.append(dict(
                            kind="paragraph",
                            text="\n".join(grp_lines),
                            locator={"slide": slide_idx, "block": block_seq},
                        ))

            # 2. 提取演讲者备注
            notes_target = _pptx_notes_target(archive, slide_name, names, budget)
            if notes_target:
                try:
                    nroot = ET.fromstring(_pptx_read_xml_bounded(archive, notes_target, budget))
                    note_lines = []
                    for sp in nroot.findall(".//p:spTree/p:sp", _PPTX_NS):
                        ph = sp.find(".//p:nvSpPr/p:nvPr/p:ph", _PPTX_NS)
                        ph_type = (ph.attrib.get("type") or "").lower() if ph is not None else ""
                        if ph_type in {"sldnum", "sldimg", "dt", "ftr", "hdr"}:
                            continue
                        for p in sp.findall(".//p:txBody/a:p", _PPTX_NS):
                            txt = _pptx_paragraph_text(p)
                            if txt and not re.fullmatch(r"\d+", txt):
                                note_lines.append(txt)
                    if note_lines:
                        block_seq += 1
                        slide_parts.append(dict(
                            kind="paragraph",
                            text="【演讲备注】" + "\n".join(note_lines),
                            locator={"slide": slide_idx, "block": block_seq, "notes": True},
                        ))
                except (ET.ParseError, KeyError):
                    pass

            if slide_parts:
                if slide_parts[0]["kind"] != "heading":
                    slide_parts.insert(0, dict(
                        kind="heading",
                        text=f"## 第 {slide_idx} 页",
                        locator={"slide": slide_idx, "block": 0},
                    ))
                parts.extend(slide_parts)
            else:
                gaps.append(f"第 {slide_idx} 页无可读文字（可能为纯图页）")
    gaps.append("已提取 PPTX 幻灯片文字、表格与演讲备注，纯图版面仍可回看原件")
    return parts, gaps


def units(path, data, sha, db):
    rep = frozen(db, sha)
    if not rep and path.suffix.lower() == ".docx":
        from ._docx.document_representation.adapters.native_docx import NativeDocxAdapter
        from ._docx.document_representation.domain import ParserInput, ParseOptions
        source = ParserInput(sha, sha, "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", path.name, "", data)
        rep = NativeDocxAdapter().parse(source, ParseOptions()).model_dump()
        # 新文档定位由固定原件和原序确定，崩溃后的重新提取应产生相同引用。
        for number, element in enumerate(rep["elements"], 1):
            element["id"] = f"{sha}:e{number}"
    if rep:
        parts = [dict(kind=e["type"], text=e["content"], locator=e["locator"], element=e["id"])
                 for e in rep["elements"] if e["content"].strip()]
        return parts, rep["warnings"], rep["source_id"], rep["snapshot_id"]
    parts, gaps = [], []
    if path.suffix.lower() == ".pdf":
        import pymupdf
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            if doc.needs_pass:
                raise RequestError("encrypted_pdf")
            for n, page in enumerate(doc, 1):
                page_items = []
                table_boxes = []
                find_tables = getattr(page, "find_tables", None)
                if callable(find_tables):
                    try:
                        found = find_tables()
                        tables = getattr(found, "tables", None) or ()
                    except Exception:
                        tables = ()
                    for table in tables:
                        try:
                            md = _format_markdown_table(table.extract())
                            bbox = list(table.bbox)
                        except Exception:
                            continue
                        if md and len(bbox) == 4:
                            table_boxes.append(bbox)
                            page_items.append((bbox[0], bbox[1], bbox[2], bbox[3], "table", md,
                                               {"page": n, "bbox": bbox}))
                blocks = page.get_text("blocks", sort=True)
                for b in blocks:
                    if b[6] != 0 or not b[4].strip():
                        continue
                    bbox = list(b[:4])
                    if table_boxes and _inside_any_bbox(bbox, table_boxes):
                        continue
                    page_items.append((bbox[0], bbox[1], bbox[2], bbox[3], "paragraph", b[4].strip(),
                                       {"page": n, "bbox": bbox}))
                page_width = getattr(getattr(page, "rect", None), "width", 0) or 0
                ordered = _order_pdf_blocks(page_items, page_width)
                parts.extend(dict(kind=item[4], text=item[5], locator=item[6]) for item in ordered)
                if not ordered:
                    gaps.append(f"第 {n} 页需要 OCR")
            gaps.append("仅提取 PDF 文字，图表与版面仍需核对")
    elif path.suffix.lower() in {".html", ".htm"}:
        parts = _extract_html_parts(data)
    elif path.suffix.lower() == ".pptx":
        parts, gaps = _extract_pptx_parts(data)
    else:
        text = data.decode("utf-8-sig")
        offset = 0
        paragraph = None
        for line in text.splitlines(keepends=True):
            raw = line.rstrip("\r\n")
            heading = re.match(r"^ {0,3}#{1,6}[ \t]+", raw)
            if paragraph is not None and (heading or not raw.strip()):
                parts.append(dict(kind="paragraph", text=text[paragraph:offset].rstrip("\r\n"), locator={"offset": paragraph}))
                paragraph = None
            if heading:
                parts.append(dict(kind="heading", text=raw, locator={"offset": offset}))
            elif raw.strip() and paragraph is None:
                paragraph = offset
            offset += len(line)
        if paragraph is not None:
            parts.append(dict(kind="paragraph", text=text[paragraph:].rstrip("\r\n"), locator={"offset": paragraph}))
    return parts, gaps, sha, sha


_MARKDOWN_ESCAPE = re.compile(r'([\\`*_{}\[\]()#+!|^~=\->$])')


def plain(value):
    # 原文另存原件。阅读页使用文字显示，禁用材料自带的嵌入、HTML 和外链。
    # 关闭 quote 转义避免英文撇号先变成 &#x27; 再被转成 &\#x27;。
    import html
    return _MARKDOWN_ESCAPE.sub(r'\\\1', html.escape(value, quote=False))


def legacy_plain(value):
    # 兼容既有历史库中使用 html.escape(quote=True) 落盘的旧文章校验。
    import html
    return _MARKDOWN_ESCAPE.sub(r'\\\1', html.escape(value, quote=True))


def safe_name(title):
    cleaned = re.sub(r'[\x00-\x1f\[\]#^|/\\:*?"<>]', " ", title).strip(" .")
    # 同时为版本后缀与文件扩展名留出空间。
    return cleaned[:65].encode()[:180].decode(errors="ignore").strip() or "研报"


def inside(root, relative):
    """只接受库内路径。逐级 lstat，不跟随库内任何软链接，包括指向库内的链接。"""
    target = root / relative
    try:
        parts = target.relative_to(root).parts
    except ValueError:
        raise RequestError("invalid_path") from None
    if ".." in parts or any("\x00" in part for part in parts):
        raise RequestError("invalid_path")
    prefix = os.fspath(root)
    for part in parts:
        prefix = os.path.join(prefix, part)
        try:
            info = os.lstat(prefix)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode):
            raise RequestError("invalid_path")
    return target


def exclusive_json(path, obj):
    # 同一文件系统中原子发布；已存在的版本与用户修改永不被覆盖。
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
        tmp = Path(f.name)
        try:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.link(tmp, path)
    finally:
        tmp.unlink()


def initial_files(evidence, original):
    relative = evidence["folder"]
    suffix = evidence["suffix"]
    parts = evidence["parts"]
    gaps = evidence["gaps"]
    text = [f"# {plain(evidence['title'])}", f"[[{relative}/原件{suffix}|打开原件]]",
            "读取范围　" + "、".join(map(plain, gaps)) if gaps else "已提取可读文字"]
    for i, unit in enumerate(parts, 1):
        page = unit["locator"].get("page")
        line = f"[[{relative}/原件.pdf#page={page}|原件第 {page} 页]]" if page and suffix == ".pdf" else ""
        text.extend([f"## 第 {i} 段", plain(unit["text"]), f"^e{i}", line])
    return {
        "原件" + suffix: original,
        "固定原文.md": "\n\n".join(text).encode(),
        "证据索引.json": json.dumps(evidence, ensure_ascii=False).encode(),
    }


def publish_first(conn, vault, path, data, sha, legacy, receipt, moved):
    if receipt:
        evidence = json.loads(zlib.decompress(receipt[0]))
        relative = locations.resolve(evidence["folder"], moved)
    else:
        parts, gaps, source_id, snapshot_id = units(path, data, sha, legacy)
        if not parts:
            gaps = list(gaps) + ["没有可读文字，原件可打开"]
        title, domain = classify_article(path.stem, parts)
        relative = locations.archive_folder(domain, f"{safe_name(title)} · {sha[:16]}")
        evidence = dict(version=1, sha256=sha, title=title, source_id=source_id, snapshot_id=snapshot_id,
                        gaps=gaps, parts=parts, folder=relative, suffix=path.suffix.lower())
    target = inside(vault, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    outputs = initial_files(evidence, data)
    reading = outputs["固定原文.md"]
    if relative != evidence["folder"]:
        outputs["固定原文.md"] = locations.rewrite(reading.decode(), moved).encode()
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".afr-") as stage:
        out = Path(stage)
        for name, content in outputs.items():
            (out / name).write_bytes(content)
        if not target.exists():
            out.rename(target)
        else:
            for name, content in outputs.items():
                saved = inside(vault, relative + "/" + name)
                if not saved.exists():
                    os.link(out / name, saved)
                elif digest(source_bytes(saved)) != digest(content):
                    raise RequestError("evidence_changed")
    encoded = outputs["证据索引.json"]
    conn.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?,?,?)",
                 (sha, zlib.compress(encoded), digest(encoded), digest(reading), bool(evidence["parts"])))
    material_quality.record(conn, evidence)
    return relative


def initial_state(conn, vault, sha, folder, receipt, moved):
    if not receipt:
        return "missing"
    folder = locations.resolve(folder, moved)
    original_folder = folder
    if folder in moved.values():
        original_folder = json.loads(zlib.decompress(receipt[0]))["folder"]
        if locations.resolve(original_folder, moved) != folder:
            raise RequestError("version_conflict")
    for name, expected in (("证据索引.json", receipt[1]), ("固定原文.md", receipt[2])):
        path = inside(vault, folder + "/" + name)
        if not path.is_file():
            return "missing"
        if name == "固定原文.md" and original_folder != folder:
            text = source_bytes(path).decode()
            mapping = {original_folder: folder}
            normalized = locations.rewrite(text, mapping, reverse=True)
            if locations.rewrite(normalized, mapping) != text:
                raise RequestError("evidence_changed")
            actual = digest(normalized.encode())
        else:
            actual = remember(conn, path)
        if actual != expected:
            raise RequestError("evidence_changed")
    files = list(inside(vault, folder).glob("原件.*"))
    if not files:
        return "missing"
    if len(files) != 1 or remember(conn, inside(vault, str(files[0].relative_to(vault)))) != sha:
        raise RequestError("evidence_changed")
    return "ready"


def library_originals(vault, moved=None):
    manifest = inside(vault, ".afr/legacy-import-manifest.json")
    if not manifest.exists():
        manifest = inside(vault, "资料导入清单.json")
        if not manifest.exists():
            return
    if moved is None:
        moved = locations.load(vault)
    rows = json.loads(manifest.read_text())
    if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("originals"), list)
            and all(isinstance(name, str) for name in row["originals"]) for row in rows):
        raise RequestError("invalid_manifest")
    for row in rows:
        for original in row["originals"]:
            yield inside(vault, locations.resolve(original, moved))


def _known_originals(conn, vault, moved, prior, observations):
    """旧版清单中每份原件都核对元数据，只为有变化的原件查询回执或重读字节。"""
    previous = prior.get("originals") if prior is not None else None
    paths = previous if previous is not None else library_originals(vault, moved)
    current = {}
    versions = set()
    for original in paths:
        try:
            info = os.stat(original, follow_symlinks=False)
        except FileNotFoundError:
            current[original] = (None, None)
            continue
        stamp = _file_stamp(info)
        if previous and previous[original][0] == stamp:
            sha = previous[original][1]
        else:
            # 首次解析清单时 library_originals 已核对边界。缓存路径变动后需重做整条路径检查。
            if previous is not None:
                inside(vault, original.relative_to(vault))
            sha = remember(conn, original) if stat.S_ISREG(info.st_mode) else None
        current[original] = (stamp, sha)
        if sha is not None:
            versions.add(sha)
    if observations is not None:
        observations["originals"] = current
        observations["legacy_files"] = [(p, metadata) for p, (metadata, _) in current.items()]
    return versions


def raise_walk_error(error):
    raise error


def inbox_files(inbox, *, strict=False):
    for parent, dirs, names in os.walk(inbox, onerror=raise_walk_error if strict else None):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not Path(parent, d).is_symlink())
        for name in sorted(names):
            path = Path(parent, name)
            if name.startswith((".", "~$")) or path.is_symlink():
                continue
            if strict:
                regular = stat.S_ISREG(path.lstat().st_mode)
            else:
                regular = path.is_file()
            if regular:
                yield path


def check_intake_roots(vault, inbox):
    if not vault.is_dir() or not inbox.is_dir() or vault == inbox or vault in inbox.parents or inbox in vault.parents:
        raise RequestError("invalid_path")


class InboxChanged(RequestError):
    pass


def inbox_identity(inbox, metadata=None):
    st = inbox.stat() if metadata is None else metadata
    return [str(inbox.resolve()), st.st_dev, st.st_ino]


def check_inbox_identity(inbox, expected):
    if expected is None:
        return
    try:
        current = inbox_identity(inbox)
    except OSError as exc:
        raise InboxChanged("inbox_changed") from exc
    if current != expected:
        raise InboxChanged("inbox_changed")


@contextlib.contextmanager
def open_inbox(inbox, expected):
    check_inbox_identity(inbox, expected)
    try:
        fd = os.open(inbox, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if expected is not None:
            raise InboxChanged("inbox_changed") from exc
        raise
    try:
        if expected is not None and inbox_identity(inbox, os.fstat(fd)) != expected:
            raise InboxChanged("inbox_changed")
        yield fd
        check_inbox_identity(inbox, expected)
    finally:
        os.close(fd)


def open_inbox_files(inbox, fd, *, observations=None, errors=None):
    """枚举前记录目录签名。列举期间新到的文件即使错过本轮，下轮也一定重新检查。"""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(directory, parent):
        before = _file_stamp(os.fstat(parent))
        if observations is not None:
            observations["dirs"][directory] = before
        children, names = [], []
        with os.scandir(parent) as entries:
            for entry in entries:
                if entry.name.startswith(".") or entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    children.append((entry.name, entry.inode()))
                elif not entry.name.startswith("~$"):
                    names.append(entry.name)
        for name in sorted(names):
            yield directory / name, parent
        for name, inode in sorted(children):
            try:
                child = os.open(name, flags, dir_fd=parent)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP) and errors is not None:
                    errors.append(dict(file=str((directory / name).relative_to(inbox)), error="directory_unreadable"))
                if observations is not None:
                    observations["unstable"] = True
                continue
            try:
                if os.fstat(child).st_ino == inode:
                    yield from walk(directory / name, child)
                elif observations is not None:
                    observations["unstable"] = True
            finally:
                os.close(child)
        if observations is not None and _file_stamp(os.fstat(parent)) != before:
            observations["unstable"] = True

    # 日期命名和实际扫描会连续列举同一目录，独立描述符避免共享目录游标。
    root = os.open(".", flags, dir_fd=fd)
    try:
        yield from walk(inbox, root)
    finally:
        os.close(root)


def _rename_exclusive(source, target, dir_fd):
    # Python 的 rename 会覆盖同名文件。macOS 和 Linux 都提供原子不覆盖移动。
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flags = libc.renameatx_np, 0x00000004  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename, flags = libc.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(dir_fd, os.fsencode(source), dir_fd, os.fsencode(target), flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def dated_names(inbox, inbox_fd):
    """同目录同日按修改时间编号，已定下的日期与序号继续占位。"""
    numbered = defaultdict(set)
    unnamed = defaultdict(list)
    for path, parent_fd in open_inbox_files(inbox, inbox_fd):
        if path.suffix.lower() not in SUPPORTED:
            continue
        try:
            metadata = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(metadata.st_mode):
            continue
        match = _DATED_STEM.fullmatch(path.stem)
        if match:
            try:
                day = date.fromisoformat(re.sub(r"\D", "", match[1]))
            except ValueError:
                continue
            ordinal = int(match[2]) if match[2] else int(match[3]) + 1 if match[3] else 1
            numbered[path.parent, day].add(ordinal)
        elif is_generic_title(path.stem):
            unnamed[path.parent, source_day(metadata.st_mtime_ns)].append((metadata.st_mtime_ns, path))
    targets = {}
    for key, files in unnamed.items():
        _, day = key
        label = day.strftime("%Y年%m月%d日")
        ordinal = max(numbered[key], default=0)
        single = not ordinal and len(files) == 1
        for modified_ns, path in sorted(files):
            ordinal += 1
            name = label if single else f"{label}-{ordinal:02d}"
            targets[path] = (name + path.suffix, modified_ns)
    return targets


def rename_dated(path, target, sha, modified_ns, dir_fd):
    def matches(name):
        metadata = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return metadata.st_mtime_ns == modified_ns and digest(source_bytes(name, dir_fd=dir_fd)) == sha

    if not matches(path.name):
        raise RequestError("file_in_progress")
    try:
        _rename_exclusive(path.name, target, dir_fd)
    except FileExistsError:
        return None
    except OSError as exc:
        if exc.errno in {errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL}:
            return None
        raise
    try:
        if matches(target):
            return path.with_name(target)
    except (OSError, RequestError):
        pass
    # 若投放者已提交替换文件，尝试恢复旧名。两处都有文件时保留两份。
    with contextlib.suppress(FileExistsError, FileNotFoundError):
        _rename_exclusive(target, path.name, dir_fd)
    raise RequestError("file_in_progress")


def _create_schema(conn):
    material_quality.initialize(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS seen (path TEXT PRIMARY KEY, stamp TEXT, sha TEXT, folder TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS articles (sha TEXT PRIMARY KEY, folder TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS receipts (sha TEXT PRIMARY KEY, payload BLOB NOT NULL, evidence TEXT, reading TEXT, readable INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS source_times (sha TEXT PRIMARY KEY, modified_ns INTEGER NOT NULL)")


def _scan_versions(conn, vault, moved, present, *, incremental):
    """完整扫描保留公开返回合同。监听器只需本轮实际核验的版本，不遍历旧阅读文件。"""
    if incremental:
        if not present:
            return [], []
        rows = (conn.execute("SELECT a.sha,a.folder,r.readable FROM articles a JOIN receipts r "
                             "ON r.sha=a.sha WHERE a.sha=?", (sha,)).fetchone() for sha in present)
    else:
        rows = conn.execute("SELECT a.sha,a.folder,r.readable FROM articles a JOIN receipts r ON r.sha=a.sha")
    versions = []
    for row in rows:
        if row is None or row[0] not in present:
            continue
        sha, prior, readable = row
        folder = locations.resolve(prior, moved)
        if inside(vault, folder).is_dir():
            versions.append(dict(sha256=sha, folder=folder, readable=bool(readable)))
    if incremental:
        return versions, []
    pending = [
        dict(sha256=row["sha256"], folder=row["folder"]) for row in versions
        if row["readable"] and not all(inside(vault, row["folder"] + "/" + name).is_file()
                                       for name in ("文章白板.canvas", "完整阅读.md"))
    ]
    return versions, pending


def scan(vault, inbox, legacy=None, settle_seconds=0, *, rename_generic=False, expected_inbox=None,
         observations=None, previous_scan=None, recheck=()):
    """收录稳定文件。previous_scan 仅用于连续监听，省略的旧文件绝不会作为新的入队凭据。"""
    import fcntl
    import time
    if previous_scan is not None and observations is None:
        raise ValueError("连续监听需要记录本轮核验结果")
    if not 0 <= settle_seconds <= 3600:
        raise RequestError("invalid_request")
    check_inbox_identity(inbox, expected_inbox)
    check_intake_roots(vault, inbox)
    state = inside(vault,".afr")
    state.mkdir(exist_ok=True)
    with inside(vault,".afr/scan.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        moved = locations.load(vault)
        with open_inbox(inbox, expected_inbox) as inbox_fd, \
                contextlib.closing(storage.connect(inside(vault, ".afr/intake.sqlite"))) as conn:
            storage.initialize(conn, state / "intake.sqlite", _create_schema)
            if observations is not None:
                observations.update(dirs={}, files=[], confirmed={}, excluded={})
                observations.setdefault("dated_sources", set())
            dates_recorded = 0
            targets = dated_names(inbox, inbox_fd) if rename_generic else {}
            known = _known_originals(conn, vault, moved, previous_scan, observations)
            retained = (previous_scan or {}).get("confirmed", {})
            excluded = (previous_scan or {}).get("excluded", {})
            added, errors, skipped = [], [], 0
            renamed = 0
            present = {}
            verified = {}
            settling = 0
            unsupported = []
            for p, parent_fd in open_inbox_files(inbox, inbox_fd, observations=observations, errors=errors):
                name = p.name
                try:
                    metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if not stat.S_ISREG(metadata.st_mode):
                        continue
                    if p.suffix.lower() not in SUPPORTED:
                        unsupported.append(str(p.relative_to(inbox)))
                        continue
                    stamp = _file_stamp(metadata)
                    if observations is not None:
                        observations["files"].append((p, stamp))
                    target, modified_ns = targets.get(p, (None, None))
                    if not target and p not in recheck:
                        prior = retained.get(p)
                        if prior and prior[0] == stamp and prior[1] not in known:
                            observations["confirmed"][p] = prior
                            continue
                        prior = excluded.get(p)
                        if prior and prior[0] == stamp and prior[1] in known:
                            skipped += 1
                            observations["excluded"][p] = prior
                            continue
                    ready_at = max(metadata.st_mtime, metadata.st_ctime) + settle_seconds
                    if time.time() < ready_at:
                        settling += 1
                        if observations is not None:
                            observations["settle_at"] = min(observations.get("settle_at", ready_at), ready_at)
                        continue
                    # 新字节既用于身份核验也用于首次解析。不要为同一材料再打开一遍文件。
                    sha, data = _identify(conn, p, stamp, dir_fd=parent_fd, keep_bytes=True)
                    if _file_stamp(os.stat(name, dir_fd=parent_fd, follow_symlinks=False)) != stamp:
                        raise RequestError("file_in_progress")
                    if conn.execute("INSERT OR IGNORE INTO source_times VALUES(?,?)",
                                    (sha, metadata.st_mtime_ns)).rowcount:
                        dates_recorded += 1
                        if observations is not None:
                            observations["dated_sources"].add(sha)
                    if sha in known:
                        skipped += 1
                        if observations is not None:
                            observations["excluded"][p] = (stamp, sha)
                        check_inbox_identity(inbox, expected_inbox)
                        if target and rename_dated(p, target, sha, modified_ns, parent_fd):
                            renamed += 1
                        continue
                    if sha in present:
                        # 同一轮的每条路径分别验字节，同一固定版本的归档只需验证一次。
                        verified[p] = (stamp, sha)
                        check_inbox_identity(inbox, expected_inbox)
                        if target and rename_dated(p, target, sha, modified_ns, parent_fd):
                            renamed += 1
                        continue
                    row = conn.execute("SELECT folder FROM articles WHERE sha=?", (sha,)).fetchone()
                    # 平时只读取小型摘要。旧回执在首次核验后补齐统计，无需迁移或重编段号。
                    receipt = conn.execute(
                        "SELECT CASE WHEN q.sha IS NULL OR ? THEN r.payload END,r.evidence,r.reading "
                        "FROM receipts r LEFT JOIN material_quality q ON q.sha=r.sha WHERE r.sha=?",
                        (bool(moved), sha),
                    ).fetchone()
                    if row and initial_state(conn, vault, sha, row[0], receipt, moved) == "ready":
                        if receipt[0] is not None and not conn.execute(
                                "SELECT 1 FROM material_quality WHERE sha=?", (sha,)).fetchone():
                            material_quality.record(conn, json.loads(zlib.decompress(receipt[0])))
                        present[sha] = None
                        verified[p] = (stamp, sha)
                        check_inbox_identity(inbox, expected_inbox)
                        if target and rename_dated(p, target, sha, modified_ns, parent_fd):
                            renamed += 1
                        continue
                    if data is None:
                        data = source_bytes(name, dir_fd=parent_fd)
                        if digest(data) != sha:
                            raise RequestError("file_in_progress")
                    check_inbox_identity(inbox, expected_inbox)
                    if receipt and receipt[0] is None:
                        receipt = conn.execute("SELECT payload,evidence,reading FROM receipts WHERE sha=?",
                                               (sha,)).fetchone()
                    t=time.monotonic()
                    folder=publish_first(conn,vault,p,data,sha,legacy,receipt,moved)
                    conn.execute("INSERT OR IGNORE INTO articles VALUES(?,?)",(sha,folder))
                    conn.execute("UPDATE seen SET folder=? WHERE path=? AND sha=?",(folder,str(p),sha))
                    conn.commit()
                    present[sha] = None
                    verified[p] = (stamp, sha)
                    added.append(dict(sha256=sha,folder=folder,publish_seconds=round(time.monotonic()-t,3)))
                    check_inbox_identity(inbox, expected_inbox)
                    if target and rename_dated(p, target, sha, modified_ns, parent_fd):
                        renamed += 1
                except InboxChanged:
                    raise
                except ImportError:
                    errors.append(dict(file=name,error="parser_unavailable"))
                except (RequestError, ValueError, OSError, RuntimeError) as exc:
                    errors.append(dict(file=name,error=str(exc) if isinstance(exc,RequestError) else type(exc).__name__))
                finally:
                    data = None
            conn.commit()
            versions, pending = _scan_versions(conn, vault, moved, present, incremental=previous_scan is not None)
            if previous_scan is not None:
                valid = {row["sha256"] for row in versions}
                observations["confirmed"].update(
                    (p, (stamp, sha)) for p, (stamp, sha) in verified.items() if sha in valid
                )
            return dict(added=added,existing=skipped,errors=errors,pending=pending,settling=settling,renamed=renamed,
                        unsupported=unsupported,versions=versions,dates_recorded=dates_recorded)


def _file_stamp(metadata):
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns)


def remember(conn, path, *, dir_fd=None):
    name = path if dir_fd is None else path.name
    stamp = _file_stamp(os.stat(name, dir_fd=dir_fd, follow_symlinks=False))
    sha, _ = _identify(conn, path, stamp, dir_fd=dir_fd)
    return sha


def _identify(conn, path, metadata, *, dir_fd=None, keep_bytes=False):
    stamp = ":".join(map(str, metadata))
    row = conn.execute("SELECT sha FROM seen WHERE path=? AND stamp=?", (str(path), stamp)).fetchone()
    if row:
        return row[0], None
    name = path if dir_fd is None else path.name
    data = source_bytes(name, dir_fd=dir_fd) if keep_bytes else None
    sha = digest(data) if data is not None else source_digest(name, dir_fd=dir_fd)
    conn.execute("""INSERT INTO seen(path,stamp,sha) VALUES(?,?,?)
                    ON CONFLICT(path) DO UPDATE SET stamp=excluded.stamp,sha=excluded.sha,
                    folder=CASE WHEN seen.sha=excluded.sha THEN seen.folder END""", (str(path), stamp, sha))
    return sha, data
