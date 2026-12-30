"""只读工作流概况。摘要不读取原件、正文、模型回执文件或工作区配置。"""
from __future__ import annotations

from collections import Counter
import json
import re
from pathlib import Path

from . import locations, reading_store, workflow
from .intake import inside
from .library import RequestError


ACTIONS = {
    "human_review": "用 human-reviews 核对原文和最后一轮校读意见。",
    "source_required": "核对原件。扫描件请补充带文字层的版本，长段请核对固定原文。",
    "index_pending": "检查领域索引是否存在或被手改。恢复索引后监听器会单独补写。",
    "local_only": "原文留在本机，可先阅读快速预览。研读需单独授权。",
    "retry_exhausted": "检查错误原因。修复后按单篇版本或批次重试。",
    "retry": "已进入重试队列。监听器运行时会在到期且有空位后处理。",
    "needs_retry": "校读没有通过，核对这批资料的证据与校读回执。",
    "deferred": "已发布的内容可以继续阅读。请核对退回的观点、段号和原文。",
    "protected": "已保留手改。核对批次回执中的受保护入口，再决定如何整理。",
}


ISSUES = {
    "invalid_source_pointer": "卡号或段号与原文不对应",
    "quote_not_in_source": "引文与原文不符",
    "quote_truncates_number": "引文截断了数字或正负号",
    "quote_length_or_format_invalid": "核对引文长度和格式",
    "viewpoint_quote_mismatch": "引文与签发观点不符",
    "viewpoint_headline_mismatch": "标题改变了原判断的范围、方向或时点",
    "viewpoint_date_mismatch": "日期与签发稿不符",
    "viewpoint_kind_mismatch": "事实、预期或观点分类与签发稿不符",
    "viewpoint_stage_mismatch": "进展阶段与签发稿不符",
    "viewpoint_claim_mismatch": "主张与签发稿不符",
    "viewpoint_origin_mismatch": "发言人与签发稿不符",
    "invalid_date": "日期无法核实",
    "conflicting_numeric_evidence": "补充出处与旧判断的数值或方向冲突",
    "conflicting_milestone_evidence": "新旧出处对是否已发生或发生时间的表述冲突",
    "invalid_support_or_repost_origin": "核对佐证是否独立、转载是否同源",
    "invalid_target_event": "核对关联的旧事件和授权范围",
    "duplicate_event_id": "同一事件的依据或关系不一致",
    "invalid_related_event": "无法定位已授权的旧出处",
    "invalid_supersedes": "更正没有对应到原判断",
    "unknown_or_duplicate_topic_id": "核对母题是否已存在或重复",
    "insufficient_knowledge_evidence": "缺少可核验的新材料",
}


def _evidence_issues(result):
    issues = result.get("deferred_reasons")
    items = []
    for raw in issues[:48] if isinstance(issues, list) else ():
        if not isinstance(raw, dict):
            continue
        code = raw.get("reason")
        if not isinstance(code, str) or not re.fullmatch(r"[a-z_]{1,64}(?::[a-z_]{1,40})?", code):
            code = "unknown"
        issue = {"code": code, "message": ISSUES.get(code, "核对本批校读回执")}
        for key in ("page", "topic_index", "event_index", "card_id", "reported_evidence_number"):
            if type(raw.get(key)) is int and raw[key] > 0:
                issue[key] = raw[key]
        if isinstance(raw.get("sha256"), str) and re.fullmatch("[0-9a-f]{64}", raw["sha256"]):
            issue["sha256"] = raw["sha256"]
        items.append(issue)
    return items


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} if db else set()


def _page(db, sql, limit, offset):
    records = [dict(row) for row in db.execute(sql + " LIMIT ? OFFSET ?", (limit + 1, offset))]
    return {"items": records[:limit], "has_more": len(records) > limit}


def _source(record, mapping):
    folder = locations.resolve(record.pop("folder"), mapping)
    record["source_path"] = f"{folder}/固定原文.md"


