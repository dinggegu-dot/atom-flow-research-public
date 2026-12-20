"""Word 解析错误与表格格式化。"""

class IngestionError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 422):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def table_markdown(rows: list[list[str]]) -> str:
    if not rows or not any(cell.strip() for row in rows for cell in row):
        return ""
    width = max(map(len, rows))
    def line(row):
        cells = [s.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ") for s in row]
        return "| " + " | ".join(cells + [""] * (width - len(cells))) + " |"
    return "\n".join([line(rows[0]), line(["---"] * width), *[line(row) for row in rows[1:]]])
