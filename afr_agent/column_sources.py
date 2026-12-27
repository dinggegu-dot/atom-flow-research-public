"""把事件、附属佐证和签发观点投影到专栏。只重建发生变化的明细。"""
from collections import defaultdict
import hashlib
import json
import re

from . import fast_index, knowledge, rotation_genre
from .reading_store import ID, INDEX, SHA, batches, encode, placeholders, reader, require, signed_articles, tables


FIELDS = ("id", "sha256", "evidence_number", "date", "kind", "stage", "origin", "independence", "headline",
          "claim", "quote", "relation", "related_event", "supersedes", "source_path", "article_title",
          "estimate", "to_verify", "context", "extension_label", "viewpoint_id", "passage_window", "source_date")
SEVERITY = ("corroborate", "advance", "dispute", "falsify")
LABEL = {"corroborate": "新增佐证", "advance": "实质进展", "dispute": "路线分歧", "falsify": "更正或撤回"}


def action(ev, previous=None):
    rel, kind = ev.get("relation"), ev.get("kind")
    if ev.get("supersedes") or {rel, kind} & {"更正", "撤回", "证伪", "correction", "falsified"}:
        return "falsify"
    if {rel, kind} & {"分歧", "反驳", "contradiction", "disagreement"}:
        return "dispute"
    if previous:
        old, new = previous.get("estimate"), ev.get("estimate")
        if old and new and re.sub(r"\s", "", new) != re.sub(r"\s", "", old):
            return "dispute"
        stage = ev.get("stage")
        if stage and stage not in ("其他", "未知", previous.get("stage")):
            return "advance"
    if rel in knowledge.EVIDENCE_RELATIONS:
        return "corroborate"
    return "advance"


def _item(raw):
    item = {k: raw[k] for k in FIELDS if k in raw}
    require(ID.fullmatch(item["id"]) and SHA.fullmatch(item["sha256"])
            and type(item["evidence_number"]) is int and item["evidence_number"] > 0, "invalid_evidence")
    item["headline"] = knowledge._headline(raw) if raw.get("claim") else raw.get("headline", "")
    item.setdefault("source_date", knowledge._source_label(raw))
    reason = raw.get("reading_reason")
    if isinstance(reason, dict) and reason.get("steps"):
        parts = (s.get("body") if isinstance(s, dict) else s for s in reason["steps"])
        item["steps"] = [s for s in parts if isinstance(s, str) and s.strip()]
    # 支持段只接受同一篇固定原文内的锚号，不保留外部路径。
    if raw.get("support_paths"):
        base = str(raw.get("source_path", "")).partition("#")[0]
        numbers = {int(m[1]) for path in raw["support_paths"] if isinstance(path, str)
                   and (m := re.fullmatch(re.escape(base) + r"#\^e([1-9]\d{0,8})", path))}
        item["support_numbers"] = sorted(numbers - {item["evidence_number"]})
    return item


def _store(db, source, parent, clause, old):
    sid = source["id"]
    data = encode(source)
    fingerprint = hashlib.sha256(data.encode()).hexdigest()
    if old and old["fingerprint"] == fingerprint and old["clause_id"] == clause and old["event_id"] == parent:
        return False
    if old:
        db.execute("DELETE FROM fts_evidence WHERE rowid=?", (old["rowid"],))
        db.execute("DELETE FROM pending_revisions WHERE source_id=?", (sid,))
    date_key = source.get("source_date", "")
    iso = re.sub(r"[年月]", "-", date_key).removesuffix("日")
    sort_key = iso if iso[:4].isdigit() else (source.get("date") or "")
    rowid = db.execute("""INSERT INTO source_items VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(source_id) DO UPDATE SET event_id=excluded.event_id,clause_id=excluded.clause_id,
        sha256=excluded.sha256,anchor=excluded.anchor,sort_key=excluded.sort_key,
        fingerprint=excluded.fingerprint,data_json=excluded.data_json RETURNING rowid""",
        (sid, parent, clause, source["sha256"], source["evidence_number"], sort_key, fingerprint, data)).fetchone()[0]
    tokens = fast_index._tokenize_for_fts(searchable(source))
    db.execute("INSERT INTO fts_evidence(rowid,tokens) VALUES (?,?)", (rowid, tokens))
    return True


def searchable(data):
    return " ".join(str(data.get(k) or "") for k in (
        "headline", "article_title", "origin", "claim", "quote", "context", "estimate", "to_verify", "steps",
        "stage", "extension_label", "relation"))



