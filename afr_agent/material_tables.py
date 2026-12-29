"""保留材料表头、列序和单列注解。不同格式共用文字渲染，不猜测空格中缺失的值。"""

import re


MAX_GRID_CELLS = 150_000


def row_label(text):
    """纵向合并的首列仅延续行名。产量、百分比和合计等数字不向下复制。"""
    return (not any(c.isdecimal() for c in text)
            or bool(re.fullmatch(r"[^%％‰]+(?:号线|号楼|号厂|号机组|车间|厂区|批次)", text)))


def format_markdown_table(rows):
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
    if width < 2 or width * len(cleaned) > MAX_GRID_CELLS:
        return ""
    normalized = [row + [""] * (width - len(row)) for row in cleaned]
    header = "| " + " | ".join(normalized[0]) + " |"
    divider = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = ["| " + " | ".join(row) + " |" for row in normalized[1:]]
    return "\n".join([header, divider, *body])


def table_text(rows):
    """单行/单列通常包含单位、分母和脚注，不能因其不构成 Markdown 表而丢弃。"""
    rows = list(rows or ())
    grid = format_markdown_table(rows)
    if grid:
        return grid
    return "\n".join(" | ".join(" ".join(str(cell).split()) if cell is not None else "" for cell in row)
                     for row in rows if isinstance(row, (list, tuple)) and any(c is not None and str(c).strip() for c in row))
