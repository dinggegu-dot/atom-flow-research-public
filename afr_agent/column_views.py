"""阅读台查询。主干不读取正文底账，明细按段分页，原文只开放受管固定锚点。"""
from contextlib import contextmanager
import json
from pathlib import Path
import re

from . import column_layout, column_sources, columns, fast_index, locations, reality
from .column_schema import get, schema
from .intake import inside
from .reading_canvas import fixed_blocks
from .reading_legacy import History
from .reading_store import BOOKS, INDEX, encode, now, reader, require, signed_versions, tables, writer


@contextmanager
def books(vault):
    with reader(vault, BOOKS) as db:
        require("columns" in tables(db) and get(db, "revision"), "columns_not_ready")
        yield db


def full_scope(db, versions):
    if versions is None:
        return True
    baseline = columns.baseline_scope(db)
    if baseline is None or not baseline <= versions:
        return False
    return all(sha in versions for (sha,) in db.execute(
        "SELECT sha256 FROM clause_scope UNION SELECT sha256 FROM indexed_versions"))


def visible(db, versions):
    if versions is None or full_scope(db, versions):
        return set(column_layout.RULES)
    if get(db, "bundle_digest"):
        return set()
    # 跨源主干只要有一个关联版本不在范围内，就整栏隐藏。原子级检索仍可用。
    allowed, denied = set(), set()
    for cid, sha in db.execute("SELECT column_id,sha256 FROM clauses JOIN clause_scope USING(clause_id)"):
        (allowed if sha in versions else denied).add(cid)
    return allowed - denied


def _marks(db):
    row = db.execute("SELECT * FROM read_watermarks WHERE reader_id='owner'").fetchone()
    return (row["last_read_global_rev"], json.loads(row["column_revs_json"])) if row else (0, {})


def watermark(vault, column_id=None, rev=None, *, versions=None):
    if rev is None:
        with books(vault) as db:
            last, marks = _marks(db)
            allowed = visible(db, versions)
            return {"last_read_global_rev": last if full_scope(db, versions) else 0,
                    "column_revs": {k: v for k, v in marks.items() if k in allowed}}
    with writer(vault, BOOKS, schema) as db:
        # 只标记浏览器实际看到的版本。并发标签页的迟到请求不能回退水位。
        require(type(rev) is int and 0 < rev <= get(db, "revision", 0))
        last, marks = _marks(db)
        if column_id:
            require(column_id in visible(db, versions), "forbidden")
            marks[column_id] = max(rev, marks.get(column_id, 0))
        else:
            require(full_scope(db, versions), "forbidden")
            last = max(last, rev)
        db.execute("INSERT OR REPLACE INTO read_watermarks VALUES ('owner',?,?,?)", (last, encode(marks), now()))
    return watermark(vault, versions=versions)


def _daily(db):
    row = db.execute("SELECT * FROM daily_editions ORDER BY edition_rev DESC LIMIT 1").fetchone()
    if not row:
        return {"title": "近期增量总编刊", "sections": []}
    data = json.loads(row["metadata_json"])
    data.update(edition_rev=row["edition_rev"], sections=json.loads(row["sections_json"]),
                hits=json.loads(row["suspense_hits_json"]), scope=row["scope_summary"],
                receipt=json.loads(row["coverage_receipt_json"]))
    return data


def daily(vault, versions=None):
    with books(vault) as db:
        require(full_scope(db, versions), "forbidden")
        return _daily(db)


def bootstrap(vault, versions=None):
    base = {"title": "近期增量总编刊", "sections": []}
    with reader(vault, BOOKS) as db:
        if "columns" not in tables(db) or not get(db, "revision"):
            return {"ready": False, "global_rev": 0, "daily": base, "columns": [
                {**{k: b[k] for k in ("id", "code", "title", "short_name")}, "count": 0, "changes": 0}
                for b in column_layout.skeleton()], "coverage": {}}
        allowed = visible(db, versions)
        last, marks = _marks(db)
        overview = []
        for col in db.execute("SELECT * FROM columns ORDER BY code"):
            cid = col["column_id"]
            if cid not in allowed:
                continue
            count, changed = db.execute("""SELECT count(*),sum(last_changed_rev>?) FROM clauses WHERE column_id=?""",
                                        (max(last, marks.get(cid, 0)), cid)).fetchone()
            overview.append({"id": cid, "code": col["code"], "title": col["title"][:128],
                             "short_name": col["short_name"][:60], "count": count, "changes": changed or 0})
        complete = full_scope(db, versions)
        if complete:
            # 不解析或传输本期悬念全量列表及原始回执。长刊按需请求详情。
            row = db.execute("""SELECT edition_rev,scope_summary,metadata_json,sections_json,coverage_receipt_json
                                FROM daily_editions ORDER BY edition_rev DESC LIMIT 1""").fetchone()
            if row:
                meta = json.loads(row["metadata_json"])
                base.update({k: meta[k] for k in ("kicker", "title", "date", "reading_minutes") if k in meta})
                base.update(scope=row["scope_summary"], edition_rev=row["edition_rev"])
                if len(row["coverage_receipt_json"].encode()) < 30000:
                    base["receipt"] = json.loads(row["coverage_receipt_json"])
                if len(row["sections_json"].encode()) < 120000:
                    base["sections"] = json.loads(row["sections_json"])
                else:
                    base["lazy"] = True
        else:
            base["restricted"] = True
        result = {"ready": True, "global_rev": get(db, "revision"), "columns": overview,
                  "coverage": columns.coverage(db) if complete else {}, "daily": base}
        if len(encode(result).encode()) >= 185000:
            result["daily"] = {"title": "近期增量总编刊", "lazy": True}
        return result


