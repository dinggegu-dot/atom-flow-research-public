"""固定原文的读取范围与草稿归属。表内不复制正文、原件文件名或发言人。"""
import json
import re

# 这两项是格式本身的阅读范围说明，不能把每一份 PDF / PPTX 都计成解析失败。
COVERAGE_NOTES = frozenset({
    "仅提取 PDF 文字，图表与版面仍需核对",
    "已提取 PPTX 幻灯片文字、表格与演讲备注，纯图版面仍可回看原件",
})
_PAGE = re.compile(r"第 (\d+) 页(?:需要 OCR|无可读文字)")


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS material_quality (
        sha TEXT PRIMARY KEY, part_count INTEGER NOT NULL, table_count INTEGER NOT NULL,
        warning_count INTEGER NOT NULL, ocr_pages TEXT NOT NULL,
        split_count INTEGER NOT NULL, preview_digest TEXT, preview_protected INTEGER NOT NULL DEFAULT 0
    )""")


def warnings(evidence):
    return [str(message) for message in evidence.get("gaps", ()) if str(message) not in COVERAGE_NOTES]


def record(db, evidence):
    parts = evidence["parts"]
    issues = warnings(evidence)
    pages = sorted({int(m[1]) for message in issues if (m := _PAGE.search(message))})
    db.execute("""INSERT OR IGNORE INTO material_quality
                  (sha,part_count,table_count,warning_count,ocr_pages,split_count)
                  VALUES(?,?,?,?,?,?)""",
               (evidence["sha256"], len(parts), sum(p["kind"] == "table" and p.get("locator", {}).get("fragment", 1) == 1 for p in parts),
                len(issues), json.dumps(pages),
                sum("fragment" in p.get("locator", {}) for p in parts)))


def mark_preview(db, sha, signature):
    db.execute("UPDATE material_quality SET preview_digest=?,preview_protected=0 WHERE sha=?", (signature, sha))