def _not_queued(vault, intake, mapping, limit, offset):
    """按两个主键顺扫，仅取本页目录。状态查询不能替代投放目录核验或自动授权。"""
    items = []
    with reading_store.reader(vault, ".afr/workflow.sqlite") as db:
        queued = (row[0] for row in db.execute("SELECT sha256 FROM workflow ORDER BY sha256")) if (
            "workflow" in _tables(db)) else iter(())
        current = next(queued, None)
        for (sha,) in intake.execute("SELECT sha FROM articles ORDER BY sha"):
            while current is not None and current < sha:
                current = next(queued, None)
            if current == sha:
                continue
            if offset:
                offset -= 1
                continue
            if len(items) == limit:
                return {"items": items, "has_more": True}
            folder, = intake.execute("SELECT folder FROM articles WHERE sha=?", (sha,)).fetchone()
            record = {"sha256": sha, "folder": folder,
                      "action": "原文已收录，暂未入队。扫描结束后再查。若需续办，请核对原投放目录、原件和许可。"}
            _source(record, mapping)
            items.append(record)
    return {"items": items, "has_more": False}


def _materials(vault, report, attention, mapping, limit, offset):
    totals = dict(versions=0, readable=0, without_text=0, measured=0, with_warnings=0,
                  ocr_pages=0, tables=0, fragments=0, protected_previews=0, previews_pending=0)
    report["intake"] = totals
    with reading_store.reader(vault, ".afr/intake.sqlite") as db:
        tables = _tables(db)
        if attention is not None and "articles" in tables:
            attention["not_queued"] = _not_queued(vault, db, mapping, limit, offset)
        if "receipts" not in tables:
            return
        totals["versions"], totals["readable"] = db.execute(
            "SELECT count(*),coalesce(sum(readable=1),0) FROM receipts"
        ).fetchone()
        totals["readable"] = int(totals["readable"])
        totals["without_text"] = totals["versions"] - totals["readable"]
        if "material_quality" not in tables:
            return
        row = db.execute("""SELECT count(*) AS measured, sum(warning_count>0) AS with_warnings,
            sum(json_array_length(ocr_pages)) AS ocr_pages, sum(table_count) AS tables,
            sum(split_count) AS fragments, sum(preview_protected) AS protected_previews FROM material_quality""").fetchone()
        totals.update({key: row[key] or 0 for key in row.keys()})
        if "pending_previews" in tables:
            totals["previews_pending"] = db.execute("SELECT count(*) FROM pending_previews").fetchone()[0]
        if attention is not None and "articles" in tables:
            retries = "pending_previews" if "pending_previews" in tables else "(SELECT NULL AS sha, NULL AS retry_at)"
            page = _page(db, f"""SELECT q.sha AS sha256, a.folder, q.part_count, q.warning_count,
                    q.ocr_pages, q.preview_protected, p.retry_at AS preview_retry_at
                FROM material_quality q JOIN articles a USING(sha) LEFT JOIN {retries} p USING(sha)
                WHERE q.warning_count>0 OR q.part_count=0 OR q.preview_protected OR p.sha IS NOT NULL
                ORDER BY q.part_count=0 DESC, q.rowid DESC""", limit, offset)
            for record in page["items"]:
                _source(record, mapping)
                record["ocr_pages"] = json.loads(record["ocr_pages"])
                record["preview_protected"] = bool(record["preview_protected"])
                if record["preview_retry_at"] is not None:
                    record["preview_action"] = "预览写入失败，监听器会自动补写。可先打开固定原文。"
            attention["materials"] = page