def _difference(db, row, mark):
    if row["last_changed_rev"] <= row["created_rev"]:
        return None
    cid = row["clause_id"]
    if mark >= row["last_changed_rev"] or not mark:
        prev = db.execute("""SELECT * FROM clause_revisions WHERE clause_id=? AND action_kind
                           NOT IN ('seed','corroborate') ORDER BY rev_id DESC LIMIT 1""", (cid,)).fetchone()
    else:
        prev = db.execute("""SELECT * FROM clause_revisions WHERE clause_id=? AND global_rev>?
                           AND action_kind NOT IN ('seed','corroborate') ORDER BY rev_id LIMIT 1""",
                          (cid, mark)).fetchone()
    if not prev:
        return None
    return {"body_text": prev["prev_body_text"], "bullets": json.loads(prev["prev_bullets_json"]),
            "changed": (prev["prev_body_text"], prev["prev_bullets_json"]) != (row["body_text"], row["bullets_json"])}


def column(vault, cid, versions=None):
    with books(vault) as db:
        allowed = visible(db, versions)
        require(cid in allowed, "forbidden")
        col = db.execute("SELECT * FROM columns WHERE column_id=?", (cid,)).fetchone()
        last, marks = _marks(db)
        mark = max(last, marks.get(cid, 0))
        result = {k: col[k] for k in ("code", "title", "short_name", "subtitle", "updated_at", "reading_minutes")}
        result.update(id=cid, global_rev=get(db, "revision"), read_rev=mark, spine=json.loads(col["spine_json"]),
                      topic_count=db.execute("SELECT count(*) FROM topic_column_map WHERE column_id=?", (cid,)).fetchone()[0])
        chapters = {r["chapter_id"]: {"id": r["chapter_id"], "title": r["title"], "roman": r["roman"],
                                      "ledger_table": json.loads(r["ledger_table_json"] or "null"), "paragraphs": []}
                    for r in db.execute("SELECT * FROM chapters WHERE column_id=? ORDER BY step", (cid,))}
        result["chapters"] = list(chapters.values())
        warnings = reality.reminders(vault, db, cid, versions=versions)
        proof_counts = {}
        if "proof_contexts" in tables(db):
            proof_counts = dict(db.execute("""SELECT p.clause_id,count(*) FROM proof_contexts p
                                         JOIN clauses c USING(clause_id) WHERE c.column_id=? GROUP BY p.clause_id""", (cid,)))
        for row in db.execute("SELECT * FROM clauses WHERE column_id=? ORDER BY order_num", (cid,)):
            key = row["clause_id"]
            count, l2, companies, cited, shared = db.execute("""SELECT
                (SELECT count(*) FROM source_items WHERE clause_id=?1),
                (SELECT count(*) FROM clause_event_links WHERE clause_id=?1 AND tier='L2'),
                (SELECT count(DISTINCT company) FROM companies WHERE clause_id=?1),
                (SELECT count(*) FROM citations WHERE clause_id=?1),
                (SELECT count(*) FROM event_contexts WHERE clause_id=?1)""", (key,)).fetchone()
            shared += proof_counts.get(key, 0)
            links = [link for link in json.loads(row["cross_links_json"])
                     if link["target_clause_id"].split(".")[0] in allowed]
            chapters[row["chapter_id"]]["paragraphs"].append({
                "id": key, "num": row["order_num"], "text": row["body_text"], "bullets": json.loads(row["bullets_json"]),
                "has_dispute": bool(row["has_dispute"]), "is_new": row["last_changed_rev"] > mark,
                "delta_note": row["last_delta_note"], "last_action": row["last_action"], "cross_links": links,
                "revision": row["last_changed_rev"], "previous": _difference(db, row, mark), "count": count + shared,
                "l2": l2 + shared, "companies": companies, "evidence_count": cited, "reminder": warnings.get(key)})
        return result


