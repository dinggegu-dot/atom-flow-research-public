"""读取离线演示文稿的展示顺序、文字、表格和演讲备注。"""
import io
from pathlib import Path
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile

from .library import RequestError
from .material_tables import table_text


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
    """有展示清单时保留缺失页的序位，整份清单不可用时才按文件编号兜底。"""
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
            used = set()
            for sld in pres_root.findall(".//p:sldIdLst/p:sldId", _PPTX_NS):
                target = rel_map.get(sld.attrib.get(rid_attr, ""))
                if target in names and target not in used:
                    ordered.append(target)
                    used.add(target)
                else:
                    ordered.append(None)
        except (ET.ParseError, KeyError):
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
        if len(names) != len(archive.infolist()):
            raise RequestError("unsupported_file")
        budget = [_PPTX_MAX_XML_BYTES]
        slides = _pptx_slide_order(archive, names, budget)
        if not slides:
            raise RequestError("unsupported_file")
        for slide_idx, slide_name in enumerate(slides, 1):
            if slide_name is None:
                gaps.append(f"第 {slide_idx} 页缺少幻灯片，请核对原件")
                continue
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
                        first, _, rest = joined.partition("\n")
                        slide_parts.append(dict(
                            kind="heading",
                            text=f"## 第 {slide_idx} 页：{first}",
                            locator={"slide": slide_idx, "block": block_seq},
                        ))
                        if rest:
                            block_seq += 1
                            slide_parts.append(dict(
                                kind="paragraph",
                                text=rest,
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
                        md = table_text(rows)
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
                        if txt:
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
                            if txt:
                                note_lines.append(txt)
                    if note_lines:
                        block_seq += 1
                        slide_parts.append(dict(
                            kind="paragraph",
                            text="【演讲备注】" + "\n".join(note_lines),
                            locator={"slide": slide_idx, "block": block_seq, "notes": True},
                        ))
                except (ET.ParseError, KeyError):
                    gaps.append(f"第 {slide_idx} 页演讲备注解析失败")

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
