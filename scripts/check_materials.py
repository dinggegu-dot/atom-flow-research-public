"""将同一组 6 种格式的合成原件送入实际 watch。可指定可信的旧源码目录作只读对照。"""
from argparse import ArgumentParser
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

if __package__:
    from .check_local import REPO, _environment
else:
    from check_local import REPO, _environment


LONG_TEXT = "# 复核范围\r\n" + "各组按相同条件记录成品件数，不含返修。" * 5600 + "末组同比−8.5%。"


def fixtures():
    import pymupdf
    from docx import Document
    from pptx import Presentation
    from pptx.util import Inches

    word = Document()
    grid = word.add_table(rows=3, cols=3)
    for row, values in zip(grid.rows, (("批次", "合计", "状态"), ("甲组", "", "已核"), ("乙组", "", "待核"))):
        for cell, value in zip(row.cells, values):
            cell.text = value
    grid.cell(1, 1).merge(grid.cell(2, 1)).text = "两批合计 9.7%"
    document = BytesIO()
    word.save(document)

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(2))
    box.text = "抽样范围\v仅含甲批"
    slide.notes_slide.notes_text_frame.text = "有效样本\n759"
    slides = BytesIO()
    deck.save(slides)

    with pymupdf.open() as pdf:
        page = pdf.new_page(width=500, height=300)
        for x in (30, 215, 435):
            page.draw_line((x, 28), (x, 73))
        for y in (28, 49, 73):
            page.draw_line((30, y), (435, y))
        for x, y, value in ((40, 42, "Batch"), (220, 42, "Failure rate"), (40, 68, "A1"),
                            (220, 68, "9.7%"), (220, 75, "Excludes returned units.")):
            page.insert_text((x, y), value)
        pdf.new_page()
        pdf.new_page().insert_text((40, 40), "Final page / A1")
        pages = pdf.tobytes()

    return {"md": LONG_TEXT.encode(), "txt": "原文签收 2,750 件，另列退回 17 件。".encode("gb18030"),
            "html": """<table><caption>退回率变化</caption><thead><tr><th>班组<th>月份<th>增幅
                <tbody><tr><td rowspan="0">甲组<td>六月<td>−8%
                <tr><td>七月<td>9%</table><p>CO<sub>2</sub>，10<sup>2</sup> J</p>""".encode(),
            "docx": document.getvalue(), "pptx": slides.getvalue(), "pdf": pages}


def checks(kind, evidence, fixed):
    parts = evidence["parts"]
    text = "\n".join(item["text"] for item in parts)
    if kind == "md":
        fragments = parts[1:]
        return {
            "各段可逐字还原长文": "".join(p["text"] for p in fragments) == LONG_TEXT.split("\r\n", 1)[1],
            "分段后能独立定位": len(fragments) >= 3 and all(
                p["text"] == LONG_TEXT[p["locator"]["offset"]:p["locator"]["offset"] + len(p["text"])]
                and len(p["text"]) <= 50_000 for p in fragments),
            "末段保留负号和小数": "末组同比−8.5%。" in text,
        }
    if kind == "txt":
        return {"中文和千分位数值": "原文签收 2,750 件，另列退回 17 件。" in text}
    if kind == "html":
        return {"表题和负数": "退回率变化" in text and "−8%" in text,
                "第二行沿用同组列名": "| 甲组 | 七月 | 9% |" in text,
                "上下标的含义": "CO₂" in text and "10² J" in text}
    if kind == "docx":
        return {"合并格总量只出现一次": text.count("9.7%") == 1,
                "跨行范围可定位": any(span["rowspan"] == 2 and span["column"] == 2
                                  for p in parts for span in p["locator"].get("spans", [])),
                "两行备注齐全": "已核" in text and "待核" in text}
    if kind == "pptx":
        return {"正文软换行": "抽样范围\n仅含甲批" in text,
                "纯数字备注与页码": any("759" in p["text"] and p["locator"].get("notes")
                                  and p["locator"].get("slide") == 1 for p in parts)}
    if kind == "pdf":
        return {"表中数值只出现一次": text.count("9.7%") == 1,
                "紧邻表格的脚注独立保留": any(p["kind"] == "paragraph" and p["text"] == "Excludes returned units."
                                           for p in parts),
                "空白页提示和回查链接": any("第 2 页需要 OCR" in gap for gap in evidence["gaps"])
                                     and "原件.pdf#page=2" in fixed,
                "空白页后仍可定位": any("Final page" in p["text"] and p["locator"].get("page") == 3 for p in parts)}
    raise ValueError(kind)


def run(source, inputs):
    with TemporaryDirectory(prefix="afr-materials-") as directory:
        root = Path(directory).resolve()
        env = _environment(root)
        inbox, vault = root / "inbox", root / "vault"
        inbox.mkdir()
        vault.mkdir()
        for suffix, data in inputs.items():
            (inbox / f"样本.{suffix}").write_bytes(data)
        process = subprocess.run([
            sys.executable, "-B", "-m", "afr_agent", "watch", "--once", "--runtime", "codex",
            "--inbox", str(inbox), "--vault", str(vault), "--settle-seconds", "0",
        ], env=env, cwd=source, check=True, capture_output=True, text=True, timeout=90)
        if (root / "blocked").exists():
            raise RuntimeError("出现未模拟的外部操作")
        status = json.loads(process.stdout)
        rows = {row["sha256"]: row for row in status["articles"]}
        results = {}
        for suffix, data in inputs.items():
            row = rows.get(sha256(data).hexdigest())
            if not row:
                results[suffix] = {"已收录": False}
                continue
            folder = (vault / row["folder"]).resolve()
            if not folder.is_relative_to(vault):
                raise RuntimeError("合成材料越出验收库")
            evidence = json.loads((folder / "证据索引.json").read_bytes())
            fixed = (folder / "固定原文.md").read_text()
            results[suffix] = {
                "原件逐字节一致": (folder / f"原件.{suffix}").read_bytes() == data,
                "段号与锚点一一对应": (
                    bool(evidence["parts"]) and
                    [int(n) for n in re.findall(r"^\^e(\d+)\s*$", fixed, re.MULTILINE)] ==
                    list(range(1, len(evidence["parts"]) + 1))
                ),
                **checks(suffix, evidence, fixed),
            }
        return {"collected": status["collected"], "results": results,
                "failed": [f"{kind} / {name}" for kind, group in results.items() for name, ok in group.items() if not ok]}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--compare-source", type=Path, help="同时运行该目录中的旧源码，仅指定已核实的本机版本")
    args = parser.parse_args()
    inputs = fixtures()
    report = {}
    if args.compare_source:
        report["baseline"] = run(args.compare_source.resolve(strict=True), inputs)
    report["current"] = run(REPO, inputs)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["current"]["failed"] or report["current"]["collected"] != len(inputs):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