def topics(vault, cid, versions=None):
    with books(vault) as db:
        require(cid in visible(db, versions), "forbidden")
        rows = db.execute("""SELECT t.*,
                          (SELECT count(*) FROM clause_event_links l WHERE l.topic_id=t.topic_id) +
                          (SELECT count(*) FROM event_contexts e WHERE e.topic_id=t.topic_id) AS n
                          FROM topic_column_map t WHERE column_id=? ORDER BY topic_id""", (cid,))
        return {"items": [dict(json.loads(r["detail_json"]), clause_id=r["clause_id"], assigned_by=r["assigned_by"],
                               approved_events=r["n"]) for r in rows]}


def check_clause(db, key, versions):
    row = db.execute("SELECT column_id FROM clauses WHERE clause_id=?", (key,)).fetchone()
    require(row and row[0] in visible(db, versions), "forbidden")
    return row[0]


def depth(vault, key, *, offset=0, limit=30, versions=None):
    with books(vault) as db:
        check_clause(db, key, versions)
        events, companies = [], []
        more_proofs = """UNION ALL SELECT p.data_json,'L2',p.event_id,s.source_id,s.sort_key,''
                         FROM proof_contexts p JOIN source_items s USING(source_id) WHERE p.clause_id=?1"""
        if "proof_contexts" not in tables(db):
            more_proofs = ""
        for row in db.execute(f"""SELECT s.data_json,l.tier,s.event_id AS parent_id,s.source_id,s.sort_key,'' AS context_topic
                FROM source_items s JOIN clause_event_links l ON s.event_id=l.event_id
                WHERE s.clause_id=?1
                UNION ALL SELECT e.data_json,'L2',e.event_id,s.source_id,s.sort_key,e.topic_id
                FROM event_contexts e JOIN source_items s ON e.event_id=s.source_id WHERE e.clause_id=?1
                {more_proofs}
                ORDER BY sort_key DESC,source_id,context_topic,parent_id LIMIT ?2 OFFSET ?3""", (key, limit + 1, offset)):
            item = json.loads(row["data_json"])
            item.pop("passage_window", None)
            item.pop("source_path", None)
            item.update(tier=row["tier"] if row["parent_id"] == row["source_id"] else "L2", parent=row["parent_id"])
            if row["context_topic"]:
                item["context_topic"] = row["context_topic"]
            events.append(item)
        for row in db.execute("""WITH latest AS (
                SELECT c.company,c.source_id,c.data_json,
                row_number() OVER (PARTITION BY c.company ORDER BY s.sort_key DESC,c.source_id) AS pos
                FROM companies c JOIN source_items s USING(source_id) WHERE c.clause_id=?)
                SELECT source_id,data_json FROM latest WHERE pos=1 ORDER BY company LIMIT ? OFFSET ?""",
                              (key, limit + 1, offset)):
            companies.append(dict(json.loads(row[1]), evidence_id=row[0]))
        return {"events": events[:limit], "companies": companies[:limit], "offset": offset,
                "next": offset + limit if max(len(events), len(companies)) > limit else None}


def _safe_path(vault, value, number, sha, mapping):
    path = locations.resolve(value, mapping)
    name, _, anchor = path.rpartition("#")
    if not (anchor == f"^e{number}" and name.startswith("资料档案/") and name.endswith("/固定原文.md")
            and not re.search(r"[\\\x00-\x1f#]", name) and not set(name.split("/")) & {"", ".", ".."}):
        return None
    file = inside(vault, name)
    folder = locations._folder(str(Path(name).parent))
    if not folder or not sha.startswith(folder[2]):
        return None
    if not file.is_file() or file.stat().st_nlink != 1:
        return None
    return file, path


