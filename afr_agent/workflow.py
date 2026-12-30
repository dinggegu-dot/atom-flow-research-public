"""AFR-owned file intake, article processing, and batch knowledge updates."""
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from threading import Event, local
import time

from . import article_queue, baseline, entities, intake, locations, reading_store, runtime, semantic, storage, watch_inventory
from .watch_inventory import stamp as _stamp
from .inbox_delta import IntakeWindow
from .intake import (SUPPORTED, InboxChanged, InboxUnavailable, check_inbox_identity, check_intake_roots,
                     exclusive_json, inbox_files, inbox_identity, inside, library_originals,
                     private_json, scan)
from .library import RequestError

RETRY_LIMIT = 3
TRANSIENT_RETRY_LIMIT = 6
INFRA_ERRORS = frozenset({
    "antigravity_network",
    "antigravity_rate_limited",
    "antigravity_timeout",
    "antigravity_crashed",
    "antigravity_authentication",
    "codex_rate_limited",
    "codex_timeout",
    "codex_authentication",
})
AUTH_ERRORS = frozenset({"antigravity_authentication", "codex_authentication"})
CIRCUIT_BASE_COOLDOWN = 45
CIRCUIT_MAX_COOLDOWN = 300
CIRCUIT_FAILURE_THRESHOLD = 2
CONTROL_QUEUE_DIR = ".afr/control-queue"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_SCOPE_HEX = re.compile(r"[0-9a-f]{8,64}")
KNOWLEDGE_BATCH_SIZE = 10
KNOWLEDGE_PEER_LIMIT = 4
ARTICLE_WORKERS = 2
MAX_ARTICLE_WORKERS = 12
KNOWLEDGE_WORKERS = 1
MAX_KNOWLEDGE_WORKERS = 4
KNOWLEDGE_MAX_WAIT_SECONDS = 120
KNOWLEDGE_CURATOR_WAIT_SECONDS = 30
KNOWLEDGE_FINAL_REVIEW_GRACE_SECONDS = 5
KNOWLEDGE_MODES = ("curator", "batch")
ARTICLE_NEEDS_RETRY = frozenset({"review_requires_human", "requires_ocr", "oversized_unit"})


def resolve_article_workers(value=None):
    """解析并校验单篇并行工人数（默认 2，支持 1–12，亦可读 AFR_ARTICLE_WORKERS 环境变量）。"""
    if value is None:
        raw = os.environ.get("AFR_ARTICLE_WORKERS", "").strip()
        if not raw:
            return ARTICLE_WORKERS
        try:
            parsed = int(raw)
        except ValueError:
            return ARTICLE_WORKERS
        return max(1, min(parsed, MAX_ARTICLE_WORKERS))
    if type(value) is not int or not 1 <= value <= MAX_ARTICLE_WORKERS:
        raise RequestError("invalid_request")
    return value


def resolve_knowledge_workers(value=None):
    """解析并校验知识策展并行泳道数（默认 1，支持 1–4，亦可读 AFR_KNOWLEDGE_WORKERS 环境变量）。"""
    if value is None:
        raw = os.environ.get("AFR_KNOWLEDGE_WORKERS", "").strip()
        if not raw:
            return KNOWLEDGE_WORKERS
        try:
            parsed = int(raw)
        except ValueError:
            return KNOWLEDGE_WORKERS
        return max(1, min(parsed, MAX_KNOWLEDGE_WORKERS))
    if type(value) is not int or not 1 <= value <= MAX_KNOWLEDGE_WORKERS:
        raise RequestError("invalid_request")
    return value


def database(vault):
    state = inside(vault, ".afr")
    state.mkdir(exist_ok=True)
    path = inside(vault, ".afr/workflow.sqlite")
    db = storage.connect(path)
    try:
        db.row_factory = sqlite3.Row
        storage.initialize(db, path, _create_schema)
        return db
    except BaseException:
        db.close()
        raise


