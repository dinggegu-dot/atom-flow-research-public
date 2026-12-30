"""阅读台 FTS 检索。统一查询入口与深翻候选集，只有展示页有数量上限。"""
from contextlib import closing
from itertools import islice
import json

from . import column_sources, column_views, entities, fast_index
from .column_schema import get
from .reading_legacy import History
from .reading_store import BOOKS, INDEX, reader, require, signed_articles, signed_versions, tables


def _expression(groups):
    # 中文二元词必须同时出现，再用全文验真。单字和纯标点没有完整倒排，退回逐行匹配。
    parts = []
    for group in groups:
        for alias in sorted(group):
            tokens = fast_index._tokenize_for_fts(alias).split()
            if not tokens:
                return ""
            if any(len(t) == 1 and fast_index._CJK_RUN.fullmatch(t) for t in tokens):
                if len(tokens) == 1:
                    return ""
                tokens = [t for t in tokens if len(t) > 1 or not fast_index._CJK_RUN.fullmatch(t)]
            terms = []
            for token in dict.fromkeys(tokens):
                if fast_index._CJK_RUN.fullmatch(token) and len(token) > 2:
                    continue
                suffix = "*" if token.isascii() else ""
                terms.append('"' + token.replace('"', '""') + '"' + suffix)
            if terms:
                parts.append("(" + " AND ".join(terms) + ")")
    # 别名爆炸时不能截断中间一段，回到精确校验。
    return " OR ".join(parts) if len(parts) <= 96 else ""


def _rows(db, table, fts, join, expression):
    if expression:
        yield from db.execute(f"""SELECT r.* FROM {fts} f JOIN {table} r ON r.rowid=f.{join}
                                  WHERE {fts} MATCH ?""", (expression,))
    else:
        yield from db.execute(f"SELECT * FROM {table}")


def _viewpoints(db, expression, terms):
    """老索引的公司简称与代码可能只在台账列，不能依赖观点正文碰巧也写了公司名。"""
    found = set()
    for row in _rows(db, "viewpoints", "fts_viewpoints", "vp_id", expression):
        found.add(row["id"])
        yield row
    if expression:
        criteria = " OR ".join("instr(lower(company_claims_json), ?) > 0" for _ in terms)
        for row in db.execute("SELECT * FROM viewpoints WHERE company_claims_json!='[]' AND (" + criteria + ")",
                              tuple(terms)):
            if row["id"] not in found:
                yield row


def references(vault, query, versions=None):
    """归档稳定引用，重排索引后 rowid 会变化，不能把它存作证据身份。"""
    require(isinstance(query, str) and 0 < len(query.strip()) <= 200)
    groups = entities.query_groups(query.strip())
    expression = _expression(groups)
    terms = {term for group in groups for term in group}
    exact_case = all(term == term.upper() for term in terms)

    def matches(text):
        folded = text if exact_case else text.casefold()
        return any(term in folded for term in terms)

    with reader(vault, BOOKS) as db:
        if "fts_evidence" in tables(db) and (versions is None or not get(db, "partial_import")):
            allowed = column_views.visible(db, versions) if versions is not None else None
            extra = {}
            for row in db.execute("SELECT event_id,clause_id,data_json FROM event_contexts"):
                ev = json.loads(row["data_json"])
                if versions is not None:
                    if ev["sha256"] not in versions:
                        continue
                    if row["clause_id"].split(".", 1)[0] not in allowed:
                        ev = column_sources.quote_only(ev)
                if matches(column_sources.searchable(ev)):
                    extra[row["event_id"]] = ev["sha256"]
            for row in _rows(db, "source_items", "fts_evidence", "rowid", expression):
                if versions is not None and row["sha256"] not in versions:
                    continue
                # 倒排已限定检索字段，命中后仍用连续原词排除分散的二元词误匹配。
                raw = row["data_json"]
                mixed = allowed is not None and row["clause_id"].split(".", 1)[0] not in allowed
                if mixed:
                    matched = matches(column_sources.searchable(column_sources.quote_only(json.loads(raw))))
                elif expression and exact_case and all(term.isalnum() for term in terms):
                    matched = matches(raw)
                else:
                    matched = matches(column_sources.searchable(json.loads(raw)))
                if matched:
                    extra.pop(row["source_id"], None)
                    yield ("事件" if row["source_id"] == row["event_id"] else "佐证", row["sha256"], row["source_id"])
            for event_id, sha in extra.items():
                yield "事件", sha, event_id
    with reader(vault, INDEX) as db:
        if "fts_passages" not in tables(db):
            return
        articles = signed_articles(vault, db, versions)
        metadata = fast_index.reading_metadata(db)
        for row in _viewpoints(db, expression, terms):
            sha = row["sha256"]
            if sha not in articles:
                continue
            matched = matches(row["judgment"]) or matches(articles[sha]) or any(matches(row[k]) for k in (
                "speaker", "grounds_json", "conditions_json", "entities_json", "evidence_json"))
            if not matched and (matches(row["chain_node"]) or matches(row["company_claims_json"])):
                matched = metadata(sha, articles[sha])["genre"] == "industrial_report"
            if matched:
                yield ("观点", sha, row["viewpoint_id"])
        history = History(vault, db) if versions is None else None
        for row in _rows(db, "passages", "fts_passages", "passage_id", expression):
            sha = row["sha256"]
            if sha in articles and not row["is_legacy"] and (matches(row["text"]) or matches(articles[sha])):
                yield ("原文", sha, row["evidence_number"])
            elif history and row["is_legacy"]:
                number = row["evidence_number"]
                article = history.article(sha, number)
                if article and (matches(article.parts[number-1]) or matches(article.title)):
                    yield ("历史原文", sha, number)