def _origin(vault, index, item, mapping, history, cache):
    number, sha = item["evidence_number"], item["sha256"]
    window = []
    src = item.get("source_path", "")
    if index is not None:
        for row in index.execute("""SELECT evidence_number,text,source_path FROM passages WHERE sha256=?
                AND is_legacy=0 AND evidence_number BETWEEN ? AND ? ORDER BY evidence_number""",
                                 (sha, number - 2, number + 2)):
            if row[0] == number:
                src = row[2]
            window.append({"number": row[0], "text": row[1], "is_anchor": row[0] == number})
    safe = _safe_path(vault, src, number, sha, mapping)
    if history and not safe and not window and src:
        article = history.event(item, locations.resolve(src, mapping))
        if article:
            path = f"{article.path}#^e{number}"
            window = [{"number": n, "text": article.parts[n-1], "is_anchor": n == number}
                      for n in range(max(1, number - 2), min(len(article.parts), number + 2) + 1)]
            also = [{"number": n, "id": f"a-{article.sha}-{n}"} for n in item.get("support_numbers", ())
                    if 1 <= n <= len(article.parts)]
            item.update(legacy=True, passage_window=window, source_path=path, also=also,
                        obsidian_uri=fast_index._obsidian_uri(vault, path))
            return
    blocks = {}
    if safe:
        # 只留当前一篇，翻阅同文多条证据时复用，下一次请求重新读盘。
        if safe[0] not in cache:
            cache.clear()
        blocks = fixed_blocks(vault, safe[0], cache)
    indexed = next((w["text"] for w in window if w["is_anchor"]), None)
    live = blocks.get(number)
    quote = " ".join((item.get("quote") or "").split())
    matches = live and (live == " ".join(indexed.split()) if indexed is not None else quote and quote in live)
    if matches and indexed is None:
        window = [{"number": n, "text": blocks[n], "is_anchor": n == number}
                  for n in range(number - 2, number + 3) if n in blocks]
    if not any(w["is_anchor"] for w in window):
        window = [{"number": r["number"], "text": r["text"], "is_anchor": r["number"] == number}
                  for r in item.get("passage_window", []) if abs(r["number"] - number) <= 2][:5]
    item.update(passage_window=window, obsidian_uri="", source_path="")
    if matches:
        item.update(source_path=safe[1], obsidian_uri=fast_index._obsidian_uri(vault, safe[1]))
    else:
        item["source_status"] = "changed"
    if item.get("support_numbers") and index:
        numbers = set(item["support_numbers"])
        item["also"] = [{"number": n, "id": f"a-{sha}-{n}"} for (n,) in index.execute(
            "SELECT evidence_number FROM passages WHERE sha256=? AND is_legacy=0 ORDER BY evidence_number",
            (sha,)) if n in numbers]


def evidence(vault, ids=(), *, clause=None, offset=0, limit=8, versions=None):
    require((clause or ids) and len(ids) <= 30)
    items, more = [], None
    with reader(vault, BOOKS) as db, reader(vault, INDEX) as index:
        if "passages" not in tables(index):
            index = None
        if clause:
            require(db, "columns_not_ready")
            check_clause(db, clause, versions)
            ids = [r[0] for r in db.execute("""SELECT source_id FROM citations JOIN source_items USING(source_id)
                      WHERE citations.clause_id=? ORDER BY sort_key DESC,source_id LIMIT ? OFFSET ?""",
                                           (clause, limit + 1, offset))]
            if len(ids) > limit:
                ids, more = ids[:limit], offset + limit
        mapping = locations.load(Path(vault))
        history = History(vault, index) if index and versions is None else None
        metadata = fast_index.reading_metadata(index) if index else None
        signed = signed_versions(vault) if any(s.startswith("a-") for s in ids) else None
        cache, allowed = {}, None
        for sid in dict.fromkeys(ids):
            anchor = re.fullmatch(r"a-([a-f0-9]{64})-([1-9]\d{0,8})", sid)
            if anchor and index:
                sha, number = anchor.groups()
                require(versions is None or sha in versions, "forbidden")
                row = index.execute("""SELECT a.title,p.text,p.source_path,a.is_legacy
                    FROM articles a JOIN passages p USING(sha256)
                    WHERE a.sha256=? AND p.evidence_number=? AND p.is_legacy=a.is_legacy
                    AND ((a.is_legacy=0 AND a.state='reviewed') OR (a.is_legacy=1 AND a.state='legacy'))""",
                                    (sha, int(number))).fetchone()
                if not row:
                    continue
                if row[3]:
                    require(history, "forbidden")
                    article = history.article(sha, int(number))
                    if not article:
                        continue
                    row = (article.title, article.parts[int(number)-1], f"{article.path}#^e{number}")
                else:
                    require(signed is None or sha in signed, "forbidden")
                item = {"id": sid, "sha256": sha, "evidence_number": int(number), "article_title": row[0],
                        "quote": row[1], "source_path": row[2]}
            elif db:
                row = db.execute("""SELECT s.sha256,s.data_json,c.column_id FROM source_items s
                                   JOIN clauses c USING(clause_id) WHERE s.source_id=?""", (sid,)).fetchone()
                require(row and (versions is None or (not get(db, "partial_import") and row[0] in versions)), "not_found")
                item = json.loads(row[1])
                if versions is not None:
                    if allowed is None:
                        allowed = visible(db, versions)
                    if row["column_id"] not in allowed:
                        item = column_sources.quote_only(item)
                    item.pop("related_event", None)
                    item.pop("supersedes", None)
            else:
                continue
            _origin(Path(vault), index, item, mapping, history, cache)
            if metadata and not item.get("legacy") and item.get("passage_window"):
                item.update(metadata(item["sha256"], item.get("article_title", ""), item["evidence_number"]))
            items.append(item)
    if versions is None:
        scores = reality.scorecards(vault, {i.get("origin") for i in items})
        for item in items:
            item["scorecard"] = scores.get(item.get("origin"))
    return {"items": items, "next": more}
