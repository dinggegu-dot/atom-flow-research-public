"""五栏固定骨架、v2 章节和母题落位。"""
from collections import Counter, defaultdict
import json

from . import knowledge
from .column_schema import get
from .reading_store import ID, encode, require


# 名称只用于新建空白书稿。导入时完整保留用户自己编定的书名、章名与脉络。
RULES = {
    "col1": ("技术与产业落地", "从研发投入到现场交付", (
        ("算力设施", ("computing",)), ("芯片与存储", ("semiconductors",)),
        ("应用与投入", ("ai-application", "robot-investment")),
        ("部件与部署", ("robot-components", "robot-deployment")))),
    "col2": ("贸易与资源", "看通道、供给与价格如何传导", (
        ("贸易通道", ("trade-policy",)), ("外部约束", ("geopolitics",)),
        ("资源供给", ("resources",)), ("价格与替代", ()))),
    "col3": ("宏观与市场", "跟踪信用、财政和市场定价", (
        ("货币信用", ("money-credit",)), ("财政支出", ("public-finance",)),
        ("市场定价", ("assets-market",)), ("风格轮动", ()))),
    "col4": ("企业经营与资本", "对照商业模式、融资和经营结果", (
        ("经营模式", ("business-model",)), ("项目融资", ("enterprise-finance",)),
        ("新产业", ("emerging-industry",)), ("经营验证", ()))),
    "col5": ("社会与研究方法", "从地区和组织细节回到证据", (
        ("区域发展", ("regional-development",)), ("组织协作", ("organization",)),
        ("劳动与家庭", ("work-employment", "family-mobility")), ("研究方法", ("research-method",)))),
}
BY_CATEGORY = {category: (column, i) for column, (_, _, steps) in RULES.items()
               for i, (_, categories) in enumerate(steps, 1) for category in categories}
ROMAN = ("I", "II", "III", "IV")


def skeleton():
    for cid, (title, subtitle, steps) in RULES.items():
        code = cid[-1]
        chapters = [{"id": f"c{code}-s{i}", "roman": ROMAN[i - 1], "title": label, "paragraphs": []}
                    for i, (label, _) in enumerate(steps, 1)]
        spine = [{"step": i, "section_id": ch["id"], "label": ch["title"], "summary": ""}
                 for i, ch in enumerate(chapters, 1)]
        yield {"id": cid, "code": code.zfill(2), "title": title, "short_name": title, "subtitle": subtitle,
               "spine": spine, "chapters": chapters, "covered_topics": []}