def _articles(db, tables, report, attention, mapping, limit, offset):
    totals = dict.fromkeys(("total", "ready", "navigation_verified", "index_pending", "queued_or_running",
                            "local_only", "source_required", "human_review", "retry", "retry_exhausted"), 0)
    report["articles"] = totals
    if "workflow" not in tables:
        return
    verified = ("EXISTS(SELECT 1 FROM domain_navigation_verified n WHERE n.sha256=w.sha256)"
                if "domain_navigation_verified" in tables else "0")
    # 计数和待办共用同一个分组，重试上限取实际调度规则。已签发未进索引仍计入可读。
    queue = f"""WITH queue AS (
        SELECT rowid AS seq, sha256,folder,error,attempts,next_at,
        CASE WHEN phase='ready' THEN CASE WHEN {verified} THEN 'navigation_verified' ELSE 'index_pending' END
             WHEN error='local_only' THEN 'local_only'
             WHEN error='review_requires_human' THEN 'human_review'
             WHEN error IN ('requires_ocr','oversized_unit') THEN 'source_required'
             WHEN attempts>=afr_retry_limit(error) THEN 'retry_exhausted'
             WHEN error IS NOT NULL THEN 'retry' ELSE 'queued_or_running' END AS reason FROM workflow w
    ) """
    for reason, count, wake in db.execute(queue + "SELECT reason,count(*),min(next_at) FROM queue GROUP BY reason"):
        totals[reason] = count
        totals["total"] += count
        if reason == "retry" and wake:
            report["next_retry_at"] = wake
    totals["ready"] = totals["navigation_verified"] + totals["index_pending"]
    if attention is not None:
        page = _page(db, queue + """SELECT sha256,folder,reason,error,attempts,next_at FROM queue
            WHERE reason NOT IN ('navigation_verified','queued_or_running')
            ORDER BY CASE reason WHEN 'human_review' THEN 1 WHEN 'source_required' THEN 2
                WHEN 'retry_exhausted' THEN 3 WHEN 'index_pending' THEN 4 WHEN 'retry' THEN 5 ELSE 6 END,
                seq DESC""", limit, offset)
        for record in page["items"]:
            _source(record, mapping)
            record["action"] = ACTIONS[record["reason"]]
        attention["articles"] = page


def _knowledge(db, tables, report, attention, mapping, limit, offset):
    summary = dict(unassigned_ready=report["articles"]["ready"], batches={}, outcomes={}, batches_with_issues=0)
    report["knowledge"] = summary
    if {"workflow", "knowledge_sources"}.issubset(tables):
        summary["unassigned_ready"] = db.execute("""SELECT count(*) FROM workflow w
            WHERE w.phase='ready' AND NOT EXISTS (SELECT 1 FROM knowledge_sources s WHERE s.sha256=w.sha256)
        """).fetchone()[0]
    if "knowledge_batches" not in tables:
        return
    queue = """WITH batches AS (
        SELECT rowid AS seq, scope,error,attempts,next_at,
            CASE WHEN json_valid(result) THEN result ELSE '{}' END AS details,
            CASE WHEN json_valid(result) THEN coalesce(json_array_length(result,'$.deferred_reasons'),0)
                 ELSE 0 END AS issues,
            CASE WHEN state='no_common_topic' THEN 'no_common_topic'
                 WHEN state='ready' AND json_valid(result) THEN
                     CASE WHEN json_array_length(result,'$.protected_paths')>0 THEN 'protected'
                          WHEN json_extract(result,'$.deferred_topics')>0
                            OR json_array_length(result,'$.deferred_reasons')>0 THEN 'deferred'
                          WHEN json_extract(result,'$.added_events')>0
                               OR json_extract(result,'$.added_evidence_links')>0 THEN 'with_increment'
                          ELSE 'no_recorded_increment' END
                 WHEN state='ready' THEN 'unknown' END AS outcome,
            CASE WHEN state='pending' AND attempts>=afr_retry_limit(error) THEN 'retry_exhausted'
                 WHEN state='pending' AND error IS NOT NULL THEN 'retry'
                 WHEN state IN ('pending','working','ready','needs_retry','no_common_topic','superseded')
                 THEN state ELSE 'unknown' END AS reason
        FROM knowledge_batches
    ) """
    for reason, outcome, count, wake, unresolved in db.execute(
            queue + "SELECT reason,outcome,count(*),min(next_at),sum(issues>0) FROM batches GROUP BY reason,outcome"):
        if reason in ("ready", "needs_retry"):
            summary["batches_with_issues"] += unresolved
        summary["batches"][reason] = summary["batches"].get(reason, 0) + count
        if outcome:
            summary["outcomes"][outcome] = count
        if reason == "retry" and wake:
            report["next_retry_at"] = min(report["next_retry_at"] or wake, wake)
    if attention is not None:
        page = _page(db, queue + """SELECT scope,coalesce(outcome,reason) AS reason,error,attempts,next_at,details FROM batches
            WHERE reason IN ('needs_retry','retry_exhausted','retry') OR outcome IN ('deferred','protected')
            ORDER BY reason='retry',seq DESC""",
                     limit, offset)
        folders = {}
        for record in page["items"]:
            record["action"] = ACTIONS[record["reason"]]
            detail = json.loads(record.pop("details"))
            if not isinstance(detail, dict):
                continue
            for field in ("added_events", "added_evidence_links", "deferred_topics"):
                if type(detail.get(field)) is int:
                    record[field] = detail[field]
            evidence = _evidence_issues(detail)
            if not evidence:
                continue
            record["issues"] = evidence
            count = detail.get("issue_count")
            record["issue_count"] = max(count, len(evidence)) if type(count) is int else len(evidence)
            for issue in evidence:
                sha = issue.get("sha256")
                if not sha or "workflow" not in tables:
                    continue
                if sha not in folders:
                    row = db.execute("SELECT folder FROM workflow WHERE sha256=?", (sha,)).fetchone()
                    folders[sha] = row[0] if row else None
                if folders[sha]:
                    issue["folder"] = folders[sha]
                    _source(issue, mapping)
        attention["knowledge"] = page