def quote_only(event):
    """来源范围不完整时，只保留已经逐字校验的原文摘引与定位信息。"""
    fields = ("id", "sha256", "topic_id", "evidence_number", "date", "source_date", "source_path",
              "article_title", "viewpoint_id", "kind", "stage", "relation", "related_event", "supersedes")
    data = {k: event[k] for k in fields if k in event}
    quote = event.get("quote", "")
    return dict(data, quote=quote, claim=quote, headline=quote, origin="")


def _previous(db, ev, tid, fallback):
    ref = ev.get("related_event") or ev.get("supersedes")
    if ref:
        row = db.execute("SELECT data_json FROM source_items WHERE source_id=?", (ref,)).fetchone()
        if row:
            return json.loads(row[0])
    if fallback or ev.get("relation") not in knowledge.EVIDENCE_RELATIONS:
        return fallback
    row = db.execute("""SELECT s.data_json FROM clause_event_links l JOIN source_items s ON s.source_id=l.event_id
        WHERE l.topic_id=? ORDER BY s.sort_key DESC LIMIT 1""", (tid,)).fetchone()
    return json.loads(row[0]) if row else None



def _same_proof(a, b):
    return (a["sha256"], a["evidence_number"], knowledge._normalized(a["quote"]),
            knowledge._normalized(a.get("origin", ""))) == (
            b["sha256"], b["evidence_number"], knowledge._normalized(b["quote"]),
            knowledge._normalized(b.get("origin", "")))


def _proof_owners(primary, old):
    parents, contents = defaultdict(set), {}
    for rows in primary.values():
        for raw in rows:
            for proof in raw.get("evidence_links", ()):
                sid = proof["id"]
                require(_same_proof(proof, contents.setdefault(sid, proof)), "duplicate_source")
                parents[sid].add(raw["id"])
    return {sid: min(ids, key=lambda eid: (sid not in old or old[sid]["event_id"] != eid, eid))
            for sid, ids in parents.items()}


def _grouped(topics, mapping, refs, links):
    """同一原文事件可以服务多个母题，主键只记一次，分别保留各处的推导和关系。"""
    groups = defaultdict(dict)
    for tid, topic in topics.items():
        for raw in topic.get("events", ()):
            eid = raw["id"]
            group = groups[eid]
            require(eid.startswith("e-") and tid not in group, "duplicate_event")
            group[tid] = raw
    primary, extras = defaultdict(list), defaultdict(list)
    for eid, group in groups.items():
        if len(group) == 1:
            tid, raw = next(iter(group.items()))
            primary[tid].append(raw)
            continue
        old = links.get(eid)
        tid = min(group, key=lambda t: (not old or old["topic_id"] != t,
                  mapping[t]["clause_id"] not in refs.get(eid, ()), -SEVERITY.index(action(group[t])), t))
        original = group[tid]
        attached = {}
        for other, raw in sorted(group.items()):
            require(all(original.get(k) == raw.get(k) for k in ("sha256", "evidence_number", "claim", "quote")),
                    "duplicate_event")
            for child in raw.get("evidence_links", ()):
                require(_same_proof(attached.setdefault(child["id"], child), child), "duplicate_source")
            if other != tid:
                extras[eid].append((other, mapping[other]["clause_id"], _item(raw)))
        primary[tid].append(dict(original, evidence_links=list(attached.values())))
    return primary, extras



def _sync_proof_contexts(db, before, secondary, owners, cited, changes, *, complete):
    affected = {sid for sid, _ in before}
    for key, (clause, item) in secondary.items():
        sid, eid = key
        affected.add(sid)
        old = before.pop(key, None)
        data = encode(item)
        if not old or (old["clause_id"], old["data_json"]) != (clause, data):
            db.execute("INSERT OR REPLACE INTO proof_contexts VALUES (?,?,?,?)", (sid, eid, clause, data))
            changes[clause].append(("corroborate", item))
    if complete:
        db.executemany("DELETE FROM proof_contexts WHERE source_id=? AND event_id=?", before)
        for (sid, eid), row in before.items():
            if sid in owners and owners[sid] != eid:
                item = json.loads(row["data_json"])
                changes[row["clause_id"]].append(("falsify", dict(item, headline="已从当前账本移除", removed=True)))
    for sid in affected:
        old = {cid for (cid,) in db.execute("SELECT clause_id FROM citations WHERE source_id=?", (sid,))}
        current = cited[sid]
        if complete:
            db.executemany("DELETE FROM citations WHERE clause_id=? AND source_id=?", ((cid, sid) for cid in old - current))
        db.executemany("INSERT INTO citations VALUES (?,?)", ((cid, sid) for cid in current - old))


