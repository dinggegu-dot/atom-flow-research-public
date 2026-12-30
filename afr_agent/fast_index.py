"""AFR 3.0 毫秒级 FTS5 检索引擎、复合研究包 (build_research_pack) 与脱敏逻辑信号出箱 (signals_outbox)。"""

from __future__ import annotations

from collections import Counter, defaultdict
import contextlib
from datetime import date, datetime, timedelta, timezone
import fcntl
from functools import lru_cache
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import quote

from . import entities, knowledge, locations, rotation_genre, semantic, storage
from .intake import inside
from .library import RequestError
from .presentation import evidence_for
from .semantic import reviewed_plan


INDEX_PATH = ".afr/search-index.sqlite"
OUTBOX_PATH = ".afr/signals-outbox.sqlite"
ROTATION_OUTBOX_PATH = ".afr/rotation-signals.sqlite"
CLAIMS_OUTBOX_PATH = ".afr/claims-outbox.sqlite"
TECH_OUTBOX_PATH = ".afr/tech-insights.sqlite"
EVENTS_OUTBOX_PATH = ".afr/events-outbox.sqlite"
OUTPUT_DATABASES = (INDEX_PATH, OUTBOX_PATH, ROTATION_OUTBOX_PATH, CLAIMS_OUTBOX_PATH, TECH_OUTBOX_PATH,
                    EVENTS_OUTBOX_PATH)
FEEDBACK_DB_PATH = ".afr/finance-feedback.sqlite"
OUTPUTS_STAMP_PATH = ".afr/outputs-refresh.json"
OUTPUTS_STAMP_VERSION = "afr50-outputs-v4"
INDEX_SCHEMA_VERSION = "afr-fast-index-v5"
TOPIC_PROVENANCE = "linked-sources-v1"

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


_PFBOEC_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("C", ("现金流", "回款", "分红", "自由现金流", "股息", "经营现金")),
    ("E", ("净利润", "营收同比", "业绩预告", "业绩兑现", "毛利率提升", "财报", "扣非")),
    ("O", ("量产", "交付", "订单", "定点", "签约", "出货", "放量", "批量供货", "中标")),
    ("B", ("招标", "建设", "开工", "扩产", "投产", "装机", "产线", "采购")),
    ("F", ("特别国债", "财政", "预算", "补贴", "贴息", "融资", "资本开支", "拨款")),
    ("P", ("政策", "规划", "顶层设计", "国常会", "发改委", "工信部", "标准", "指导意见")),
)


def _infer_pfboec_stage(stage: str = "", text: str = "") -> str:
    """将阶段与正文映射为 P-F-B-O-E-C 产业兑现层级。"""
    if stage in ("支付",):
        return "C"
    if stage in ("量产", "交付", "定点", "签约", "推广", "生产部署"):
        return "O"
    if stage in ("实际建设", "投产", "试点"):
        return "B"
    if stage in ("审批",):
        return "P"
    hay = text or ""
    for code, cues in _PFBOEC_CUES:
        if any(c in hay for c in cues):
            return code
    return ""


def _read_finance_feedback(vault: Path) -> dict:
    """只读读取下游金融研究中枢回写的脱敏验证回执（TOPS 来源胜率、★我的已核验研判、证伪警示）。"""
    fb_path = inside(vault, FEEDBACK_DB_PATH)
    empty = {"sources": {}, "syntheses": [], "falsified": []}
    if not fb_path.is_file():
        return empty
    sources: dict[str, dict] = {}
    syntheses: list[dict] = []
    falsified: list[dict] = []
    try:
        with contextlib.closing(storage.connect(fb_path, readonly=True)) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "source_feedback" in tables:
                for row in conn.execute(
                    "SELECT source_org, total_scored, hit_count, partial_count, miss_count, invalidated_count, "
                    "hit_rate_pct, avg_excess_pct, updated_at FROM source_feedback"
                ):
                    org = str(row[0] or "").strip()
                    if not org:
                        continue
                    scored = int(row[1] or 0)
                    hit_rate = float(row[6]) if row[6] is not None else None
                    badge = (
                        f"TOPS 命中率 {hit_rate:.0f}%（{scored}条）"
                        if (hit_rate is not None and scored >= 3)
                        else (f"TOPS 已核 {scored} 条（样本<3）" if scored > 0 else "")
                    )
                    sources[org.casefold()] = {
                        "source_org": org,
                        "verified_count": scored,
                        "hit_count": int(row[2] or 0),
                        "partial_count": int(row[3] or 0),
                        "miss_count": int(row[4] or 0),
                        "invalidated_count": int(row[5] or 0),
                        "hit_rate_pct": hit_rate,
                        "avg_excess_pct": float(row[7]) if row[7] is not None else None,
                        "low_sample": scored < 3,
                        "badge": badge,
                        "updated_at": str(row[8] or ""),
                    }
            if "verified_syntheses" in tables:
                for row in conn.execute(
                    "SELECT view_id, asof_date, title, speaker, market_stance, position_bias, "
                    "sectors_json, key_takeaways_json, parent_view_id, updated_at "
                    "FROM verified_syntheses ORDER BY asof_date DESC, updated_at DESC LIMIT 40"
                ):
                    syntheses.append({
                        "view_id": str(row[0] or ""),
                        "asof_date": str(row[1] or ""),
                        "title": str(row[2] or ""),
                        "speaker": str(row[3] or "我的研判"),
                        "market_stance": str(row[4] or ""),
                        "position_bias": str(row[5] or ""),
                        "sectors": json.loads(row[6] or "[]"),
                        "key_takeaways": json.loads(row[7] or "[]"),
                        "parent_view_id": str(row[8] or ""),
                        "updated_at": str(row[9] or ""),
                    })
            if "scored_claims_log" in tables:
                sc_cols = {r[1] for r in conn.execute("PRAGMA table_info(scored_claims_log)")}
                sha_sel = "source_sha256" if "source_sha256" in sc_cols else "''"
                for row in conn.execute(
                    f"SELECT claim_id, source_org, theme, debate_topic, thesis, verify_status, "
                    f"realized_excess_pct, verify_note, due_date, verified_at, {sha_sel} "
                    "FROM scored_claims_log WHERE verify_status IN ('verified_miss', 'invalidated') "
                    "ORDER BY verified_at DESC LIMIT 60"
                ):
                    falsified.append({
                        "claim_id": str(row[0] or ""),
                        "source_org": str(row[1] or ""),
                        "theme": str(row[2] or ""),
                        "debate_topic": str(row[3] or ""),
                        "thesis": str(row[4] or ""),
                        "verify_status": str(row[5] or ""),
                        "realized_excess_pct": float(row[6]) if row[6] is not None else None,
                        "verify_note": str(row[7] or ""),
                        "due_date": str(row[8] or ""),
                        "verified_at": str(row[9] or ""),
                        "source_sha256": str(row[10] or ""),
                    })
    except (OSError, ValueError, sqlite3.Error):
        return empty
    return {"sources": sources, "syntheses": syntheses, "falsified": falsified}


def _match_source_record(speaker: str, title: str, feedback_sources: dict[str, dict]) -> dict | None:
    if not feedback_sources:
        return None
    for cand in (speaker, _clean_source_org(speaker, title)):
        key = str(cand or "").strip().casefold()
        if key and key in feedback_sources:
            return feedback_sources[key]
    return None


def _read_finance_context(
    groups: list[frozenset[str]],
    *,
    finance_dir: Path | None = None,
    allowed_signed: set[str] | frozenset[str] | None = None,
) -> dict:
    """只读读取本机金融研究中枢快照（动态产业链、SW2 行业动量与活跃路标），未挂载时优雅降级。"""
    target_dir = finance_dir
    if target_dir is None:
        env_dir = os.environ.get("AFR_FINANCE_DATA_DIR", "").strip()
        if env_dir:
            target_dir = Path(env_dir).expanduser()
    if target_dir is None or not target_dir.is_dir():
        return {"available": False, "sectors": [], "sw2_snapshot": [], "active_signposts": []}

    sectors_hit: list[dict] = []
    sw2_hit: list[dict] = []
    signposts_hit: list[dict] = []

    bb_path = target_dir / "v05-chains-blackboard.sqlite3"
    if bb_path.is_file():
        try:
            with contextlib.closing(storage.connect(bb_path, readonly=True)) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "sector_chains" in tables:
                    for sid, name, summary, contra, afr_q in conn.execute(
                        "SELECT sector_id, name, summary, primary_contradiction, afr_query FROM sector_chains"
                    ):
                        hay = f"{sid} {name} {summary} {contra} {afr_q}".casefold()
                        hits, _ = _score_groups(hay, groups)
                        if not hits:
                            continue
                        theses = []
                        if "living_theses" in tables:
                            theses = [
                                {"title": r[0], "status": r[1]}
                                for r in conn.execute(
                                    "SELECT title, status FROM living_theses WHERE sector_id=? ORDER BY updated_at DESC LIMIT 4",
                                    (sid,),
                                )
                            ]
                        core_cnt = 0
                        if "dual_track_stocks" in tables:
                            core_cnt = int(conn.execute(
                                "SELECT COUNT(*) FROM dual_track_stocks WHERE sector_id=? AND track='core_a'",
                                (sid,),
                            ).fetchone()[0])
                        sectors_hit.append({
                            "sector_id": sid,
                            "name": name,
                            "primary_contradiction": str(contra or "")[:140],
                            "core_a_count": core_cnt,
                            "living_theses": theses,
                        })
        except (OSError, sqlite3.Error):
            pass

    mkt_path = target_dir / "v06-market-cache.sqlite3"
    if mkt_path.is_file():
        try:
            with contextlib.closing(storage.connect(mkt_path, readonly=True)) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "sector_flow_snapshot" in tables:
                    latest_row = conn.execute("SELECT MAX(trade_date) FROM sector_flow_snapshot").fetchone()
                    latest_dt = latest_row[0] if latest_row and latest_row[0] else ""
                    if latest_dt:
                        for code, nm, pct_chg, net_amt, net_rate in conn.execute(
                            "SELECT ts_code, name, pct_change, net_amount, net_rate FROM sector_flow_snapshot WHERE trade_date=?",
                            (latest_dt,),
                        ):
                            if _score_groups(str(nm or "").casefold(), groups)[0] > 0:
                                sw2_hit.append({
                                    "ts_code": code,
                                    "name": nm,
                                    "trade_date": latest_dt,
                                    "pct_change": pct_chg,
                                    "net_amount": net_amt,
                                    "net_rate": net_rate,
                                })
                                if len(sw2_hit) >= 6:
                                    break
                elif "sw_daily" in tables:
                    latest_row = conn.execute("SELECT MAX(trade_date) FROM sw_daily").fetchone()
                    latest_dt = latest_row[0] if latest_row and latest_row[0] else ""
                    if latest_dt:
                        for code, nm, pct_chg, pe, pb in conn.execute(
                            "SELECT ts_code, name, pct_change, pe, pb FROM sw_daily WHERE trade_date=?",
                            (latest_dt,),
                        ):
                            if _score_groups(str(nm or "").casefold(), groups)[0] > 0:
                                sw2_hit.append({
                                    "ts_code": code,
                                    "name": nm,
                                    "trade_date": latest_dt,
                                    "pct_change": pct_chg,
                                    "pe": pe,
                                    "pb": pb,
                                })
                                if len(sw2_hit) >= 6:
                                    break
        except (OSError, sqlite3.Error):
            pass

    ws_path = target_dir / "v03-workspace.sqlite3"
    if ws_path.is_file():
        try:
            with contextlib.closing(storage.connect(ws_path, readonly=True)) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "afr_claims" in tables:
                    ac_cols = {r[1] for r in conn.execute("PRAGMA table_info(afr_claims)")}
                    sha_sel = "source_sha256" if "source_sha256" in ac_cols else "''"
                    for cid, ttl, org, th, thesis, due, vst, src_sha in conn.execute(
                        f"SELECT id, title, source_org, theme, thesis, due_date, verify_status, {sha_sel} "
                        "FROM afr_claims ORDER BY seq DESC LIMIT 80"
                    ):
                        if src_sha and allowed_signed is not None and src_sha not in allowed_signed:
                            continue
                        if _score_groups(f"{ttl} {th} {thesis}".casefold(), groups)[0] > 0:
                            signposts_hit.append({
                                "id": cid,
                                "title": str(ttl or "")[:80],
                                "source_org": org,
                                "theme": th,
                                "due_date": due or "",
                                "verify_status": vst or "pending",
                            })
                            if len(signposts_hit) >= 6:
                                break
        except (OSError, sqlite3.Error):
            pass

    return {
        "available": True,
        "sectors": sectors_hit[:5],
        "sw2_snapshot": sw2_hit[:6],
        "active_signposts": signposts_hit[:6],
    }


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
        base = f"{st.st_ino}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_size}"
    except OSError:
        return "missing"
    if path.suffix.lower() in (".sqlite", ".sqlite3", ".db"):
        wal = Path(f"{path}-wal")
        try:
            wst = wal.stat()
            return f"{base}|wal:{wst.st_ino}:{wst.st_mtime_ns}:{wst.st_ctime_ns}:{wst.st_size}"
        except OSError:
            pass
    return base


