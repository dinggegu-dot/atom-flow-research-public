"""AFR 3.0 毫秒级 FTS5 检索引擎、复合研究包 (build_research_pack) 与脱敏逻辑信号出箱 (signals_outbox)。"""

from __future__ import annotations

from collections import Counter, defaultdict
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import quote

from . import entities, knowledge, locations, semantic, storage
from .intake import inside
from .library import RequestError
from .presentation import evidence_for
from .semantic import reviewed_plan


INDEX_PATH = ".afr/search-index.sqlite"
OUTBOX_PATH = ".afr/signals-outbox.sqlite"
INDEX_SCHEMA_VERSION = "afr-fast-index-v1"

_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN = re.compile(r"[a-z0-9][a-z0-9._+-]{0,31}")
_TICKER_PATTERN = re.compile(r"\b(?:[036]\d{5}(?:\.(?:SZ|SH|BJ))?)\b")

_STAGE_TO_LEVEL = {
    "量产": "L5",
    "交付": "L5",
    "投产": "L5",
    "生产部署": "L5",
    "推广": "L5",
    "实际建设": "L4",
    "签约": "L4",
    "支付": "L4",
    "定点": "L4",
    "试点": "L4",
    "审批": "L3",
    "样件": "L2",
    "意向": "L1",
}

_TEXT_STAGE_HINTS = (
    ("L5", ("批量量产", "批量供货", "正式量产", "规模化量产", "批量交付")),
    ("L4", ("小批量", "定点", "小批交付", "拿到订单")),
    ("L3", ("通过认证", "完成验证", "客户认证", "合格供应商")),
    ("L2", ("送样", "样件", "测试中", "验证中")),
    ("L1", ("研发中", "实验室", "尚在研", "预研")),
)

_CONTESTED_RELATIONS = frozenset({"contradiction", "correction", "reversal", "disagreement", "分歧", "更正", "反驳"})
_CONTESTED_KINDS = frozenset({"uncertainty", "contradiction", "correction"})


def _tokenize_for_fts(text: str) -> str:
    """将中英文混合文本转为适配 SQLite FTS5 的词元序列（保留 ASCII 词元与中文二元组/单字）。"""
    if not text:
        return ""
    folded = text.casefold()
    tokens: list[str] = []
    for match in _ASCII_TOKEN.finditer(folded):
        tokens.append(match.group(0))
    for match in _CJK_RUN.finditer(folded):
        run = match.group(0)
        n = len(run)
        if n == 1:
            tokens.append(run)
        else:
            for idx in range(n - 1):
                tokens.append(run[idx : idx + 2])
            if n <= 4:
                tokens.append(run)
    return " ".join(tokens)


def _query_fts_terms(groups: list[frozenset[str]], max_tokens: int = 28) -> list[str]:
    """从别名扩展后的查询词组提取安全的 FTS5 候选检索词。"""
    seen: list[str] = []
    seen_set: set[str] = set()
    for group in groups:
        # 优先取每个词组较短/核心的别名，控制 FTS 表达树规模
        for alias in sorted(group, key=lambda s: (len(s), s)):
            for tok in _tokenize_for_fts(alias).split():
                if tok not in seen_set:
                    seen_set.add(tok)
                    seen.append(tok)
                    if len(seen) >= max_tokens:
                        return seen
    return seen


def _fts_or_expr(tokens: list[str]) -> str:
    if not tokens:
        return ""
    escaped = ['"' + tok.replace('"', '""') + '"' for tok in tokens if tok]
    return " OR ".join(escaped)


def _obsidian_uri(vault: Path, relative_path: str) -> str:
    return (
        "obsidian://open?vault="
        + quote(Path(vault).name, safe="")
        + "&file="
        + quote(relative_path, safe="")
    )


def _infer_stage_level(stage: str = "", text: str = "") -> str:
    if stage in _STAGE_TO_LEVEL:
        return _STAGE_TO_LEVEL[stage]
    hay = text or ""
    for level, markers in _TEXT_STAGE_HINTS:
        if any(m in hay for m in markers):
            return level
    return ""


def _stat_sig(path: Path) -> str:
    try:
        st = path.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return "missing"


