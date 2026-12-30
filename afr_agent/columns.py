"""五栏增量账本。命令行和 watch 都只从已审知识账本与本机索引读取。"""
from collections import Counter, defaultdict
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from . import column_layout as layout, column_sources as sources, fast_index, knowledge
from .column_model import Permission, lint_research_prose
from .column_schema import get, put, schema
from .intake import inside, source_bytes
from .library import RequestError
from .reading_store import (BOOKS, INDEX, NOTES, encode, local_path, now, reader, require, tables, writer)


def _fingerprint(vault):
    return [fast_index._stat_sig(inside(vault, f"{knowledge.STATE}/ledger.json")),
            fast_index._stat_sig(local_path(vault, INDEX))]


def baseline_scope(db):
    """导入时的来源单独核对。新稿、后续撤回或同名替换均不能补足首版的许可缺口。"""
    if get(db, "partial_import"):
        return None
    if not get(db, "bundle_digest"):
        return set()
    versions = set(get(db, "bundle_scope") or ())
    if not versions or len(versions) < get(db, "declared", {}).get("articles", 0):
        return None
    return versions


def coverage(db):
    """分别核对映射与主归属，不把佐证计作另一条事件。"""
    counts = dict(db.execute("SELECT tier,count(*) FROM clause_event_links GROUP BY tier"))
    events = sum(counts.values())
    declared = get(db, "declared", {})
    return {"columns": db.execute("SELECT count(*) FROM columns").fetchone()[0],
            "chapters": db.execute("SELECT count(*) FROM chapters").fetchone()[0],
            "clauses": db.execute("SELECT count(*) FROM clauses").fetchone()[0],
            "tables": db.execute("SELECT count(*) FROM chapters WHERE ledger_table_json IS NOT NULL").fetchone()[0],
            "topics": db.execute("SELECT count(*) FROM topic_column_map").fetchone()[0],
            "events": events, "L1": counts.get("L1", 0), "L2": counts.get("L2", 0),
            "sources": db.execute("SELECT count(*) FROM source_items").fetchone()[0],
            "pending_clauses": db.execute("SELECT count(DISTINCT clause_id) FROM pending_revisions").fetchone()[0],
            "articles": db.execute("SELECT count(*) FROM indexed_versions").fetchone()[0],
            **({"baseline_sources_complete": baseline_scope(db) is not None} if declared else {}),
            "bundle_events": declared.get("bundle_events", 0), "declared_events": declared.get("events", 0),
            "unavailable": max(0, declared.get("events", 0) - events) if get(db, "partial_import") else 0,
            "global_rev": get(db, "revision", 0)}