def _version_hash(versions):
    return hashlib.sha256(",".join(sorted(versions)).encode("ascii")).hexdigest()[:16]


def reading_metadata(index):
    """同一次读取复用体裁和页码。旧索引可只读分流，不推测缺失的 PDF 页码。"""
    has_meta = index.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='article_reading'").fetchone()

    @lru_cache(maxsize=64)
    def profile(sha, title):
        if has_meta:
            row = index.execute("SELECT genre,pages_json FROM article_reading WHERE sha256=?", (sha,)).fetchone()
            if row:
                return row[0], json.loads(row[1])
        text = "\n".join(r[0] for r in index.execute(
            "SELECT text FROM passages WHERE sha256=? ORDER BY evidence_number LIMIT 35", (sha,)))
        return rotation_genre.detect_document_genre(title or "", text)["genre"], {}

    def lookup(sha, title, number=None):
        genre, pages = profile(sha, title)
        page = pages.get(str(number))
        return {"genre": genre, "page": page} if type(page) is int and page > 0 else {"genre": genre}

    return lookup


def output_database_signatures(vault):
    return {name: _stat_sig(inside(vault, name)) for name in OUTPUT_DATABASES}


def _compute_fingerprint(vault: Path, versions: frozenset[str], legacy_articles: dict | None) -> str:
    legacy_shas = sorted(legacy_articles.keys()) if legacy_articles else []
    payload = {
        "schema": INDEX_SCHEMA_VERSION, "topic_provenance": TOPIC_PROVENANCE,
        "incremental": 1,
        "workflow": _stat_sig(inside(vault, ".afr/workflow.sqlite")),
        "ledger": _stat_sig(inside(vault, f"{knowledge.STATE}/ledger.json")),
        "legacy_manifest": _stat_sig(inside(vault, ".afr/legacy-import-manifest.json")),
        "locations": _stat_sig(inside(vault, ".afr/article-locations.json")),
        "taxonomy": _stat_sig(entities.shared_taxonomy_path()),
        "signed_count": len(versions),
        "signed_hash": _version_hash(versions),
        "legacy_count": len(legacy_shas),
        "legacy_hash": hashlib.sha256(",".join(legacy_shas).encode("ascii")).hexdigest()[:16],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _init_index_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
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
        CREATE TABLE IF NOT EXISTS article_inputs (
            sha256 TEXT PRIMARY KEY, original_folder TEXT NOT NULL, viewpoint_count INTEGER NOT NULL,
            receipt_stamps TEXT
        );
        CREATE TABLE IF NOT EXISTS article_reading (
            sha256 TEXT PRIMARY KEY, genre TEXT NOT NULL, pages_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS output_dirty (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT NOT NULL UNIQUE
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
    if "receipt_stamps" not in {row[1] for row in conn.execute("PRAGMA table_info(article_inputs)")}:
        conn.execute("ALTER TABLE article_inputs ADD COLUMN receipt_stamps TEXT")


def _read_meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else None
    except sqlite3.Error:
        return None


def _changed_receipts(conn, vault, versions):
    """刷新出箱时只核对元数据，变更的签发凭据才重新读取和验真。"""
    analysis = vault / ".afr" / "analysis"
    remaining = set(versions)
    changed = set()
    for sha, state, stamps in conn.execute(
        "SELECT a.sha256,a.state,i.receipt_stamps FROM articles a LEFT JOIN article_inputs i USING(sha256) "
        "WHERE a.is_legacy=0"
    ):
        if sha not in remaining:
            continue
        remaining.remove(sha)
        folder = analysis / sha
        if state != "reviewed":
            if (folder / "publication.json").is_file():
                changed.add(sha)
            continue
        try:
            saved = json.loads(stamps) if stamps else {}
            if not saved or any(
                Path(name).name != name or semantic._receipt_stamp(folder / name) != tuple(expected)
                for name, expected in saved.items()
            ):
                changed.add(sha)
        except (OSError, TypeError, ValueError, AttributeError):
            changed.add(sha)
    return changed | remaining


def _rebuild_articles_and_topics(
    conn: sqlite3.Connection,
    vault: Path,
    versions: frozenset[str],
    legacy_articles: dict | None,
    *,
    force_reindex: bool = False,
    changed_receipts: frozenset[str] = frozenset(),
) -> None:
    """增量同步已获准文章、历史固定原文与知识账本到 SQLite FTS5 派生缓存。"""
    existing_rows = {row[0]: row[1:] for row in conn.execute(
        "SELECT a.sha256,a.title,a.source_path,a.is_legacy,a.state,a.rel_folder,i.original_folder,i.viewpoint_count "
        "FROM articles a LEFT JOIN article_inputs i USING(sha256)")}
    indexed_viewpoint_shas = {row[0] for row in conn.execute("SELECT DISTINCT sha256 FROM viewpoints")}
    mapping = locations.load(vault)
    target_signed = set(versions)

    # 1. 增量写入缺失或路径变更的 signed 文章
    for sha in sorted(target_signed):
        cached = existing_rows.get(sha)
        if cached and sha not in changed_receipts and not force_reindex and not cached[2]:
            _, _, _, state, previous, original, count = cached
            same_path = locations.resolve(original or previous, mapping) == previous
            if same_path and state == "reviewed" and (sha in indexed_viewpoint_shas or count == 0):
                continue
            if same_path and state in ("review_pending", "requires_ocr") and not (
                    vault / ".afr" / "analysis" / sha / "publication.json").is_file():
                continue
        try:
            folder, evidence = evidence_for(vault, sha, mapping=mapping)
        except (OSError, ValueError, TypeError, KeyError, RequestError):
            if cached and not cached[2] and cached[5]:
                for table in ("fts_passages", "passages", "fts_viewpoints", "viewpoints", "article_inputs",
                              "article_reading", "articles"):
                    conn.execute(f"DELETE FROM {table} WHERE sha256=?", (sha,))
                conn.execute("INSERT OR REPLACE INTO output_dirty(sha256) VALUES (?)", (sha,))
            continue
        rel_folder = folder.relative_to(vault).as_posix()
        title = evidence["title"]
        if rel_folder != evidence["folder"]:
            title = folder.name.rsplit(" · ", 1)[0]
        source_path = f"{rel_folder}/固定原文.md"
        board_path = f"{rel_folder}/文章白板.canvas"

        plan = None
        proof = {}
        state = "review_pending" if evidence["parts"] else "requires_ocr"
        try:
            plan = semantic.take_publication(vault, sha, folder, evidence, proof=proof)
            if plan is None:
                plan = reviewed_plan(vault, sha, source=(folder, evidence), proof=proof,
                                     stored_locations=mapping)
            state = "reviewed"
        except RequestError:
            plan = None

        # FTS 的 sha256 是 UNINDEXED，新增稿不做四次无意义删除。
        if cached:
            conn.execute("DELETE FROM fts_passages WHERE sha256=?", (sha,))
            conn.execute("DELETE FROM passages WHERE sha256=?", (sha,))
            conn.execute("DELETE FROM fts_viewpoints WHERE sha256=?", (sha,))
            conn.execute("DELETE FROM viewpoints WHERE sha256=?", (sha,))
        viewpoints = list(semantic.article_viewpoints(plan)) if plan is not None else []
        conn.execute("INSERT OR REPLACE INTO article_inputs VALUES (?,?,?,?)",
                     (sha, evidence["folder"], len(viewpoints), json.dumps(proof) if plan is not None else None))
        opening = "\n".join(part["text"] for part in evidence["parts"][:35])
        genre = rotation_genre.detect_document_genre(title, opening)["genre"]
        industrial = genre == "industrial_report"
        pages = {n: p for n, part in enumerate(evidence["parts"], 1)
                 if type(p := part.get("locator", {}).get("page")) is int and p > 0}
        conn.execute("INSERT OR REPLACE INTO article_reading VALUES (?,?,?)", (sha, genre, json.dumps(pages)))
        conn.execute("INSERT OR REPLACE INTO output_dirty(sha256) VALUES (?)", (sha,))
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
            for vp in viewpoints:
                grounds = vp.get("grounds") or []
                conditions = vp.get("conditions") or []
                ents = vp.get("entities") or []
                evs = vp.get("evidence") or []
                stage_lvl = _infer_stage_level(str(vp.get("stage", "")), str(vp.get("judgment", ""))) if industrial else ""
                chain_node = str(vp.get("chain_node") or "").strip()
                if not industrial:
                    chain_node = ""
                elif not chain_node:
                    chain_node = entities.match_chain_node(f"{title} {vp.get('judgment', '')} {' '.join(ents)}")
                raw_cc = (vp.get("company_claims") or []) if industrial else []
                company_claims = []
                seen_cc: set[str] = set()
                for item in raw_cc:
                    if not isinstance(item, dict):
                        continue
                    comp = str(item.get("company") or "").strip()
                    if not comp:
                        continue
                    enriched = dict(item)
                    if not enriched.get("ts_code"):
                        code = entities.lookup_stock_code(comp)
                        if code:
                            enriched["ts_code"] = code
                    key = str(enriched.get("ts_code") or comp)
                    if key not in seen_cc:
                        seen_cc.add(key)
                        company_claims.append(enriched)
                if industrial and len(company_claims) < 6:
                    for auto_item in entities.extract_company_claims(
                        f"{vp.get('judgment', '')} {' '.join(grounds)}",
                        ents,
                        stage_level=stage_lvl,
                        limit=6 - len(company_claims),
                    ):
                        key = str(auto_item.get("ts_code") or auto_item.get("company") or "")
                        if key and key not in seen_cc:
                            seen_cc.add(key)
                            company_claims.append(auto_item)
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
            if not force_reindex and cached and cached[:3] == (article.title, article.path, 1):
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

    # 3. 确认账本没有中断写入，才能清理旧索引。
    from . import ledger_io
    ledger_path = inside(vault, f"{knowledge.STATE}/ledger.json")
    has_ledger = ledger_io.present(ledger_path)
    topic_sig = TOPIC_PROVENANCE + "|" + _stat_sig(ledger_path) + "|" + _stat_sig(vault / locations.MANIFEST)
    if not force_reindex and _read_meta(conn, "topics_input") == topic_sig:
        return
    conn.execute("DELETE FROM topics_cache")
    conn.execute("DELETE FROM fts_topics")
    if has_ledger:
        ledger = knowledge._state(ledger_path)
        for tid, topic in ledger.get("topics", {}).items():
            category = knowledge._category(topic)
            events = sorted(topic.get("events", ()), key=knowledge._source_order)
            packed_events = []
            tok_parts = [
                str(topic.get("short_title", "")),
                str(topic.get("object", "")),
                str(topic.get("dimension", "")),
                str(topic.get("main_judgment", "")),
                str(topic.get("overview", "")),
                *(str(n) for n in (topic.get("chain_nodes") or ())),
                *(
                    f"{e.get('label', '')} {e.get('summary', '')}"
                    for e in (topic.get("extensions") or ()) if isinstance(e, dict)
                ),
            ]
            for ev in events:
                resolved_path = locations.resolve(ev["source_path"], mapping)
                packed_events.append(
                    {
                        "id": ev["id"],
                        "sha256": ev["sha256"],
                        "topic_id": ev["topic_id"],
                        "linked_sources": [link.get("sha256") for link in ev.get("evidence_links", ())],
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
                tok_parts.extend((
                    knowledge._headline(ev), ev["claim"], ev.get("origin", ""), ev["quote"],
                    str(ev.get("extension_label", "")),
                ))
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
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('topics_input',?)", (topic_sig,))


def ensure_index(
    vault: Path,
    versions: frozenset[str],
    legacy_articles: dict | None = None,
    *,
    verify_receipts: bool = False,
) -> tuple[sqlite3.Connection, bool]:
    """确保派生 FTS5 索引存在且与当前授权范围/文件指纹一致；返回 (连接, cache_hit)。"""
    vault = Path(vault).resolve()
    db_path = inside(vault, INDEX_PATH)
    fp = _compute_fingerprint(vault, versions, legacy_articles)
    changed_receipts = frozenset()

    # 快速路径：只读探测指纹是否已最新
    if db_path.is_file():
        ro = None
        try:
            ro = storage.connect(db_path, readonly=True)
            if verify_receipts and _read_meta(ro, "schema_version") == INDEX_SCHEMA_VERSION:
                changed_receipts = frozenset(_changed_receipts(ro, vault, versions))
            if _read_meta(ro, "fingerprint") == fp and not changed_receipts:
                hit, ro = ro, None
                return hit, True
        except (OSError, sqlite3.Error):
            pass
        finally:
            if ro is not None:
                ro.close()

    # 需要增量构建或更新；若目录只读则回退内存库，保证绝不阻塞查询
    conn = None
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = storage.connect(db_path, readonly=False)
        _init_index_schema(conn)
        tax_sig = _stat_sig(entities.shared_taxonomy_path())
        force_reindex = (
            _read_meta(conn, "schema_version") != INDEX_SCHEMA_VERSION
            or _read_meta(conn, "taxonomy_sig") != tax_sig
        )
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            _rebuild_articles_and_topics(conn, vault, versions, legacy_articles, force_reindex=force_reindex,
                                         changed_receipts=changed_receipts)
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('fingerprint', ?)",
                (fp,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (INDEX_SCHEMA_VERSION,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('taxonomy_sig', ?)",
                (tax_sig,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('updated_at', ?)",
                (datetime.now(timezone.utc).isoformat(),),
            )
        return conn, False
    except (OSError, sqlite3.Error):
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        mem = sqlite3.connect(":memory:")
        try:
            _init_index_schema(mem)
            _rebuild_articles_and_topics(mem, vault, versions, legacy_articles, force_reindex=True)
        except BaseException:
            mem.close()
            raise
        return mem, False
    except BaseException:
        if conn is not None:
            conn.close()
        raise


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
    include_finance_feedback: bool | None = None,
    include_finance_context: bool = False,
    finance_dir: Path | None = None,
    readonly: bool = False,
) -> dict:
    """一次调用完成跨知识库 + 签发观点 + 全文 + 可选金融验证反馈与行情快照的毫秒级综合研究包组装。"""
    from .column_sources import quote_only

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
    feedback_enabled = (
        bool(include_finance_context or finance_dir is not None)
        if include_finance_feedback is None
        else bool(include_finance_feedback)
    )
    feedback = _read_finance_feedback(vault) if feedback_enabled else {"sources": {}, "syntheses": [], "falsified": []}
    feedback_sources = feedback["sources"]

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

    if readonly:
        # 阅读台查询不能因为会话范围变窄而改写 watch 共享的索引。
        from .reading_store import local_path, open_snapshot
        conn, cache_hit = open_snapshot(local_path(vault, INDEX_PATH)), True
    else:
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

        metadata = reading_metadata(conn)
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
            )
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
                # 旧缓存无附属凭据的版本清单，按混源处理，待下一次正常同步补齐。
                all_approved = len(approved_events) == len(all_events) and all(
                    "linked_sources" in ev and set(ev["linked_sources"]) <= allowed_signed for ev in all_events
                )
                if not all_approved:
                    obj_name = dim = ""
                    approved_events = [quote_only(event) for event in approved_events]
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
                            # 排名和总数基于全部证据，展示仅需最后五条及其已许可的前序关系。
                            "events": approved_events[-5:],
                            "approved_ids": {ev.get("related_event") for ev in approved_events[-5:]
                                             if ev.get("related_event") in approved_ids},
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
                    art = articles_meta.get(ev["sha256"])
                    industrial = art and metadata(ev["sha256"], art["title"])["genre"] == "industrial_report"
                    lvl = _infer_stage_level(ev.get("stage", ""), ev["claim"]) if industrial else ""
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
                    "SELECT vp_id, sha256 FROM fts_viewpoints WHERE fts_viewpoints MATCH ? ORDER BY bm25(fts_viewpoints)",
                    (fts_expr,),
                )
                # 先按本次许可过滤，其他会话建立的缓存不能挤掉获准查看的匹配项。
                vp_candidates = list(islice((row[0] for row in rows if row[1] in allowed_signed), 80))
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
                first_num = evs[0]["number"] if evs else 1
                profile = metadata(sha, art["title"], first_num)
                industrial = profile["genre"] == "industrial_report"
                if not industrial:
                    chain_node = ""
                    company_claims = []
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
                track_rec = _match_source_record(speaker, art["title"], feedback_sources)
                if track_rec and not track_rec["low_sample"] and isinstance(track_rec.get("hit_rate_pct"), (int, float)):
                    if track_rec["hit_rate_pct"] >= 60.0:
                        score += 3
                    elif track_rec["hit_rate_pct"] < 40.0:
                        score -= 2
                ev_path = f"{art['source_path']}#^e{first_num}"
                vp_payload = {
                    **profile,
                    "sha256": sha,
                    "article_title": art["title"],
                    "viewpoint_id": vpid,
                    "card_id": card_id,
                    "judgment": knowledge._short(judgment, 200),
                    "speaker": speaker,
                    "kind": kind,
                    "stage": stage,
                    "stage_level": _infer_stage_level(stage, judgment) if industrial else "",
                    "pfboec_stage": _infer_pfboec_stage(stage, f"{judgment} {' '.join(grounds)}") if industrial else "",
                    "event_date": ev_date,
                    "grounds": [knowledge._short(g, 120) for g in grounds[:3]],
                    "conditions": [knowledge._short(c, 120) for c in conditions[:3]],
                    "entities": ents[:6],
                    "chain_node": chain_node,
                    "company_claims": company_claims[:4],
                    "source_path": ev_path,
                    "obsidian_uri": _obsidian_uri(vault, ev_path),
                }
                if track_rec:
                    vp_payload["source_track_record"] = track_rec
                ranked_vps.append((-score, sha, vid, vp_payload))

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
                    "SELECT passage_id, sha256 FROM fts_passages WHERE fts_passages MATCH ? ORDER BY bm25(fts_passages)",
                    (fts_expr,),
                )
                passage_candidates = list(islice((row[0] for row in rows if row[1] in allowed_all), 120))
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
            p_item.update(metadata(sha, p_item["title"], p_item["evidence_number"]))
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

    # 整理时间线（新事件在前）、实体汇总，以及严格分区的「★ 我的已核验研判」与「历史证伪警示」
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
    my_syntheses = []
    for syn in feedback["syntheses"]:
        hay = " ".join((
            syn.get("title", ""), syn.get("market_stance", ""), syn.get("position_bias", ""),
            " ".join(str(s.get("sector", "")) for s in syn.get("sectors") or () if isinstance(s, dict)),
            " ".join(str(k) for k in syn.get("key_takeaways") or ()),
        )).casefold()
        if _score_groups(hay, groups)[0] > 0:
            my_syntheses.append(syn)
            if len(my_syntheses) >= 5:
                break
    falsified_pitfalls = []
    for pit in feedback["falsified"]:
        src_sha = str(pit.get("source_sha256") or "")
        if src_sha and src_sha not in allowed_signed:
            continue
        hay = f"{pit.get('theme', '')} {pit.get('debate_topic', '')} {pit.get('thesis', '')} {pit.get('verify_note', '')}".casefold()
        if _score_groups(hay, groups)[0] > 0:
            falsified_pitfalls.append(pit)
            if len(falsified_pitfalls) >= 5:
                break

    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    pack = {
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
        "my_verified_synthesis": my_syntheses,
        "falsified_pitfalls": falsified_pitfalls,
        "coverage_note": (
            f"本次检索覆盖 {len(allowed_signed)} 篇已签发文章与 {len(legacy_map)} 篇获准历史归档，"
            f"命中 {len(topics_out)} 个知识主题、{len(viewpoints_out)} 条结构化观点、{len(passages_out)} 条固定原文片段"
            + (f"，并匹配 {len(my_syntheses)} 条「★ 我的研判」" if my_syntheses else "")
            + (f"与 {len(falsified_pitfalls)} 条历史证伪警示" if falsified_pitfalls else "")
            + "。"
        ),
    }
    if include_finance_context or finance_dir is not None:
        pack["finance_context"] = _read_finance_context(
            groups, finance_dir=finance_dir, allowed_signed=allowed_signed,
        )
    return pack


# ---------------------------------------------------------------------------
# 脱敏逻辑信号出箱 (signals_outbox) — 供下游政策/新闻 Agent 与产业链 Agent 消费
# ---------------------------------------------------------------------------

def _init_outbox_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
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
            required_shas_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_outbox_created ON signals_outbox(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_outbox_category ON signals_outbox(category);
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(signals_outbox)")}
    if "required_shas_json" not in cols:
        conn.execute("ALTER TABLE signals_outbox ADD COLUMN required_shas_json TEXT NOT NULL DEFAULT '[]'")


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


_REVISED_RELATIONS = frozenset({"更正", "修正", "correction", "revised"})
_INVALIDATED_CUES = ("证伪", "撤回", "推翻", "作废", "失效", "取消", "终止")


def _classify_logic_event_type(latest: dict, events: list[dict]) -> str:
    """将知识主题最新事件映射为标准活逻辑状态机（proposed/strengthened/revised/contested/invalidated）。"""
    rel = str(latest.get("relation") or "").strip()
    kind = str(latest.get("kind") or "").strip()
    claim_blob = f"{latest.get('claim', '')} {latest.get('headline', '')}"
    if rel in _REVISED_RELATIONS or str(latest.get("supersedes") or "").strip():
        if any(cue in claim_blob for cue in _INVALIDATED_CUES):
            return "invalidated"
        return "revised"
    if rel in _CONTESTED_RELATIONS or kind in _CONTESTED_KINDS:
        return "contested"
    if len(events) == 1 or rel == "新增":
        return "proposed"
    return "strengthened"


def _resolve_signal_source_date(
    latest: dict,
    admitted_dates: dict[str, str],
    article_titles: dict[str, str],
) -> str:
    """优先提取可核验的事件/来源日期，避免在已有标题或入库日时回退为“原件修改时间待核”。"""
    raw_label = str(knowledge._source_label(latest) or "").strip()
    if raw_label and "待核" not in raw_label:
        m = re.search(r"(20\d{2}-\d{2}-\d{2})", raw_label)
        if m:
            return m.group(1)
        m_ym = re.search(r"(20\d{2}-\d{2})", raw_label)
        if m_ym:
            return m_ym.group(1)
    raw_date = str(latest.get("date") or "").strip()
    if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", raw_date):
        return raw_date
    sha = str(latest.get("sha256") or "")
    title = str(latest.get("article_title") or article_titles.get(sha) or "")
    inferred = _infer_date_from_title(title, fallback="") if title else ""
    if inferred:
        return inferred
    if sha in admitted_dates:
        return admitted_dates[sha]
    if re.fullmatch(r"20\d{2}(?:-\d{2})?", raw_date):
        return raw_date
    return ""


def emit_topic_signals(vault: Path, state: dict, topic_ids: list[str] | set[str], *, prune_missing: bool = False) -> int:
    """在知识账本入账后向 .afr/signals-outbox.sqlite 写入脱敏的逻辑变化信号（按 topic_id 精确去重）。"""
    vault = Path(vault).resolve()
    topics = state.get("topics", {}) if isinstance(state, dict) else {}
    if not topic_ids and not prune_missing:
        return 0
    mapping = locations.load(vault)
    admitted_dates = _workflow_admitted_dates(vault)
    article_titles: dict[str, str] = {}
    idx_path = inside(vault, INDEX_PATH)
    if idx_path.is_file():
        try:
            with contextlib.closing(storage.connect(idx_path, readonly=True)) as iconn:
                article_titles = {
                    r[0]: r[1]
                    for r in iconn.execute("SELECT sha256, title FROM articles")
                    if isinstance(r[0], str)
                }
        except (OSError, sqlite3.Error):
            article_titles = {}
    outbox_path = inside(vault, OUTBOX_PATH)
    outbox_path.parent.mkdir(parents=True, exist_ok=True)
    emitted = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    with contextlib.closing(storage.connect(outbox_path, readonly=False)) as conn:
        _init_outbox_schema(conn)
        with conn:
            if prune_missing:
                active_tids = set(topics.keys())
                for (old_tid,) in conn.execute("SELECT DISTINCT topic_id FROM signals_outbox").fetchall():
                    if old_tid not in active_tids:
                        conn.execute("DELETE FROM signals_outbox WHERE topic_id=?", (old_tid,))
            for tid in topic_ids:
                topic = topics.get(tid)
                if not isinstance(topic, dict):
                    continue
                events = sorted(topic.get("events", ()), key=knowledge._source_order)
                if not events:
                    continue
                latest = events[-1]
                ev_type = _classify_logic_event_type(latest, events)

                required_sha_set: set[str] = set()
                for ev in events:
                    s_val = ev.get("sha256")
                    if isinstance(s_val, str) and s_val.strip():
                        required_sha_set.add(s_val.strip())
                    for extra in ev.get("evidence_links") or ():
                        if isinstance(extra, dict) and isinstance(extra.get("sha256"), str) and extra["sha256"].strip():
                            required_sha_set.add(extra["sha256"].strip())
                required_shas = sorted(required_sha_set)
                evidence_refs = [
                    {
                        "sha256": ev["sha256"],
                        "source_path": locations.resolve(ev["source_path"], mapping),
                        "evidence_number": ev.get("evidence_number", 1),
                    }
                    for ev in events[-6:]
                    if isinstance(ev.get("sha256"), str) and ev.get("sha256").strip()
                ]
                if not required_shas:
                    continue
                keywords = _extract_sanitized_keywords(topic, events)
                category = knowledge._category(topic)
                obj_name = str(topic.get("object", ""))[:60]
                dimension = str(topic.get("dimension", ""))[:60]
                src_date = _resolve_signal_source_date(latest, admitted_dates, article_titles)
                headline_short = knowledge._short(f"{obj_name}｜{dimension}（{ev_type}）", 80)
                sig_hash = hashlib.sha256(
                    f"{tid}:{latest['id']}:{ev_type}".encode("utf-8")
                ).hexdigest()[:20]
                signal_id = f"sig-{sig_hash}"
                # 每个 topic_id 仅保留最新事件对应的精准状态信号，清除历史重复残留
                conn.execute("DELETE FROM signals_outbox WHERE topic_id=? AND signal_id!=?", (tid, signal_id))
                conn.execute(
                    """INSERT OR REPLACE INTO signals_outbox
                       (signal_id, topic_id, event_type, category, object_name, dimension,
                        source_date, headline_short, sanitized_keywords_json, evidence_refs_json,
                        required_shas_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                        json.dumps(required_shas, ensure_ascii=False),
                        now_iso,
                    ),
                )
                emitted += 1
    return emitted


def sync_signals_from_ledger(vault: Path) -> int:
    """将当前知识账本中的全部既有主题幂等同步到脱敏信号出箱，供下游立即消费。"""
    vault = Path(vault).resolve()
    ledger_path = inside(vault, f"{knowledge.STATE}/ledger.json")
    state = knowledge._state(ledger_path)
    return emit_topic_signals(vault, state, list(state.get("topics", {}).keys()), prune_missing=True)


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
        cols = {r[1] for r in conn.execute("PRAGMA table_info(signals_outbox)")}
        has_req = "required_shas_json" in cols
        req_sel = "required_shas_json" if has_req else "'[]'"
        query = (
            "SELECT signal_id, topic_id, event_type, category, object_name, dimension, "
            f"source_date, headline_short, sanitized_keywords_json, evidence_refs_json, {req_sel}, created_at "
            "FROM signals_outbox"
        )
        params: list = []
        if category is not None:
            query += " WHERE category=?"
            params.append(category)
        query += " ORDER BY source_date DESC, created_at DESC"
        for row in conn.execute(query, params):
            (
                sig_id, tid, ev_type, cat, obj_name, dim,
                src_date, headline_short, kw_raw, refs_raw, req_raw, created_at,
            ) = row
            refs = json.loads(refs_raw)
            req_shas = [s for s in json.loads(req_raw or "[]") if isinstance(s, str) and s.strip()]
            if not req_shas:
                req_shas = [str(r.get("sha256") or "") for r in refs if r.get("sha256")]
            # 严格失败闭合：必须存在至少一条来源且全部历史事件引用均获当前会话授权，防 6 条截断旁路泄漏
            if not req_shas or not all(s in allowed for s in req_shas):
                continue
            approved_refs = [r for r in refs if r.get("sha256") in allowed]
            if not approved_refs or len(approved_refs) != len(refs):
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


# ---------------------------------------------------------------------------
# AFR 4.0 四路脱敏出箱扩展：市场轮动出箱 (rotation_signals) & 可核验预测主张 (verifiable_claims)
# ---------------------------------------------------------------------------

_QUARTER_PATTERN = r"Q([1-4])|第?([一二三四1-4])季度"
_TIME_HORIZON_RE = re.compile(
    r"(20[2-3]\d)\s*年?\s*(?:" + _QUARTER_PATTERN + r"|([上下])半年|年底|年末|底)?"
    r"|(?<![\d年])(?:1[0-2]|0?[1-9])月(?:[12]\d|3[01]|0?[1-9])[日号]"
    r"|未来\s*(\d{1,2})\s*(个?月|周|年|季度)|([明后今]年)(?:Q([1-4])|([上下])半年|年底)?"
    r"|短期内|年内|本季度|下季度|下周|本周|下个月|下月|本月",
    re.IGNORECASE,
)
_RELATIVE_FUTURE_RE = re.compile(
    r"未来\s*\d{1,2}\s*(?:个?月|周|年|季度)|[明后]年|短期内|年内|本季度|下季度|下周|本周|下个月|下月|本月"
    r"|(?<![\d年])(?:1[0-2]|0?[1-9])月(?:[12]\d|3[01]|0?[1-9])[日号]",
    re.IGNORECASE,
)
_MEASURABLE_CUES = (
    "%", "％", "亿", "万", "倍", "增长", "同比", "环比", "下滑", "承压", "量产", "交付", "定点",
    "突破", "拐点", "见底", "企稳", "回升", "涨价", "扩产", "良率", "毛利率", "净利", "营收",
    "市占率", "渗透率", "出货", "装机", "产能", "目标价", "估值", "订单", "降价", "过剩",
)
_REFUTE_CUES = ("风险", "承压", "不及预期", "推迟", "证伪", "下滑", "过剩", "回调", "谨慎", "警惕", "下修", "砍单", "走弱", "见顶")
_NEUTRAL_CUES = ("分歧", "不确定", "待核", "观察", "有待", "尚难")
_CLAIM_THEMES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("具身智能/机器人", ("机器人", "具身智能", "人形", "灵巧手", "丝杠", "减速器", "物理ai", "optimus", "宇树")),
    ("算力/AI硬件", ("算力", "光模块", "cpo", "服务器", "gpu", "asic", "英伟达", "pcb", "液冷", "数据中心", "hbm")),
    ("半导体/芯片", ("半导体", "芯片", "光刻", "晶圆", "存储", "台积电", "国产替代")),
    ("电网/电力设备", ("电网", "电力", "特高压", "变压器", "储能", "算电协同")),
    ("新能源/电池", ("固态电池", "锂电", "电池", "光伏", "风电", "宁德", "比亚迪", "电动车", "新能源")),
    ("通信/海缆", ("通信", "海缆", "光纤", "卫星", "运营商")),
    ("医药/创新药", ("医药", "创新药", "cxo", "医疗", "临床", "生物制品")),
    ("消费/内需", ("消费", "白酒", "食品", "家电", "零售", "旅游", "内需")),
    ("有色/化工/资源", ("有色", "黄金", "铜", "铝", "稀土", "化工", "原油", "煤炭", "大宗")),
    ("军工/航天", ("军工", "商业航天", "低空", "航空", "航天", "船舶")),
    ("宏观/策略/轮动", ("大盘", "沪深300", "策略", "轮动", "高低切", "降息", "通胀", "汇率", "流动性", "红利", "银行", "券商")),
)


def _init_rotation_outbox_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS rotation_signals (
            signal_id TEXT PRIMARY KEY,
            content_sha256 TEXT UNIQUE NOT NULL,
            source_sha256 TEXT NOT NULL DEFAULT '',
            asof_date TEXT NOT NULL,
            speaker TEXT NOT NULL,
            title TEXT NOT NULL,
            market_stance TEXT NOT NULL,
            stance_tone TEXT NOT NULL,
            position_bias TEXT NOT NULL,
            sectors_json TEXT NOT NULL,
            triggers_json TEXT NOT NULL,
            invalidations_json TEXT NOT NULL,
            source_path TEXT NOT NULL DEFAULT '',
            half_life_days INTEGER NOT NULL DEFAULT 14,
            expires_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_rot_date ON rotation_signals(asof_date DESC);
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(rotation_signals)")}
    if "source_sha256" not in cols:
        conn.execute("ALTER TABLE rotation_signals ADD COLUMN source_sha256 TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rot_sha ON rotation_signals(source_sha256)")
    if "half_life_days" not in cols:
        conn.execute("ALTER TABLE rotation_signals ADD COLUMN half_life_days INTEGER NOT NULL DEFAULT 14")
    if "expires_at" not in cols:
        conn.execute("ALTER TABLE rotation_signals ADD COLUMN expires_at TEXT NOT NULL DEFAULT ''")


def _init_claims_outbox_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS verifiable_claims (
            claim_id TEXT PRIMARY KEY,
            source_sha256 TEXT NOT NULL,
            article_title TEXT NOT NULL,
            source_org TEXT NOT NULL,
            author TEXT NOT NULL DEFAULT '',
            theme TEXT NOT NULL,
            debate_topic TEXT NOT NULL,
            stance TEXT NOT NULL,
            thesis TEXT NOT NULL,
            verify_metric TEXT NOT NULL,
            due_date TEXT NOT NULL,
            published_date TEXT NOT NULL,
            stage_level TEXT NOT NULL DEFAULT '',
            entities_json TEXT NOT NULL DEFAULT '[]',
            source_path TEXT NOT NULL DEFAULT '',
            evidence_number INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_claims_due ON verifiable_claims(due_date ASC, published_date DESC);
        CREATE INDEX IF NOT EXISTS idx_claims_sha ON verifiable_claims(source_sha256);
        """
    )


def _infer_date_from_title(title: str, fallback: str = "") -> str:
    s = rotation_genre.normalize_text(title)
    for pat in (
        r"(?<!\d)(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)",
        r"(?<!\d)(20\d{2})年(\d{1,2})月(\d{1,2})(?:[日号]|(?=$|[,。】)]|\s+(?!\s*[亿万千元吨片股台%])))",
    ):
        m4 = re.search(pat, s)
        if m4:
            try:
                return date(int(m4.group(1)), int(m4.group(2)), int(m4.group(3))).isoformat()
            except ValueError:
                pass
    m8 = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", s)
    if m8:
        try:
            return date(int(m8.group(1)), int(m8.group(2)), int(m8.group(3))).isoformat()
        except ValueError:
            pass
    m6 = re.search(r"(?<!\d)(2[4-9])(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)", s)
    if m6:
        try:
            return date(2000 + int(m6.group(1)), int(m6.group(2)), int(m6.group(3))).isoformat()
        except ValueError:
            pass
    return fallback


def _resolve_article_published_date(title: str, ev_date: str, fallback_day: str = "") -> str:
    """严格区分文章发布日与观点中的未来验证路标日：绝不把未来日期写成 published_date。"""
    today = date.today()
    for raw in (_infer_date_from_title(title or ""), fallback_day, ev_date):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(raw or "")):
            continue
        try:
            candidate = date.fromisoformat(str(raw))
        except ValueError:
            continue
        if candidate <= today:
            return candidate.isoformat()
    # 无有效日期时留空，避免同一篇材料每次重建都变成当天发布。
    return ""


def _infer_claim_due_date(text: str, pub_date: str, *, event_date: str = "") -> str:
    try:
        base = date.fromisoformat(pub_date) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_date or "") else date.today()
    except ValueError:
        base = date.today()
    norm = rotation_genre.normalize_text(text)

    # 1. 优先识别文本中显式的具体验证/到期日期（严格区分数值分隔符与中文年月日，防止把“2026年6月15亿元”误当15日）
    explicit_dates: list[date] = []
    for pat in (
        r"(?<!\d)(20[2-3]\d)[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)",
        r"(?<!\d)(20[2-3]\d)年(\d{1,2})月(\d{1,2})[日号]",
    ):
        for m_full in re.finditer(pat, norm):
            try:
                cand = date(int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3)))
                if cand >= base:
                    explicit_dates.append(cand)
            except ValueError:
                pass
    if explicit_dates:
        return min(explicit_dates).isoformat()

    # 2. 识别文本中的月日（M月D日前/左右，排除前接年份如“2025年3月15日”），按发布基准年推算未来日期
    md_dates: list[date] = []
    for m_md in re.finditer(r"(?<![\d年])(1[0-2]|0?[1-9])月([12]\d|3[01]|0?[1-9])[日号](?:前|以前|之前|左右|附近|底)?", norm):
        try:
            yr = base.year
            cand = date(yr, int(m_md.group(1)), int(m_md.group(2)))
            if cand < base - timedelta(days=7):
                cand = date(yr + 1, int(m_md.group(1)), int(m_md.group(2)))
            if cand >= base:
                md_dates.append(cand)
        except ValueError:
            pass
    if md_dates:
        return min(md_dates).isoformat()

    # 3. 若观点抽取出的 event_date 严格晚于文章发布日，视为精确路标验证日而非发布日
    ev_s = str(event_date or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", ev_s):
        try:
            ev_d = date.fromisoformat(ev_s)
            if ev_d > base:
                return ev_d.isoformat()
        except ValueError:
            pass

    q_map = {"1": "03-31", "2": "06-30", "3": "09-30", "4": "12-31", "一": "03-31", "二": "06-30", "三": "09-30", "四": "12-31"}
    q_cands: list[str] = []
    for m_q in re.finditer(r"(20[2-3]\d)\s*年?\s*(?:" + _QUARTER_PATTERN + r")", norm, re.IGNORECASE):
        yr = int(m_q.group(1))
        q_raw = (m_q.group(2) or m_q.group(3) or "").upper()
        cand_s = f"{yr}-{q_map.get(q_raw, '12-31')}"
        if cand_s >= base.isoformat():
            q_cands.append(cand_s)
    if q_cands:
        return min(q_cands)

    h_cands: list[str] = []
    for m_h in re.finditer(r"(20[2-3]\d)\s*年?\s*([上下])半年", norm):
        cand_s = f"{int(m_h.group(1))}-{'06-30' if m_h.group(2) == '上' else '12-31'}"
        if cand_s >= base.isoformat():
            h_cands.append(cand_s)
    if h_cands:
        return min(h_cands)

    y_cands: list[str] = []
    for m_y in re.finditer(r"(20[2-3]\d)\s*年", norm):
        yr = int(m_y.group(1))
        if yr >= base.year:
            y_cands.append(f"{yr}-12-31")
    if y_cands:
        return min(y_cands)

    m_rel = re.search(r"未来\s*(\d{1,2})\s*(个?月|周|季度|年)", norm)
    if m_rel:
        n = min(int(m_rel.group(1)), 24)
        unit = m_rel.group(2)
        days = n * 7 if "周" in unit else (n * 90 if "季" in unit else (n * 365 if "年" in unit else n * 30))
        return (base + timedelta(days=min(days, 730))).isoformat()
    if "下周" in norm or "本周" in norm:
        return (base + timedelta(days=10)).isoformat()
    if "下个月" in norm or "下月" in norm or "本月" in norm:
        return (base + timedelta(days=30)).isoformat()
    if "明年" in norm:
        return f"{base.year + 1}-06-30"
    if "年底" in norm or "年内" in norm:
        return f"{base.year}-12-31"
    return (base + timedelta(days=90)).isoformat()


def _infer_claim_theme(blob: str) -> str:
    low = blob.casefold()
    for theme, kws in _CLAIM_THEMES:
        if any(k in low for k in kws):
            return theme
    for sec_name, kws in entities.shared_sector_keywords():
        if any(k.casefold() in low for k in kws):
            return sec_name
    return "综合/产业研究"


def _infer_claim_stance(kind: str, text: str) -> str:
    k = (kind or "").casefold()
    if k in _CONTESTED_KINDS or any(c in text for c in _REFUTE_CUES):
        return "refute"
    if any(c in text for c in _NEUTRAL_CUES):
        return "neutral"
    return "support"


def _affected(conn, sql, changed):
    if changed is None:
        return conn.execute(sql)
    where = " AND " if " WHERE " in sql else " WHERE "
    return conn.execute(sql + where + "sha256 IN (SELECT value FROM json_each(?))", (json.dumps(changed),))


def _clear_affected(db, table, changed):
    if changed is not None:
        db.executemany(f"DELETE FROM {table} WHERE source_sha256=?", ((sha,) for sha in changed))
    elif table == "rotation_signals":
        # 轮动还可以来自对话直贴，不能清掉与本次刷新无关的独立来源。
        db.execute("DELETE FROM rotation_signals WHERE source_sha256 <> ''")
    else:
        db.execute(f"DELETE FROM {table}")


def _selected_articles(changed, versions):
    # 清理范围包含已撤下的文章，重发范围只包含当前签发的文章。检索缓存仍可保留历史。
    if versions is None:
        return changed
    return sorted(versions) if changed is None else [sha for sha in changed if sha in versions]


def sync_rotation_signals(vault: Path, conn_index: sqlite3.Connection | None = None, *,
                          changed=None, versions=None) -> int:
    """扫描已签发文章中的市场轮动体裁材料，幂等写入 `.afr/rotation-signals.sqlite`。"""
    vault = Path(vault).resolve()
    idx_path = inside(vault, INDEX_PATH)
    if conn_index is None:
        if not idx_path.is_file():
            return 0
        with contextlib.closing(storage.connect(idx_path, readonly=True)) as own:
            return sync_rotation_signals(vault, own, changed=changed, versions=versions)

    out_path = inside(vault, ROTATION_OUTBOX_PATH)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    selected = _selected_articles(changed, versions)
    admitted_dates = _workflow_admitted_dates(vault, selected)
    rows = _affected(conn_index, "SELECT sha256, title, source_path FROM articles WHERE is_legacy = 0 AND state='reviewed'",
                     selected).fetchall()
    with contextlib.closing(storage.connect(out_path, readonly=False)) as out_conn:
        _init_rotation_outbox_schema(out_conn)
        with out_conn:
            _clear_affected(out_conn, "rotation_signals", changed)
            for sha, title, sp in rows:
                passages = [
                    r[0]
                    for r in conn_index.execute(
                        "SELECT text FROM passages WHERE sha256=? ORDER BY evidence_number ASC LIMIT 35",
                        (sha,),
                    )
                ]
                if not passages:
                    continue
                body = "\n".join(passages)
                g = rotation_genre.detect_document_genre(title or "", body)
                if g["genre"] != "market_rotation":
                    continue
                asof = _infer_date_from_title(
                    title or "",
                    fallback=admitted_dates.get(sha) or date.today().isoformat(),
                )
                sig = rotation_genre.extract_rotation_signal(
                    title or "",
                    body,
                    asof_date=asof,
                    speaker=g.get("speaker") or "AFR策略研报",
                    source_path=sp or "",
                    sha256=sha,
                )
                half_life = 14
                try:
                    exp = (date.fromisoformat(sig["asof_date"]) + timedelta(days=half_life)).isoformat()
                except ValueError:
                    exp = ""
                out_conn.execute(
                    """INSERT INTO rotation_signals
                       (signal_id, content_sha256, source_sha256, asof_date, speaker, title,
                        market_stance, stance_tone, position_bias, sectors_json, triggers_json,
                        invalidations_json, source_path, half_life_days, expires_at, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                    (
                        sig["signal_id"],
                        sig["content_sha256"],
                        sha,
                        sig["asof_date"],
                        sig["speaker"],
                        sig["title"],
                        sig["market_stance"],
                        sig["stance_tone"],
                        sig["position_bias"],
                        json.dumps(sig.get("sectors") or [], ensure_ascii=False),
                        json.dumps(sig.get("triggers") or [], ensure_ascii=False),
                        json.dumps(sig.get("invalidations") or [], ensure_ascii=False),
                        sig.get("source_path") or "",
                        half_life,
                        exp,
                        sig["created_at"],
                    ),
                )
        return out_conn.execute("SELECT count(*) FROM rotation_signals").fetchone()[0]


_GENERIC_SPEAKERS = (
    "作者", "报告", "原文", "发言人", "报告作者", "本文作者", "研报作者", "原文作者",
    "本报告作者", "本策略周报作者", "策略周报作者", "会议发言人", "会议受访者", "受访者",
    "主讲人", "原文主讲人", "讲者", "整理者", "未知",
)


def _clean_source_org(speaker: str, title: str) -> str:
    spk = rotation_genre.normalize_text(speaker or "").strip()
    base_spk = re.sub(r"[（(].*?[）)]", "", spk).strip()
    if base_spk and base_spk not in _GENERIC_SPEAKERS and not any(base_spk == g for g in _GENERIC_SPEAKERS):
        return spk[:48]
    t = rotation_genre.normalize_text(title or "").strip()
    return (t[:28] if t else "AFR 签发研报")


def _workflow_admitted_dates(vault: Path, changed=None) -> dict[str, str]:
    wf_path = inside(vault, ".afr/workflow.sqlite")
    out: dict[str, str] = {}
    if not wf_path.is_file():
        return out
    try:
        with contextlib.closing(storage.connect(wf_path, readonly=True)) as wconn:
            for sha, ts in _affected(wconn, "SELECT sha256, admitted FROM workflow", changed):
                if isinstance(sha, str) and isinstance(ts, (int, float)) and ts > 0:
                    out[sha] = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d")
    except (OSError, sqlite3.Error):
        pass
    return out


def sync_verifiable_claims(vault: Path, conn_index: sqlite3.Connection | None = None, *,
                           changed=None, versions=None) -> int:
    """从已签发结构化观点中提炼带时间窗/量化指标的可核验预测主张，写入 `.afr/claims-outbox.sqlite`。"""
    vault = Path(vault).resolve()
    idx_path = inside(vault, INDEX_PATH)
    if conn_index is None:
        if not idx_path.is_file():
            return 0
        with contextlib.closing(storage.connect(idx_path, readonly=True)) as own:
            return sync_verifiable_claims(vault, own, changed=changed, versions=versions)

    out_path = inside(vault, CLAIMS_OUTBOX_PATH)
    metadata = reading_metadata(conn_index)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()
    selected = _selected_articles(changed, versions)
    admitted_dates = _workflow_admitted_dates(vault, selected)
    art_map = {
        r[0]: (r[1], r[2])
        for r in _affected(conn_index, "SELECT sha256, title, source_path FROM articles WHERE is_legacy = 0", selected)
    }
    vp_rows = _affected(conn_index,
        """SELECT id, sha256, card_id, viewpoint_id, judgment, speaker, kind, stage, event_date,
                  grounds_json, conditions_json, entities_json, evidence_json, chain_node
           FROM viewpoints""", selected
    ).fetchall()
    with contextlib.closing(storage.connect(out_path, readonly=False)) as out_conn:
        _init_claims_outbox_schema(out_conn)
        with out_conn:
            _clear_affected(out_conn, "verifiable_claims", changed)
            for row in vp_rows:
                (
                    vid, sha, card_id, vp_id, judgment, speaker, kind, stage, ev_date,
                    grounds_raw, conds_raw, ents_raw, evs_raw, chain_node,
                ) = row
                if sha not in art_map:
                    continue
                title, src_path = art_map[sha]
                genre = metadata(sha, title)["genre"]
                if genre == "theory_canon":
                    continue
                # 屏蔽纯社会/地方治理/历史纪要，避免污染金融 TOPS 记分卡
                if src_path and any(skip in src_path for skip in ("资料档案/治理与地缘/", "资料档案/社会与劳动/", "资料档案/认知与方法/")):
                    if not _TICKER_PATTERN.search(f"{title} {judgment}"):
                        continue
                j_norm = rotation_genre.normalize_text(judgment or "")
                if len(j_norm) < 14:
                    continue
                conds = json.loads(conds_raw or "[]")
                ents = json.loads(ents_raw or "[]")
                evs = json.loads(evs_raw or "[]")
                combined = f"{j_norm} {' '.join(conds)}"
                has_horizon = bool(_TIME_HORIZON_RE.search(combined))
                has_measurable = any(c in combined for c in _MEASURABLE_CUES)
                stage_lvl = _infer_stage_level(stage or "", combined) if genre == "industrial_report" else ""
                # 严苛门槛：必须同时具备可验证量化/阶段特征，且含时间窗或明确的 L2–L5 产业节点，过滤空泛观点
                if not ((has_horizon and has_measurable) or (stage_lvl in ("L2", "L3", "L4", "L5") and (ents or has_measurable))):
                    continue

                fallback_day = admitted_dates.get(sha, "")
                pub_date = _resolve_article_published_date(title or "", str(ev_date or ""), fallback_day)
                # 若观点仅提及早于文章发布年的历史年份且无未来/相对时间窗与 L2-L5 产业进度，则过滤纯回顾陈述
                try:
                    pub_year = date.fromisoformat(pub_date).year
                except ValueError:
                    pub_year = date.today().year
                explicit_years = [int(y) for y in re.findall(r"(?<!\d)(20\d{2})(?=\s*年|Q[1-4]|q[1-4]|[-/.]\d{1,2})", combined)]
                if (
                    explicit_years
                    and all(y < pub_year for y in explicit_years)
                    and not _RELATIVE_FUTURE_RE.search(combined)
                    and stage_lvl not in ("L2", "L3", "L4", "L5")
                ):
                    continue
                due_date = _infer_claim_due_date(combined, pub_date, event_date=str(ev_date or ""))
                theme = _infer_claim_theme(f"{title} {j_norm} {' '.join(ents)} {chain_node or ''}")
                stance = _infer_claim_stance(kind or "", j_norm)
                spk = rotation_genre.normalize_text(speaker or "").strip()
                source_org = _clean_source_org(spk, title or "")
                debate = (chain_node or "").strip() or (ents[0] if ents else title[:32])
                metric = (conds[0][:140] if conds else f"核验「{j_norm[:55]}」在 {due_date} 前的公告/行情/产业数据兑现情况")
                ev_num = int(evs[0].get("number", 1)) if (evs and isinstance(evs[0], dict)) else 1
                stable_sig = hashlib.sha256(
                    f"{sha}:{card_id}:{vp_id or j_norm[:80]}".encode("utf-8")
                ).hexdigest()[:10]
                cid = f"afr-{sha[:10]}-{card_id}-{stable_sig}"

                out_conn.execute(
                    """INSERT OR REPLACE INTO verifiable_claims
                       (claim_id, source_sha256, article_title, source_org, author, theme,
                        debate_topic, stance, thesis, verify_metric, due_date, published_date,
                        stage_level, entities_json, source_path, evidence_number, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        cid,
                        sha,
                        title or "",
                        source_org[:48],
                        spk[:48],
                        theme,
                        debate[:64],
                        stance,
                        j_norm[:280],
                        metric[:220],
                        due_date,
                        pub_date,
                        stage_lvl,
                        json.dumps(ents[:6], ensure_ascii=False),
                        f"{src_path}#^e{ev_num}" if src_path else "",
                        ev_num,
                        now_iso,
                    ),
                )
        return out_conn.execute("SELECT count(*) FROM verifiable_claims").fetchone()[0]


_TECH_CATEGORIES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("boll_volatility", "布林带与波动收口", "boll_squeeze_breakout", ("布林", "boll", "开口", "收口", "上轨", "中轨", "下轨", "带宽")),
    ("oscillator_divergence", "MACD / KDJ / 背离参数", "mistery_macd_kdj", ("macd", "kdj", "rsi", "背离", "背驰", "金叉", "死叉", "零轴", "水上")),
    ("volume_chips", "量价结构与筹码锁仓", "platform_shrink_pullback", ("筹码", "获利盘", "锁仓", "洗盘", "震仓", "缩量", "放量突破", "放量上涨", "放量下跌", "放量滞涨", "换手", "量比", "平台突破", "平底")),
    ("market_breadth_antidrop", "冰点宽度与逆风抗跌", "freeze_day_antidrop", ("冰点", "抗跌", "逆势", "市场宽度", "涨跌家数", "高低切", "情绪周期", "涨停梯队")),
    ("ma_structure", "均线与多周期共振", "ma5_reclaim_trend", ("5日线", "五日线", "10日线", "20日线", "60日线", "均线", "破五", "反五", "回踩", "多头排列", "三周期", "周线", "月线")),
    ("position_exit", "仓位金字塔与防守止损", "ma5_reclaim_trend", ("金字塔", "止损", "止盈", "逃顶", "仓位", "底仓", "分批", "回撤", "不追高")),
)

