"""按入队顺序选择可执行的文章。许可暂停与材料自身的失败、重试次数和到期时间相互独立。"""
from __future__ import annotations


def initialize(db):
    if "paused_error" not in {row[1] for row in db.execute("PRAGMA table_info(workflow)")}:
        db.execute("ALTER TABLE workflow ADD COLUMN paused_error TEXT")


_PAUSE = ("UPDATE workflow SET paused_error=error,error='local_only' "
          "WHERE phase!='ready' AND error IS NOT 'local_only'")


def pause(db, identifiers):
    """在调用者的事务中暂停，重复执行不得覆盖上一次失败。"""
    db.executemany(_PAUSE + " AND sha256=?", ((sha,) for sha in identifiers))


def _prior_error(db, row):
    if row["paused_error"] is not None or not (row["attempts"] or row["next_at"]):
        return row["paused_error"]
    # 老库可能只保留了 local_only。只按相同重试时间追溯原错误，查不到时仍遵守原有退避。
    last = db.execute("""SELECT error FROM workflow_events WHERE scope=? AND kind='article_failed'
        AND error IS NOT NULL AND error!='local_only' AND retry_at=? ORDER BY id DESC LIMIT 1""",
                      (row["sha256"], row["next_at"])).fetchone()
    return last[0] if last else "retry_pending"


def candidates(db, *, allowed, running, attempted, blocked, retry_limit, capacity, now):
    """返回至多 capacity 项和下一次到期时间。签发计划和证据不进入候选列表。"""
    if not allowed and not running and not attempted:
        placeholders = ",".join("?" for _ in blocked)
        with db:
            db.execute(_PAUSE + f" AND (error IS NULL OR error NOT IN ({placeholders}))", tuple(blocked))
        return [], None
    selected, paused, resumed = [], [], []
    wake = None
    rows = db.execute("SELECT sha256,error,attempts,next_at,paused_error FROM workflow WHERE phase!='ready' "
                      "ORDER BY admitted,rowid")
    for row in rows:
        sha, error = row["sha256"], row["error"]
        if sha in running or (attempted is not None and sha in attempted) or error in blocked:
            continue
        if sha not in allowed:
            if error != "local_only":
                paused.append(sha)
            continue
        if error == "local_only":
            error = _prior_error(db, row)
            resumed.append((error, sha))
        if len(selected) >= capacity or error in blocked or row["attempts"] >= retry_limit(error):
            continue
        if row["next_at"] > now:
            wake = min(wake, row["next_at"]) if wake is not None else row["next_at"]
        else:
            selected.append({"sha256": sha, "attempts": row["attempts"]})
    if paused or resumed:
        with db:
            pause(db, paused)
            db.executemany("UPDATE workflow SET error=?,paused_error=NULL "
                           "WHERE sha256=? AND phase!='ready' AND error='local_only'", resumed)
    return selected, wake