def _journal(db, clause, rev, action, events, stamp, delta, patch=None):
    old = db.execute("SELECT * FROM clauses WHERE clause_id=?", (clause,)).fetchone()
    body = patch["body_text"] if patch else old["body_text"]
    bullets = encode(patch["bullets"]) if patch else old["bullets_json"]
    ids = [e["id"] for e in events if not e.get("removed")]
    hashes = sorted({e["sha256"] for e in events})
    initial = action == "seed"
    db.execute("""INSERT INTO clause_revisions(global_rev,clause_id,action_kind,prev_body_text,new_body_text,
                  prev_bullets_json,new_bullets_json,added_evidence_ids_json,trigger_shas_json,delta_note,created_at)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
               (rev, clause, action, None if initial else old["body_text"], body,
                None if initial else old["bullets_json"], bullets, encode(ids), encode(hashes), delta, stamp))
    if action == "corroborate":
        return
    disputed = old["has_dispute"] or action in ("dispute", "falsify") or any(
        sources.action(e) in ("dispute", "falsify") for e in events)
    db.execute("""UPDATE clauses SET body_text=?,bullets_json=?,last_changed_rev=?,last_action=?,
                  last_delta_note=?,has_dispute=? WHERE clause_id=?""",
               (body, bullets, rev, action, delta, bool(disputed), clause))
    db.execute("UPDATE columns SET head_rev=?,updated_at=? WHERE column_id=?", (rev, stamp, old["column_id"]))


def _cross_links(db, topics, mapping, clauses):
    """只提示可复核的共用环节或明确的跨栏引用，不从词元相似度杜撰传导方向。"""
    nodes, edges = defaultdict(set), defaultdict(dict)
    for tid, topic in topics.items():
        clause = mapping[tid]["clause_id"]
        if not clause:
            continue
        for name in topic.get("chain_nodes", []):
            if isinstance(name, str) and 2 <= len(name) <= 50:
                nodes[name].add(clause)
    for row in db.execute("SELECT DISTINCT company,clause_id FROM companies"):
        nodes[row["company"]].add(row["clause_id"])
    for name, group in sorted(nodes.items()):
        for a in sorted(group):
            for b in sorted(group):
                if clauses[b]["column_id"] != clauses[a]["column_id"]:
                    edges[a].setdefault(b, name)
                    break
    for cid, row in clauses.items():
        manual = [link for link in json.loads(row["cross_links_json"]) if link.get("via") != "shared"]
        require(all(link.get("target_clause_id") in clauses for link in manual), "invalid_cross_link")
        known = {e["target_clause_id"] for e in manual}
        for target, name in edges[cid].items():
            if target in known or len(manual) >= 2:
                continue
            other = clauses[target]
            manual.append({"target_clause_id": target, "target_column_code": other["column_id"][-1].zfill(2),
                           "label": other["chapter_title"], "mechanism": f"沿「{name}」核对两栏的成立条件",
                           "via": "shared"})
        if encode(manual) != row["cross_links_json"]:
            db.execute("UPDATE clauses SET cross_links_json=? WHERE clause_id=?", (encode(manual), cid))


def _watching(vault):
    with reader(vault, NOTES) as notes:
        if "notes" not in tables(notes):
            return []
        return [(r[0], r[1], json.loads(r[2])) for r in notes.execute(
            "SELECT note_id,title,watch_terms_json FROM notes WHERE status='watching' AND kind='suspense'")]


def _hits(watching, changes, fresh):
    from . import entities
    matches, seen = [], set()
    batch = [(cid, k, e) for cid, items in changes.items() for k, e in items if not e.get("removed")]
    batch.extend(("", "advance", item) for item in fresh)
    for nid, title, terms in watching:
        groups = [entities.synonyms_for(word.casefold()) for word in terms]
        for cid, action, ev in batch:
            text = sources.searchable(ev).casefold()
            if not any(alias in text for group in groups for alias in group):
                continue
            key = (nid, ev["sha256"], ev["evidence_number"])
            if key in seen:
                continue
            seen.add(key)
            matches.append({"note_id": nid, "title": title, "action": action, "clause_id": cid,
                            "evidence_id": ev["id"] if cid else f"a-{ev['sha256']}-{ev['evidence_number']}",
                            "text": ev.get("headline") or ev.get("claim")})
    return sorted(matches, key=lambda m: -sources.SEVERITY.index(m["action"]))


def _publish(db, stamp, receipt, changes, hits, daily=None):
    daily = daily or {}
    sections = list(daily.get("sections", []))
    if not sections:
        rows = sorted(((sources.SEVERITY.index(k), cid, k, e) for cid, events in changes.items()
                       for k, e in events),
                      key=lambda x: (x[0], x[3].get("date", "")), reverse=True)
        used, paragraphs = set(), []
        for _, cid, kind, ev in rows:
            if cid in used or len(paragraphs) >= 12:
                continue
            used.add(cid)
            removed = ev.get("removed", False)
            paragraphs.append({"num": len(paragraphs) + 1, "clause_id": cid,
                               "evidence_ids": [] if removed else [ev["id"]],
                               "has_dispute": kind in ("dispute", "falsify"),
                               "text": "撤回 · 原文证据已从当前账本移除。" if removed else
                               (ev.get("claim") or ev.get("headline")), "action": kind})
        if paragraphs:
            sections.append({"id": "updates", "roman": "II" if hits else "I",
                             "heading": "本期新增与修订", "paragraphs": paragraphs})
    if hits:
        sections.insert(0, {"id": "suspense", "roman": "I", "heading": "直击你在盯的悬念",
                            "paragraphs": [dict(num=i, text=h["text"], question=h["title"], clause_id=h["clause_id"],
                                                evidence_ids=[h["evidence_id"]], has_dispute=h["action"] in ("dispute", "falsify"))
                                           for i, h in enumerate(hits[:12], 1)]})
    meta = {k: v for k, v in daily.items() if k not in ("sections", "cutting_room_receipt")}
    meta.setdefault("title", "近期增量总编刊")
    meta.setdefault("date", date.today().isoformat())
    db.execute("""INSERT INTO daily_editions(generated_at,scope_summary,sections_json,suspense_hits_json,
                  coverage_receipt_json, metadata_json) VALUES (?,?,?,?,?,?)""",
               (stamp, daily.get("scope") or f"本期涉及 {len(changes)} 段", encode(sections),
                encode(hits), encode(daily.get("cutting_room_receipt", receipt)), encode(meta)))


def _patch(db, vault, cid, row, events, permission, preparing, patches):
    if get(db, "partial_import", False):
        return None, "incomplete_scope"
    scoped = {r[0] for r in db.execute("SELECT sha256 FROM clause_scope WHERE clause_id=?", (cid,))}
    if row["created_rev"] == 1 and get(db, "bundle_digest"):
        # 旧书稿的角标只标代表性原文，整套导入的来源范围才覆盖未单列出处的编辑正文。
        baseline = baseline_scope(db)
        if baseline is None:
            return None, "incomplete_scope"
        scoped.update(baseline)
    # 跨事件综合判断可能引用该段相关母题的其余来源，不能只查角标。
    scoped.update(r[0] for r in db.execute("""SELECT DISTINCT s.sha256 FROM source_items s
        JOIN clause_event_links l USING(event_id) WHERE l.topic_id IN
        (SELECT topic_id FROM clause_event_links WHERE clause_id=? UNION
         SELECT topic_id FROM topic_column_map WHERE clause_id=?)""", (cid, cid)))
    key = hashlib.sha256(encode([cid, row["body_text"], row["bullets_json"], events, sorted(scoped)]).encode()).digest()
    if preparing and sum(status not in ("not_permitted", "incomplete_scope")
                         for _, status in patches.values()) < 3:
        patches[key] = permission.revise(vault, scoped, row["body_text"], json.loads(row["bullets_json"]), events)
    result = patches.get(key, (None, "local_only"))
    if result[0] and not preparing and not scoped <= permission.versions(vault):
        return None, "not_permitted"
    return result


def _promote(db, cid, row, events):
    ids = list(dict.fromkeys([*json.loads(row["evidence_ids_json"]), *(e["id"] for e in events)]))
    db.execute("UPDATE clauses SET evidence_ids_json=? WHERE clause_id=?", (encode(ids), cid))
    for ev in events:
        db.execute("INSERT OR IGNORE INTO citations VALUES (?,?)", (cid, ev["id"]))
        db.execute("UPDATE clause_event_links SET tier='L1' WHERE event_id=?", (ev["id"],))
        db.execute("DELETE FROM pending_revisions WHERE clause_id=? AND source_id=?", (cid, ev["id"]))


def _pending(db, cid):
    rows = db.execute("""SELECT p.action_kind,s.data_json FROM pending_revisions p JOIN source_items s
                      USING(source_id) WHERE p.clause_id=? AND p.clause_id=s.clause_id
                      ORDER BY priority DESC,queued_rev DESC,s.sort_key DESC,p.source_id LIMIT 8""", (cid,))
    return [(kind, json.loads(raw)) for kind, raw in rows]


def _resume_pending(db, vault, stamp, rev, permission, preparing, patches):
    """watch 先确定性归档，之后显式请求修订仍能处理待办。拒绝或返工失败不新增版本。"""
    counts, models = Counter(), Counter()
    queue = db.execute("""SELECT clause_id FROM pending_revisions GROUP BY clause_id
                         ORDER BY max(priority) DESC,min(queued_rev),clause_id""").fetchall()
    for (cid,) in queue:
        items = _pending(db, cid)
        if not items:
            continue
        events = [ev for _, ev in items]
        row = db.execute("SELECT * FROM clauses WHERE clause_id=?", (cid,)).fetchone()
        patch, status = _patch(db, vault, cid, row, events, permission, preparing, patches)
        models[status] += 1
        if not patch:
            continue
        kind = items[0][0]
        _promote(db, cid, row, events)
        if row["body_text"] == patch["body_text"] and json.loads(row["bullets_json"]) == patch["bullets"]:
            continue
        _journal(db, cid, rev + 1, kind, events, stamp, row["last_delta_note"], patch)
        counts[kind] += 1
    if counts:
        put(db, "revision", rev + 1)
    return dict(coverage(db), changed=bool(counts), actions=dict(counts), model=dict(models), hits=0)


def _known_versions(db):
    return {sha for (sha,) in db.execute("SELECT sha256 FROM clause_scope UNION SELECT sha256 FROM indexed_versions")}


def _apply(db, vault, *, bundle=None, signature, permission=None, patches=None, preparing=False):
    stamp = now()
    rev = get(db, "revision", 0)
    first = not rev
    if not first and not bundle and get(db, "inputs") == signature:
        if permission:
            report = _resume_pending(db, vault, stamp, rev, permission, preparing, patches)
            require(signature == _fingerprint(vault), "source_changed_retry")
            return report
        return dict(coverage(db), changed=False, actions={}, model={}, hits=0)
    if first:
        books = bundle["columns"] if bundle else list(layout.skeleton())
        refs, manual = layout.seed(db, books, stamp)
    else:
        refs, manual = defaultdict(list), {}
        for cid, raw in db.execute("SELECT clause_id,evidence_ids_json FROM clauses ORDER BY clause_id"):
            for eid in json.loads(raw):
                refs[eid].append(cid)
    ledger = inside(vault, f"{knowledge.STATE}/ledger.json")
    topics = knowledge._state(ledger)["topics"]
    ledger_sources = {e["id"]: [e["sha256"], e["evidence_number"]]
                      for t in topics.values() for e in t.get("events", ())}
    ledger_ids = ledger_sources.keys()
    if bundle:
        declared = bundle.get("meta", {})
        supplied = layout.bundle_topics(bundle, refs, manual)
        bundle_ids = set(bundle["evidence_store"])
        put(db, "declared", {"events": int(declared.get("approved_events_total", len(bundle_ids))),
                             "articles": int(declared.get("authorized_articles", 0)), "bundle_events": len(bundle_ids)})
        # 真实账本有权威归属。没有账本时仅对包内可见凭据做可追溯的归位。
        for tid, topic in supplied.items():
            if tid not in topics:
                topics[tid] = dict(topic, events=[])
            topics[tid]["events"].extend(e for e in topic["events"] if e["id"] not in ledger_ids)
        for t in topics.values():
            for ev in t.get("events", ()):
                if ev["id"] in bundle_ids:
                    original = bundle["evidence_store"][ev["id"]]
                    require(original["sha256"] == ev["sha256"] and original["evidence_number"] == ev["evidence_number"],
                            "bundle_source_mismatch")
        put(db, "bundle_digest", hashlib.sha256(encode(bundle).encode()).hexdigest())
        put(db, "bundle_inventory", {eid: [e["sha256"], e["evidence_number"]]
                                    for eid, e in bundle["evidence_store"].items()})
    declared = get(db, "declared", {})
    imported_before = get(db, "partial_import")
    reconciled = get(db, "bundle_reconciled", bool(declared and imported_before is False))
    if declared and not reconciled and ledger.exists():
        inventory = get(db, "bundle_inventory")
        if inventory is None:
            # 兼容已运行旧版本的导入账本。此前记录的 L1 基线来源必须全部对齐。
            inventory = {sid: [sha, anchor] for sid, sha, anchor in db.execute("""SELECT DISTINCT
                s.source_id,s.sha256,s.anchor FROM source_items s JOIN citations c USING(source_id)
                JOIN clauses p ON p.clause_id=c.clause_id WHERE p.created_rev=1 AND s.source_id=s.event_id""")}
        reconciled = (len(ledger_ids) >= declared["events"] and
                      all(ledger_sources.get(eid) == identity for eid, identity in inventory.items()))
        if reconciled:
            put(db, "bundle_reconciled", True)
    partial = bool(declared and not reconciled)
    complete = ledger.exists() and not partial
    if not first and not ledger.exists() and not partial and db.execute("SELECT 1 FROM source_items LIMIT 1").fetchone():
        raise RequestError("missing_knowledge_ledger")
    if get(db, "partial_import") != partial:
        put(db, "partial_import", partial)
    mapping, clauses, seeds = layout.assign(db, topics, refs, manual, rev + 1, stamp)
    if first:
        seeds.update(clauses)
    changes, touched, main = sources.ingest(db, topics, mapping, clauses, refs, initial=first, complete=complete)
    watching = _watching(vault)
    fresh = sources.enrich(db, vault, touched, observe=bool(watching))
    if complete and declared and get(db, "bundle_scope") is None and (first or imported_before is True):
        put(db, "bundle_scope", sorted(_known_versions(db)))
    if complete:
        obsolete = set(mapping) - topics.keys()
        db.executemany("DELETE FROM topic_column_map WHERE topic_id=?", ((k,) for k in obsolete))
    # 这两项是提交前的硬校验。显式比较集合，等量的漏项与重复不能互相抵消。
    linked = {r[0] for r in db.execute("SELECT event_id FROM clause_event_links")}
    require(main <= linked and (not complete or linked == main), "orphan_events")
    require(topics.keys() <= mapping.keys(), "unmapped_topics")
    require(not db.execute("PRAGMA foreign_key_check").fetchone(), "inconsistent_columns")
    if first or changes:
        _cross_links(db, topics, mapping, clauses)
    if first or seeds or any(k != "corroborate" for items in changes.values() for k, _ in items):
        rev += 1
        put(db, "revision", rev)
    counts, models = Counter(), Counter()
    for cid in sorted(set(changes) | seeds):
        items = sorted(changes[cid], key=lambda pair: -sources.SEVERITY.index(pair[0]))
        events = [ev for _, ev in items]
        kind = "seed" if cid in seeds else items[0][0]
        row = clauses[cid]
        patch, delta = None, row["last_delta_note"]
        if kind != "seed":
            delta = sources.LABEL[kind] + " · " + (events[0].get("headline") or events[0].get("claim", ""))
            if kind != "corroborate":
                for k, ev in items:
                    if k != "corroborate" and not ev.get("removed"):
                        db.execute("""INSERT OR REPLACE INTO pending_revisions
                                      SELECT ?,source_id,?,?,? FROM source_items WHERE source_id=? AND clause_id=?""",
                                   (cid, k, sources.SEVERITY.index(k), rev, ev["id"], cid))
                if permission and not any(ev.get("removed") for ev in events):
                    pending = [ev for _, ev in _pending(db, cid)]
                    if pending:
                        patch, status = _patch(db, vault, cid, row, pending, permission, preparing, patches)
                        models[status] += 1
                        if patch:
                            _promote(db, cid, row, pending)
        _journal(db, cid, rev, kind, events, stamp, delta, patch)
        counts[kind] += 1
    hits = _hits(watching, changes, fresh)
    result = coverage(db)
    if first or changes or hits:
        _publish(db, stamp, result, changes, hits, bundle.get("daily_edition") if bundle else None)
    require(signature == _fingerprint(vault), "source_changed_retry")
    put(db, "inputs", signature)
    return dict(result, changed=bool(first or changes or hits), actions=dict(counts), model=dict(models), hits=len(hits))


def sync_columns(vault, approvals=None, runtime_config=None, dry_run=False, *, allow_signed=False, allow_new=False):
    """默认本机确定性。显式许可修订先在内存副本试编，不让模型阻塞水位线写入。"""
    vault = Path(vault)
    signature = _fingerprint(vault)
    patches = {}
    permission = None
    if approvals and not dry_run:
        permission = Permission(approvals, runtime_config, allow_signed, allow_new)
        with writer(vault, BOOKS, schema, dry_run=True) as db:
            _apply(db, vault, signature=signature, permission=permission, patches=patches, preparing=True)
    with writer(vault, BOOKS, schema, dry_run=dry_run) as db:
        return _apply(db, vault, signature=signature, permission=permission, patches=patches)


def import_bundle(vault, bundle, *, dry_run=False):
    """零模型迁移。不论预演或重放，都不覆盖新版书稿。"""
    vault = Path(vault)
    if not isinstance(bundle, dict):
        bundle = json.loads(source_bytes(Path(bundle)))
    require(isinstance(bundle, dict) and bundle, "invalid_bundle")
    try:
        with writer(vault, BOOKS, schema, dry_run=dry_run) as db:
            if get(db, "revision"):
                if get(db, "bundle_digest") == hashlib.sha256(encode(bundle).encode()).hexdigest():
                    return dict(coverage(db), changed=False)
                raise RequestError("columns_already_initialized")
            return _apply(db, vault, bundle=bundle, signature=_fingerprint(vault))
    except (KeyError, TypeError, AttributeError, IndexError, sqlite3.IntegrityError):
        raise RequestError("invalid_bundle") from None


def sync_if_enabled(vault):
    """只有明确建过专栏的库才随 watch 更新，空闲轮询不读账本。"""
    if not local_path(vault, BOOKS).is_file():
        return
    with reader(vault, BOOKS) as db:
        if "column_meta" not in tables(db) or not get(db, "revision") or get(db, "inputs") == _fingerprint(vault):
            return
    sync_columns(vault)


def _markdown(title, sections, intro=""):
    lines = [f"# {title}", ""]
    if intro:
        lines += [intro, ""]
    for section in sections:
        if not section.get("paragraphs") and not section.get("ledger_table"):
            continue
        heading = section.get("heading") or section.get("title", "")
        lines += [f"## {section.get('roman', '')}　{heading}", ""]
        for p in section.get("paragraphs", []):
            if p.get("question"):
                lines.extend([f"**{p['question']}**", ""])
            lines.extend([f"**{p['num']:02d}**　{p['text']}", ""])
            if p.get("bullets"):
                lines.extend(["- " + b for b in p["bullets"]] + [""])
            if p.get("delta_note"):
                lines.extend(["> " + p["delta_note"], ""])
        table = section.get("ledger_table")
        if table:
            def row(values):
                return "| " + " | ".join(str(v).replace("|", r"\|").replace("\n", " ") for v in values) + " |"
            lines.extend([f"**{table['title']}**", "", row(table["columns"]), row(["---"] * len(table["columns"]))])
            lines.extend(row(r) for r in table["rows"])
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def export_markdown(vault, out):
    """只向指定的库外空目录输出，文件名不取自资料。"""
    from . import column_views
    vault, out = Path(vault).resolve(), Path(out)
    require(not out.is_symlink() and not out.resolve().is_relative_to(vault), "external_directory_required")
    content = {}
    with column_views.books(vault) as db:
        daily = column_views._daily(db)
        content["00-近期增量总编刊.md"] = _markdown(daily["title"], daily["sections"], daily.get("scope"))
        for r in db.execute("SELECT column_id,title,subtitle FROM columns ORDER BY code"):
            sections = []
            for ch in db.execute("SELECT * FROM chapters WHERE column_id=? ORDER BY step", (r[0],)):
                paragraphs = [{"num": p["order_num"], "text": p["body_text"], "bullets": json.loads(p["bullets_json"]),
                               "delta_note": p["last_delta_note"]} for p in db.execute(
                    "SELECT * FROM clauses WHERE chapter_id=? ORDER BY order_num", (ch["chapter_id"],))]
                sections.append({"title": ch["title"], "roman": ch["roman"], "paragraphs": paragraphs,
                                 "ledger_table": json.loads(ch["ledger_table_json"] or "null")})
            content[f"0{r[0][-1]}-专栏.md"] = _markdown(r["title"], sections, r["subtitle"])
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not any(out.iterdir()), "output_not_empty")
    for name, text in content.items():
        fd = os.open(out / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
    return {"exported": len(content), "files": list(content)}