def ingest(db, topics, mapping, clauses, refs, *, initial, complete):
    """按事件唯一归位，另外保留多段引用。原子证据的 hash 不含录入时钟。"""
    old = {r["source_id"]: r for r in db.execute(
        "SELECT rowid,source_id,event_id,clause_id,fingerprint FROM source_items")}
    links = {r["event_id"]: r for r in db.execute("SELECT * FROM clause_event_links")}
    primary, extra = _grouped(topics, mapping, refs, links)
    proof_owners = _proof_owners(primary, old)
    previous_proofs = {(r["source_id"], r["event_id"]): r for r in db.execute("SELECT * FROM proof_contexts")}
    secondary_proofs, proof_citations = {}, defaultdict(set)
    contexts = {(r["event_id"], r["topic_id"]): r for r in db.execute("SELECT * FROM event_contexts")}
    present, main, touched = set(), set(), set()
    changes = defaultdict(list)
    targets = {}
    for tid, rows in primary.items():
        for raw in rows:
            eid = raw["id"]
            main.add(eid)
            existing = links.get(eid)
            if refs.get(eid):
                clause = refs[eid][0]
            elif existing and (existing["topic_id"] == tid or existing["tier"] == "L1"):
                clause = existing["clause_id"]
            else:
                clause = mapping[tid]["clause_id"]
            targets[eid] = clause

    for tid, rows in primary.items():
        for raw in rows:
            ev = _item(raw)
            eid = ev["id"]
            existing = links.get(eid)
            ref = ev.get("related_event") or ev.get("supersedes")
            clause = targets[eid]
            if not existing and not refs.get(eid) and ref in targets:
                clause = targets[ref]
            section = clauses[clause]
            tier = "L1" if refs.get(eid) or eid in json.loads(section["evidence_ids_json"]) else "L2"
            record = (eid, tid, section["column_id"], section["chapter_id"], clause, tier)
            if not existing or tuple(existing) != record:
                db.execute("""INSERT INTO clause_event_links VALUES (?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET
                    topic_id=excluded.topic_id,column_id=excluded.column_id,chapter_id=excluded.chapter_id,
                    clause_id=excluded.clause_id,tier=excluded.tier""", record)
            all_items = [ev, *(_item(link) for link in raw.get("evidence_links", ()))]
            scope_clauses = set(refs.get(eid, ())) | {clause}
            for other, dest, item in extra.get(eid, ()):
                prev = contexts.pop((eid, other), None)
                context = (eid, other, dest, encode(item))
                if not prev or tuple(prev) != context:
                    db.execute("INSERT OR REPLACE INTO event_contexts VALUES (?,?,?,?)", context)
                    if dest != clause:
                        changes[dest].append((action(item), item))
                # 仅次归属变化时主事件指纹可能完全不变，授权范围仍须补全。
                for source in all_items:
                    db.execute("INSERT OR IGNORE INTO clause_scope VALUES (?,?)", (dest, source["sha256"]))
            for source in all_items:
                sid = source["id"]
                is_link = sid != eid
                if is_link:
                    source.setdefault("relation", "佐证")
                    proof_citations[sid].update(scope_clauses)
                    if proof_owners[sid] != eid:
                        secondary_proofs[sid, eid] = clause, source
                        db.executemany("INSERT OR IGNORE INTO clause_scope VALUES (?,?)",
                                       ((target, source["sha256"]) for target in scope_clauses))
                        continue
                require(sid not in present, "duplicate_source")
                present.add(sid)
                before = None
                if not initial and sid in old:
                    # 老段的旧值只在发生实际变化时需要，下面先比指纹。
                    if old[sid]["fingerprint"] != hashlib.sha256(encode(source).encode()).hexdigest():
                        before = json.loads(db.execute(
                            "SELECT data_json FROM source_items WHERE source_id=?", (sid,)).fetchone()[0])
                changed = _store(db, source, eid, clause, old.get(sid))
                if not changed and eid not in extra:
                    continue
                if changed:
                    touched.add(source["sha256"])
                previous = ev if is_link else (before or _previous(db, source, tid, None))
                kind = action(source, previous)
                if before and before.get("claim") != source.get("claim") and kind == "corroborate":
                    kind = "advance"
                if changed:
                    changes[clause].append((kind, source))
                # 历史授权范围只增不减。即使证据后续改归属，也不能借此放行旧正文。
                for target in scope_clauses:
                    db.execute("INSERT OR IGNORE INTO clause_scope VALUES (?,?)", (target, source["sha256"]))
                    if (tier == "L1" or is_link or (not initial and kind == "corroborate")):
                        db.execute("INSERT OR IGNORE INTO citations VALUES (?,?)", (target, sid))
    _sync_proof_contexts(db, previous_proofs, secondary_proofs, proof_owners, proof_citations, changes, complete=complete)
    if complete:
        db.executemany("DELETE FROM event_contexts WHERE event_id=? AND topic_id=?", contexts)
        for sid in old.keys() - present:
            row = old[sid]
            data = json.loads(db.execute("SELECT data_json FROM source_items WHERE source_id=?", (sid,)).fetchone()[0])
            db.execute("DELETE FROM fts_evidence WHERE rowid=?", (row["rowid"],))
            db.execute("DELETE FROM source_items WHERE source_id=?", (sid,))
            changes[row["clause_id"]].append(("falsify", dict(data, headline="已从当前账本移除", removed=True)))
        db.executemany("DELETE FROM clause_event_links WHERE event_id=?", ((k,) for k in links.keys() - main))
    # 段落可能引用了另一栏的事件。原母题概述仍含这份材料，必须保留原栏的许可约束。
    db.execute("""INSERT OR IGNORE INTO clause_scope
                SELECT m.clause_id,s.sha256 FROM topic_column_map m
                JOIN clause_event_links l USING(topic_id) JOIN source_items s USING(event_id)
                WHERE m.clause_id IS NOT NULL AND m.clause_id<>s.clause_id""")
    return changes, touched, main