def summary(vault: Path, *, attention=False, limit=10, offset=0):
    """两个库分别使用已提交的只读快照。待办按组分页，不从回执推断模型仍在运行。"""
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset <= 2**31-1:
        raise RequestError("invalid_request")
    report = {"next_retry_at": None}
    pages = None
    mapping = {}
    if attention:
        pages = {key: {"items": [], "has_more": False} for key in ("materials", "not_queued", "articles", "knowledge")}
        mapping = locations.load(vault)
    _materials(vault, report, pages, mapping, limit, offset)
    report["intake"]["unmeasured"] = report["intake"]["versions"] - report["intake"]["measured"]
    with reading_store.reader(vault, ".afr/workflow.sqlite") as db:
        if db is not None:
            db.create_function("afr_retry_limit", 1, workflow.retry_limit_for, deterministic=True)
        tables = _tables(db)
        _articles(db, tables, report, pages, mapping, limit, offset)
        _knowledge(db, tables, report, pages, mapping, limit, offset)
    from . import knowledge, ledger_io
    try:
        ledger_io.present(inside(vault, f"{knowledge.STATE}/ledger.json"))
    except RequestError as exc:
        report["knowledge"]["ledger_error"] = str(exc)
        if pages is not None:
            report["knowledge"]["action"] = "请暂停写入，在库外保留完整副本，核对未完成写入和当前总账。"
    if pages is not None:
        report["attention"] = dict(limit=limit, offset=offset, **pages)
    return report

def watch_summary(data):
    """常驻监听日志只报数量与错误代码。文章明细从 status 按需读取。"""
    rows = data.get("articles", ())
    output = {k: data.get(k, 0) for k in ("collected", "settling", "renamed", "pending_files", "previews_pending")}
    output["unsupported"] = len(data.get("unsupported", ()))
    if "article_totals" in data:
        output.update(data["article_totals"])
    else:
        output.update(total=len(rows), ready=sum(row["phase"] == "ready" for row in rows))
        output["article_errors"] = dict(Counter(row["error"] for row in rows if row["error"]))
    output["errors"] = dict(Counter(row["error"] for row in data.get("errors", ())))
    if data.get("warning"):
        output["warning"] = data["warning"].get("code")
    for field in ("dashboard_error", "knowledge_view_error"):
        if field in data:
            output[field] = data[field]
    if data.get("dashboard_protected_paths"):
        output["dashboard_protected"] = len(data["dashboard_protected_paths"])
    if data.get("circuit"):
        output["circuit"] = {k: data["circuit"].get(k) for k in ("state", "reason", "resume_at")}
    if latest := data.get("knowledge_summary"):
        output["knowledge_summary"] = {key: latest.get(key) for key in ("state", "error", "attempts")}
        result = latest.get("result") or {}
        for key in ("topics", "added_events", "added_evidence_links", "deferred_topics", "issue_count"):
            if type(result.get(key)) is int:
                output["knowledge_summary"][key] = result[key]
    return output
