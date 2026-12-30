"""在安装 wheel 的干净环境下执行 python -I scripts/check_installed.py，无需实际资料或模型。"""
from hashlib import sha256
from importlib.resources import files
from io import BytesIO
from pathlib import Path

from docx import Document
from afr_agent.intake import units


def main():
    for name in ("ARTICLE-BOARD-STANDARD.md", "KNOWLEDGE-SUMMARY-STANDARD.md",
                 "MARKET-ROTATION-STANDARD.md", "reading_style.css", "afr-directory-pilot.css",
                 "workbench_static/index.html", "workbench_static/app.js", "workbench_static/styles.css"):
        if not files("afr_agent").joinpath(name).read_bytes():
            raise RuntimeError(f"安装包缺少资源 {name}")
    doc = Document()
    doc.add_paragraph("安装包样例")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "测试表格"
    buf = BytesIO()
    doc.save(buf)
    data = buf.getvalue()
    parts, *_ = units(Path("sample.docx"), data, sha256(data).hexdigest(), None)
    if not (parts[0]["text"] == "安装包样例" and "测试表格" in parts[1]["text"]):
        raise RuntimeError("安装包未能保留段落与表格")
    print("AFR wheel OK")


if __name__ == "__main__":
    main()