def add_clause(db, chapter, num, rev, body, *, bullets=(), dispute=False, refs=(), links=(), delta="", table=None):
    cid = chapter["column_id"]
    clause = f"{cid}.c{chapter['step']}.{num:02d}"
    db.execute("""INSERT INTO clauses VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (clause, cid, chapter["chapter_id"], chapter["roman"], chapter["title"], num, body, encode(bullets),
                int(dispute), encode(refs), encode(links), encode(table) if table else None, rev, rev, "seed", delta))
    return clause


def seed(db, books, stamp):
    """校验整套编排和引用，后续任何步骤失败都回滚。"""
    require(len(books) == 5 and {b["id"] for b in books} == RULES.keys(), "invalid_columns")
    refs = defaultdict(list)
    manual = {}
    for col in books:
        cid = col["id"]
        require(len(col["chapters"]) == len(col["spine"]) == 4, "invalid_spine")
        db.execute("INSERT INTO columns VALUES (?,?,?,?,?,?,?,?,?,?)", (
            cid, col.get("code") or cid[-1].zfill(2), col["title"], col.get("short_name", col["title"]),
            col.get("subtitle", ""), encode([k for k, (c, _) in BY_CATEGORY.items() if c == cid]),
            encode(col["spine"]), col.get("updated_at") or stamp, 1, col.get("reading_minutes", 0)))
        for i, chapter in enumerate(col["chapters"], 1):
            key = chapter["id"]
            require(ID.fullmatch(key) and col["spine"][i - 1].get("section_id", key) == key, "invalid_chapter")
            table = chapter.get("ledger_table")
            db.execute("INSERT INTO chapters VALUES (?,?,?,?,?,?)", (
                key, cid, i, chapter.get("roman", ROMAN[i - 1]), chapter["title"], encode(table) if table else None))
            ch = db.execute("SELECT * FROM chapters WHERE chapter_id=?", (key,)).fetchone()
            for j, p in enumerate(chapter["paragraphs"]):
                require(isinstance(p["num"], int) and 0 < p["num"] < 1000 and isinstance(p["text"], str))
                ids = list(dict.fromkeys(p.get("evidence_ids", [])))
                clause = add_clause(db, ch, p["num"], 1, p["text"], bullets=p.get("bullets", []),
                                    dispute=p.get("has_dispute", False), refs=ids,
                                    links=p.get("cross_links", []), delta=p.get("delta_note", ""),
                                    table=table if j == 0 else None)
                for eid in ids:
                    refs[eid].append(clause)
        for detail in col.get("covered_topics", ()):
            tid = detail["topic_id"]
            require(tid not in manual and ID.fullmatch(tid), "duplicate_topic")
            manual[tid] = cid, detail
        for tid in col.get("topic_ids", ()):
            require(tid not in manual or manual[tid][0] == cid, "duplicate_topic")
            manual.setdefault(tid, (cid, {"topic_id": tid}))
    return refs, manual


def bundle_topics(bundle, refs, manual):
    """无原生账本时，保留包内样本归属。其余证据按主引段与词元相似度归位。"""
    topics = {tid: dict(detail, events=[]) for tid, (_, detail) in manual.items()}
    samples = {eid: tid for tid, topic in topics.items() for eid in topic.get("sample_evidence_ids", ())}
    terms = {tid: knowledge._words(_label(t) + t.get("main_judgment", "")) for tid, t in topics.items()}
    store = bundle["evidence_store"]
    daily = [eid for s in bundle.get("daily_edition", {}).get("sections", [])
             for p in s.get("paragraphs", []) for eid in p.get("evidence_ids", [])]
    require((refs.keys() | samples.keys() | set(daily)) <= store.keys(), "missing_evidence")
    for eid, ev in store.items():
        require(ev.get("id") == eid and len(topics), "invalid_evidence")
        tid = samples.get(eid)
        if not tid:
            col = refs[eid][0].split(".")[0] if refs.get(eid) else None
            candidates = [k for k in topics if manual[k][0] == col] or topics
            words = knowledge._words(ev.get("claim", "") + ev.get("headline", ""))
            tid = max(candidates, key=lambda k: len(words & terms[k]))
        topics[tid]["events"].append(ev)
    return topics


def _label(topic):
    return topic.get("short_title") or topic.get("object", "") + topic.get("dimension", "")


def detail_of(tid, topic):
    fields = ("short_title", "tier", "main_judgment", "follow_up", "chain_nodes", "category_label")
    detail = {k: topic[k] for k in fields if k in topic}
    detail.setdefault("category_label", knowledge.CATEGORIES[knowledge._category(topic)])
    detail.update(topic_id=tid, short_title=_label(topic), approved_events=len(topic.get("events", ())))
    return detail


def _affinity(topic, words, candidates):
    name = _label(topic)
    entities = set(map(str, topic.get("chain_nodes", ()))) | {s for s in (topic.get("object"), name) if s}
    def score(row):
        text = row[1]
        return (sum(4 for e in entities if isinstance(e, str) and len(e) > 1 and e in text)
                + len(words & knowledge._words(text)))
    return max(candidates, key=score)[0]


def assign(db, topics, refs, manual, rev, stamp):
    imported = bool(get(db, "bundle_digest"))
    chapters = {(ch["column_id"], ch["step"]): ch for ch in db.execute("SELECT * FROM chapters ORDER BY step")}
    clauses = {r["clause_id"]: r for r in db.execute("SELECT * FROM clauses ORDER BY order_num")}
    mapping = {r["topic_id"]: r for r in db.execute("SELECT * FROM topic_column_map")}
    occupied = Counter(r["clause_id"] for r in mapping.values())
    usage = Counter(r["chapter_id"] for r in mapping.values())
    last_num = Counter()
    for row in clauses.values():
        last_num[row["column_id"]] = max(last_num[row["column_id"]], row["order_num"])
    # 已知领域先落位，让跨界观察项可以利用本批已确定的实体和章节。
    def order(tid):
        topic = topics[tid]
        return (topic.get("tier") == "observation" or topic.get("category") not in BY_CATEGORY, tid)
    seeded = set()
    for tid in sorted(topics, key=order):
        t = topics[tid]
        details = encode(manual[tid][1] if tid in manual else detail_of(tid, t))
        existing = mapping.get(tid)
        if existing and existing["clause_id"]:
            if existing["assigned_by"] != "manual" and existing["detail_json"] != details:
                db.execute("UPDATE topic_column_map SET detail_json=?,updated_at=? WHERE topic_id=?",
                           (details, stamp, tid))
            continue
        location = BY_CATEGORY.get(t.get("category"))
        parent = mapping.get(t.get("parent_topic_id"))
        text = _label(t) + " ".join(map(str, t.get("chain_nodes", []))) + t.get("main_judgment", "")
        words = knowledge._words(text)
        assigned = "rule"
        if tid in manual:
            cid, step = manual[tid][0], 1
            assigned = "manual"
        elif parent:
            cid = parent["column_id"]
            step = next(i for (c, i), v in chapters.items() if v["chapter_id"] == parent["chapter_id"])
            assigned = "affinity"
        elif location and t.get("tier") != "observation":
            cid, step = location
        else:
            pool = [((r["column_id"], i), r["title"]) for (_, i), r in chapters.items()]
            pool += [((c, i), r["body_text"]) for (c, i), ch in chapters.items()
                     for r in clauses.values() if r["chapter_id"] == ch["chapter_id"]]
            # 无重叠时依次沿用已知分类、研究方法观察章，绝不新开第六栏。
            cid, step = _affinity(t, words, [(location or ("col5", 4), ""), *pool])
            assigned = "affinity"
        candidates = [r for r in clauses.values() if r["column_id"] == cid]
        cited = Counter(cl for ev in t.get("events", ()) for cl in refs.get(ev["id"], ())
                        if clauses[cl]["column_id"] == cid)
        target = cited.most_common(1)[0][0] if cited else None
        if not target and candidates and (imported or len(candidates) >= 12):
            target = _affinity(t, words, [(r["clause_id"], r["chapter_title"] + r["body_text"]) for r in candidates])
        if not target:
            ch = chapters[cid, step]
            if usage[ch["chapter_id"]] >= 3:
                ch = min((r for (c, _), r in chapters.items() if c == cid), key=lambda r: usage[r["chapter_id"]])
            room = [r for r in candidates if r["chapter_id"] == ch["chapter_id"]]
            if len(room) >= 3:
                target = _affinity(t, words, [(r["clause_id"], r["body_text"])
                                              for r in sorted(room, key=lambda r: occupied[r["clause_id"]])])
            elif t.get("events"):
                ev = t["events"][-1]
                last_num[cid] += 1
                body = t.get("main_judgment") or ev.get("claim") or ev.get("headline") or _label(t)
                target = add_clause(db, ch, last_num[cid], rev, body, refs=[ev["id"]])
                refs[ev["id"]].append(target)
                seeded.add(target)
                clauses[target] = db.execute("SELECT * FROM clauses WHERE clause_id=?", (target,)).fetchone()
        chapter = clauses[target]["chapter_id"] if target else chapters[cid, step]["chapter_id"]
        db.execute("""INSERT INTO topic_column_map VALUES (?,?,?,?,?,?,?) ON CONFLICT(topic_id) DO UPDATE SET
                      chapter_id=excluded.chapter_id, column_id=excluded.column_id, assigned_by=excluded.assigned_by,
                      updated_at=excluded.updated_at,clause_id=excluded.clause_id,detail_json=excluded.detail_json""",
                   (tid, cid, chapter, assigned, stamp, target, details))
        mapping[tid] = db.execute("SELECT * FROM topic_column_map WHERE topic_id=?", (tid,)).fetchone()
        occupied[target] += 1
        usage[chapter] += 1
    return mapping, clauses, seeded