# 排除产业基本面/制造端“放量/突破”（如“机器人放量”“产能放量”“良率突破”）误入盘面技术指标实验室
_INDUSTRIAL_VOLUME_RE = re.compile(
    r"(?:产能|出货|订单|需求|销量|装机|产品|产业|商业化|应用|供给|招标|交付|下游|行业|终端|机器人|人形|电池|模组|芯片|丝杠|药|单品|客户|主机厂|海外|国内|规模化?|批量|商业|202\d年?).{0,8}放量"
    r"|放量.{0,4}(?:交付|生产|出货|增长|爬坡|落地|阶段|周期|元年|弹性|节奏|预期|至|到)"
)
_MARKET_VOLUME_CTX_RE = re.compile(
    r"(?:成交额|成交量|量能|换手|k线|均线|日线|周线|月线|涨停|跌停|阳线|阴线|上轨|下轨|中轨|筹码|获利盘|大盘|上证|沪深|指数|回踩|缩量|滞涨|背离|金叉|死叉|布林|boll|macd|kdj|支撑位|压力位|阻力位|放量突破|放量上涨|放量下跌|放量滞涨|缩量回踩|缩量回调)"
)
_INDUSTRIAL_NOISE_CTX_RE = re.compile(
    r"(?:毛利率|营收|净利|市占率|渗透率|出货量|产能|良率|定点|送样|晶圆|产线|主机厂|临床|商业化|招采|中标|装机量|销量)"
)


