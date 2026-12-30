"""固定原文的读取范围与草稿归属。表内不复制正文、原件文件名或发言人。"""
import json
import re
import time

# 这两项是格式本身的阅读范围说明，不能把每一份 PDF / PPTX 都计成解析失败。
COVERAGE_NOTES = frozenset({
    "仅提取 PDF 文字，图表与版面仍需核对",
    "已提取 PPTX 幻灯片文字、表格与演讲备注，纯图版面仍可回看原件",
})
_PAGE = re.compile(r"第 (\d{1,8}) 页(?:需要 OCR|无可读文字)")
_LOCATION = re.compile(r"第 (\d{1,8}) 页")


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS material_quality (
        sha TEXT PRIMARY KEY, part_count INTEGER NOT NULL, table_count INTEGER NOT NULL,
        warning_count INTEGER NOT NULL, ocr_pages TEXT NOT NULL,
        split_count INTEGER NOT NULL, preview_digest TEXT, preview_protected INTEGER NOT NULL DEFAULT 0
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS pending_previews (
        sha TEXT PRIMARY KEY, attempts INTEGER NOT NULL, retry_at REAL NOT NULL
    )""")


def warnings(evidence):
    return [str(message) for message in evidence.get("gaps", ()) if str(message) not in COVERAGE_NOTES]


def page_link(evidence, folder, notice):
    """页码仅取自解析器的定位信息。旧回执不带标记，恢复时保持原文的字节身份。"""
    if evidence.get("suffix") != ".pdf" or evidence.get("pdf_page_links") != 1:
        return ""
    hit = _LOCATION.match(notice)
    if not hit or int(hit[1]) <= 0:
        return ""
    page = int(hit[1])
    return f" · [[{folder}/原件.pdf#page={page}|核对第 {page} 页]]"


def reading_limits(evidence):
    """只携带有界页码和范围提示，不能把旧解析器日志或本机路径拼入模型输入。"""
    issues = warnings(evidence)
    if not issues:
        return None
    pages = sorted({int(hit[1]) for msg in issues if (hit := _LOCATION.search(msg))})
    ocr = sorted({int(hit[1]) for msg in issues if (hit := _PAGE.search(msg))})
    return {
        "warning_count": len(issues),
        "pages": pages[:32], "ocr_pages": ocr[:32], "more_pages": len(pages) > 32,
        "table_alignment_uncertain": any("表" in msg or "table" in msg for msg in issues),
        "note": "只基于可读原文。存在未能完整提取的内容，不能推断缺页、图表或缺失的列，也不能当成零值。",
    }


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


def defer_preview(db, sha, attempts=0):
    # 第一次失败，下一轮就从固定原文补。连续失败才逐步降频，最长五分钟。
    retry_at = time.time() + min(300, 2 ** min(attempts, 9)) if attempts else 0
    db.execute("INSERT OR REPLACE INTO pending_previews VALUES(?,?,?)", (sha, attempts + 1, retry_at))
