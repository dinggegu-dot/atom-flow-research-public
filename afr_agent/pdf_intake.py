"""PDF 原文按页提取。不能可靠恢复版面时，保留可读文字及需要核查的页码。"""
from .library import RequestError
from .material_tables import table_text


def _inside_any_bbox(bbox, boxes):
    # 跨出表格的块可能连着表注。仅删除确定完全在表内的重复块。
    x0, y0, x1, y1 = bbox
    return any(bx0 - 2 <= x0 and by0 - 2 <= y0 and x1 <= bx1 + 2 and y1 <= by1 + 2
               for bx0, by0, bx1, by1 in boxes)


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
        key=lambda item: (item[1], item[0]),
    )
    columnar = [item for item in items if item[2] <= left_limit or item[0] >= right_limit]

    def sort_band(band):
        left = sorted([it for it in band if (it[0] + it[2]) / 2.0 < mid],
                      key=lambda item: (round(item[1], 1), round(item[0], 1)))
        right = sorted([it for it in band if (it[0] + it[2]) / 2.0 >= mid],
                       key=lambda item: (round(item[1], 1), round(item[0], 1)))
        return [*left, *right]

    ordered = []
    columnar.sort(key=lambda item: item[1])
    start = 0
    for span in spanning:
        end = start
        while end < len(columnar) and columnar[end][1] < span[1]:
            end += 1
        ordered.extend(sort_band(columnar[start:end]))
        ordered.append(span)
        start = end
    ordered.extend(sort_band(columnar[start:]))
    return ordered


def _separate_footnote(line, tables):
    """字框碰到表底时，提取器有时把实际基线在表外的脚注也接在末行数字后面。"""
    x0, y0, x1, _ = line["bbox"]
    spans = line["spans"]
    if not spans:
        return
    baseline = min(span["origin"][1] for span in spans)
    text = "".join(span["text"] for span in spans).strip()
    for box, rows in tables:
        if not (box[0] <= x0 < x1 <= box[2] and y0 < box[3] < baseline and rows):
            continue
        for i, cell in enumerate(rows[-1]):
            if isinstance(cell, str):
                body, newline, tail = cell.rpartition("\n")
                if newline and body.strip() and tail.strip() == text:
                    rows[-1][i] = body
                    return


def _text_blocks(page, table_boxes, tables):
    if not table_boxes:
        return page.get_text("blocks", sort=True)
    import pymupdf

    # 表格和表注常被合为同一文本块。逐行排除表内文字，保留跨界行，不解码图片。
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    raw = page.get_text("dict", flags=flags, sort=True)
    result = []
    for block in raw["blocks"]:
        if block["type"] != 0:
            continue
        lines = [line for line in block["lines"] if not _inside_any_bbox(line["bbox"], table_boxes)]
        if not lines:
            continue
        for line in lines:
            _separate_footnote(line, tables)
        text = "\n".join("".join(span["text"] for span in line["spans"]) for line in lines)
        x0, y0, x1, y1 = zip(*(line["bbox"] for line in lines))
        result.append((min(x0), min(y0), max(x1), max(y1), text, block.get("number"), 0))
    return result


def extract_pdf(data):
    import pymupdf

    parts, gaps = [], []
    try:
        document = pymupdf.open(stream=data, filetype="pdf")
    except (pymupdf.FileDataError, pymupdf.EmptyFileError) as exc:
        raise RequestError("invalid_pdf") from exc
    with document as doc:
        if doc.needs_pass:
            raise RequestError("encrypted_pdf")
        for n, page in enumerate(doc, 1):
            page_items = []
            table_boxes, table_rows = [], []
            find_tables = getattr(page, "find_tables", None)
            if callable(find_tables):
                try:
                    found = find_tables()
                    tables = getattr(found, "tables", None) or ()
                except Exception:
                    # PyMuPDF 不同版本对损坏对象的异常类型不一。继续读该页的文字层。
                    gaps.append(f"第 {n} 页表格识别失败，请核对列位")
                    tables = ()
                for index, table in enumerate(tables, 1):
                    try:
                        rows = [list(row) for row in table.extract()]
                        bbox = list(table.bbox)
                    except Exception:
                        rows = []
                    if not any(cell for row in rows for cell in row) or len(bbox) != 4:
                        gaps.append(f"第 {n} 页第 {index} 张表未能还原，请核对原件")
                        continue
                    table_boxes.append(bbox)
                    table_rows.append((bbox, rows))
            try:
                blocks = _text_blocks(page, table_boxes, table_rows)
            except Exception:
                blocks = ()
                if table_boxes:
                    try:
                        blocks = page.get_text("blocks", sort=True)
                    except Exception:
                        pass
                if blocks:
                    gaps.append(f"第 {n} 页未能区分表格与表注，请核对重复数字")
                else:
                    gaps.append(f"第 {n} 页文字层提取失败，请核对原件")
            for bbox, rows in table_rows:
                page_items.append((*bbox, "table", table_text(rows), {"page": n, "bbox": bbox}))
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
    return parts, gaps