def _init_tech_outbox_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tech_insights (
            insight_id TEXT PRIMARY KEY,
            source_sha256 TEXT NOT NULL,
            article_title TEXT NOT NULL,
            speaker TEXT NOT NULL,
            category TEXT NOT NULL,
            category_label TEXT NOT NULL,
            hypothesis TEXT NOT NULL,
            quant_hint TEXT NOT NULL DEFAULT '',
            preset_id TEXT NOT NULL DEFAULT '',
            published_date TEXT NOT NULL,
            source_path TEXT NOT NULL DEFAULT '',
            evidence_number INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tech_sha ON tech_insights(source_sha256);
        CREATE INDEX IF NOT EXISTS idx_tech_cat ON tech_insights(category, published_date DESC);
        """
    )


def sync_tech_insights(vault: Path, conn_index: sqlite3.Connection | None = None, *,
                       changed=None, versions=None) -> int:
    """AFR 4.5 第五路出箱：从已签发研报与市场观察中自动捕获技术指标与盘面细节假设，喂入技术研发实验室。"""
    vault = Path(vault).resolve()
    idx_path = inside(vault, INDEX_PATH)
    if conn_index is None:
        if not idx_path.is_file():
            return 0
        with contextlib.closing(storage.connect(idx_path, readonly=True)) as own:
            return sync_tech_insights(vault, own, changed=changed, versions=versions)

    out_path = inside(vault, TECH_OUTBOX_PATH)
    metadata = reading_metadata(conn_index)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()
    selected = _selected_articles(changed, versions)
    admitted_dates = _workflow_admitted_dates(vault, selected)
    art_map = {
        r[0]: (r[1], r[2])
        for r in _affected(conn_index, "SELECT sha256, title, source_path FROM articles WHERE is_legacy = 0", selected)
    }
    vp_rows = _affected(conn_index,
        """SELECT id, sha256, card_id, viewpoint_id, judgment, speaker, event_date, conditions_json, evidence_json
           FROM viewpoints""", selected
    ).fetchall()
    with contextlib.closing(storage.connect(out_path, readonly=False)) as out_conn:
        _init_tech_outbox_schema(out_conn)
        with out_conn:
            _clear_affected(out_conn, "tech_insights", changed)
            for vid, sha, card_id, vp_id, judgment, speaker, ev_date, conds_raw, evs_raw in vp_rows:
                if sha not in art_map:
                    continue
                title, src_path = art_map[sha]
                if metadata(sha, title)["genre"] == "theory_canon":
                    continue
                j_norm = rotation_genre.normalize_text(judgment or "")
                conds = json.loads(conds_raw or "[]")
                evs = json.loads(evs_raw or "[]")
                blob = f"{j_norm} {' '.join(conds)}".casefold()
                # 排除非金融社科/地缘治理文章及政治/社会博弈中的比喻性用词（如“政治筹码/高位筹码换手”），除非含明确K线/指标术语
                is_non_fin_folder = any(
                    p in (src_path or "")
                    for p in ("资料档案/治理与地缘/", "资料档案/社会与劳动/", "资料档案/认知与方法/")
                )
                is_social_metaphor = any(
                    w in blob
                    for w in ("政商", "旋转门", "政治博弈", "选举", "老百姓", "地方势力", "西方", "操盘周期", "社会操盘", "内外套利")
                )
                strict_chart_term = any(
                    t in blob
                    for t in (
                        "布林", "boll", "macd", "kdj", "rsi", "破五", "反五", "均线",
                        "5日线", "五日线", "10日线", "20日线", "60日线", "k线", "日线",
                        "涨停", "回踩", "量比", "冰点", "止损", "放量突破", "放量滞涨", "缩量回踩",
                    )
                )
                if (is_non_fin_folder or is_social_metaphor) and not strict_chart_term:
                    continue
                # 若出现产业端“产能/出货/机器人放量”且缺乏明确二级市场盘面指标词，直接跳过
                if _INDUSTRIAL_VOLUME_RE.search(blob) and not strict_chart_term:
                    continue
                if _INDUSTRIAL_NOISE_CTX_RE.search(blob) and not _MARKET_VOLUME_CTX_RE.search(blob):
                    continue

                best = None
                best_hits = 0
                matched_terms: list[str] = []
                for cat, cat_lbl, preset_id, kws in _TECH_CATEGORIES:
                    hits = [k for k in kws if k in blob]
                    if len(hits) > best_hits:
                        best_hits = len(hits)
                        best = (cat, cat_lbl, preset_id)
                        matched_terms = hits
                # 至少命中 2 个技术特征词（或 1 个强专用K线/指标词）才捕获；严防产业“放量/突破”误触发
                trading_tech_ctx = bool(_MARKET_VOLUME_CTX_RE.search(blob)) or any(
                    t in blob
                    for t in (
                        "套牢", "买点", "卖点", "洗盘", "震仓", "破五", "反五",
                        "量比", "冰点", "抗跌", "高低切", "趋势线", "缺口", "止损", "仓位", "平台突破",
                    )
                )
                strong_single = any(
                    t in blob
                    for t in (
                        "布林", "boll", "macd", "kdj", "rsi", "破五", "反五", "冰点",
                        "均线", "5日线", "五日线", "20日线", "60日线", "回踩", "背离", "背驰",
                        "金叉", "死叉", "缩量", "获利盘", "放量突破", "放量滞涨", "平台突破",
                    )
                )
                if not best or not trading_tech_ctx or (best_hits < 2 and not strong_single):
                    continue
                cat, cat_lbl, preset_id = best
                fallback_day = admitted_dates.get(sha, "")
                pub_date = _resolve_article_published_date(title or "", str(ev_date or ""), fallback_day)
                ev_num = int(evs[0].get("number", 1)) if (evs and isinstance(evs[0], dict)) else 1
                stable_sig = hashlib.sha256(
                    f"{sha}:{card_id}:{vp_id or j_norm[:80]}".encode("utf-8")
                ).hexdigest()[:10]
                iid = f"tech-{sha[:10]}-{card_id}-{stable_sig}"
                q_hint = f"命中技术维度：{'、'.join(matched_terms[:4])}" + (f"；前提：{conds[0][:80]}" if conds else "")
                out_conn.execute(
                    """INSERT OR REPLACE INTO tech_insights
                       (insight_id, source_sha256, article_title, speaker, category, category_label,
                        hypothesis, quant_hint, preset_id, published_date, source_path, evidence_number, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        iid,
                        sha,
                        title or "",
                        _clean_source_org(speaker or "", title or ""),
                        cat,
                        cat_lbl,
                        j_norm[:260],
                        q_hint[:200],
                        preset_id,
                        pub_date,
                        f"{src_path}#^e{ev_num}" if src_path else "",
                        ev_num,
                        now_iso,
                    ),
                )
        return out_conn.execute("SELECT count(*) FROM tech_insights").fetchone()[0]