def _genre(index, sha, title):
    text = "\n".join(row[0] for row in index.execute(
        "SELECT text FROM passages WHERE sha256=? ORDER BY evidence_number LIMIT 35", (sha,)))
    return rotation_genre.detect_document_genre(title, text)["genre"]


def company_items(vp, genre):
    if genre != "industrial_report":
        return []
    data = []
    for item in json.loads(vp["company_claims_json"]):
        if not isinstance(item, dict) or not item.get("company"):
            continue
        stage, claim = vp["stage"], vp["judgment"]
        level = item.get("stage", "")
        if not re.fullmatch(r"L[1-5]", level):
            level = fast_index._infer_stage_level(level) or fast_index._infer_stage_level(stage, claim)
        data.append({"company": item["company"], "ts_code": item.get("ts_code", ""), "stage_level": level,
                     "pfboec": fast_index._infer_pfboec_stage(stage, claim), "claim": claim,
                     "chain_node": vp["chain_node"] or item.get("product", ""), "stage": stage})
    return data


def enrich(db, vault, touched, *, observe):
    """新增签发即能命中悬念，即使该篇还没有对应的知识事件。"""
    fresh = []
    with reader(vault, INDEX) as index:
        if "viewpoints" not in tables(index):
            return fresh
        articles = signed_articles(vault, index)
        known = {r[0] for r in db.execute("SELECT sha256 FROM indexed_versions")}
        incoming = articles.keys() - known
        for group in batches(incoming | (touched & articles.keys())):
            bind = placeholders(group)
            sources = defaultdict(list)
            for row in db.execute(f"SELECT source_id,sha256,anchor,data_json FROM source_items WHERE sha256 IN ({bind})", group):
                sources[row["sha256"]].append((row["source_id"], row["anchor"],
                                               json.loads(row["data_json"]).get("viewpoint_id")))
            genres = {}
            db.execute(f"""DELETE FROM companies WHERE source_id IN
                            (SELECT source_id FROM source_items WHERE sha256 IN ({bind}))""", group)
            for vp in index.execute(f"SELECT * FROM viewpoints WHERE sha256 IN ({bind})", group):
                sha = vp["sha256"]
                evidence = json.loads(vp["evidence_json"])
                numbers = {e["number"] for e in evidence if isinstance(e, dict) and "number" in e}
                if observe and sha in incoming:
                    fresh.append({"id": vp["viewpoint_id"], "sha256": sha, "article_title": articles[sha],
                                  "claim": vp["judgment"], "kind": vp["kind"], "stage": vp["stage"],
                                  "context": " ".join(json.loads(vp["grounds_json"]) + json.loads(vp["entities_json"])),
                                  "to_verify": " ".join(json.loads(vp["conditions_json"])),
                                  "evidence_number": min(numbers, default=1)})
                if vp["company_claims_json"] == "[]" or not sources[sha]:
                    continue
                if sha not in genres:
                    genres[sha] = _genre(index, sha, articles[sha])
                for sid, num, vid in sources[sha]:
                    if (vid and vid != vp["viewpoint_id"]) or (not vid and num not in numbers):
                        continue
                    for item in company_items(vp, genres[sha]):
                        db.execute("""INSERT OR REPLACE INTO companies
                            SELECT source_id,clause_id,?,? FROM source_items WHERE source_id=?""",
                            (item["company"], encode(item), sid))
        db.executemany("INSERT INTO indexed_versions VALUES (?)", ((s,) for s in incoming))
        db.executemany("DELETE FROM indexed_versions WHERE sha256=?", ((s,) for s in known - articles.keys()))
    return fresh