def materialize(vault, refs, query, versions=None):
    """只展开本页明细。来源撤下时保留缺口，不能错连到重建后的其他材料。"""
    groups = entities.query_groups(query.strip())
    result = []
    signed = signed_versions(vault) if any(r[0] in ("观点", "原文") for r in refs) else None
    with reader(vault, BOOKS) as db, reader(vault, INDEX) as index:
        permitted = versions is not None and db and "column_meta" in tables(db)
        allow_atomic = not permitted or not get(db, "partial_import")
        allowed = column_views.visible(db, versions) if permitted and allow_atomic else None
        history = History(vault, index) if index and versions is None else None
        metadata = fast_index.reading_metadata(index) if index else None
        for kind, sha, key in refs:
            require(versions is None or sha in versions, "forbidden")
            item = {"type": kind, "sha256": sha, "title": "这条凭据已不在当前索引", "text": "请重新深翻。"}
            if kind in ("事件", "佐证") and db and allow_atomic:
                row = db.execute("SELECT * FROM source_items WHERE source_id=? AND sha256=?", (key, sha)).fetchone()
                if row:
                    ev = json.loads(row["data_json"])
                    if allowed is not None and row["clause_id"].split(".", 1)[0] not in allowed:
                        ev = column_sources.quote_only(ev)
                    item.update(id=key, title=ev.get("headline") or ev.get("article_title"),
                                text=ev.get("claim") or ev.get("quote"), origin=ev.get("origin", ""),
                                date=row["sort_key"], relation=ev.get("relation"), kind=ev.get("kind"),
                                to_verify=ev.get("to_verify", ""), estimate=ev.get("estimate", ""),
                                clause_id=row["clause_id"] if versions is None else "")
            elif kind == "历史原文":
                require(versions is None, "forbidden")
                article = history.article(sha, key) if history else None
                if article:
                    item.update(id=f"a-{sha}-{key}", title=article.title,
                                text=fast_index._snippet_around(article.parts[key-1], groups))
            elif signed is not None and sha not in signed:
                pass
            elif kind == "观点" and index:
                row = index.execute("""SELECT v.*,a.title FROM viewpoints v JOIN articles a USING(sha256)
                        WHERE v.sha256=? AND v.viewpoint_id=? AND a.is_legacy=0 AND a.state='reviewed'""", (sha, key)).fetchone()
                if row:
                    evidence = json.loads(row["evidence_json"])
                    number = None
                    for entry in evidence if isinstance(evidence, list) else ():
                        n = entry.get("number") if isinstance(entry, dict) else None
                        if type(n) is int and 0 < n < 10**9 and index.execute(
                                "SELECT 1 FROM passages WHERE sha256=? AND evidence_number=? AND is_legacy=0",
                                (sha, n)).fetchone():
                            number = n
                            item["id"] = f"a-{sha}-{n}"
                            break
                    profile = metadata(sha, row["title"], number)
                    item.update(viewpoint_id=key, title=row["title"], text=row["judgment"],
                                origin=row["speaker"], date=row["event_date"], kind=row["kind"], stage=row["stage"],
                                companies=json.loads(row["company_claims_json"])
                                if profile["genre"] == "industrial_report" else [], **profile)
            elif kind == "原文" and index:
                row = index.execute("""SELECT a.title,p.text FROM passages p JOIN articles a USING(sha256)
                        WHERE p.sha256=? AND p.evidence_number=? AND p.is_legacy=0 AND a.state='reviewed'""", (sha, key)).fetchone()
                if row:
                    item.update(id=f"a-{sha}-{key}", title=row["title"], text=fast_index._snippet_around(row["text"], groups),
                                **metadata(sha, row["title"], key))
            result.append(item)
    return result


def hits(vault, query, versions=None):
    with closing(references(vault, query, versions)) as stream:
        while page := list(islice(stream, 30)):
            yield from materialize(vault, page, query, versions)


def search(vault, query, *, versions=None, offset=0, limit=25):
    from .column_views import visible
    require(isinstance(query, str) and 0 < len(query.strip()) <= 200)
    def stream():
        words = query.strip().casefold().split()
        with reader(vault, BOOKS) as db:
            if "clauses" in tables(db):
                allowed = visible(db, versions)
                for row in db.execute("SELECT * FROM clauses ORDER BY column_id,order_num"):
                    text = " ".join([row["body_text"], *json.loads(row["bullets_json"])])
                    if row["column_id"] in allowed and all(w in text.casefold() for w in words):
                        yield {"type": "专栏", "clause_id": row["clause_id"], "title": row["chapter_title"],
                               "text": text}
                for row in db.execute("SELECT * FROM topic_column_map WHERE clause_id IS NOT NULL"):
                    if row["column_id"] not in allowed:
                        continue
                    data = json.loads(row["detail_json"])
                    title, text = data.get("short_title", ""), data.get("main_judgment", "")
                    if all(w in (title + text).casefold() for w in words):
                        yield {"type": "母题", "clause_id": row["clause_id"], "title": title, "text": text}
        yield from hits(vault, query, versions)
    with closing(stream()) as incoming:
        items = list(islice(incoming, offset, offset + limit + 1))
    return {"items": items[:limit], "next": offset + limit if len(items) > limit else None}