def list_tech_insights(
    vault: Path,
    versions: frozenset[str],
    *,
    category: str | None = None,
    limit: int = 40,
) -> dict:
    """只读读取获准来源对应的技术指标与盘面细节假设（供技术研发实验室消费）。"""
    if not 1 <= limit <= 100:
        raise RequestError("invalid_request")
    vault = Path(vault).resolve()
    out_path = inside(vault, TECH_OUTBOX_PATH)
    if not out_path.is_file():
        return {"insights": [], "count": 0}
    allowed = set(versions)
    insights: list[dict] = []
    with contextlib.closing(storage.connect(out_path, readonly=True)) as conn:
        query = (
            "SELECT insight_id, source_sha256, article_title, speaker, category, category_label, "
            "hypothesis, quant_hint, preset_id, published_date, source_path, evidence_number, created_at "
            "FROM tech_insights"
        )
        params: list = []
        if category:
            query += " WHERE category=?"
            params.append(category)
        query += " ORDER BY published_date DESC"
        for row in conn.execute(query, params):
            iid, src_sha, art_title, spk, cat, cat_lbl, hyp, qh, pid, pub, sp, ev_num, cr = row
            if src_sha not in allowed:
                continue
            insights.append({
                "insight_id": iid,
                "article_title": art_title,
                "speaker": spk,
                "category": cat,
                "category_label": cat_lbl,
                "hypothesis": hyp,
                "quant_hint": qh,
                "preset_id": pid,
                "published_date": pub,
                "source_path": sp or "",
                "evidence_number": ev_num,
                "obsidian_uri": _obsidian_uri(vault, sp) if sp else "",
                "created_at": cr,
            })
            if len(insights) >= limit:
                break
    return {"insights": insights, "count": len(insights)}