def _create_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS workflow (
        sha256 TEXT PRIMARY KEY, folder TEXT NOT NULL, admitted INTEGER NOT NULL,
        phase TEXT NOT NULL DEFAULT 'admitted', error TEXT,
        attempts INTEGER NOT NULL DEFAULT 0, next_at INTEGER NOT NULL DEFAULT 0,
        plan TEXT, deferred TEXT, question_count INTEGER
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS cross_article_review (
        scope TEXT PRIMARY KEY, state TEXT NOT NULL, error TEXT,
        attempts INTEGER NOT NULL DEFAULT 0, next_at INTEGER NOT NULL DEFAULT 0,
        result TEXT
    )""")
    db.execute("CREATE TABLE IF NOT EXISTS domain_navigation (sha256 TEXT PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS domain_navigation_verified (sha256 TEXT PRIMARY KEY)")
    db.execute("""CREATE TABLE IF NOT EXISTS automatic_admission (
        sha256 TEXT NOT NULL, inbox_path TEXT NOT NULL, inbox_inode INTEGER NOT NULL,
        PRIMARY KEY (sha256, inbox_path, inbox_inode)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS knowledge_batches (
        scope TEXT PRIMARY KEY, state TEXT NOT NULL, error TEXT,
        attempts INTEGER NOT NULL DEFAULT 0, next_at INTEGER NOT NULL DEFAULT 0,
        result TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS knowledge_sources (
        sha256 TEXT PRIMARY KEY, scope TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS knowledge_article_terms (
        sha256 TEXT PRIMARY KEY, revision TEXT NOT NULL, focus TEXT NOT NULL, context TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS workflow_events (
        id INTEGER PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL,
        error TEXT, retry_at INTEGER, detail TEXT
    )""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(workflow_events)")}
    if "detail" not in columns:
        db.execute("ALTER TABLE workflow_events ADD COLUMN detail TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS workflow_admitted ON workflow(admitted)")
    db.execute("CREATE INDEX IF NOT EXISTS workflow_ready ON workflow(admitted) WHERE phase='ready'")
    db.execute("CREATE INDEX IF NOT EXISTS workflow_events_scope ON workflow_events(kind,scope,id)")
    db.execute("CREATE INDEX IF NOT EXISTS workflow_events_timeline ON workflow_events(scope,kind,at)")
    # 首次迁移会写入一行版本标识，不把写锁带给调用者。
    with db:
        article_queue.initialize(db)
        watch_inventory.track_admissions(db)


def status(vault, *, connection=None, compact=False):
    """完整状态沿用现有字段。查看空库或旧库时不创建数据库或迁移表。"""
    # 监听线程在自己的事务提交后直接读同一连接，避免与后台线程关闭 WAL 的时点竞争。
    context = (contextlib.nullcontext(connection) if connection is not None
               else reading_store.reader(vault, ".afr/workflow.sqlite"))
    with context as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} if db else set()
        if "workflow" not in tables:
            return {"articles": [], "cross_article_review": None, "knowledge_summary": None}
        if compact:
            # 常驻进程只需要数量。完整详情仍由 status 按需查询，不在每轮构造所有文章和待办。
            errors = Counter()
            total = ready = 0
            for phase, error, count in db.execute("SELECT phase,error,count(*) FROM workflow GROUP BY phase,error"):
                total += count
                if phase == "ready":
                    ready += count
                if error:
                    errors[error] += count
            report = {"article_totals": dict(total=total, ready=ready, article_errors=dict(errors))}
        else:
            report = {"articles": [dict(row) for row in db.execute(
                "SELECT sha256,folder,admitted,phase,error,attempts,next_at,question_count,deferred "
                "FROM workflow ORDER BY admitted, rowid"
            )]}
        columns = "state,error,attempts,result"
        review = (db.execute(f"SELECT {columns} FROM cross_article_review ORDER BY rowid DESC LIMIT 1").fetchone()
                  if "cross_article_review" in tables else None)
        knowledge = (db.execute(f"SELECT {columns} FROM knowledge_batches ORDER BY rowid DESC LIMIT 1").fetchone()
                     if "knowledge_batches" in tables else None)
    if not compact:
        mapping = locations.load(vault)
        for row in report["articles"]:
            row["folder"] = locations.resolve(row["folder"], mapping)
            row["deferred"] = json.loads(row["deferred"]) if row["deferred"] is not None else []

    def details(row):
        if row is None:
            return None
        value = dict(row)
        value["result"] = json.loads(value["result"]) if value["result"] else None
        return value

    return {**report, "cross_article_review": details(review), "knowledge_summary": details(knowledge)}


def process_article(vault, identifier, approvals, *, preserve_original, runtime_config=None):
    kwargs = {"preserve_original": preserve_original}
    if runtime_config is not None:
        kwargs["runtime_config"] = runtime_config
    hints = semantic.load_targeted_hints(vault, identifier)
    if hints:
        kwargs["targeted_hints"] = hints
    result = semantic.process(vault, identifier, approvals, **kwargs)
    if result["state"] == "existing_publication":
        raise RequestError("legacy_publication_requires_review")
    if hints:
        semantic.clear_targeted_hints(vault, identifier)
    count = result.get("topics")
    if count is None:
        count = len(semantic.reviewed_plan(vault, identifier)["groups"])
    return count


def retry_limit_for(error):
    """外部基础设施瞬时故障允许更多次退避重试，内容校读问题保持原有 3 次上限。"""
    return TRANSIENT_RETRY_LIMIT if error in INFRA_ERRORS else RETRY_LIMIT


def _event(db, scope, kind, error=None, retry_at=None, detail=None):
    cleaned_detail = str(detail)[:240] if detail else None
    db.execute("INSERT INTO workflow_events(scope,kind,at,error,retry_at,detail) VALUES (?,?,?,?,?,?)",
               (scope, kind, time.time(), error, retry_at, cleaned_detail))


def _retry_delay(error, attempts):
    if error in {"codex_rate_limited", "antigravity_rate_limited"}:
        if attempts <= 2:
            return 120 * max(1, attempts)
        return min(5400, 150 * (2 ** attempts))
    if error in AUTH_ERRORS:
        return min(1800, 300 * max(1, attempts))
    if error in {"antigravity_network", "antigravity_crashed", "antigravity_timeout", "codex_timeout"}:
        return min(900, 30 * (2 ** max(0, attempts - 1)))
    return 30 * max(1, attempts)


def _exception_detail(exc):
    if isinstance(exc, RequestError):
        return getattr(exc, "detail", None)
    tb = getattr(exc, "__traceback__", None)
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    if tb is not None:
        return f"{type(exc).__name__}@{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}"
    return type(exc).__name__


def record_failure(db, row, exc):
    error = str(exc) if isinstance(exc, RequestError) else "local_io_failed"
    detail = _exception_detail(exc)
    if error == "local_only":
        with db:
            article_queue.pause(db, [row["sha256"]])
            _event(db, row["sha256"], "article_failed", error, detail=detail)
        return error, detail
    attempts = row["attempts"] + 1
    next_at = 0 if error in ARTICLE_NEEDS_RETRY else int(time.time()) + _retry_delay(error, attempts)
    with db:
        if error in {"revision_changed", "existing_question_required"}:
            db.execute("UPDATE workflow SET plan=NULL WHERE sha256=?", (row["sha256"],))
        db.execute("UPDATE workflow SET error=?,attempts=?,next_at=? WHERE sha256=?",
                   (error, attempts, next_at, row["sha256"]))
        _event(db, row["sha256"], "article_failed", error, next_at, detail=detail)
    return error, detail


def _signed_knowledge_terms(vault, db, versions, folders):
    from .knowledge import _words

    records = {}
    missing = []
    for sha in versions:
        review = semantic.receipt(vault, sha, "review")
        publication = semantic.receipt(vault, sha, "publication")
        try:
            files = (review.stat(), publication.stat())
            revision = "v3:" + ":".join(f"{item.st_ino}-{item.st_size}-{item.st_mtime_ns}" for item in files)
            previous = db.execute("SELECT * FROM knowledge_article_terms WHERE sha256=?", (sha,)).fetchone()
            if previous and previous["revision"] == revision:
                records[sha] = (set(json.loads(previous["focus"])), set(json.loads(previous["context"])))
                continue
            signed = semantic.read_json(review)
            published = semantic.read_json(publication)
            plan = signed.get("plan", {})
            if (plan.get("sha256") != sha or signed.get("version") != semantic.REVIEW_VERSION
                    or published.get("sha256") != sha or published.get("state") != "published"
                    or signed.get("plan_sha256") != published.get("plan_sha256")
                    or signed.get("plan_sha256") != semantic.fingerprint(plan)):
                continue
            title = re.sub(r"(?<![a-f0-9])[a-f0-9]{8,64}(?![a-f0-9])", "",
                           folders.get(sha, "").rsplit("/", 1)[-1])
            groups = plan["groups"]
            viewpoint_terms = [
                f"{record.get('judgment', '')} {record.get('speaker', '')} {' '.join(record.get('entities', ()))}"
                for group in groups for record in group.get("viewpoints", ())
                if isinstance(record, dict)
            ]
            focus = entities.expand_terms(_words(" ".join([
                title,
                *(group["title"] + " " + group["branch"] for group in groups),
                *viewpoint_terms,
            ])))
            context = entities.expand_terms(_words(" ".join(group["summary"][:200] for group in groups)))
        except (OSError, RequestError, KeyError, TypeError, AttributeError, ValueError):
            continue
        records[sha] = (focus, context)
        missing.append((sha, revision, json.dumps(sorted(focus), ensure_ascii=False),
                        json.dumps(sorted(context), ensure_ascii=False)))
    if missing:
        with db:
            db.executemany("""INSERT INTO knowledge_article_terms VALUES (?,?,?,?)
                ON CONFLICT(sha256) DO UPDATE SET revision=excluded.revision,
                focus=excluded.focus,context=excluded.context""", missing)
    return records


def _related_knowledge_sources(vault, db, new, candidates, folders, limit):
    from .knowledge import STATE, _state, _words

    if not candidates or not limit:
        return []
    incoming = _signed_knowledge_terms(vault, db, new, folders)
    if not incoming:
        return []
    terms = _signed_knowledge_terms(vault, db, candidates, folders)
    labels = defaultdict(list)
    try:
        ledger = _state(inside(vault, f"{STATE}/ledger.json"), select=lambda *_: ("sha256",))
    except (OSError, RequestError):
        ledger = {}
    eligible = set(candidates) & terms.keys()
    for topic in ledger.get("topics", {}).values():
        subjects = _words(topic["object"])
        dimensions = _words(topic["dimension"])
        for event in topic["events"]:
            if event["sha256"] in eligible:
                labels[event["sha256"]].append((subjects, dimensions))
    frequency = Counter(term for sha in eligible for term in terms[sha][0])

    # 按每篇新来料分别排序再轮询取优，防止单篇热门文章吃光全部旧出处名额。
    per_incoming = []
    for inc_sha, (title, summary) in incoming.items():
        matches = []
        for sha in candidates:
            if sha not in eligible:
                continue
            focus, context = terms[sha]
            shared = (focus & title) | (focus & summary) | (context & title)
            focused = focus & title
            # 必须存在具体标题/主线/签发观点的交集或对象与维度同时吻合。通用摘要词不能独自匹配。
            direct = (sum(1 / frequency.get(term, 1) for term in shared)
                      if len(shared) >= 2 and focused else 0)
            known = max((2 + len(title & subjects) + len((title | summary) & dimensions)
                         for subjects, dimensions in labels[sha]
                         if subjects and len(title & subjects) >= (len(subjects) + 1) // 2
                         and dimensions and len((title | summary) & dimensions) >= (len(dimensions) + 1) // 2),
                        default=0)
            score = max(direct, known)
            if score:
                matches.append((score, sha))
        if matches:
            matches.sort(key=lambda match: (-match[0], match[1]))
            per_incoming.append((matches[0][0], inc_sha, matches))
    per_incoming.sort(key=lambda item: (-item[0], item[1]))

    selected = []
    selected_set = set()
    cursors = [0] * len(per_incoming)
    while len(selected) < limit:
        progressed = False
        for idx, (_, _, matches) in enumerate(per_incoming):
            while cursors[idx] < len(matches) and matches[cursors[idx]][1] in selected_set:
                cursors[idx] += 1
            if cursors[idx] < len(matches):
                _, peer = matches[cursors[idx]]
                cursors[idx] += 1
                selected.append(peer)
                selected_set.add(peer)
                progressed = True
                if len(selected) >= limit:
                    break
        if not progressed:
            break
    return selected


_GENERIC_LANE_TOKENS = frozenset({
    "原文未明示", "作者", "研报", "调研", "行业调研", "业调", "报告", "分析师", "机构", "行业",
    "公司", "市场", "中国", "全球", "预计", "可能", "认为", "表示", "指出", "同比", "环比",
    "增长", "下降", "提升", "持续", "阶段", "目前", "未来", "主要", "核心", "方面",
    "纪要", "直播", "分享", "交流", "会议", "问答", "摘要", "专题", "深度", "研究", "逻辑",
})
_DATE_NOISE_TERM = re.compile(r"^(?:\d{1,4}[年月日至号]?|[年月]\d{1,2}|q[1-4]|h[12]|\d{4}-\d{1,2}(?:-\d{1,2})?|上半年|下半年|一季度|二季度|三季度|四季度)$")


def _folder_domain(folder):
    parts = (folder or "").split("/")
    return parts[1] if len(parts) >= 3 and parts[0] == "资料档案" else ""


def _signal_terms(focus):
    """过滤日期、月份与高频通用措辞，保留能代表具体实体/主题的冲突检测词。"""
    return {
        term for term in focus
        if term not in _GENERIC_LANE_TOKENS and not _DATE_NOISE_TERM.fullmatch(term)
    }


def _terms_conflict(left_terms, right_terms):
    shared = left_terms & right_terms
    if not shared:
        return False
    # 命中任一受控实体别名（如英伟达/台积电/CoWoS/HBM等）即视为相关，串行以保障时间线衔接。
    if any(term in entities._TOKEN_TO_GROUP for term in shared):
        return True
    # 无受控实体命中时，要求至少 4 个高区分度主题词重合（且占较短集合 >=25%），避免普通词/日期误杀并行度。
    smallest = min(len(left_terms), len(right_terms))
    return len(shared) >= 4 and len(shared) * 4 >= smallest


def _batch_focus_terms(vault, db, shas, folders):
    terms = _signed_knowledge_terms(vault, db, shas, folders)
    union = set()
    for sha in shas:
        focus, _ = terms.get(sha, (set(), set()))
        union.update(_signal_terms(focus))
    return union


def _pick_curator_batch(vault, db, new, folders, limit, *,
                        excluded_terms=frozenset(), preferred_avoid_domains=frozenset(),
                        split_unrelated=False):
    """策展模式优先调度最新投放的已签发文章，并按不重叠实体/焦点词支持多泳道安全并行。"""
    if not new:
        return []
    need_terms = len(new) > limit or bool(excluded_terms) or split_unrelated
    terms = _signed_knowledge_terms(vault, db, new, folders) if need_terms else {}
    if excluded_terms:
        # 仅挑选与所有正在运行泳道在实体/高区分度焦点词上不冲突的文章，避免并发改撞同一主题。
        eligible = [
            sha for sha in new
            if not _terms_conflict(_signal_terms(terms.get(sha, (set(), set()))[0]), excluded_terms)
        ]
        if not eligible:
            return []
        # 优先不同领域泳道，其次按最新投放顺序挑选锚点。
        diff_domain = [sha for sha in eligible if _folder_domain(folders.get(sha, "")) not in preferred_avoid_domains]
        anchor = diff_domain[-1] if diff_domain else eligible[-1]
        pool = [sha for sha in reversed(eligible) if sha != anchor]
    else:
        if len(new) <= limit and not split_unrelated:
            return list(new)
        anchor = new[-1]
        pool = list(reversed(new[:-1]))

    anchor_focus, anchor_ctx = terms.get(anchor, (set(), set()))
    anchor_sig = _signal_terms(anchor_focus)
    scored = []
    for pos, sha in enumerate(pool):
        focus, ctx = terms.get(sha, (set(), set()))
        sig = _signal_terms(focus)
        overlap = len(anchor_sig & sig) * 3 + len((anchor_sig | _signal_terms(anchor_ctx)) & (sig | _signal_terms(ctx)))
        scored.append((overlap, -pos, sha))
    scored.sort(reverse=True)
    # 有实质词项亲和度时聚到同批；多泳道模式下仅在确属相关主题时合批，其余无关稿件交由其他泳道并行处理。
    threshold = 6 if split_unrelated else 3
    related = [
        sha for overlap, _, sha in scored
        if overlap >= threshold or (split_unrelated and _terms_conflict(anchor_sig, _signal_terms(terms.get(sha, (set(), set()))[0])))
    ][:limit - 1]
    return [anchor, *related] if related else [anchor]


def _knowledge_batch(vault, db, versions, folders, *, allow_new=True, mode="batch",
                     active_scopes=frozenset(), excluded_terms=frozenset(),
                     preferred_avoid_domains=frozenset(), split_unrelated=False):
    from . import curator

    authorized = set(versions)
    now = time.time()
    ready = db.execute("SELECT scope FROM knowledge_batches WHERE state IN ('ready','no_common_topic')").fetchall()
    ready_scopes = {scope for (scope,) in ready}
    pending = db.execute("""SELECT * FROM knowledge_batches
        WHERE state IN ('working','pending') ORDER BY rowid""").fetchall()
    for row in pending:
        if row["scope"] in active_scopes:
            continue
        manifest = json.loads(row["result"])
        if not set(manifest["versions"]).issubset(authorized):
            with db:
                db.execute("UPDATE knowledge_batches SET state='superseded',error='local_only' WHERE scope=?",
                           (row["scope"],))
                db.execute("DELETE FROM knowledge_sources WHERE scope=?", (row["scope"],))
        elif mode == "curator" and manifest.get("mode") != "curator":
            # 切入策展模式时释放旧大批量中断任务，改由轻量化增量策展接管。
            with db:
                db.execute("UPDATE knowledge_batches SET state='superseded',error='mode_upgraded' WHERE scope=?",
                           (row["scope"],))
                db.execute("DELETE FROM knowledge_sources WHERE scope=?", (row["scope"],))
        elif row["attempts"] < retry_limit_for(row["error"]) and row["next_at"] <= now:
            if excluded_terms and _terms_conflict(_batch_focus_terms(vault, db, manifest["new_versions"], folders), excluded_terms):
                continue
            if row["state"] != "working":
                with db:
                    db.execute("UPDATE knowledge_batches SET state='working' WHERE scope=?", (row["scope"],))
                row = db.execute("SELECT * FROM knowledge_batches WHERE scope=?", (row["scope"],)).fetchone()
            return row, manifest
    if not allow_new:
        return None, None

    observed = dict(db.execute("SELECT sha256,scope FROM knowledge_sources"))
    completed = [sha for sha in versions if observed.get(sha) in ready_scopes]
    new = [sha for sha in versions if sha not in observed]
    if not new:
        return None, None
    if mode == "curator":
        picked = _pick_curator_batch(
            vault, db, new, folders, curator.MAX_CURATOR_BATCH,
            excluded_terms=excluded_terms, preferred_avoid_domains=preferred_avoid_domains,
            split_unrelated=split_unrelated,
        )
        if not picked:
            return None, None
        manifest = {"versions": sorted(picked), "new_versions": sorted(picked), "mode": "curator"}
    else:
        # 旧批量模式：第一批可一并比较十篇，续批为允许使用的既有出处保留位置。
        comparison_count = min(len(new), KNOWLEDGE_BATCH_SIZE - 2)
        peer_limit = min(KNOWLEDGE_PEER_LIMIT, KNOWLEDGE_BATCH_SIZE - comparison_count)
        peers = _related_knowledge_sources(vault, db, new[:comparison_count], completed, folders, peer_limit)
        new = new[:KNOWLEDGE_BATCH_SIZE - len(peers)] if not peers else new[:comparison_count]
        manifest = {"versions": sorted(new + peers), "new_versions": sorted(new)}
    scope = semantic.fingerprint(manifest)
    with db:
        db.execute("""INSERT INTO knowledge_batches (scope,state,result) VALUES (?,'working',?)
                   ON CONFLICT(scope) DO UPDATE SET state='working',attempts=0,next_at=0,
                   error=NULL,result=excluded.result""", (scope, json.dumps(manifest)))
        db.executemany("INSERT INTO knowledge_sources VALUES (?,?)",
                       ((sha, scope) for sha in manifest["new_versions"]))
    return db.execute("SELECT * FROM knowledge_batches WHERE scope=?", (scope,)).fetchone(), manifest


def _in_final_review(vault, sha):
    """文章已产出初稿且尚未签发，处于签发前校读或返工阶段。"""
    try:
        folder = inside(vault, f".afr/analysis/{sha}")
    except RequestError:
        return False
    if not folder.is_dir():
        return False
    return any(folder.glob("*-reader.json")) or any(folder.glob("*-source_topics.json"))


def _knowledge_rows(db, allowed, *, unassigned_only=False):
    """只读可供知识总结使用的签发稿。等待中的原文不查签发时间，不读目录。"""
    if not allowed:
        return []
    where = "AND s.sha256 IS NULL" if unassigned_only else ""
    params = ()
    if len(allowed) <= 256:
        # 刚授权一篇时按主键找它，避免为大量未获准的签发稿逐篇查时间和排序。
        params = tuple(allowed)
        where += " AND w.sha256 IN (" + ",".join("?" for _ in params) + ")"
    rows = db.execute(f"""SELECT w.sha256,w.folder,s.scope,
        COALESCE((SELECT e.at FROM workflow_events e WHERE e.kind='article_signed' AND e.scope=w.sha256
                  ORDER BY e.id DESC LIMIT 1), w.admitted) AS signed_at
        FROM workflow w LEFT JOIN knowledge_sources s USING(sha256)
        WHERE w.phase='ready' {where} ORDER BY w.admitted,w.rowid""", params)
    return [row for row in rows if row["sha256"] in allowed]


def _new_knowledge_at(vault, db, allowed, approved, knowledge_mode, now):
    """派发和领取共享同一等待条件。只须区分还有零篇、一篇或多篇可签发。"""
    earliest = min((row["signed_at"] for row in approved if row["scope"] is None), default=None)
    if earliest is None:
        return None
    ready_at = earliest + (KNOWLEDGE_CURATOR_WAIT_SECONDS if knowledge_mode == "curator"
                           else KNOWLEDGE_MAX_WAIT_SECONDS)
    if now >= ready_at + KNOWLEDGE_FINAL_REVIEW_GRACE_SECONDS:
        return ready_at
    # 退避、耗尽重试、需要人工处理或未获准的文章均不能拖住已签发批次。
    last = None
    for row in db.execute("SELECT sha256,error,attempts,next_at FROM workflow WHERE phase!='ready'"):
        error = row["error"]
        if (row["sha256"] not in allowed or error in ARTICLE_NEEDS_RETRY
                or row["attempts"] >= retry_limit_for(error)
                or (error not in (None, "local_only") and row["next_at"] > now)):
            continue
        if now < ready_at or last is not None:
            return ready_at
        last = row["sha256"]
    if last is None:
        return now
    return ready_at + KNOWLEDGE_FINAL_REVIEW_GRACE_SECONDS if _in_final_review(vault, last) else ready_at


def _claim_knowledge_batch(vault, db, approvals, *, runtime_config=None, knowledge_mode="batch",
                           active_scopes=frozenset(), excluded_terms=frozenset(),
                           preferred_avoid_domains=frozenset(), split_unrelated=False):
    config = runtime.ensure(runtime_config)
    allowed = semantic.approved_versions(approvals, destination=config.required_destinations(runtime.KNOWLEDGE_ROLES))
    approved = _knowledge_rows(db, allowed)
    now = time.time()
    ready_at = _new_knowledge_at(vault, db, allowed, approved, knowledge_mode, now)
    versions = [row["sha256"] for row in approved]
    folders = {row["sha256"]: row["folder"] for row in approved}
    state, manifest = _knowledge_batch(
        vault, db, versions, folders,
        allow_new=ready_at is not None and ready_at <= now, mode=knowledge_mode,
        active_scopes=active_scopes, excluded_terms=excluded_terms,
        preferred_avoid_domains=preferred_avoid_domains,
        split_unrelated=split_unrelated,
    )
    return state, manifest, folders


def _record_knowledge_outcome(db, scope, manifest, result):
    phase = "ready"
    if result.get("topics") == 0:
        if result.get("deferred_topics"):
            phase = "needs_retry"
        else:
            phase = "no_common_topic"
    with db:
        db.execute("UPDATE knowledge_batches SET state=?,error=NULL,next_at=0,result=? WHERE scope=?",
                   (phase, json.dumps({**manifest, **result}, ensure_ascii=False), scope))
        _event(db, scope, "knowledge_finished")


def _record_knowledge_failure(db, scope, previous_attempts, exc):
    error = str(exc) if isinstance(exc, RequestError) else "local_io_failed"
    detail = _exception_detail(exc)
    attempts = previous_attempts + 1
    next_at = int(time.time()) + _retry_delay(error, attempts)
    with db:
        db.execute("UPDATE knowledge_batches SET state='pending',error=?,attempts=?,next_at=? WHERE scope=?",
                   (error, attempts, next_at, scope))
        _event(db, scope, "knowledge_failed", error, next_at, detail=detail)
    return error, detail


def supplement_knowledge(vault, db, approvals, *, runtime_config=None, knowledge_mode="batch"):
    from . import curator, knowledge

    state, manifest, _ = _claim_knowledge_batch(
        vault, db, approvals, runtime_config=runtime_config, knowledge_mode=knowledge_mode,
    )
    if state is None:
        return
    scope = state["scope"]
    with db:
        _event(db, scope, "knowledge_started")
    try:
        if manifest.get("mode") == "curator" or knowledge_mode == "curator":
            result = curator.run(vault, manifest["new_versions"], approvals, runtime_config=runtime_config)
        else:
            kwargs = {"new_version_ids": manifest["new_versions"]}
            if runtime_config is not None:
                kwargs["runtime_config"] = runtime_config
            result = knowledge.run(vault, manifest["versions"], approvals, **kwargs)
    except (RequestError, OSError, sqlite3.Error) as exc:
        error, detail = _record_knowledge_failure(db, scope, state["attempts"], exc)
        return ("failed", error, detail)
    _record_knowledge_outcome(db, scope, manifest, result)
    return ("ok", None, None)


def seed_baseline(vault, inbox, *, legacy_roots=(), legacy_db=None):
    from . import domain_index

    check_intake_roots(vault, inbox)
    with watcher_lock(vault):
        path = inside(vault, ".afr/automatic-baseline.json")
        if path.exists():
            raise RequestError("baseline_exists")
        identity = inbox_identity(inbox)
        historical = {intake.source_digest(file) for file in library_originals(vault)}
        for root in (inbox, *legacy_roots):
            if not root.is_dir():
                raise RequestError("invalid_path")
            historical.update(intake.source_digest(file) for file in inbox_files(root, strict=True)
                              if file.suffix.lower() in SUPPORTED)
        for filename, queries in (
            ("intake.sqlite", {"articles": "SELECT sha FROM articles",
                               "seen": "SELECT sha FROM seen"}),
            ("workflow.sqlite", {"workflow": "SELECT sha256 FROM workflow"}),
        ):
            db_path = inside(vault, f".afr/{filename}")
            if db_path.is_file():
                with contextlib.closing(storage.connect(db_path, readonly=True)) as db:
                    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    for table, query in queries.items():
                        if table in tables:
                            historical.update(sha for (sha,) in db.execute(query))
        if legacy_db is not None:
            with contextlib.closing(storage.connect(legacy_db, readonly=True)) as db:
                historical.update(sha for (sha,) in db.execute("""
                    SELECT json_extract(a.value, '$.object_sha256')
                    FROM evidence_snapshots s, json_each(s.artifact_manifest_json) a
                """))
        if any(not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha) for sha in historical):
            raise RequestError("invalid_baseline")
        if inbox_identity(inbox) != identity:
            raise RequestError("inbox_changed")
        if not legacy_roots and legacy_db is None:
            domain_index.initialize_if_empty(vault)
        exclusive_json(path, {"version": 1, "inbox": identity, "sha256": sorted(historical)})
    return {"historical_versions": len(historical)}


class BaselineError(RequestError):
    """自动授权基线不可用，本次只收录本地原文。"""


def _historical(path, previous=None):
    try:
        return baseline.read(path, previous)
    except FileNotFoundError as exc:
        raise BaselineError("baseline_required") from exc
    except (OSError, ValueError, RecursionError) as exc:
        raise BaselineError("invalid_baseline") from exc


def read_baseline(path):
    snapshot = _historical(path)
    return json.loads(snapshot.raw), snapshot.versions


def _rebind_baseline_unlocked(vault, inbox, *, old_device, new_device):
    """在已持有 watcher_lock 的前提下原子更新设备号（仅当路径与目录 inode 均一致时允许）。"""
    path = inside(vault, ".afr/automatic-baseline.json")
    try:
        original = path.lstat()
    except FileNotFoundError as exc:
        raise BaselineError("baseline_required") from exc
    state, versions = read_baseline(path)
    canonical, current_device, inode = inbox_identity(inbox)
    if current_device != new_device:
        raise RequestError("inbox_changed")
    result = {"historical_versions": len(versions), "rebound": False}
    if state["inbox"] == [canonical, new_device, inode]:
        return result
    if state["inbox"] != [canonical, old_device, inode]:
        raise BaselineError("invalid_baseline")

    expected = [canonical, new_device, inode]
    state["inbox"][1] = new_device
    # 暂存到同一目录，仅替换设备号，保留历史版本与私有文件权限。
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temporary = stream.name
        try:
            fd = stream.fileno()
            if os.fstat(fd).st_gid != original.st_gid:
                os.fchown(fd, -1, original.st_gid)
            os.fchmod(fd, stat.S_IMODE(original.st_mode))
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(fd)
            if inbox_identity(inbox) != expected or path.lstat() != original:
                raise RequestError("inbox_changed")
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return {**result, "rebound": True}


def _bound_baseline(vault, inbox, approvals, *, auto_rebind_device=False, previous=None):
    check_intake_roots(vault, inbox)
    if approvals is None:
        raise RequestError("approval_path_required")
    for root in (vault, inbox):
        if approvals.resolve().is_relative_to(root.resolve()) or approvals.absolute().is_relative_to(root.absolute()):
            raise RequestError("invalid_approval_path")
    path = inside(vault, ".afr/automatic-baseline.json")
    snapshot = _historical(path, previous)
    try:
        current = tuple(inbox_identity(inbox))
    except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
        raise InboxUnavailable("invalid_path") from exc
    if snapshot.binding != current:
        # macOS 重启后设备号可能顺延；仅当路径和 inode 未变且显式启用自愈时更新。
        prior = snapshot.binding
        if (auto_rebind_device and prior[0] == current[0] and prior[2] == current[2]
                and prior[1] != current[1]):
            _rebind_baseline_unlocked(vault, inbox, old_device=prior[1], new_device=current[1])
            snapshot = _historical(path)
        if snapshot.binding != current:
            raise BaselineError("invalid_baseline")
    return snapshot


def load_baseline(vault, inbox, approvals, *, auto_rebind_device=False):
    snapshot = _bound_baseline(vault, inbox, approvals, auto_rebind_device=auto_rebind_device)
    return list(snapshot.binding), snapshot.versions


def rebind_baseline(vault, inbox, *, old_device, new_device):
    check_intake_roots(vault, inbox)
    if min(old_device, new_device) < 0 or old_device == new_device:
        raise RequestError("invalid_request")
    with watcher_lock(vault):
        return _rebind_baseline_unlocked(vault, inbox, old_device=old_device, new_device=new_device)


def _index_ready_articles(vault, db, errors):
    from .domain_index import ensure_entry

    rows = db.execute("""SELECT sha256,folder FROM workflow WHERE phase='ready' AND NOT EXISTS
        (SELECT 1 FROM domain_navigation_verified WHERE sha256=workflow.sha256)""").fetchall()
    for sha, folder in rows:
        try:
            indexed = ensure_entry(vault, folder, sha)
        except (RequestError, OSError) as exc:
            errors.append({"file": folder, "error": str(exc) if isinstance(exc, RequestError) else type(exc).__name__})
            continue
        if indexed is not None:
            with db:
                # 旧监听器仍可读取原来的单列标记。
                db.execute("INSERT OR IGNORE INTO domain_navigation VALUES (?)", (sha,))
                db.execute("INSERT OR IGNORE INTO domain_navigation_verified VALUES (?)", (sha,))
                _event(db, sha, "article_indexed")


def _knowledge_worker(vault, approvals, runtime_config=None, knowledge_mode="batch"):
    with contextlib.closing(database(vault)) as db:
        kwargs = {}
        if runtime_config is not None:
            kwargs["runtime_config"] = runtime_config
        if knowledge_mode != "batch":
            kwargs["knowledge_mode"] = knowledge_mode
        return supplement_knowledge(vault, db, approvals, **kwargs)


def _run_curator_lane(vault, manifest, approvals, runtime_config=None):
    from . import curator

    return curator.run(vault, manifest["new_versions"], approvals, runtime_config=runtime_config)


class RuntimeCircuitBreaker:
    """基础设施级熔断器：遇到代理/网络/认证抖动时暂停派发并单篇探路，防止整批排队文章白白耗尽重试。"""

    def __init__(self, *, threshold=CIRCUIT_FAILURE_THRESHOLD, base_cooldown=CIRCUIT_BASE_COOLDOWN,
                 max_cooldown=CIRCUIT_MAX_COOLDOWN):
        self.threshold = max(1, int(threshold))
        self.base_cooldown = max(1, int(base_cooldown))
        self.max_cooldown = max(self.base_cooldown, int(max_cooldown))
        self.consecutive_infra = 0
        self.trips = 0
        self.open_until = 0.0
        self.reason = None
        self.probing = False

    @staticmethod
    def is_infra_failure(error, detail=None):
        if error in INFRA_ERRORS:
            return True
        if error == "antigravity_failed" and isinstance(detail, str) and "stage=init" in detail:
            return True
        return False

    def reset(self):
        self.consecutive_infra = 0
        self.trips = 0
        self.open_until = 0.0
        self.reason = None
        self.probing = False

    def record_success(self):
        self.reset()

    def record_failure(self, error, detail=None, *, now=None):
        ts = time.time() if now is None else now
        if not self.is_infra_failure(error, detail):
            self.probing = False
            return False
        self.consecutive_infra += 1
        self.reason = error
        immediate = error in AUTH_ERRORS
        if self.probing or immediate or self.consecutive_infra >= self.threshold:
            self.trips += 1
            self.probing = False
            base = 120 if immediate else self.base_cooldown
            cooldown = min(self.max_cooldown, base * (2 ** (self.trips - 1)))
            self.open_until = ts + cooldown
            return True
        return False

    def allow_dispatch(self, *, active_count, now=None):
        if self.trips == 0:
            return True
        ts = time.time() if now is None else now
        if ts < self.open_until:
            return False
        # 冷却结束后进入半开探路状态，全系统只放行 1 个任务探路。
        return active_count == 0 and not self.probing

    def mark_probe_dispatched(self):
        if self.trips > 0:
            self.probing = True

    def next_wakeup(self, *, now=None):
        if self.trips == 0:
            return None
        ts = time.time() if now is None else now
        return self.open_until if self.open_until > ts else None

    def snapshot(self, *, now=None):
        if self.trips == 0:
            return None
        ts = time.time() if now is None else now
        return {
            "state": "open" if ts < self.open_until else "half_open",
            "reason": self.reason or "antigravity_network",
            "resume_at": int(self.open_until),
            "trips": self.trips,
        }


class WatchJobs:
    """跨轮保留任务。单路知识处理可用独立连接提交回执，主线程负责文章和多路调度。"""

    def __init__(self, *, article_workers=None, knowledge_workers=None, intake_batch_size=None):
        if intake_batch_size is not None and (type(intake_batch_size) is not int or not 1 <= intake_batch_size <= 256):
            raise RequestError("invalid_request")
        self.intake_batch_size = intake_batch_size
        self.pending_paths = ()
        self.article_workers = resolve_article_workers(article_workers)
        self.knowledge_workers = resolve_knowledge_workers(knowledge_workers)
        self._article_pool = ThreadPoolExecutor(max_workers=self.article_workers)
        self._knowledge_pool = ThreadPoolExecutor(max_workers=self.knowledge_workers)
        self.articles = {}
        self._knowledge = None
        self._knowledge_lanes = {}
        self.knowledge_error = None
        self._next_retry = None
        self.breaker = RuntimeCircuitBreaker()
        self.stopping = Event()
        self.idle = None
        self.inventory = None
        self.baseline = None
        self.validated_intake_roots = None
        self._settle_at = None
        from .knowledge import SourceDateIndex
        self.dates = SourceDateIndex()
        self.date_inputs = None
        self.date_revision = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stopping.set()
        try:
            self._article_pool.shutdown(cancel_futures=True)
        finally:
            self._knowledge_pool.shutdown(cancel_futures=True)

    def _active_total(self):
        running_kb = len(self._knowledge_lanes) + (1 if self._knowledge is not None and not self._knowledge.done() else 0)
        return len(self.articles) + running_kb

    def complete_articles(self, db):
        for future, row in list(self.articles.items()):
            if not future.done():
                continue
            del self.articles[future]
            try:
                count = future.result()
            except Exception as exc:
                error, detail = record_failure(db, row, exc)
                self.breaker.record_failure(error, detail)
                continue
            self.breaker.record_success()
            with db:
                db.execute("""UPDATE workflow SET phase='ready',error=NULL,next_at=0,deferred=?,question_count=0
                    WHERE sha256=?""", (json.dumps(list(range(1, count + 1))), row["sha256"]))
                _event(db, row["sha256"], "article_signed")

    def _effective_article_limit(self, config):
        limit = self.article_workers
        route = config.for_role("article_reader")
        if route.runtime == runtime.ANTIGRAVITY and route.fallback_route is None:
            from . import antigravity
            if antigravity.should_failover_model(route.resolved_model, min_five_hour_pct=8):
                return min(limit, 1)
        return limit

    def schedule_articles(self, vault, db, approvals, preserve_original, attempted=None, *, runtime_config=None):
        config = runtime.ensure(runtime_config)
        running = {row["sha256"] for row in self.articles.values()}
        required = config.required_destinations(runtime.ARTICLE_ROLES)
        allowed = semantic.approved_versions(approvals, destination=required)
        now = time.time()
        self._next_retry = self.breaker.next_wakeup(now=now)
        candidates, wake = article_queue.candidates(
            db, allowed=allowed, running=running, attempted=attempted, blocked=ARTICLE_NEEDS_RETRY,
            retry_limit=retry_limit_for, capacity=self.article_workers - len(self.articles), now=now,
        )
        if wake is not None and (self._next_retry is None or wake < self._next_retry):
            self._next_retry = wake

        def recheck(rows):
            current = semantic.approved_versions(approvals, destination=required)
            revoked = [row["sha256"] for row in rows if row["sha256"] not in current]
            if revoked:
                with db:
                    article_queue.pause(db, revoked)
            return [row for row in rows if row["sha256"] in current]

        # 查询额度可能启动供应商 CLI。仅在确有获准任务、到期且有执行名额时查询。
        if not candidates or not self.breaker.allow_dispatch(active_count=self._active_total(), now=now):
            return
        candidates = recheck(candidates)
        if not candidates:
            return
        worker_cap = self._effective_article_limit(config)
        # 查询额度时可能已经撤权。任务真正调用模型前还会按目的地再检查一次。
        for row in recheck(candidates):
            if len(self.articles) >= worker_cap or not self.breaker.allow_dispatch(active_count=self._active_total(), now=now):
                break
            sha = row["sha256"]
            with db:
                _event(db, sha, "article_started")
            if attempted is not None:
                attempted.add(sha)
            kwargs = {"preserve_original": preserve_original}
            if runtime_config is not None:
                kwargs["runtime_config"] = runtime_config
            future = self._article_pool.submit(process_article, vault, sha, approvals, **kwargs)
            self.articles[future] = row
            self.breaker.mark_probe_dispatched()

    def complete_knowledge(self, db):
        for future, lane in list(self._knowledge_lanes.items()):
            if not future.done():
                continue
            del self._knowledge_lanes[future]
            scope = lane["scope"]
            try:
                result = future.result()
            except Exception as exc:
                error, detail = _record_knowledge_failure(db, scope, lane["attempts"], exc)
                self.breaker.record_failure(error, detail)
                if not isinstance(exc, (RequestError, OSError, sqlite3.Error)):
                    self.knowledge_error = "local_io_failed"
                continue
            self.breaker.record_success()
            _record_knowledge_outcome(db, scope, lane["manifest"], result)
            self.knowledge_error = None

    def schedule_knowledge(self, vault, approvals, *, runtime_config=None, knowledge_mode="batch", db=None):
        now = time.time()
        if knowledge_mode != "curator" or self.knowledge_workers <= 1:
            if self._knowledge is None or self._knowledge.done():
                if self._knowledge is not None:
                    outcome = None
                    try:
                        outcome = self._knowledge.result()
                    except Exception as exc:
                        self.knowledge_error = str(exc) if isinstance(exc, RequestError) else "local_io_failed"
                        self.breaker.record_failure(self.knowledge_error, _exception_detail(exc))
                    else:
                        self.knowledge_error = None
                        if isinstance(outcome, tuple) and outcome:
                            if outcome[0] == "ok":
                                self.breaker.record_success()
                            elif outcome[0] == "failed":
                                self.breaker.record_failure(outcome[1], outcome[2])
                        elif self.breaker.probing and not self.articles:
                            self.breaker.probing = False
                    self._knowledge = None
                if not self.breaker.allow_dispatch(active_count=self._active_total(), now=now):
                    return
                # 没有获准的新来源和到期批次时，不再不断启动空任务占住监听器。
                if db is not None:
                    config = runtime.ensure(runtime_config)
                    allowed = semantic.approved_versions(
                        approvals, destination=config.required_destinations(runtime.KNOWLEDGE_ROLES))
                    pending = db.execute(
                        "SELECT next_at,error,attempts FROM knowledge_batches WHERE state IN ('working','pending')"
                    ).fetchall()
                    due = any(row["attempts"] < retry_limit_for(row["error"]) and row["next_at"] <= now
                              for row in pending)
                    if not due:
                        rows = _knowledge_rows(db, allowed, unassigned_only=True)
                        ready_at = _new_knowledge_at(vault, db, allowed, rows, knowledge_mode, now)
                        if ready_at is None:
                            return
                        if ready_at > now:
                            if self._next_retry is None or ready_at < self._next_retry:
                                self._next_retry = ready_at
                            return
                if knowledge_mode != "batch":
                    self._knowledge = self._knowledge_pool.submit(
                        _knowledge_worker, vault, approvals, runtime_config, knowledge_mode,
                    )
                elif runtime_config is not None:
                    self._knowledge = self._knowledge_pool.submit(_knowledge_worker, vault, approvals, runtime_config)
                else:
                    self._knowledge = self._knowledge_pool.submit(_knowledge_worker, vault, approvals)
                self.breaker.mark_probe_dispatched()
            return

        ctx = contextlib.nullcontext(db) if db is not None else contextlib.closing(database(vault))
        with ctx as conn:
            self.complete_knowledge(conn)
            while len(self._knowledge_lanes) < self.knowledge_workers:
                if not self.breaker.allow_dispatch(active_count=self._active_total(), now=now):
                    break
                active_scopes = frozenset(lane["scope"] for lane in self._knowledge_lanes.values())
                active_terms = frozenset().union(*(lane["terms"] for lane in self._knowledge_lanes.values())) if self._knowledge_lanes else frozenset()
                active_domains = frozenset().union(*(lane["domains"] for lane in self._knowledge_lanes.values())) if self._knowledge_lanes else frozenset()
                state, manifest, folders = _claim_knowledge_batch(
                    vault, conn, approvals, runtime_config=runtime_config, knowledge_mode="curator",
                    active_scopes=active_scopes, excluded_terms=active_terms,
                    preferred_avoid_domains=active_domains,
                    split_unrelated=True,
                )
                if state is None:
                    break
                scope = state["scope"]
                with conn:
                    _event(conn, scope, "knowledge_started")
                lane_terms = _batch_focus_terms(vault, conn, manifest["new_versions"], folders)
                lane_domains = frozenset(
                    dom for dom in (_folder_domain(folders.get(sha, "")) for sha in manifest["new_versions"]) if dom
                )
                future = self._knowledge_pool.submit(_run_curator_lane, vault, manifest, approvals, runtime_config)
                self._knowledge_lanes[future] = {
                    "scope": scope,
                    "manifest": manifest,
                    "attempts": state["attempts"],
                    "terms": lane_terms,
                    "domains": lane_domains,
                }
                self.breaker.mark_probe_dispatched()

    def wait(self, seconds):
        futures = list(self.articles)
        if self._knowledge is not None:
            futures.append(self._knowledge)
        futures.extend(self._knowledge_lanes)
        if futures or self._next_retry is not None:
            seconds = min(seconds, 3)
        if len(self.articles) < self.article_workers and self._next_retry is not None:
            seconds = min(seconds, max(0, self._next_retry - time.time()))
        if self.idle is not None:
            seconds = min(seconds, max(0, self.idle["wake"] - time.time()))
        if self._settle_at is not None:
            seconds = min(seconds, max(0, self._settle_at - time.time()))
        if futures:
            wait(futures, timeout=seconds, return_when=FIRST_COMPLETED)
        else:
            time.sleep(seconds)


def _maybe_refresh_fast_outputs(vault, db, errors):
    """AFR 4.0：当已签发文章数或知识账本发生真实变化时，自动增量刷新索引与四路脱敏出箱（空闲轮询 <0.5ms 零开销）。"""
    from . import fast_index, knowledge

    try:
        ready_shas = frozenset(
            row[0] for row in db.execute("SELECT sha256 FROM workflow WHERE phase='ready'")
            if isinstance(row[0], str) and len(row[0]) == 64
        )
        stamp_path = inside(vault, fast_index.OUTPUTS_STAMP_PATH)
        # 空库无需初始化。曾经出箱的库撤下最后一篇后仍需清理派生记录。
        if not ready_shas and not stamp_path.is_file() and not inside(vault, fast_index.CLAIMS_OUTBOX_PATH).is_file():
            return None
        ledger_sig = fast_index._stat_sig(inside(vault, f"{knowledge.STATE}/ledger.json"))
        if stamp_path.is_file():
            try:
                prev = json.loads(stamp_path.read_text(encoding="utf-8"))
                database_sigs = fast_index.output_database_signatures(vault)
                if (fast_index.OUTPUTS_STAMP_VERSION == prev.get("schema")
                        and prev.get("article_scope_tracked") is True
                        and prev.get("index_schema") == fast_index.INDEX_SCHEMA_VERSION
                        and prev.get("signed_articles") == len(ready_shas)
                        and prev.get("signed_hash") == fast_index._version_hash(ready_shas)
                        and prev.get("locations_sig") == fast_index._stat_sig(vault / locations.MANIFEST)
                        and prev.get("taxonomy_sig") == fast_index._stat_sig(entities.shared_taxonomy_path())
                        and prev.get("ledger_sig") == ledger_sig
                        and "missing" not in database_sigs.values()
                        and prev.get("database_sigs") == database_sigs):
                    return None
            except (OSError, ValueError):
                pass
        return fast_index.refresh_all_outputs(vault, ready_shas)
    except (RequestError, OSError, ValueError, sqlite3.Error) as exc:
        errors.append({"file": "fast_outputs", "error": str(exc) if isinstance(exc, RequestError) else type(exc).__name__})
        return None


_last_cycle = local()


def _watch_inputs(vault, approvals, legacy_db):
    paths = [vault / name for name in (
        CONTROL_QUEUE_DIR, ".afr/automatic-baseline.json", locations.MANIFEST, ".afr/legacy-import-manifest.json",
        "资料导入清单.json", ".afr/knowledge-summary/ledger.json", ".afr/knowledge-summary/views.dirty",
    )]
    paths.extend(p for p in (approvals, legacy_db, entities.shared_taxonomy_path()) if p is not None)
    return tuple(_stamp(p) for p in paths)


def _watch_outputs(vault):
    # WAL 存在时数据库主文件时间可以保持不变。外部 retry/补录也必须唤醒。
    from . import fast_index

    databases = (".afr/columns.sqlite", *fast_index.OUTPUT_DATABASES)
    return (watch_inventory.queue_files(vault), _stamp(vault / fast_index.OUTPUTS_STAMP_PATH),
            *(_stamp(vault / (name + suffix)) for name in databases for suffix in ("", "-wal")))


def _busy(jobs):
    return jobs is not None and (jobs.articles or jobs._knowledge is not None or jobs._knowledge_lanes
                                 or jobs.stopping.is_set() or jobs.breaker.snapshot() is not None)


def _idle_hit(snapshot, options, inputs, vault):
    if (not snapshot or snapshot["options"] != options or snapshot["inputs"] != inputs
            or snapshot["wake"] <= time.time() or snapshot["outputs"] != _watch_outputs(vault)):
        return False
    return watch_inventory.same_inbox(snapshot)


def _next_work(db, jobs, approvals, runtime_config):
    if db.execute("SELECT 1 FROM workflow w WHERE phase='ready' AND NOT EXISTS "
                  "(SELECT 1 FROM domain_navigation_verified d WHERE d.sha256=w.sha256) LIMIT 1").fetchone():
        return 0  # 缺失的领域索引可能由用户补回
    due = [jobs._next_retry] if jobs is not None and jobs._next_retry is not None else []
    for row in db.execute("SELECT next_at,attempts,error FROM workflow WHERE phase!='ready' AND error IS NOT 'local_only' "
                          "UNION ALL SELECT next_at,attempts,error FROM knowledge_batches "
                          "WHERE state IN ('working','pending')"):
        if (row["error"] not in ARTICLE_NEEDS_RETRY and row["error"] != "local_only"
                and row["attempts"] < retry_limit_for(row["error"])):
            due.append(row["next_at"])
    if jobs is None:
        config = runtime.ensure(runtime_config)
        allowed = semantic.approved_versions(
            approvals, destination=config.required_destinations(runtime.KNOWLEDGE_ROLES))
        if allowed and any(sha in allowed for sha, in db.execute(
                "SELECT w.sha256 FROM workflow w LEFT JOIN knowledge_sources s USING (sha256) "
                "WHERE phase='ready' AND s.sha256 IS NULL")):
            return 0
    return min(due, default=float("inf"))


def _unavailable_inbox(vault, inbox, jobs, compact, exc):
    if jobs is None or jobs.validated_intake_roots != (vault, inbox):
        raise exc
    # 投放目录可能在同步、挂载或移动时短暂不可用。恢复后从磁盘重核清单和授权。
    jobs.inventory = jobs.baseline = jobs.idle = jobs._settle_at = None
    return {"collected": 0, "settling": 0, "renamed": 0, "errors": [], "unsupported": [],
            **status(vault, compact=compact), "warning": {"code": "inbox_unavailable", "mode": "local_intake_only"}}


def cycle(vault, inbox, approvals=None, *, settle_seconds=2, preserve_original=False, new_articles=False,
          legacy_db=None, rename_generic=False, jobs=None, runtime_config=None, knowledge_mode="batch",
          article_workers=None, auto_rebind_device=False, startup_clock=None, compact=False):
    holder = jobs if jobs is not None else _last_cycle
    options = (vault, inbox, approvals, settle_seconds, preserve_original, new_articles, legacy_db,
               rename_generic, runtime_config, knowledge_mode, article_workers, auto_rebind_device, compact)
    policy = approvals
    inputs = _watch_inputs(vault, policy, legacy_db)
    snapshot = getattr(holder, "idle", None)
    if not _busy(jobs) and _idle_hit(snapshot, options, inputs, vault):
        return dict(snapshot["result"])
    holder.idle = None
    observed = {}
    started = time.time_ns()
    binding = None
    historical = frozenset()
    warning = None
    history = None
    if new_articles:
        try:
            history = _bound_baseline(vault, inbox, approvals, auto_rebind_device=auto_rebind_device,
                                      previous=jobs.baseline if jobs is not None else None)
            binding, historical = list(history.binding), history.versions
        except BaselineError as exc:
            warning = {"code": str(exc), "mode": "local_intake_only"}
        except InboxUnavailable as exc:
            return _unavailable_inbox(vault, inbox, jobs, compact, exc)
    if jobs is not None:
        jobs.baseline = history
    inventory = window = None
    incremental = jobs is not None and warning is None
    if jobs is not None:
        previous, jobs.inventory = jobs.inventory, None
        jobs._settle_at = None
        scan_inputs = watch_inventory.context(vault, legacy_db)
        if incremental and previous and previous.matches(vault, inbox, options, binding, scan_inputs):
            inventory = previous
    try:
        scan_options = dict(legacy=legacy_db, settle_seconds=settle_seconds, observations=observed,
                            rename_generic=rename_generic and warning is None, expected_inbox=binding)
        scan_options["previews"] = warning is None
        # 空闲探测一旦发现变化就必须扫描，不能被下一次轮转探测跳过。
        if inventory and snapshot is None and inventory.no_change():
            observed = inventory.observed
            collected = inventory.unchanged_result()
        else:
            if incremental:
                if jobs.intake_batch_size is not None:
                    window = IntakeWindow(jobs.intake_batch_size, jobs.pending_paths)
                    scan_options["window"] = window
                scan_options.update(previous_scan=inventory.observed if inventory else {},
                                    recheck=inventory.recheck() if inventory else ())
            collected = scan(vault, inbox, **scan_options)
        if jobs is None and binding is not None and collected["added"] and collected["settling"]:
            # 同一批在写稳窗口两侧到达时，先补扫一次，避免等长文校读完才收下剩余材料。
            time.sleep(min(settle_seconds, 2))
            next_scan = scan(vault, inbox, **scan_options)
            next_scan["added"] = collected["added"] + next_scan["added"]
            next_scan["errors"] = collected["errors"] + next_scan["errors"]
            next_scan["renamed"] += collected["renamed"]
            next_scan["dates_recorded"] = next_scan.get("dates_recorded", 0) + collected.get("dates_recorded", 0)
            collected = next_scan
        check_inbox_identity(inbox, binding)
    except InboxUnavailable as exc:
        return _unavailable_inbox(vault, inbox, jobs, compact, exc)
    except InboxChanged:
        return {"collected": 0, "settling": 0, "renamed": 0, "errors": [], "unsupported": [],
                **status(vault, compact=compact), "warning": {"code": "inbox_changed", "mode": "local_intake_only"}}
    if jobs is not None:
        jobs.validated_intake_roots = (vault, inbox)
    result = {
        "collected": len(collected["added"]), "settling": collected["settling"], "renamed": collected["renamed"],
        "errors": collected["errors"], "unsupported": collected["unsupported"],
    }
    if warning is not None:
        # 只冻结本地原文。待识别到获准投放目录后，再把仍在其中的版本纳入处理队列。
        return {**result, **status(vault, compact=compact), "warning": warning}
    if observed.get("previews_pending"):
        result["previews_pending"] = observed["previews_pending"]
    if window is not None:
        jobs.pending_paths = window.pending()
        if jobs.pending_paths:
            result["pending_files"] = len(jobs.pending_paths)
            observed["has_backlog"] = True
            # 扫描后输出库也可能有新写入，提前返回时也要继续消化积压。
            jobs._settle_at = time.time()
    admitted = {row["sha256"]: row["folder"] for row in collected["versions"]}
    # 预览会写入归属记录。日期检查只认此时的数据库，不能给稍后的外部写入背书。
    checked_intake = watch_inventory.database_files(vault, "intake.sqlite") if incremental else None
    added_dates = collected.get("dates_recorded", 0)
    invalid_view = None
    try:
        external_dates = False
        if incremental and (added_dates or checked_intake != jobs.date_inputs):
            revision = watch_inventory.date_revision(vault)
            # 冷启动与首轮扫描之间也可能有人修订旧日期。未经过启动检查的调用者只在首轮完整比对。
            previous = jobs.date_revision if jobs.date_revision is not None else startup_clock
            external_dates = watch_inventory.external_dates(
                previous, revision, added_dates, observed.get("prior_date_revision"))
            jobs.date_revision, jobs.date_inputs = revision, checked_intake
        elif jobs is None and startup_clock is not None and not added_dates:
            external_dates = startup_clock != watch_inventory.date_revision(vault)
        if added_dates or external_dates:
            from . import knowledge
            if external_dates and jobs is not None:
                # 备份恢复或库外补录可能改了旧日期，不能只按本轮新增的版本判断。
                jobs.dates = knowledge.SourceDateIndex()
            knowledge.refresh_views(vault, source_dates_changed=True,
                                    date_index=jobs.dates if jobs is not None else None,
                                    changed_sources=observed.get("dated_sources", ()))
    except (RequestError, OSError, sqlite3.Error) as exc:
        from . import knowledge
        if jobs is not None:
            jobs.date_inputs = jobs.date_revision = ()
        issue = {"file": knowledge.OVERVIEW,
                 "error": str(exc) if isinstance(exc, RequestError) else "local_io_failed"}
        result["errors"].append(issue)
        if issue["error"] == "invalid_knowledge_state":
            invalid_view = issue
    now = int(time.time())
    views_pending = False
    with contextlib.closing(database(vault)) as db:
        generation = db.execute("PRAGMA data_version").fetchone()[0]
        with db:
            db.executemany("INSERT OR IGNORE INTO workflow (sha256,folder,admitted) VALUES (?,?,?)",
                           ((sha, folder, now) for sha, folder in admitted.items()))
            # 空扫描件不能通过重试得到新文字。标记后停止调度，不占用研读或知识等待名额。
            db.executemany("""UPDATE workflow SET error='requires_ocr',next_at=0
                                WHERE sha256=? AND phase!='ready' AND (error IS NULL OR error='local_only')""",
                           ((row["sha256"],) for row in collected["versions"] if row.get("readable") is False))
            if binding is not None:
                # 设备号可由 rebind 更新。只延续同一路径、同一目录 inode 的入队记录。
                inbox_path, _, inbox_inode = binding
                db.executemany("INSERT OR IGNORE INTO automatic_admission VALUES (?,?,?)",
                               ((sha, inbox_path, inbox_inode) for sha in admitted if sha not in historical))
            if incremental:
                revision = watch_inventory.admission_revision(db)
        if binding is not None:
            admitted_hashes = frozenset(sha for (sha,) in db.execute(
                "SELECT sha256 FROM automatic_admission WHERE inbox_path=? AND inbox_inode=?",
                (inbox_path, inbox_inode)))
            approvals = semantic.WatchApprovals(approvals, admitted_hashes, historical,
                                                 inside(vault, ".afr/automatic-baseline.json"), tuple(binding),
                                                 jobs.stopping if jobs is not None else None, history)
        if jobs is None:
            # 单次运行仍同步完成当前可执行的文章，供重放和现有调用方使用。
            with WatchJobs(article_workers=article_workers) as current:
                attempted = set()
                _index_ready_articles(vault, db, collected["errors"])
                current.schedule_articles(vault, db, approvals, preserve_original, attempted,
                                          runtime_config=runtime_config)
                while current.articles:
                    wait(list(current.articles), return_when=FIRST_COMPLETED)
                    current.complete_articles(db)
                    _index_ready_articles(vault, db, collected["errors"])
                    current.schedule_articles(vault, db, approvals, preserve_original, attempted,
                                              runtime_config=runtime_config)
            kb_kwargs = {}
            if runtime_config is not None:
                kb_kwargs["runtime_config"] = runtime_config
            if knowledge_mode != "batch":
                kb_kwargs["knowledge_mode"] = knowledge_mode
            supplement_knowledge(vault, db, approvals, **kb_kwargs)
        else:
            jobs.complete_articles(db)
            jobs.complete_knowledge(db)
            running_articles = frozenset(row["sha256"] for row in jobs.articles.values())
            running_knowledge = frozenset(lane["scope"] for lane in jobs._knowledge_lanes.values())
            drain_control_queue(
                vault, db,
                running_articles=running_articles,
                running_knowledge=running_knowledge,
                breaker=jobs.breaker,
            )
            _index_ready_articles(vault, db, collected["errors"])
            jobs.schedule_articles(vault, db, approvals, preserve_original, runtime_config=runtime_config)
            jobs.schedule_knowledge(vault, approvals, runtime_config=runtime_config, knowledge_mode=knowledge_mode, db=db)
            if jobs.knowledge_error:
                result["errors"].append({"file": "knowledge_summary", "error": jobs.knowledge_error})
            circuit = jobs.breaker.snapshot()
            if circuit is not None and circuit["state"] == "half_open" and jobs._active_total() == 0:
                jobs.breaker.reset()
                circuit = None
            if circuit is not None:
                result["circuit"] = circuit
        if not _busy(jobs):
            from . import knowledge

            dirty = vault / knowledge.VIEWS_DIRTY
            if not invalid_view and _stamp(dirty) and _stamp(vault / knowledge.STATE / "ledger.json"):
                try:
                    knowledge.refresh_on_startup(vault, nonblocking=True)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    code = str(exc) if isinstance(exc, RequestError) else "local_io_failed"
                    result["errors"].append({"file": knowledge.OVERVIEW, "error": code})
                views_pending = _stamp(dirty) is not None
        _maybe_refresh_fast_outputs(vault, db, result["errors"])
        if (vault / ".afr" / "columns.sqlite").exists():
            # 专栏是签发后的本机派生物。失败单独重试，绝不能回滚已签发文章。
            from . import columns
            try:
                columns.sync_if_enabled(vault)
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                result["errors"].append({"file": "columns", "error": type(exc).__name__})
        wake = _next_work(db, jobs, approvals, runtime_config) if not _busy(jobs) else 0
        if observed.get("preview_due") is not None:
            wake = min(wake, observed["preview_due"])
        result.update(status(vault, connection=db, compact=compact))
        # 无新扫描且入队身份不变时，本轮资料和上一轮完全相同。调度仍读取本轮绑定和许可。
        retained = inventory is not None and observed is inventory.observed and revision == inventory.revision
        if incremental and not retained:
            queued = ({sha for sha, in db.execute("SELECT sha256 FROM workflow")} if compact
                      else {row["sha256"] for row in result["articles"]})
        external_write = db.execute("PRAGMA data_version").fetchone()[0] != generation
    databases = watch_inventory.queue_files(vault)
    outputs = _watch_outputs(vault)
    if incremental and (checked_intake != databases[0] or checked_intake != outputs[0][0]):
        return result
    if incremental:
        # 只有入队事务已提交后才复用本轮文件列表，中断重启会从原件重新核对。
        if scan_inputs == watch_inventory.context(vault, legacy_db):
            if retained and watch_inventory.admission_intact(vault, revision):
                inventory.databases = databases
                jobs.inventory = inventory
            elif not retained and watch_inventory.admission_intact(
                    vault, revision, binding, observed["confirmed"], historical):
                jobs.inventory = watch_inventory.Inventory.capture(
                    options, binding, scan_inputs, databases, revision, observed, collected, inventory, queued,
                )
        if not jobs.pending_paths:
            jobs._settle_at = observed.get("settle_at")
        if jobs.inventory is None:
            return result
    if external_write or databases != outputs[0]:
        # 入队身份未变时仍可沿用投放清单。控制请求与知识回执可能已变，不能缓存本轮状态。
        return result
    # 不完整的账本无法靠重复排版修复。保留明确错误，账本、标记或投放变化立即唤醒。
    stable_errors = watch_inventory.source_errors(observed)
    if invalid_view is not None:
        stable_errors.append(invalid_view)
    # 扫描/调度期间若有新文件、热指令或许可变更，不能用本轮旧结果盖过变更。
    if (wake > time.time() and not _busy(jobs) and observed.get("dirs") and not observed.get("unstable")
            and not result["settling"] and not result.get("pending_files")
            and not views_pending and not result["collected"] and not result["renamed"] and result["errors"] == stable_errors
            and all(stamp[3] < started for stamp in observed["dirs"].values())
            and inputs == _watch_inputs(vault, policy, legacy_db)):
        holder.idle = dict(observed, options=options, inputs=inputs, outputs=outputs,
                           cursor=observed.get("cursor", 0), wake=wake, result=dict(result))
    return result


@contextlib.contextmanager
def watcher_lock(vault):
    if not vault.is_dir():
        raise RequestError("invalid_vault")
    state = inside(vault, ".afr")
    state.mkdir(exist_ok=True)
    with inside(vault, ".afr/workflow.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RequestError("watcher_running") from exc
        yield


def _apply_retry_locked(db, *, identifier=None, scope=None, all_failed=False, include_knowledge=True,
                        include_human=False, running_articles=frozenset(), running_knowledge=frozenset()):
    """在已持有唯一写权时重置失败文章或知识批次，严格避开正在运行中的任务。"""
    if all_failed:
        art_changed = 0
        for row in db.execute(
            "SELECT sha256, error FROM workflow WHERE phase!='ready' AND error IS NOT NULL AND error!='local_only'"
        ).fetchall():
            sha, err = row["sha256"], row["error"]
            if sha in running_articles:
                continue
            if not include_human and err in ARTICLE_NEEDS_RETRY:
                continue
            art_changed += db.execute(
                "UPDATE workflow SET error=NULL,paused_error=NULL,attempts=0,next_at=0 WHERE sha256=? AND phase!='ready'",
                (sha,),
            ).rowcount
        kb_changed = 0
        if include_knowledge:
            for row in db.execute(
                "SELECT scope, error FROM knowledge_batches WHERE state IN ('pending','needs_retry') "
                "AND error IS NOT NULL AND error!='local_only'"
            ).fetchall():
                kb_scope = row["scope"]
                if kb_scope in running_knowledge:
                    continue
                kb_changed += db.execute(
                    "UPDATE knowledge_batches SET state='pending',error=NULL,attempts=0,next_at=0 WHERE scope=?",
                    (kb_scope,),
                ).rowcount
        if art_changed or kb_changed:
            _event(db, "control", "control_retry", detail=f"all_failed:articles={art_changed},knowledge={kb_changed}")
        return {"articles": art_changed, "knowledge_batches": kb_changed}

    if scope:
        if scope in running_knowledge:
            return {"articles": 0, "knowledge_batches": 0, "skipped_running": True}
        changed = db.execute(
            "UPDATE knowledge_batches SET state='pending',error=NULL,attempts=0,next_at=0 "
            "WHERE scope=? AND state IN ('pending','needs_retry')",
            (scope,),
        ).rowcount
        if changed:
            _event(db, scope, "control_retry", detail="scope")
        return {"articles": 0, "knowledge_batches": changed}

    if identifier in running_articles:
        return {"articles": 0, "knowledge_batches": 0, "skipped_running": True}
    changed = db.execute(
        "UPDATE workflow SET error=NULL,paused_error=NULL,attempts=0,next_at=0 WHERE sha256=? AND phase!='ready'",
        (identifier,),
    ).rowcount
    kb_changed = 0
    if not changed:
        kb_changed = db.execute("""UPDATE knowledge_batches SET error=NULL,attempts=0,next_at=0
            WHERE state='pending' AND scope=(
                SELECT scope FROM knowledge_sources WHERE sha256=?
            )""", (identifier,)).rowcount
    if not changed and not kb_changed:
        kb_changed = db.execute("""UPDATE knowledge_batches SET state='pending',error=NULL,attempts=0,next_at=0
            WHERE state IN ('ready','needs_retry') AND json_extract(result,'$.topics')=0
              AND json_extract(result,'$.deferred_topics')>0 AND scope=(
                SELECT scope FROM knowledge_sources WHERE sha256=?
            )""", (identifier,)).rowcount
    if not changed and not kb_changed:
        empty = db.execute("""SELECT b.scope FROM knowledge_batches AS b
              JOIN knowledge_sources AS s USING(scope) WHERE s.sha256=?
              AND b.state IN ('ready','no_common_topic') AND json_extract(b.result,'$.topics')=0
              AND json_extract(b.result,'$.index_path') IS NULL""", (identifier,)).fetchone()
        if empty is not None:
            empty_scope = empty["scope"]
            db.execute("UPDATE knowledge_batches SET state='superseded' WHERE scope=?", (empty_scope,))
            db.execute("DELETE FROM knowledge_sources WHERE scope=?", (empty_scope,))
            kb_changed = 1
    if changed or kb_changed:
        _event(db, identifier, "control_retry", detail=f"single:articles={changed},knowledge={kb_changed}")
    return {"articles": changed, "knowledge_batches": kb_changed}


def _enqueue_control_request(vault, payload):
    """在监听守护进程在线时原子投递控制指令，避免抢锁或中断正在运行的文章。"""
    queue_dir = inside(vault, CONTROL_QUEUE_DIR)
    queue_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(queue_dir, 0o700)
    filename = f"{time.time_ns()}-{os.getpid()}-{os.urandom(4).hex()}.json"
    target = queue_dir / filename
    with tempfile.NamedTemporaryFile(dir=queue_dir, mode="w", encoding="utf-8", delete=False) as stream:
        staged = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(staged, target)
        finally:
            if staged.exists():
                staged.unlink(missing_ok=True)
    return filename


def drain_control_queue(vault, db, *, running_articles=frozenset(), running_knowledge=frozenset(), breaker=None):
    """监听主线程每轮消费热重排指令队列，保持单写者安全并在收到重排时立即重置熔断器。"""
    try:
        queue_dir = inside(vault, CONTROL_QUEUE_DIR)
    except RequestError:
        return 0
    if not queue_dir.is_dir() or queue_dir.is_symlink():
        return 0
    processed = 0
    for path in sorted(queue_dir.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            payload = private_json(path, 64 * 1024)
        except (OSError, ValueError, RequestError):
            path.unlink(missing_ok=True)
            continue
        if isinstance(payload, dict) and payload.get("action") == "approve_human":
            identifier = payload.get("sha256")
            note = str(payload.get("note") or "")
            if (payload.get("confirm") is True and isinstance(identifier, str)
                    and bool(_HEX64.fullmatch(identifier)) and identifier not in running_articles):
                wf_row = db.execute(
                    "SELECT phase, error FROM workflow WHERE sha256=?",
                    (identifier,),
                ).fetchone()
                if wf_row and wf_row["phase"] != "ready" and wf_row["error"] == "review_requires_human":
                    try:
                        res = semantic.approve_human_publication(vault, identifier, confirm=True, note=note)
                        with db:
                            db.execute(
                                "UPDATE workflow SET phase='ready',error=NULL,next_at=0,deferred=?,question_count=0 WHERE sha256=?",
                                (json.dumps(list(range(1, int(res.get("topics") or 1) + 1))), identifier),
                            )
                            _event(db, identifier, "article_signed", detail="human_approved")
                        processed += 1
                    except (RequestError, OSError, sqlite3.Error):
                        pass
        elif isinstance(payload, dict) and payload.get("action") == "retry":
            identifier = payload.get("sha256")
            scope = payload.get("scope")
            all_failed = bool(payload.get("all_failed"))
            include_knowledge = bool(payload.get("include_knowledge", True))
            include_human = bool(payload.get("include_human", False))
            targeted_repair = bool(payload.get("targeted_repair", False))
            valid_id = identifier is None or (isinstance(identifier, str) and bool(_HEX64.fullmatch(identifier)))
            valid_scope = scope is None or (isinstance(scope, str) and bool(_SCOPE_HEX.fullmatch(scope)))
            if valid_id and valid_scope and (all_failed or identifier or scope):
                if targeted_repair and identifier:
                    _prepare_targeted_repair_hints(vault, identifier)
                    include_human = True
                with db:
                    _apply_retry_locked(
                        db,
                        identifier=identifier,
                        scope=scope,
                        all_failed=all_failed,
                        include_knowledge=include_knowledge,
                        include_human=include_human,
                        running_articles=running_articles,
                        running_knowledge=running_knowledge,
                    )
                if breaker is not None:
                    breaker.reset()
                processed += 1
        path.unlink(missing_ok=True)
    return processed


def _prepare_targeted_repair_hints(vault, identifier):
    """从最近一轮校读回执中提取精准修复提示，供定向手术修复注入。"""
    try:
        info = semantic.inspect_human_review(vault, identifier)
    except (RequestError, OSError):
        return ()
    hints = []
    for issue in info.get("issues") or ():
        if isinstance(issue, dict):
            hints.append(
                f"[start={issue.get('start')}, source=第{issue.get('source')}段, kind={issue.get('kind')}] "
                f"{issue.get('detail', '')}"
            )
    if hints:
        semantic.save_targeted_hints(vault, identifier, hints)
    return tuple(hints)


def list_human_reviews(vault):
    """只读列出全部停在 review_requires_human 的文章及其最近一轮逐条校读问题，零模型开销、零数据库写入。"""
    vault = Path(vault).resolve()
    db_path = inside(vault, ".afr/workflow.sqlite")
    if not db_path.is_file():
        return {"items": [], "count": 0}
    items = []
    rows = []
    try:
        with contextlib.closing(storage.connect(db_path, readonly=True)) as db:
            db.row_factory = sqlite3.Row
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "workflow" not in tables:
                return {"items": [], "count": 0}
            rows = db.execute(
                "SELECT sha256, folder, admitted, attempts, error FROM workflow "
                "WHERE phase!='ready' AND error='review_requires_human' ORDER BY admitted DESC, rowid DESC"
            ).fetchall()
    except (OSError, sqlite3.Error):
        return {"items": [], "count": 0}
    mapping = locations.load(vault)
    for row in rows:
        sha = row["sha256"]
        try:
            info = semantic.inspect_human_review(vault, sha)
        except (RequestError, OSError):
            folder = locations.resolve(row["folder"], mapping)
            info = {
                "sha256": sha,
                "title": folder.rsplit("/", 1)[-1].rsplit(" · ", 1)[0],
                "folder": folder,
                "source_path": f"{folder}/固定原文.md",
                "preview_path": f"{folder}/快速预览.md" if inside(vault, f"{folder}/快速预览.md").is_file() else "",
                "review_role": "",
                "issues": [],
                "has_draft": False,
                "draft_role": "",
            }
        items.append({
            "sha256": sha,
            "title": info["title"],
            "folder": info["folder"],
            "admitted": row["admitted"],
            "attempts": row["attempts"],
            "review_role": info["review_role"],
            "issue_count": len(info["issues"]),
            "issues": info["issues"][:12],
            "has_draft": bool(info.get("has_draft")),
            "draft_role": info.get("draft_role", ""),
            "source_path": info["source_path"],
            "preview_path": info.get("preview_path", ""),
        })
    return {"items": items, "count": len(items)}


def _require_human_review_state(vault, db, identifier):
    row = db.execute("SELECT phase, error FROM workflow WHERE sha256=?", (identifier,)).fetchone()
    if row is None or row["phase"] == "ready" or row["error"] != "review_requires_human":
        raise RequestError("not_human_review")


def approve_human(vault, identifier, *, confirm=False, note=""):
    """显式确认将 review_requires_human 文章以带风险徽章方式签发（在线监听时自动走控制队列）。"""
    if confirm is not True:
        raise RequestError("confirmation_required")
    if not isinstance(identifier, str) or not _HEX64.fullmatch(identifier):
        raise RequestError("invalid_request")
    try:
        with watcher_lock(vault), contextlib.closing(database(vault)) as db:
            _require_human_review_state(vault, db, identifier)
            res = semantic.approve_human_publication(vault, identifier, confirm=True, note=note)
            with db:
                db.execute(
                    "UPDATE workflow SET phase='ready',error=NULL,next_at=0,deferred=?,question_count=0 WHERE sha256=?",
                    (json.dumps(list(range(1, int(res.get("topics") or 1) + 1))), identifier),
                )
                _event(db, identifier, "article_signed", detail="human_approved")
            errors = []
            _index_ready_articles(vault, db, errors)
            _maybe_refresh_fast_outputs(vault, db, errors)
        return {**res, "human_approved": True, "state": "published"}
    except RequestError as exc:
        if str(exc) != "watcher_running":
            raise
        db_path = inside(vault, ".afr/workflow.sqlite")
        if not db_path.is_file():
            raise RequestError("not_human_review") from None
        with contextlib.closing(storage.connect(db_path, readonly=True)) as ro:
            ro.row_factory = sqlite3.Row
            _require_human_review_state(vault, ro, identifier)
        request_id = _enqueue_control_request(vault, {
            "version": 1,
            "action": "approve_human",
            "sha256": identifier,
            "confirm": True,
            "note": str(note or "")[:300],
        })
        return {"sha256": identifier, "state": "queued_live", "human_approved": True, "request": request_id}


def retry(vault, identifier=None, *, all_failed=False, include_knowledge=True, include_human=False, scope=None,
          targeted_repair=False):
    """重排失败的文章或知识批次：监听离线时立即落库，监听在线时无中断热投递到控制队列。"""
    if not all_failed and not identifier and not scope:
        raise RequestError("invalid_request")
    if identifier is not None and (not isinstance(identifier, str) or not _HEX64.fullmatch(identifier)):
        raise RequestError("invalid_request")
    if scope is not None and (not isinstance(scope, str) or not _SCOPE_HEX.fullmatch(scope)):
        raise RequestError("invalid_request")
    if targeted_repair and identifier:
        _prepare_targeted_repair_hints(vault, identifier)
        include_human = True
    try:
        with watcher_lock(vault), contextlib.closing(database(vault)) as db, db:
            counts = _apply_retry_locked(
                db,
                identifier=identifier,
                scope=scope,
                all_failed=all_failed,
                include_knowledge=include_knowledge,
                include_human=include_human,
            )
    except RequestError as exc:
        if str(exc) != "watcher_running":
            raise
        request_id = _enqueue_control_request(vault, {
            "version": 1,
            "action": "retry",
            "sha256": identifier,
            "scope": scope,
            "all_failed": bool(all_failed),
            "include_knowledge": bool(include_knowledge),
            "include_human": bool(include_human),
            "targeted_repair": bool(targeted_repair),
        })
        result = {"state": "queued_live", "request": request_id}
        if identifier:
            result["sha256"] = identifier
        if scope:
            result["scope"] = scope
        if all_failed:
            result["all_failed"] = True
        if targeted_repair:
            result["targeted_repair"] = True
        return result
    if all_failed:
        return {"state": "queued", "all_failed": True, **counts}
    if not counts["articles"] and not counts["knowledge_batches"]:
        raise RequestError("not_found")
    if scope:
        return {"scope": scope, "state": "queued"}
    res = {"sha256": identifier, "state": "queued"}
    if targeted_repair:
        res["targeted_repair"] = True
    return res
