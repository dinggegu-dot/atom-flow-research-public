"""本机兑现日历与信源记分卡。三个上游库永远只读，快照只由独立命令导入。"""
from collections import Counter, defaultdict
from datetime import date, timedelta
import json
import math
from pathlib import Path

from .fast_index import CLAIMS_OUTBOX_PATH, FEEDBACK_DB_PATH, ROTATION_OUTBOX_PATH
from .intake import source_bytes
from .reading_store import REALITY, SHA, batches, placeholders, reader, require, tables, writer


def _schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS metrics(
        metric_key TEXT PRIMARY KEY, label TEXT NOT NULL, latest_value REAL NOT NULL,
        unit TEXT NOT NULL, asof_date TEXT NOT NULL, source TEXT NOT NULL)""")


def import_snapshot(vault, snapshot):
    if isinstance(snapshot, (Path, str)):
        snapshot = json.loads(source_bytes(Path(snapshot)))
    if isinstance(snapshot, dict):
        snapshot = snapshot.get("metrics", [snapshot])
    require(isinstance(snapshot, list) and 0 < len(snapshot) <= 10000, "invalid_snapshot")
    rows = []
    for item in snapshot:
        fields = ("metric_key", "label", "unit", "asof_date", "source")
        require(isinstance(item, dict) and all(isinstance(item.get(k), str)
                and len(item[k]) <= 200 and (item[k].strip() or k == "unit") for k in fields), "invalid_snapshot")
        value = item.get("latest_value")
        require(type(value) in (int, float) and abs(value) < 1e100 and math.isfinite(value), "invalid_snapshot")
        require(date.fromisoformat(item["asof_date"]).isoformat() == item["asof_date"], "invalid_snapshot")
        rows.append((item["metric_key"], item["label"], value, item["unit"], item["asof_date"], item["source"]))
    with writer(vault, REALITY, _schema) as db:
        db.executemany("""INSERT INTO metrics VALUES (?,?,?,?,?,?) ON CONFLICT(metric_key) DO UPDATE SET
            label=excluded.label,latest_value=excluded.latest_value,unit=excluded.unit,
            asof_date=excluded.asof_date,source=excluded.source WHERE excluded.asof_date>=metrics.asof_date
            AND (excluded.label,excluded.latest_value,excluded.unit,excluded.asof_date,excluded.source)
              !=(metrics.label,metrics.latest_value,metrics.unit,metrics.asof_date,metrics.source)""", rows)
        return {"imported": db.total_changes, "unchanged_or_older": len(rows) - db.total_changes}


def _records(db, table, keys=None, field="source_sha256"):
    if table not in tables(db):
        return
    if keys is None:
        for row in db.execute(f"SELECT * FROM {table}"):
            yield dict(row)
        return
    for group in batches(keys):
        for row in db.execute(f"SELECT * FROM {table} WHERE {field} IN ({placeholders(group)})", group):
            yield dict(row)


def _scored(vault):
    scores = {}
    with reader(vault, FEEDBACK_DB_PATH) as db:
        for name in ("scored_claims_log", "falsified"):
            for row in _records(db, name):
                if name == "falsified":
                    row.setdefault("verify_status", "falsified")
                key = row.get("claim_id")
                if key and str(row.get("verified_at") or "") >= str(scores.get(key, {}).get("verified_at") or ""):
                    scores[key] = row
    return scores


STATUS = {"verified_hit": "兑现", "verified_partial": "部分兑现", "verified_miss": "未兑现",
          "invalidated": "证伪", "falsified": "证伪", "delayed": "延期"}


def _status(due, verified, today):
    if verified in STATUS:
        return STATUS[verified]
    if not due:
        return "日期待核"
    if due < today.isoformat():
        return "逾期待验"
    if due <= (today + timedelta(days=30)).isoformat():
        return "即将到期"
    return "待兑现"


def _anchor(sha, number):
    return f"a-{sha}-{number}" if SHA.fullmatch(sha or "") and type(number) is int and number > 0 else ""



def _rotation_due(row, days):
    expires = row.get("expires_at") or ""
    try:
        if expires:
            return date.fromisoformat(expires).isoformat()
        return (date.fromisoformat(row["asof_date"]) + timedelta(days=days)).isoformat()
    except (TypeError, ValueError, OverflowError):
        return ""


def calendar(vault, *, today=None, offset=0, limit=40, versions=None):
    today = today or date.today()
    scores = _scored(vault) if versions is None else {}
    items = []
    with reader(vault, CLAIMS_OUTBOX_PATH) as db:
        for row in _records(db, "verifiable_claims", versions):
            sha = row["source_sha256"]
            record = scores.pop(row["claim_id"], {})
            due = row["due_date"] or ""
            verified = record.get("verify_status") or row.get("verify_status")
            items.append({"type": "claim", "id": row["claim_id"], "month": due[:7], "due_date": due,
                          "source_org": row.get("source_org", ""), "thesis": row["thesis"],
                          "verify_metric": row["verify_metric"], "status": _status(due, verified, today),
                          "note": record.get("verify_note") or "", "evidence_id": _anchor(sha, row.get("evidence_number"))})
    for key, row in scores.items():
        if row.get("verify_status") in ("falsified", "verified_miss", "invalidated"):
            due = row.get("due_date") or ""
            items.append({"type": "feedback", "id": key, "month": due[:7], "due_date": due,
                          "source_org": row.get("source_org"), "thesis": row.get("thesis"),
                          "verify_metric": row.get("verify_metric", ""), "status": STATUS[row["verify_status"]],
                          "note": row.get("verify_note"), "evidence_id": _anchor(row.get("source_sha256"), row.get("evidence_number"))})
    with reader(vault, ROTATION_OUTBOX_PATH) as db:
        for row in _records(db, "rotation_signals"):
            sha = row.get("source_sha256") or row.get("content_sha256", "")
            if versions is not None and sha not in versions:
                continue
            days = row.get("half_life_days") or 14
            due = _rotation_due(row, days)
            status = ("已过观察期" if due < today.isoformat() else "观察中") if due else "日期待核"
            items.append({"type": "market_rotation", "id": row["signal_id"], "month": due[:7], "due_date": due,
                          "source_org": row.get("speaker"), "thesis": row["market_stance"],
                          "verify_metric": " · ".join(json.loads(row.get("invalidations_json") or "[]")),
                          "status": status, "half_life_days": days,
                          "evidence_id": _anchor(sha, 1), "note": row.get("position_bias")})
    items.sort(key=lambda i: (i["due_date"] or "9999", i["id"]))
    metrics = []
    if versions is None and offset == 0:
        with reader(vault, REALITY) as db:
            if "metrics" in tables(db):
                metrics = [dict(r) for r in db.execute("SELECT * FROM metrics ORDER BY asof_date DESC,metric_key LIMIT 60")]
    return {"items": items[offset:offset + limit], "metrics": metrics, "total": len(items),
            "next": offset + limit if offset + limit < len(items) else None}


def reminders(vault, db, column_id, *, today=None, versions=None):
    """只在主张的版本和原文锚点同时匹配时提醒，避免同篇多段串标。"""
    today = today or date.today()
    by_anchor = defaultdict(set)
    for sha, n, cid in db.execute("""SELECT s.sha256,s.anchor,s.clause_id FROM source_items s
            JOIN clauses c ON c.clause_id=s.clause_id WHERE c.column_id=?""", (column_id,)):
        if versions is None or sha in versions:
            by_anchor[sha, n].add(cid)
    scores = _scored(vault) if versions is None else {}
    priority = ("即将到期", "逾期待验", "延期", "未兑现", "证伪")
    highest = {}
    with reader(vault, CLAIMS_OUTBOX_PATH) as claims:
        for row in _records(claims, "verifiable_claims", {key[0] for key in by_anchor}):
            verified = scores.get(row["claim_id"], {}).get("verify_status") or row.get("verify_status")
            state = _status(row["due_date"], verified, today)
            if state not in priority:
                continue
            for cid in by_anchor[row["source_sha256"], row.get("evidence_number")]:
                rank = priority.index(state)
                if cid not in highest or rank > highest[cid][0]:
                    highest[cid] = rank, {"status": state, "due_date": row["due_date"], "id": row["claim_id"]}
    return {cid: item for cid, (_, item) in highest.items()}


def scorecards(vault, origins, *, today=None):
    origins = {s for s in origins if s}
    if not origins:
        return {}
    result = {}
    with reader(vault, FEEDBACK_DB_PATH) as db:
        for item in _records(db, "source_feedback", origins, "source_org"):
            total = item.get("total_scored") or 0
            if total:
                result[item["source_org"]] = {
                    "total": total, "hits": item.get("hit_count", 0), "partial": item.get("partial_count", 0),
                    "misses": item.get("miss_count", 0), "invalidated": item.get("invalidated_count", 0),
                    "rate": item.get("hit_rate_pct"), "low_sample": total < 3, "asof": item.get("updated_at")}
    pending = origins - result.keys()
    if not pending:
        return result
    today = (today or date.today()).isoformat()
    counters = defaultdict(Counter)
    scored = _scored(vault)
    with reader(vault, CLAIMS_OUTBOX_PATH) as db:
        for row in _records(db, "verifiable_claims", pending, "source_org"):
            if row.get("due_date") and row["due_date"] <= today:
                state = scored.get(row["claim_id"], {}).get("verify_status") or row.get("verify_status")
                counters[row["source_org"]][state or "unknown"] += 1
    for org, counts in counters.items():
        total = sum(counts[k] for k in STATUS if k != "delayed")
        hits = counts["verified_hit"]
        result[org] = {"total": total, "hits": hits, "partial": counts["verified_partial"],
                       "misses": counts["verified_miss"], "invalidated": counts["invalidated"] + counts["falsified"],
                       "pending": sum(counts.values()) - total, "low_sample": total < 3,
                       "rate": round(100 * hits / total, 1) if total else None}
    return result