def _init_events_outbox_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS finance_events (
            event_id TEXT PRIMARY KEY,
            event_kind TEXT NOT NULL,
            source_sha256 TEXT NOT NULL DEFAULT '',
            required_shas_json TEXT NOT NULL DEFAULT '[]',
            sector_hint TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            event_date TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_fev_kind ON finance_events(event_kind, event_date DESC);
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(finance_events)")}
    if "required_shas_json" not in cols:
        conn.execute("ALTER TABLE finance_events ADD COLUMN required_shas_json TEXT NOT NULL DEFAULT '[]'")


def sync_finance_events(vault: Path) -> int:
    """AFR 5.0 事件驱动增量总线：汇总最新逻辑信号、轮动只读预览与实验室干跑预设写入 .afr/events-outbox.sqlite（强制携带全量 required_shas）。"""
    vault = Path(vault).resolve()
    out_path = inside(vault, EVENTS_OUTBOX_PATH)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()
    emitted = 0

    with contextlib.closing(storage.connect(out_path, readonly=False)) as conn:
        _init_events_outbox_schema(conn)
        with conn:
            conn.execute("DELETE FROM finance_events")
            # 1. 产业链逻辑增量事件
            sig_db = inside(vault, OUTBOX_PATH)
            if sig_db.is_file():
                with contextlib.closing(storage.connect(sig_db, readonly=True)) as sconn:
                    scols = {r[1] for r in sconn.execute("PRAGMA table_info(signals_outbox)")}
                    req_sel = "required_shas_json" if "required_shas_json" in scols else "'[]'"
                    for sig_id, tid, ev_t, cat, obj, dim, sd, head, kw_r, refs_r, req_r in sconn.execute(
                        "SELECT signal_id, topic_id, event_type, category, object_name, dimension, "
                        f"source_date, headline_short, sanitized_keywords_json, evidence_refs_json, {req_sel} "
                        "FROM signals_outbox ORDER BY source_date DESC, created_at DESC LIMIT 80"
                    ):
                        refs = json.loads(refs_r or "[]")
                        req_shas = sorted({
                            str(s).strip() for s in json.loads(req_r or "[]")
                            if isinstance(s, str) and s.strip()
                        } | {
                            str(r.get("sha256") or "").strip() for r in refs
                            if isinstance(r, dict) and str(r.get("sha256") or "").strip()
                        })
                        if not req_shas:
                            continue
                        first_sha = req_shas[0]
                        sector_hint = entities.match_chain_node(f"{obj} {dim} {' '.join(json.loads(kw_r or '[]'))}")
                        conn.execute(
                            """INSERT OR REPLACE INTO finance_events
                               (event_id, event_kind, source_sha256, required_shas_json, sector_hint,
                                title, payload_json, event_date, created_at)
                               VALUES (?,?,?,?,?,?,?,?,?)""",
                            (
                                f"ev-sig-{sig_id}",
                                "chain_evidence",
                                first_sha,
                                json.dumps(req_shas, ensure_ascii=False),
                                sector_hint,
                                head,
                                json.dumps({
                                    "signal_id": sig_id, "topic_id": tid, "event_type": ev_t,
                                    "category": cat, "object": obj, "dimension": dim,
                                    "sanitized_keywords": json.loads(kw_r or "[]"),
                                    "evidence_refs": refs,
                                }, ensure_ascii=False),
                                sd or "",
                                now_iso,
                            ),
                        )
                        emitted += 1

            # 2. 轮动只读预览事件（绝不自动落盘已确认观点）
            rot_db = inside(vault, ROTATION_OUTBOX_PATH)
            if rot_db.is_file():
                with contextlib.closing(storage.connect(rot_db, readonly=True)) as rconn:
                    cols = {r[1] for r in rconn.execute("PRAGMA table_info(rotation_signals)")}
                    src_col = (
                        "COALESCE(NULLIF(source_sha256, ''), content_sha256)"
                        if "source_sha256" in cols
                        else "content_sha256"
                    )
                    for row in rconn.execute(
                        f"SELECT signal_id, {src_col}, asof_date, speaker, title, market_stance, stance_tone, "
                        "position_bias, sectors_json, triggers_json, invalidations_json, source_path "
                        "FROM rotation_signals ORDER BY asof_date DESC LIMIT 20"
                    ):
                        src_sha = str(row[1] or "").strip()
                        if not src_sha:
                            continue
                        conn.execute(
                            """INSERT OR REPLACE INTO finance_events
                               (event_id, event_kind, source_sha256, required_shas_json, sector_hint,
                                title, payload_json, event_date, created_at)
                               VALUES (?,?,?,?,?,?,?,?,?)""",
                            (
                                f"ev-rot-{row[0]}",
                                "rotation_preview",
                                src_sha,
                                json.dumps([src_sha], ensure_ascii=False),
                                "市场轮动",
                                str(row[4] or ""),
                                json.dumps({
                                    "signal_id": row[0], "asof_date": row[2], "speaker": row[3],
                                    "market_stance": row[5], "stance_tone": row[6],
                                    "position_bias": row[7], "sectors": json.loads(row[8] or "[]"),
                                    "triggers": json.loads(row[9] or "[]"),
                                    "invalidations": json.loads(row[10] or "[]"),
                                    "source_path": row[11] or "", "readonly_preview": True,
                                }, ensure_ascii=False),
                                str(row[2] or ""),
                                now_iso,
                            ),
                        )
                        emitted += 1

            # 3. 技术假设 1-click dryrun 卡片事件
            tech_db = inside(vault, TECH_OUTBOX_PATH)
            if tech_db.is_file():
                with contextlib.closing(storage.connect(tech_db, readonly=True)) as tconn:
                    for row in tconn.execute(
                        "SELECT insight_id, source_sha256, article_title, speaker, category, category_label, "
                        "hypothesis, quant_hint, preset_id, published_date, source_path "
                        "FROM tech_insights ORDER BY published_date DESC LIMIT 30"
                    ):
                        src_sha = str(row[1] or "").strip()
                        if not src_sha:
                            continue
                        conn.execute(
                            """INSERT OR REPLACE INTO finance_events
                               (event_id, event_kind, source_sha256, required_shas_json, sector_hint,
                                title, payload_json, event_date, created_at)
                               VALUES (?,?,?,?,?,?,?,?,?)""",
                            (
                                f"ev-lab-{row[0]}",
                                "lab_dryrun_card",
                                src_sha,
                                json.dumps([src_sha], ensure_ascii=False),
                                str(row[5] or ""),
                                str(row[6] or "")[:90],
                                json.dumps({
                                    "insight_id": row[0], "article_title": row[2], "speaker": row[3],
                                    "category": row[4], "category_label": row[5],
                                    "hypothesis": row[6], "quant_hint": row[7],
                                    "preset_id": row[8], "source_path": row[10] or "",
                                    "dryrun_payload": {"preset_id": row[8], "save": False},
                                }, ensure_ascii=False),
                                str(row[9] or ""),
                                now_iso,
                            ),
                        )
                        emitted += 1
    return emitted


def refresh_all_outputs(
    vault: Path,
    versions: frozenset[str] | None = None,
    *,
    legacy_articles: dict | None = None,
) -> dict:
    """AFR 5.0 统一六路出箱增量刷新：FTS5 索引 + 产业逻辑信号 + 市场轮动信号 + 可核验卖方主张 + 技术细节假设 + 金融事件总线。"""
    vault = Path(vault).resolve()
    lock_path = inside(vault, ".afr/fast-outputs.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _refresh_outputs(vault, versions, legacy_articles)


def _refresh_outputs(vault, versions, legacy_articles):
    t0 = time.perf_counter()
    if versions is None:
        wf_path = inside(vault, ".afr/workflow.sqlite")
        found: set[str] = set()
        if wf_path.is_file():
            with contextlib.closing(storage.connect(wf_path, readonly=True)) as wconn:
                for (sha,) in wconn.execute("SELECT sha256 FROM workflow WHERE phase='ready'"):
                    if isinstance(sha, str) and len(sha) == 64:
                        found.add(sha)
        versions = frozenset(found)

    conn, cache_hit = ensure_index(vault, versions, legacy_articles=legacy_articles, verify_receipts=True)
    try:
        # 查询也可能先更新 FTS。脏记录随索引同事务提交，只有六路成功后才确认本批序号。
        conn.execute("BEGIN")
        durable = bool(conn.execute("PRAGMA database_list").fetchone()[2])
        dirty = conn.execute("SELECT seq,sha256 FROM output_dirty ORDER BY seq").fetchall()
        prior = _read_meta(conn, "outbox_input")
        topics_input = _read_meta(conn, "topics_input")
        last_scope = _read_meta(conn, "outbox_versions")
        scope = json.dumps(sorted(versions))
        changed = None
        untracked = set()
        if durable and prior is not None and last_scope and all(
            inside(vault, name).is_file() for name in (ROTATION_OUTBOX_PATH, CLAIMS_OUTBOX_PATH, TECH_OUTBOX_PATH)
        ):
            affected = {sha for _, sha in dirty}
            if last_scope != scope:
                untracked = versions.symmetric_difference(json.loads(last_scope)) - affected
            changed = sorted(affected | untracked)

        # 多库不能一起提交。范围切换或重建中断时，下次即使切回原范围也须重建。
        if durable and last_scope and (untracked or changed is None):
            with contextlib.closing(storage.connect(inside(vault, INDEX_PATH))) as writer, writer:
                writer.execute("DELETE FROM meta WHERE key='outbox_versions'")
        logic_path = inside(vault, OUTBOX_PATH)
        if prior == topics_input and logic_path.is_file():
            with contextlib.closing(storage.connect(logic_path, readonly=True)) as signals:
                logic_cnt = signals.execute("SELECT count(*) FROM signals_outbox").fetchone()[0]
        else:
            logic_cnt = sync_signals_from_ledger(vault)
        rot_cnt = sync_rotation_signals(vault, conn, changed=changed, versions=versions)
        claims_cnt = sync_verifiable_claims(vault, conn, changed=changed, versions=versions)
        tech_cnt = sync_tech_insights(vault, conn, changed=changed, versions=versions)
    finally:
        conn.close()
    events_cnt = sync_finance_events(vault)
    if durable and (dirty or prior != topics_input or scope != last_scope or changed is None):
        with contextlib.closing(storage.connect(inside(vault, INDEX_PATH))) as writer, writer:
            writer.execute("INSERT OR REPLACE INTO meta VALUES ('outbox_versions', ?)", (scope,))
            writer.executemany("DELETE FROM output_dirty WHERE seq=? AND sha256=?", dirty)
            writer.execute("INSERT OR REPLACE INTO meta VALUES ('outbox_input', ?)", (topics_input,))

    stamp = {
        "schema": OUTPUTS_STAMP_VERSION,
        "index_schema": INDEX_SCHEMA_VERSION,
        "signed_hash": _version_hash(versions),
        "locations_sig": _stat_sig(vault / locations.MANIFEST),
        "taxonomy_sig": _stat_sig(entities.shared_taxonomy_path()),
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "index_cache_hit": cache_hit,
        "signed_articles": len(versions),
        "article_scope_tracked": durable,
        "logic_signals": logic_cnt,
        "rotation_signals": rot_cnt,
        "verifiable_claims": claims_cnt,
        "tech_insights": tech_cnt,
        "finance_events": events_cnt,
        "workflow_sig": _stat_sig(inside(vault, ".afr/workflow.sqlite")),
        "ledger_sig": _stat_sig(inside(vault, f"{knowledge.STATE}/ledger.json")),
        "database_sigs": output_database_signatures(vault),
    }
    try:
        stamp_path = inside(vault, OUTPUTS_STAMP_PATH)
        stamp_path.parent.mkdir(parents=True, exist_ok=True)
        storage.replace_cache(stamp_path, json.dumps(stamp, ensure_ascii=False, indent=2).encode())
    except OSError:
        pass
    return stamp


def list_rotation_signals(
    vault: Path,
    versions: frozenset[str],
    *,
    include_stale: bool = True,
    limit: int = 30,
) -> dict:
    """只读读取获准来源对应的市场轮动结构化信号（严格按 versions 授权过滤，含时效半衰期判定）。"""
    if not 1 <= limit <= 100:
        raise RequestError("invalid_request")
    vault = Path(vault).resolve()
    out_path = inside(vault, ROTATION_OUTBOX_PATH)
    if not out_path.is_file():
        return {"signals": [], "count": 0}
    allowed = set(versions)
    today_iso = date.today().isoformat()
    signals: list[dict] = []
    with contextlib.closing(storage.connect(out_path, readonly=True)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(rotation_signals)")}
        has_src_sha = "source_sha256" in cols
        has_exp = "expires_at" in cols
        sel = (
            "SELECT signal_id, content_sha256, "
            + ("source_sha256, " if has_src_sha else "content_sha256, ")
            + "asof_date, speaker, title, market_stance, stance_tone, position_bias, "
            + "sectors_json, triggers_json, invalidations_json, source_path, "
            + ("half_life_days, expires_at, " if has_exp else "14, '', ")
            + "created_at FROM rotation_signals ORDER BY asof_date DESC, created_at DESC"
        )
        for row in conn.execute(sel):
            (
                sig_id, csha, src_sha, asof, speaker, title, stance, tone, pos_bias,
                sec_raw, trig_raw, inv_raw, sp, hl_days, exp_at, created_at,
            ) = row
            check_sha = src_sha or csha
            if check_sha not in allowed:
                continue
            is_stale = bool(exp_at and today_iso > exp_at)
            if not include_stale and is_stale:
                continue
            signals.append(
                {
                    "signal_id": sig_id,
                    "asof_date": asof,
                    "speaker": speaker,
                    "title": title,
                    "market_stance": stance,
                    "stance_tone": tone,
                    "position_bias": pos_bias,
                    "sectors": json.loads(sec_raw or "[]"),
                    "triggers": json.loads(trig_raw or "[]"),
                    "invalidations": json.loads(inv_raw or "[]"),
                    "half_life_days": int(hl_days or 14),
                    "expires_at": exp_at or "",
                    "is_stale": is_stale,
                    "source_path": sp or "",
                    "obsidian_uri": _obsidian_uri(vault, sp) if sp else "",
                    "created_at": created_at,
                }
            )
            if len(signals) >= limit:
                break
    return {"signals": signals, "count": len(signals)}


def list_verifiable_claims(
    vault: Path,
    versions: frozenset[str],
    *,
    theme: str | None = None,
    limit: int = 40,
) -> dict:
    """只读读取获准来源对应的可核验预测主张（供 TOPS 卖方记分卡与到期复盘）。"""
    if not 1 <= limit <= 100:
        raise RequestError("invalid_request")
    vault = Path(vault).resolve()
    out_path = inside(vault, CLAIMS_OUTBOX_PATH)
    if not out_path.is_file():
        return {"claims": [], "count": 0}
    allowed = set(versions)
    claims: list[dict] = []
    with contextlib.closing(storage.connect(out_path, readonly=True)) as conn:
        query = (
            "SELECT claim_id, source_sha256, article_title, source_org, author, theme, "
            "debate_topic, stance, thesis, verify_metric, due_date, published_date, "
            "stage_level, entities_json, source_path, evidence_number, created_at "
            "FROM verifiable_claims"
        )
        params: list = []
        if theme:
            query += " WHERE theme LIKE ?"
            params.append(f"%{theme}%")
        query += " ORDER BY published_date DESC, due_date ASC"
        for row in conn.execute(query, params):
            (
                cid, src_sha, art_title, org, author, th, debate, stance, thesis,
                metric, due, pub, stg_lvl, ents_raw, sp, ev_num, created_at,
            ) = row
            if src_sha not in allowed:
                continue
            claims.append(
                {
                    "claim_id": cid,
                    "article_title": art_title,
                    "source_org": org,
                    "author": author,
                    "theme": th,
                    "debate_topic": debate,
                    "stance": stance,
                    "thesis": thesis,
                    "verify_metric": metric,
                    "due_date": due,
                    "published_date": pub,
                    "stage_level": stg_lvl,
                    "entities": json.loads(ents_raw or "[]"),
                    "source_path": sp or "",
                    "evidence_number": ev_num,
                    "obsidian_uri": _obsidian_uri(vault, sp) if sp else "",
                    "created_at": created_at,
                }
            )
            if len(claims) >= limit:
                break
    return {"claims": claims, "count": len(claims)}
