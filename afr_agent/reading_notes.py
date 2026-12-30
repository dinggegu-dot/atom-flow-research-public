"""个人批注、悬念与全库特刊。默认只用已有倒排和可复核的证据，不启动运行时。"""
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from itertools import islice
import json
import re
import uuid

from . import column_sources, column_views, columns, fast_index, reading_search
from .reading_store import (BOOKS, ID, INDEX, NOTES, batches, encode, placeholders, reader,
                            require, signed_articles, tables, writer)


def schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS notes(
            note_id TEXT PRIMARY KEY,kind TEXT NOT NULL CHECK(kind IN ('suspense','annotation')),
            status TEXT NOT NULL DEFAULT 'watching' CHECK(status IN ('watching','archived')),
            target_clause_id TEXT, column_id TEXT, title TEXT NOT NULL, body TEXT NOT NULL, watch_terms_json TEXT,
            dossier_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_note_target ON notes(target_clause_id,status);
        CREATE TABLE IF NOT EXISTS dossier_pages(
            note_id TEXT REFERENCES notes ON DELETE CASCADE,page INTEGER,items_json TEXT NOT NULL,
            PRIMARY KEY(note_id,page)
        );
    """)


def _check_session(vault, versions):
    if versions is not None:
        with column_views.books(vault) as db:
            require(column_views.full_scope(db, versions), "forbidden")


def _public(row):
    data = {k: row[k] for k in ("note_id", "kind", "status", "target_clause_id", "column_id", "title", "body",
                                "created_at", "updated_at")}
    data.update(watch_terms=json.loads(row["watch_terms_json"]), has_dossier=bool(row["has_dossier"]))
    return data


_FIELDS = """note_id,kind,status,target_clause_id,column_id,title,body,created_at,updated_at,watch_terms_json,
             dossier_json IS NOT NULL AS has_dossier"""


def notes(vault, *, versions=None, offset=0, limit=40, clause=None):
    _check_session(vault, versions)
    with reader(vault, NOTES) as db:
        if "notes" not in tables(db):
            return {"items": [], "next": None}
        items = [_public(row) for row in db.execute(f"""SELECT {_FIELDS} FROM notes
                 WHERE (? IS NULL OR target_clause_id=?) ORDER BY status DESC,updated_at DESC,note_id LIMIT ? OFFSET ?""",
                 (clause, clause, limit + 1, offset))]
        return {"items": items[:limit], "next": offset + limit if len(items) > limit else None}


def save(vault, data, *, versions=None):
    require(isinstance(data, dict))
    _check_session(vault, versions)
    with writer(vault, NOTES, schema) as db:
        stamp = datetime.now(timezone.utc).isoformat()
        if "note_id" in data:
            require(isinstance(data["note_id"], str) and ID.fullmatch(data["note_id"]))
            row = db.execute(f"SELECT {_FIELDS} FROM notes WHERE note_id=?", (data["note_id"],)).fetchone()
            require(row, "not_found")
            require(data.get("updated_at") == row["updated_at"], "note_changed")
            old = _public(row)
            data = {**old, **data}
            require(data["kind"] == old["kind"] and data["target_clause_id"] == old["target_clause_id"])
        else:
            old = None
        kind, status = data.get("kind", "suspense"), data.get("status", "watching")
        require(kind in ("suspense", "annotation") and status in ("watching", "archived"))
        title, body = data.get("title", ""), data.get("body", "")
        require(isinstance(title, str) and isinstance(body, str) and len(title) <= 180 and len(body) <= 8000)
        title, body = title.strip(), body.strip()
        clause = data.get("target_clause_id") or None
        cid = None
        if clause:
            require(isinstance(clause, str) and ID.fullmatch(clause))
            with column_views.books(vault) as books:
                cid = column_views.check_clause(books, clause, versions)
        if kind == "annotation":
            require(clause and body)
            title = title or body[:32]
            terms = []
        else:
            require(title)
            terms = data.get("watch_terms") or re.split(r"[，,、。？?\s]+", title)
            require(isinstance(terms, list) and all(isinstance(t, str) and len(t) <= 64 for t in terms))
            terms = list(dict.fromkeys(t.strip() for t in terms if t.strip()))
            require(terms and len(terms) <= 16 and len(" ".join(terms)) <= 200)
        nid = old["note_id"] if old else "n-" + uuid.uuid4().hex
        if old:
            reset = terms != old["watch_terms"] or title != old["title"]
            db.execute("""UPDATE notes SET status=?,title=?,body=?,watch_terms_json=?,updated_at=?,
                         dossier_json=CASE WHEN ? THEN NULL ELSE dossier_json END WHERE note_id=?""",
                       (status, title, body, encode(terms), stamp, reset, nid))
            if reset:
                db.execute("DELETE FROM dossier_pages WHERE note_id=?", (nid,))
        else:
            db.execute("INSERT INTO notes VALUES (?,?,?,?,?,?,?,?,NULL,?,?)",
                       (nid, kind, status, clause, cid, title, body, encode(terms), stamp, stamp))
        return _public(db.execute(f"SELECT {_FIELDS} FROM notes WHERE note_id=?", (nid,)).fetchone())


PAGE_SIZE = 30


def dossier(vault, nid, *, versions=None, offset=0, created_at=None):
    _check_session(vault, versions)
    require(offset >= 0 and offset % PAGE_SIZE == 0)
    with reader(vault, NOTES) as db:
        require("notes" in tables(db), "not_found")
        row = db.execute("SELECT dossier_json,watch_terms_json FROM notes WHERE note_id=?", (nid,)).fetchone()
        require(row and row[0], "not_found")
        data = json.loads(row[0])
        require(created_at is None or data["created_at"] == created_at, "dossier_changed")
        hashes = data.pop("source_sha256", [])
        scope_checked = data.pop("summary_scope_checked", False)
        has_summary = any(data.get(field) for field in ("topics", "counterpoints", "companies"))
        require(versions is None or (set(hashes) <= versions and (scope_checked or not has_summary)
                                    and not data.get("counts", {}).get("历史原文")), "forbidden")
        page = db.execute("SELECT items_json FROM dossier_pages WHERE note_id=? AND page=?",
                          (nid, offset // PAGE_SIZE)).fetchone()
        refs = json.loads(page[0]) if page else []
        items = reading_search.materialize(vault, refs, " ".join(json.loads(row[1])), versions)
        return dict(data, items=items,
                    next=offset + PAGE_SIZE if offset + PAGE_SIZE < data["total"] else None)



def _scope(vault, ids, hashes):
    required = set(hashes)
    with reader(vault, BOOKS) as db:
        if ids and "source_items" in tables(db):
            baseline = columns.baseline_scope(db)
            if baseline is None:
                return None
            required.update(baseline)
            for group in batches(ids):
                required.update(r[0] for r in db.execute(f"""SELECT DISTINCT sha256 FROM clause_scope WHERE clause_id IN
                    (SELECT clause_id FROM source_items WHERE source_id IN ({placeholders(group)}))""", group))
    return required


def deep_dive(vault, nid, *, versions=None, synthesize=False, permission=None, updated_at=None):
    _check_session(vault, versions)
    with reader(vault, NOTES) as db:
        require("notes" in tables(db), "not_found")
        note = db.execute("SELECT * FROM notes WHERE note_id=? AND kind='suspense'", (nid,)).fetchone()
        require(note, "not_found")
        require(updated_at is None or updated_at == note["updated_at"], "note_changed")
        query = " ".join(json.loads(note["watch_terms_json"]))
    with reader(vault, INDEX) as index:
        signed = frozenset(signed_articles(vault, index, versions)) if "articles" in tables(index) else frozenset()
    pack = fast_index.build_research_pack(vault, signed, query, readonly=True,
                                          include_finance_feedback=False) if signed else {}
    # 研究包只作提要。所有命中按证据、观点、原文顺序流式分页，长文章不常驻 Python 堆。
    counts, hashes = Counter(), set()
    ids, selected = [], []
    summary = {"note_id": nid, "title": note["title"], "created_at": datetime.now(timezone.utc).isoformat(),
               "model": "not_permitted" if synthesize else "local_only", "synthesis": None,
               "topics": pack.get("topics", []), "counterpoints": pack.get("contested_and_risks", []),
               "companies": pack.get("entity_summary", []), "coverage": pack.get("indexed_scope", {})}
    for topic in summary["topics"]:
        for event in topic.get("recent_events", []):
            event.pop("obsidian_uri", None)
    with writer(vault, NOTES, schema) as db, closing(reading_search.references(vault, query, versions)) as stream:
        # 研究包生成期间可能已被另一窗口更新，先核对再清页。
        require(db.execute("SELECT 1 FROM notes WHERE note_id=? AND updated_at=? AND dossier_json IS ?",
                           (nid, note["updated_at"], note["dossier_json"])).fetchone(), "note_changed")
        db.execute("DELETE FROM dossier_pages WHERE note_id=?", (nid,))
        number = 0
        while page := list(islice(stream, PAGE_SIZE)):
            counts.update(item[0] for item in page)
            hashes.update(item[1] for item in page)
            db.execute("INSERT INTO dossier_pages VALUES (?,?,?)", (nid, number, encode(page)))
            number += 1
            if synthesize and permission:
                ids.extend(item[2] for item in page if item[0] in ("事件", "佐证"))
                selected.extend(item for item in reading_search.materialize(vault, page, query, versions)
                                if item.get("id") and item.get("text"))
                selected.sort(key=lambda item: (column_sources.SEVERITY.index(column_sources.action(item)),
                                                 item.get("date") or ""), reverse=True)
                del selected[8:]
        # 研究包可能仅命中综合摘要，没有进入原子匹配页。仍记录用于摘要的签发来源范围。
        summary_scope = signed if any(summary[field] for field in ("topics", "counterpoints", "companies")) else set()
        summary.update(total=sum(counts.values()), articles=len(hashes), counts=dict(counts),
                       source_sha256=sorted(hashes | summary_scope), summary_scope_checked=True)
        original = encode(summary)
        updated = db.execute("UPDATE notes SET dossier_json=? WHERE note_id=? AND updated_at=?",
                             (original, nid, note["updated_at"]))
        require(updated.rowcount == 1, "note_changed")
    if selected and not counts["历史原文"]:
        # 在事务外等模型。旧请求不能覆盖用户的后续编辑或更新的特刊。
        required = _scope(vault, ids, hashes)
        if not required:
            return dossier(vault, nid, versions=versions, created_at=summary["created_at"])
        events = [dict(id=i["id"], claim=i["text"][:500], relation=i.get("relation"), date=i.get("date"),
                       estimate=i.get("estimate"), to_verify=i.get("to_verify")) for i in selected]
        patch, status = permission.revise(vault, required, "", [], events, question=note["title"])
        if patch and not required <= permission.versions(vault):
            patch, status = None, "not_permitted"
        summary.update(synthesis=patch, model=status,
                       source_sha256=sorted(required | summary_scope if patch else hashes | summary_scope))
        with writer(vault, NOTES, schema) as db:
            updated = db.execute("UPDATE notes SET dossier_json=? WHERE note_id=? AND updated_at=? AND dossier_json=?",
                                 (encode(summary), nid, note["updated_at"], original))
            require(updated.rowcount == 1, "note_changed")
    return dossier(vault, nid, versions=versions, created_at=summary["created_at"])