def _compute_fingerprint(vault: Path, versions: frozenset[str], legacy_articles: dict | None) -> str:
    legacy_shas = sorted(legacy_articles.keys()) if legacy_articles else []
    payload = {
        "schema": INDEX_SCHEMA_VERSION,
        "workflow": _stat_sig(inside(vault, ".afr/workflow.sqlite")),
        "ledger": _stat_sig(inside(vault, f"{knowledge.STATE}/ledger.json")),
        "legacy_manifest": _stat_sig(inside(vault, ".afr/legacy-import-manifest.json")),
        "locations": _stat_sig(inside(vault, ".afr/article-locations.json")),
        "signed_count": len(versions),
        "signed_hash": hashlib.sha256(",".join(sorted(versions)).encode("ascii")).hexdigest()[:16],
        "legacy_count": len(legacy_shas),
        "legacy_hash": hashlib.sha256(",".join(legacy_shas).encode("ascii")).hexdigest()[:16],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _init_index_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA synchronous = NORMAL;
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS articles (
            sha256 TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            rel_folder TEXT NOT NULL,
            source_path TEXT NOT NULL,
            board_path TEXT NOT NULL,
            is_legacy INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS passages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sha256 TEXT NOT NULL,
            evidence_number INTEGER NOT NULL,
            text TEXT NOT NULL,
            source_path TEXT NOT NULL,
            is_legacy INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_passages_sha ON passages(sha256);
        CREATE VIRTUAL TABLE IF NOT EXISTS fts_passages USING fts5(
            tokens,
            sha256 UNINDEXED,
            passage_id UNINDEXED,
            is_legacy UNINDEXED
        );
        CREATE TABLE IF NOT EXISTS viewpoints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sha256 TEXT NOT NULL,
            card_id INTEGER NOT NULL,
            viewpoint_id TEXT NOT NULL,
            judgment TEXT NOT NULL,
            speaker TEXT NOT NULL,
            kind TEXT NOT NULL,
            stage TEXT NOT NULL DEFAULT '',
            event_date TEXT NOT NULL DEFAULT '',
            grounds_json TEXT NOT NULL DEFAULT '[]',
            conditions_json TEXT NOT NULL DEFAULT '[]',
            entities_json TEXT NOT NULL DEFAULT '[]',
            evidence_json TEXT NOT NULL DEFAULT '[]',
            chain_node TEXT NOT NULL DEFAULT '',
            company_claims_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS idx_viewpoints_sha ON viewpoints(sha256);
        CREATE VIRTUAL TABLE IF NOT EXISTS fts_viewpoints USING fts5(
            tokens,
            sha256 UNINDEXED,
            vp_id UNINDEXED
        );
        CREATE TABLE IF NOT EXISTS topics_cache (
            topic_id TEXT PRIMARY KEY,
            object_name TEXT NOT NULL,
            dimension TEXT NOT NULL,
            category TEXT NOT NULL,
            category_label TEXT NOT NULL,
            main_judgment TEXT NOT NULL DEFAULT '',
            overview TEXT NOT NULL DEFAULT '',
            follow_up TEXT NOT NULL DEFAULT '',
            change_summary TEXT NOT NULL DEFAULT '',
            events_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS fts_topics USING fts5(
            tokens,
            topic_id UNINDEXED
        );
        """
    )


def _read_meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else None
    except sqlite3.Error:
        return None


def _rebuild_articles_and_topics(
    conn: sqlite3.Connection,
    vault: Path,
    versions: frozenset[str],
    legacy_articles: dict | None,
) -> None:
    """增量同步已获准文章、历史固定原文与知识账本到 SQLite FTS5 派生缓存。"""
    existing_rows = {
        row[0]: (row[1], row[2], row[3])
        for row in conn.execute("SELECT sha256, title, source_path, is_legacy FROM articles")
    }
    target_signed = set(versions)
    target_legacy = set(legacy_articles.keys()) if legacy_articles else set()

    # 1. 增量写入缺失或路径变更的 signed 文章
    for sha in sorted(target_signed):
        try:
            folder, evidence = evidence_for(vault, sha)
        except (OSError, ValueError, TypeError, KeyError, RequestError):
            continue
        rel_folder = folder.relative_to(vault).as_posix()
        title = evidence["title"]
        if rel_folder != evidence["folder"]:
            title = folder.name.rsplit(" · ", 1)[0]
        source_path = f"{rel_folder}/固定原文.md"
        board_path = f"{rel_folder}/文章白板.canvas"

        plan = None
        state = "review_pending" if evidence["parts"] else "requires_ocr"
        try:
            plan = reviewed_plan(vault, sha, source=(folder, evidence))
            state = "reviewed"
        except RequestError:
            plan = None

        cached = existing_rows.get(sha)
        # 如果已索引且标题/路径/状态无变化，且如果是 reviewed 则检查是否已有 viewpoints
        if cached == (title, source_path, 0):
            has_vp = conn.execute("SELECT 1 FROM viewpoints WHERE sha256=? LIMIT 1", (sha,)).fetchone()
            if state != "reviewed" or has_vp is not None:
                continue

        # 删除旧记录后重插该 sha
        conn.execute("DELETE FROM fts_passages WHERE sha256=?", (sha,))
        conn.execute("DELETE FROM passages WHERE sha256=?", (sha,))
        conn.execute("DELETE FROM fts_viewpoints WHERE sha256=?", (sha,))
        conn.execute("DELETE FROM viewpoints WHERE sha256=?", (sha,))
        conn.execute(
            """INSERT OR REPLACE INTO articles
               (sha256, title, rel_folder, source_path, board_path, is_legacy, state)
               VALUES (?, ?, ?, ?, ?, 0, ?)""",
            (sha, title, rel_folder, source_path, board_path, state),
        )
        for number, part in enumerate(evidence["parts"], 1):
            text = part["text"]
            cur = conn.execute(
                "INSERT INTO passages (sha256, evidence_number, text, source_path, is_legacy) VALUES (?, ?, ?, ?, 0)",
                (sha, number, text, f"{source_path}#^e{number}"),
            )
            pid = cur.lastrowid
            toks = _tokenize_for_fts(f"{title} {text}")
            conn.execute(
                "INSERT INTO fts_passages (tokens, sha256, passage_id, is_legacy) VALUES (?, ?, ?, 0)",
                (toks, sha, pid),
            )
        if plan is not None:
            for vp in semantic.article_viewpoints(plan):
                grounds = vp.get("grounds") or []
                conditions = vp.get("conditions") or []
                ents = vp.get("entities") or []
                evs = vp.get("evidence") or []
                chain_node = vp.get("chain_node") or ""
                company_claims = vp.get("company_claims") or []
                cur = conn.execute(
                    """INSERT INTO viewpoints
                       (sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                        grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        sha,
                        int(vp.get("topic_id", 1)),
                        str(vp.get("id", "")),
                        str(vp.get("judgment", "")),
                        str(vp.get("speaker", "")),
                        str(vp.get("kind", "")),
                        str(vp.get("stage", "")),
                        str(vp.get("event_date", "")),
                        json.dumps(grounds, ensure_ascii=False),
                        json.dumps(conditions, ensure_ascii=False),
                        json.dumps(ents, ensure_ascii=False),
                        json.dumps(evs, ensure_ascii=False),
                        str(chain_node),
                        json.dumps(company_claims, ensure_ascii=False),
                    ),
                )
                vid = cur.lastrowid
                vp_text = " ".join(
                    (
                        title,
                        str(vp.get("judgment", "")),
                        str(vp.get("speaker", "")),
                        " ".join(grounds),
                        " ".join(conditions),
                        " ".join(ents),
                        str(chain_node),
                        " ".join(str(item.get("quote", "")) for item in evs),
                    )
                )
                conn.execute(
                    "INSERT INTO fts_viewpoints (tokens, sha256, vp_id) VALUES (?, ?, ?)",
                    (_tokenize_for_fts(vp_text), sha, vid),
                )

    # 2. 增量写入缺失的 legacy 文章
    if legacy_articles:
        for sha, article in legacy_articles.items():
            cached = existing_rows.get(sha)
            if cached == (article.title, article.path, 1):
                continue
            conn.execute("DELETE FROM fts_passages WHERE sha256=?", (sha,))
            conn.execute("DELETE FROM passages WHERE sha256=?", (sha,))
            rel_folder = article.path.rpartition("/")[0]
            conn.execute(
                """INSERT OR REPLACE INTO articles
                   (sha256, title, rel_folder, source_path, board_path, is_legacy, state)
                   VALUES (?, ?, ?, ?, ?, 1, 'legacy')""",
                (sha, article.title, rel_folder, article.path, article.path),
            )
            for number, text in enumerate(article.parts, 1):
                cur = conn.execute(
                    "INSERT INTO passages (sha256, evidence_number, text, source_path, is_legacy) VALUES (?, ?, ?, ?, 1)",
                    (sha, number, text, f"{article.path}#^e{number}"),
                )
                pid = cur.lastrowid
                toks = _tokenize_for_fts(f"{article.title} {text}")
                conn.execute(
                    "INSERT INTO fts_passages (tokens, sha256, passage_id, is_legacy) VALUES (?, ?, ?, 1)",
                    (toks, sha, pid),
                )

    # 3. 同步知识主题账本（轻量，通常 < 20ms）
    conn.execute("DELETE FROM topics_cache")
    conn.execute("DELETE FROM fts_topics")
    ledger_path = inside(vault, f"{knowledge.STATE}/ledger.json")
    if ledger_path.is_file():
        try:
            ledger = knowledge._state(ledger_path)
            mapping = locations.load(vault)
        except (OSError, ValueError, RequestError):
            ledger = {"topics": {}}
            mapping = {}
        for tid, topic in ledger.get("topics", {}).items():
            category = knowledge._category(topic)
            events = sorted(topic.get("events", ()), key=knowledge._source_order)
            packed_events = []
            tok_parts = [
                str(topic.get("object", "")),
                str(topic.get("dimension", "")),
                str(topic.get("main_judgment", "")),
                str(topic.get("overview", "")),
            ]
            for ev in events:
                resolved_path = locations.resolve(ev["source_path"], mapping)
                packed_events.append(
                    {
                        "id": ev["id"],
                        "sha256": ev["sha256"],
                        "topic_id": ev["topic_id"],
                        "evidence_number": ev["evidence_number"],
                        "date": ev.get("date", ""),
                        "source_date": knowledge._source_label(ev),
                        "stage": ev.get("stage", ""),
                        "kind": ev.get("kind", ""),
                        "origin": ev.get("origin", ""),
                        "independence": ev.get("independence", ""),
                        "headline": knowledge._headline(ev),
                        "claim": ev["claim"],
                        "quote": ev["quote"],
                        "source_path": resolved_path,
                        "relation": ev.get("relation", ""),
                        "related_event": ev.get("related_event", ""),
                        "supersedes": ev.get("supersedes", ""),
                        "to_verify": ev.get("to_verify", ""),
                        "context": ev.get("context", ""),
                        "estimate": ev.get("estimate", ""),
                        "article_title": ev.get("article_title", ""),
                    }
                )
                tok_parts.extend((knowledge._headline(ev), ev["claim"], ev.get("origin", ""), ev["quote"]))
            conn.execute(
                """INSERT INTO topics_cache
                   (topic_id, object_name, dimension, category, category_label,
                    main_judgment, overview, follow_up, change_summary, events_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    tid,
                    str(topic.get("object", "")),
                    str(topic.get("dimension", "")),
                    category,
                    knowledge.CATEGORIES.get(category, category),
                    str(topic.get("main_judgment", "")),
                    str(topic.get("overview", "")),
                    str(topic.get("follow_up", "")),
                    str(topic.get("change_summary", "")),
                    json.dumps(packed_events, ensure_ascii=False),
                ),
            )
            conn.execute(
                "INSERT INTO fts_topics (tokens, topic_id) VALUES (?, ?)",
                (_tokenize_for_fts(" ".join(tok_parts)), tid),
            )


def ensure_index(
    vault: Path,
    versions: frozenset[str],
    legacy_articles: dict | None = None,
) -> tuple[sqlite3.Connection, bool]:
    """确保派生 FTS5 索引存在且与当前授权范围/文件指纹一致；返回 (连接, cache_hit)。"""
    vault = Path(vault).resolve()
    db_path = inside(vault, INDEX_PATH)
    fp = _compute_fingerprint(vault, versions, legacy_articles)

    # 快速路径：只读探测指纹是否已最新
    if db_path.is_file():
        try:
            ro = storage.connect(db_path, readonly=True)
            if _read_meta(ro, "fingerprint") == fp:
                return ro, True
            ro.close()
        except (OSError, sqlite3.Error):
            pass

    # 需要增量构建或更新；若目录只读则回退内存库，保证绝不阻塞查询
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = storage.connect(db_path, readonly=False)
        _init_index_schema(conn)
        with conn:
            _rebuild_articles_and_topics(conn, vault, versions, legacy_articles)
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('fingerprint', ?)",
                (fp,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('updated_at', ?)",
                (datetime.now(timezone.utc).isoformat(),),
            )
        return conn, False
    except (OSError, sqlite3.Error):
        mem = sqlite3.connect(":memory:")
        _init_index_schema(mem)
        _rebuild_articles_and_topics(mem, vault, versions, legacy_articles)
        return mem, False


def _score_groups(text_folded: str, groups: list[frozenset[str]]) -> tuple[int, int]:
    """返回 (命中的不同词组数, 全部命中标志 0/1)。"""
    hits = sum(1 for group in groups if any(alias in text_folded for alias in group))
    return hits, (1 if hits == len(groups) and hits > 0 else 0)


def _snippet_around(text: str, groups: list[frozenset[str]], width: int = 200) -> str:
    folded = text.casefold()
    positions = [folded.index(alias) for group in groups for alias in group if alias in folded]
    if not positions:
        return text[:width].replace("\n", " ").strip()
    pos = min(positions)
    start = max(0, pos - 40)
    end = min(len(text), start + width)
    return text[start:end].replace("\n", " ").strip()


def build_research_pack(
    vault: Path,
    versions: frozenset[str],
    query: str,
    *,
    legacy_articles: dict | None = None,
    category: str | None = None,
    limit_topics: int = 6,
    limit_articles: int = 8,
    limit_passages: int = 10,
) -> dict:
    """一次调用完成跨知识库 + 签发观点 + 全文(含历史迁移)的毫秒级综合研究包组装。"""
    t0 = time.perf_counter()
    groups = entities.query_groups(query)
    if not groups:
        raise RequestError("invalid_request")
    if category is not None and category not in knowledge.CATEGORIES:
        raise RequestError("invalid_request")
    if not (1 <= limit_topics <= 30 and 1 <= limit_articles <= 30 and 1 <= limit_passages <= 40):
        raise RequestError("invalid_request")

    vault = Path(vault).resolve()
    legacy_map = legacy_articles or {}
    allowed_signed = set(versions)
    allowed_all = allowed_signed | set(legacy_map.keys())
    expanded_terms = sorted({alias for group in groups for alias in group})[:24]

    fts_tokens = _query_fts_terms(groups)
    fts_expr = _fts_or_expr(fts_tokens)

    topics_out: list[dict] = []
    timeline_out: list[dict] = []
    contested_out: list[dict] = []
    viewpoints_out: list[dict] = []
    passages_out: list[dict] = []
    entity_counter: Counter[str] = Counter()
    entity_stages: dict[str, set[str]] = defaultdict(set)
    entity_refs: dict[str, list[str]] = defaultdict(list)

    conn, cache_hit = ensure_index(vault, versions, legacy_articles)
    try:
        articles_meta = {
            row[0]: {
                "title": row[1],
                "rel_folder": row[2],
                "source_path": row[3],
                "board_path": row[4],
                "is_legacy": bool(row[5]),
            }
            for row in conn.execute(
                "SELECT sha256, title, rel_folder, source_path, board_path, is_legacy FROM articles"
            )
            if row[0] in allowed_all
        }

        # 1. 检索知识主题（严格执行 partial_scope 授权隔离，绝不泄漏未授权来源的综合文案）
        candidate_tids: list[str] = []
        if fts_expr:
            try:
                rows = conn.execute(
                    "SELECT topic_id FROM fts_topics WHERE fts_topics MATCH ? ORDER BY bm25(fts_topics) LIMIT 40",
                    (fts_expr,),
                ).fetchall()
                candidate_tids = [row[0] for row in rows]
            except sqlite3.Error:
                candidate_tids = []
        if not candidate_tids:
            candidate_tids = [row[0] for row in conn.execute("SELECT topic_id FROM topics_cache LIMIT 80")]

        ranked_topics: list[tuple] = []
        if candidate_tids:
            placeholders = ",".join("?" for _ in candidate_tids)
            topic_rows = conn.execute(
                f"""SELECT topic_id, object_name, dimension, category, category_label,
                           main_judgment, overview, follow_up, change_summary, events_json
                    FROM topics_cache WHERE topic_id IN ({placeholders})""",
                candidate_tids,
            ).fetchall()
            for row in topic_rows:
                (
                    tid, obj_name, dim, cat, cat_label,
                    main_j, overview, follow_up, change_sum, events_raw,
                ) = row
                if category is not None and cat != category:
                    continue
                all_events = json.loads(events_raw)
                approved_events = [ev for ev in all_events if ev.get("sha256") in allowed_signed]
                if not approved_events:
                    continue
                all_approved = len(approved_events) == len(all_events)
                approved_ids = {ev["id"] for ev in approved_events}

                header_parts = [obj_name, dim]
                if all_approved:
                    header_parts.extend((main_j, overview))
                header_folded = " ".join(header_parts).casefold()
                h_hits, h_full = _score_groups(header_folded, groups)

                best_ev_hits = 0
                matched_ev_count = 0
                for ev in approved_events:
                    hay = " ".join((header_folded, ev["headline"], ev["claim"], ev["origin"], ev["quote"])).casefold()
                    e_hits, _ = _score_groups(hay, groups)
                    if e_hits > 0:
                        matched_ev_count += 1
                        best_ev_hits = max(best_ev_hits, e_hits)

                if h_hits == 0 and best_ev_hits == 0:
                    continue
                score = h_full * 20 + h_hits * 8 + best_ev_hits * 4 + min(matched_ev_count, 5)
                ranked_topics.append(
                    (
                        -score,
                        tid,
                        {
                            "topic_id": tid,
                            "object": obj_name,
                            "dimension": dim,
                            "category": cat,
                            "category_label": cat_label,
                            "approved_events": len(approved_events),
                            "partial_scope": not all_approved,
                            "main_judgment": main_j if all_approved else "",
                            "overview": overview if all_approved else "",
                            "follow_up": follow_up if all_approved else "",
                            "change_summary": change_sum if all_approved else "",
                            "events": approved_events,
                            "approved_ids": approved_ids,
                        },
                    )
                )

        ranked_topics.sort(key=lambda item: (item[0], item[1]))
        for _, _, tdata in ranked_topics[:limit_topics]:
            events = tdata["events"]
            approved_ids = tdata["approved_ids"]
            compact_events = []
            for ev in events[-5:]:
                ev_item = {
                    "id": ev["id"],
                    "source_date": ev["source_date"],
                    "kind": ev["kind"],
                    "stage": ev["stage"],
                    "relation": ev["relation"] if ev.get("related_event") in approved_ids else "",
                    "headline": ev["headline"],
                    "claim": knowledge._short(ev["claim"], 200),
                    "origin": ev["origin"],
                    "source_path": ev["source_path"],
                    "obsidian_uri": _obsidian_uri(vault, ev["source_path"]),
                }
                compact_events.append(ev_item)
                timeline_out.append(
                    {
                        "date": ev["source_date"] or ev["date"] or "",
                        "topic_id": tdata["topic_id"],
                        "topic": f"{tdata['object']} · {tdata['dimension']}",
                        "kind": ev["kind"],
                        "relation": ev_item["relation"],
                        "headline": ev["headline"],
                        "claim": ev_item["claim"],
                        "origin": ev["origin"],
                        "source_path": ev["source_path"],
                        "obsidian_uri": ev_item["obsidian_uri"],
                    }
                )
                # 捕捉分歧/更正/不确定/待核查信号
                if (
                    ev_item["relation"] in _CONTESTED_RELATIONS
                    or ev["kind"] in _CONTESTED_KINDS
                    or ev.get("to_verify")
                ):
                    contested_out.append(
                        {
                            "source_type": "knowledge_event",
                            "topic": f"{tdata['object']} · {tdata['dimension']}",
                            "date": ev["source_date"],
                            "signal_type": ev_item["relation"] or ev["kind"] or "to_verify",
                            "detail": knowledge._short(ev.get("to_verify") or ev["claim"], 180),
                            "source_path": ev["source_path"],
                            "obsidian_uri": ev_item["obsidian_uri"],
                        }
                    )
                # 统计主题对象作为核心实体
                if tdata["object"]:
                    entity_counter[tdata["object"]] += 1
                    lvl = _infer_stage_level(ev.get("stage", ""), ev["claim"])
                    if lvl:
                        entity_stages[tdata["object"]].add(lvl)
                    if len(entity_refs[tdata["object"]]) < 3:
                        entity_refs[tdata["object"]].append(ev["source_path"])

            t_summary = {
                "topic_id": tdata["topic_id"],
                "object": tdata["object"],
                "dimension": tdata["dimension"],
                "category": tdata["category"],
                "category_label": tdata["category_label"],
                "approved_events": tdata["approved_events"],
                "partial_scope": tdata["partial_scope"],
                "recent_events": compact_events,
            }
            for field in ("main_judgment", "overview", "follow_up", "change_summary"):
                if tdata[field]:
                    t_summary[field] = knowledge._short(tdata[field], 240)
            topics_out.append(t_summary)

        # 2. 检索已签发结构化观点（viewpoints）
        vp_candidates: list[int] = []
        if fts_expr and allowed_signed:
            try:
                rows = conn.execute(
                    "SELECT vp_id, sha256 FROM fts_viewpoints WHERE fts_viewpoints MATCH ? ORDER BY bm25(fts_viewpoints) LIMIT 80",
                    (fts_expr,),
                ).fetchall()
                vp_candidates = [row[0] for row in rows if row[1] in allowed_signed]
            except sqlite3.Error:
                vp_candidates = []

        ranked_vps: list[tuple] = []
        if vp_candidates:
            placeholders = ",".join("?" for _ in vp_candidates)
            vp_rows = conn.execute(
                f"""SELECT id, sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                           grounds_json, conditions_json, entities_json, evidence_json, chain_node, company_claims_json
                    FROM viewpoints WHERE id IN ({placeholders})""",
                vp_candidates,
            ).fetchall()
            for row in vp_rows:
                (
                    vid, sha, card_id, vpid, judgment, speaker, kind, stage, ev_date,
                    grounds_raw, conds_raw, ents_raw, evs_raw, chain_node, cc_raw,
                ) = row
                art = articles_meta.get(sha)
                if not art:
                    continue
                grounds = json.loads(grounds_raw)
                conditions = json.loads(conds_raw)
                ents = json.loads(ents_raw)
                evs = json.loads(evs_raw)
                company_claims = json.loads(cc_raw)
                hay = " ".join(
                    (
                        art["title"],
                        judgment,
                        speaker,
                        " ".join(grounds),
                        " ".join(conditions),
                        " ".join(ents),
                        chain_node,
                        " ".join(str(item.get("quote", "")) for item in evs),
                    )
                ).casefold()
                hits, full = _score_groups(hay, groups)
                if hits == 0:
                    continue
                score = full * 15 + hits * 5 + (2 if kind in ("reported_fact", "interpretation") else 1)
                first_num = evs[0]["number"] if evs else 1
                ev_path = f"{art['source_path']}#^e{first_num}"
                ranked_vps.append(
                    (
                        -score,
                        sha,
                        vid,
                        {
                            "sha256": sha,
                            "article_title": art["title"],
                            "viewpoint_id": vpid,
                            "card_id": card_id,
                            "judgment": knowledge._short(judgment, 200),
                            "speaker": speaker,
                            "kind": kind,
                            "stage": stage,
                            "stage_level": _infer_stage_level(stage, judgment),
                            "event_date": ev_date,
                            "grounds": [knowledge._short(g, 120) for g in grounds[:3]],
                            "conditions": [knowledge._short(c, 120) for c in conditions[:3]],
                            "entities": ents[:6],
                            "chain_node": chain_node,
                            "company_claims": company_claims[:4],
                            "source_path": ev_path,
                            "obsidian_uri": _obsidian_uri(vault, ev_path),
                        },
                    )
                )

        ranked_vps.sort(key=lambda item: (item[0], item[1], item[2]))
        seen_vp_per_article: Counter[str] = Counter()
        for _, sha, _, vp_item in ranked_vps:
            if seen_vp_per_article[sha] >= 3:
                continue
            seen_vp_per_article[sha] += 1
            viewpoints_out.append(vp_item)
            if vp_item["kind"] == "uncertainty" or vp_item["conditions"]:
                if len(contested_out) < 12:
                    detail = (
                        vp_item["judgment"]
                        if vp_item["kind"] == "uncertainty"
                        else f"适用前提/限制：{'；'.join(vp_item['conditions'][:2])}"
                    )
                    contested_out.append(
                        {
                            "source_type": "viewpoint",
                            "topic": vp_item["article_title"],
                            "date": vp_item["event_date"],
                            "signal_type": "uncertainty" if vp_item["kind"] == "uncertainty" else "condition",
                            "detail": knowledge._short(detail, 180),
                            "source_path": vp_item["source_path"],
                            "obsidian_uri": vp_item["obsidian_uri"],
                        }
                    )
            for ent in vp_item["entities"]:
                entity_counter[ent] += 1
                if vp_item["stage_level"]:
                    entity_stages[ent].add(vp_item["stage_level"])
                if len(entity_refs[ent]) < 3:
                    entity_refs[ent].append(vp_item["source_path"])
            if len(viewpoints_out) >= limit_articles * 2:
                break

        # 3. 检索全库固定原文段落（同时覆盖已签发文章与授权历史迁移文章）
        passage_candidates: list[int] = []
        if fts_expr and allowed_all:
            try:
                rows = conn.execute(
                    "SELECT passage_id, sha256 FROM fts_passages WHERE fts_passages MATCH ? ORDER BY bm25(fts_passages) LIMIT 120",
                    (fts_expr,),
                ).fetchall()
                passage_candidates = [row[0] for row in rows if row[1] in allowed_all]
            except sqlite3.Error:
                passage_candidates = []

        ranked_passages: list[tuple] = []
        if passage_candidates:
            placeholders = ",".join("?" for _ in passage_candidates)
            p_rows = conn.execute(
                f"SELECT id, sha256, evidence_number, text, source_path, is_legacy FROM passages WHERE id IN ({placeholders})",
                passage_candidates,
            ).fetchall()
            for pid, sha, ev_num, text, source_path, is_legacy in p_rows:
                art = articles_meta.get(sha)
                if not art:
                    continue
                folded = f"{art['title']} {text}".casefold()
                hits, full = _score_groups(folded, groups)
                if hits == 0:
                    continue
                title_hits, _ = _score_groups(art["title"].casefold(), groups)
                score = full * 16 + hits * 5 + title_hits * 4 + (0 if is_legacy else 1)
                ranked_passages.append(
                    (
                        -score,
                        sha,
                        ev_num,
                        {
                            "sha256": sha,
                            "title": art["title"],
                            "legacy": bool(is_legacy),
                            "evidence_number": ev_num,
                            "snippet": _snippet_around(text, groups, width=210),
                            "source_path": source_path,
                            "obsidian_uri": _obsidian_uri(vault, source_path),
                        },
                    )
                )

        ranked_passages.sort(key=lambda item: (item[0], item[1], item[2]))
        per_art_passages: Counter[str] = Counter()
        articles_hit: dict[str, dict] = {}
        for _, sha, _, p_item in ranked_passages:
            if per_art_passages[sha] >= 2:
                continue
            per_art_passages[sha] += 1
            passages_out.append(p_item)
            if sha not in articles_hit and len(articles_hit) < limit_articles:
                art = articles_meta[sha]
                articles_hit[sha] = {
                    "sha256": sha,
                    "title": art["title"],
                    "legacy": art["is_legacy"],
                    "obsidian_uri": _obsidian_uri(vault, art["board_path"]),
                    "source_path": p_item["source_path"],
                }
            if len(passages_out) >= limit_passages:
                break
    finally:
        conn.close()

    # 整理时间线（新事件在前）与实体汇总
    timeline_out.sort(key=lambda item: item.get("date") or "", reverse=True)
    entity_summary = [
        {
            "entity": ent,
            "mentions": count,
            "stages": sorted(entity_stages.get(ent, ())),
            "sample_refs": entity_refs.get(ent, [])[:2],
        }
        for ent, count in entity_counter.most_common(16)
    ]

    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {
        "query": query,
        "expanded_terms": expanded_terms,
        "latency_ms": latency_ms,
        "indexed_scope": {
            "authorized_signed": len(allowed_signed),
            "legacy_included": len(legacy_map),
            "total_searchable": len(allowed_all),
            "cache_hit": cache_hit,
        },
        "topics": topics_out,
        "timeline": timeline_out[:14],
        "contested_and_risks": contested_out[:10],
        "viewpoints": viewpoints_out[:12],
        "entity_summary": entity_summary,
        "articles": list(articles_hit.values()),
        "passages": passages_out,
        "coverage_note": (
            f"本次检索覆盖 {len(allowed_signed)} 篇已签发文章与 {len(legacy_map)} 篇获准历史归档，"
            f"命中 {len(topics_out)} 个知识主题、{len(viewpoints_out)} 条结构化观点、{len(passages_out)} 条固定原文片段。"
        ),
    }


# ---------------------------------------------------------------------------
# 脱敏逻辑信号出箱 (signals_outbox) — 供下游政策/新闻 Agent 与产业链 Agent 消费
# ---------------------------------------------------------------------------

def _init_outbox_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA synchronous = NORMAL;
        CREATE TABLE IF NOT EXISTS signals_outbox (
            signal_id TEXT PRIMARY KEY,
            topic_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            category TEXT NOT NULL,
            object_name TEXT NOT NULL,
            dimension TEXT NOT NULL,
            source_date TEXT NOT NULL DEFAULT '',
            headline_short TEXT NOT NULL,
            sanitized_keywords_json TEXT NOT NULL,
            evidence_refs_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_outbox_created ON signals_outbox(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_outbox_category ON signals_outbox(category);
        """
    )


def _extract_sanitized_keywords(topic: dict, events: list[dict]) -> list[str]:
    """仅提取可安全用于外部新闻/行情监控的技术词、产品词与行业实体，绝不带入私密正文或引文。"""
    raw_terms: list[str] = []
    for key in ("object", "dimension"):
        val = str(topic.get(key) or "").strip()
        if val:
            raw_terms.append(val)
    # 从标题与客体提取简短实体词（过滤过长句子与标点）
    for ev in events[-4:]:
        stage = str(ev.get("stage") or "").strip()
        if stage and stage not in ("不适用", "其他", "未知"):
            raw_terms.append(stage)
        headline = str(knowledge._headline(ev) or "")
        for part in re.split(r"[，。、：:；;（）()\s/·\-—|]+", headline):
            part = part.strip()
            if 2 <= len(part) <= 16:
                raw_terms.append(part)
    # 去重保序，限制最多 12 个
    seen: set[str] = set()
    cleaned: list[str] = []
    for term in raw_terms:
        if term not in seen:
            seen.add(term)
            cleaned.append(term)
            if len(cleaned) >= 12:
                break
    return cleaned


def emit_topic_signals(vault: Path, state: dict, topic_ids: list[str] | set[str]) -> int:
    """在知识账本入账后向 .afr/signals-outbox.sqlite 写入脱敏的逻辑变化信号。"""
    vault = Path(vault).resolve()
    topics = state.get("topics", {}) if isinstance(state, dict) else {}
    if not topic_ids or not topics:
        return 0
    mapping = locations.load(vault)
    outbox_path = inside(vault, OUTBOX_PATH)
    outbox_path.parent.mkdir(parents=True, exist_ok=True)
    emitted = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    with contextlib.closing(storage.connect(outbox_path, readonly=False)) as conn:
        _init_outbox_schema(conn)
        with conn:
            for tid in topic_ids:
                topic = topics.get(tid)
                if not isinstance(topic, dict):
                    continue
                events = sorted(topic.get("events", ()), key=knowledge._source_order)
                if not events:
                    continue
                latest = events[-1]
                rel = str(latest.get("relation") or "")
                if rel in _CONTESTED_RELATIONS:
                    ev_type = "contradiction"
                elif len(events) == 1:
                    ev_type = "new_topic"
                else:
                    ev_type = "logic_update"

                evidence_refs = [
                    {
                        "sha256": ev["sha256"],
                        "source_path": locations.resolve(ev["source_path"], mapping),
                        "evidence_number": ev.get("evidence_number", 1),
                    }
                    for ev in events[-6:]
                    if isinstance(ev.get("sha256"), str)
                ]
                keywords = _extract_sanitized_keywords(topic, events)
                category = knowledge._category(topic)
                obj_name = str(topic.get("object", ""))[:60]
                dimension = str(topic.get("dimension", ""))[:60]
                src_date = knowledge._source_label(latest)
                headline_short = knowledge._short(f"{obj_name}｜{dimension}（{ev_type}）", 80)
                sig_hash = hashlib.sha256(
                    f"{tid}:{latest['id']}:{ev_type}".encode("utf-8")
                ).hexdigest()[:20]
                signal_id = f"sig-{sig_hash}"
                conn.execute(
                    """INSERT OR REPLACE INTO signals_outbox
                       (signal_id, topic_id, event_type, category, object_name, dimension,
                        source_date, headline_short, sanitized_keywords_json, evidence_refs_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        signal_id,
                        tid,
                        ev_type,
                        category,
                        obj_name,
                        dimension,
                        src_date,
                        headline_short,
                        json.dumps(keywords, ensure_ascii=False),
                        json.dumps(evidence_refs, ensure_ascii=False),
                        now_iso,
                    ),
                )
                emitted += 1
    return emitted


def sync_signals_from_ledger(vault: Path) -> int:
    """将当前知识账本中的全部既有主题幂等同步到脱敏信号出箱，供下游立即消费。"""
    vault = Path(vault).resolve()
    ledger_path = inside(vault, f"{knowledge.STATE}/ledger.json")
    if not ledger_path.is_file():
        return 0
    state = knowledge._state(ledger_path)
    return emit_topic_signals(vault, state, list(state.get("topics", {}).keys()))


def list_logic_signals(
    vault: Path,
    versions: frozenset[str],
    *,
    category: str | None = None,
    limit: int = 30,
) -> dict:
    """读取获准来源对应的脱敏逻辑变化信号（严格按 versions 过滤，不泄密）。"""
    if category is not None and category not in knowledge.CATEGORIES:
        raise RequestError("invalid_request")
    if not 1 <= limit <= 100:
        raise RequestError("invalid_request")
    vault = Path(vault).resolve()
    outbox_path = inside(vault, OUTBOX_PATH)
    # 若出箱为空但账本已有主题，尝试自动幂等回填
    if not outbox_path.is_file():
        try:
            sync_signals_from_ledger(vault)
        except (OSError, ValueError, sqlite3.Error, RequestError):
            return {"signals": []}
    if not outbox_path.is_file():
        return {"signals": []}

    allowed = set(versions)
    signals: list[dict] = []
    with contextlib.closing(storage.connect(outbox_path, readonly=True)) as conn:
        query = (
            "SELECT signal_id, topic_id, event_type, category, object_name, dimension, "
            "source_date, headline_short, sanitized_keywords_json, evidence_refs_json, created_at "
            "FROM signals_outbox"
        )
        params: list = []
        if category is not None:
            query += " WHERE category=?"
            params.append(category)
        query += " ORDER BY source_date DESC, created_at DESC LIMIT ?"
        params.append(limit * 3)
        for row in conn.execute(query, params):
            (
                sig_id, tid, ev_type, cat, obj_name, dim,
                src_date, headline_short, kw_raw, refs_raw, created_at,
            ) = row
            refs = json.loads(refs_raw)
            approved_refs = [r for r in refs if r.get("sha256") in allowed]
            if not approved_refs:
                continue
            # 只有全部引用均获本会话授权时才透出完整主题信号，防止旁路泄漏未授权主题名
            if len(approved_refs) != len(refs):
                continue
            signals.append(
                {
                    "signal_id": sig_id,
                    "topic_id": tid,
                    "event_type": ev_type,
                    "category": cat,
                    "category_label": knowledge.CATEGORIES.get(cat, cat),
                    "object": obj_name,
                    "dimension": dim,
                    "source_date": src_date,
                    "headline_short": headline_short,
                    "sanitized_keywords": json.loads(kw_raw),
                    "evidence_refs": [
                        {**r, "obsidian_uri": _obsidian_uri(vault, r["source_path"])}
                        for r in approved_refs
                    ],
                    "created_at": created_at,
                }
            )
            if len(signals) >= limit:
                break
    return {"signals": signals, "count": len(signals)}
