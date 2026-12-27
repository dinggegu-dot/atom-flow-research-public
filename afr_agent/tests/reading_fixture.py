"""全合成的阅读台边界夹具。端到端签发另由 scripts/make_synthetic_vault.py 覆盖。"""
from contextlib import closing
import hashlib
import json
from pathlib import Path

from afr_agent import column_layout, fast_index, knowledge, storage
from afr_agent.reading_store import encode


def sha(i):
    return hashlib.sha256(f"simulated-receipt-{i}".encode()).hexdigest()


def event(i=1, **fields):
    company = f"虚构云沚设备厂{i}"
    text = f"云沚试验机柜批次{i}在同一负载下完成18台验收。"
    folder = f"资料档案/综合研究/合成试验{i} · {sha(i)[:16]}"
    result = {"id": f"e-test-{i}", "sha256": sha(i), "topic_id": 1, "evidence_number": 3,
              "source_path": f"{folder}/固定原文.md#^e3", "article_title": f"合成机柜试验{i}",
              "date": f"2026-11-{i % 28 + 1:02d}", "kind": "预期", "stage": "试点", "relation": "新增",
              "origin": "虚构云沚检测站", "claim": text, "quote": text, "context": "连续运行后按机柜编号清点。",
              "headline": f"云沚机柜批次{i}完成验收", "estimate": "验收18台", "to_verify": "核本批验收签字。",
              "viewpoint_id": f"v-test-{i}", "company": company}
    result.update(fields)
    return result


def topic(*events, **fields):
    result = {"object": "云沚试验机柜", "dimension": "验收", "category": "computing", "tier": "anchor",
              "short_title": "云沚机柜试验", "main_judgment": "首批18台通过验收。", "events": list(events)}
    result.update(fields)
    return result


def ledger(vault, topics):
    path = Path(vault) / knowledge.STATE / "ledger.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(encode({"contract": knowledge.CONTRACT, "topics": topics, "batches": {}, "projections": {}}))


def index(vault, events):
    path = Path(vault) / fast_index.INDEX_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(storage.connect(path)) as db, db:
        fast_index._init_index_schema(db)
        for ev in events:
            sha_id, title, src = ev["sha256"], ev["article_title"], ev["source_path"]
            if db.execute("SELECT 1 FROM articles WHERE sha256=?", (sha_id,)).fetchone():
                continue
            source = src.split("#")[0]
            folder = str(Path(source).parent)
            root = Path(vault) / folder
            root.mkdir(parents=True, exist_ok=True)
            db.execute("INSERT INTO articles VALUES (?,?,?,?,?,0,'reviewed')",
                       (sha_id, title, folder, source, folder + "/文章白板.canvas"))
            md = []
            for n in range(1, 7):
                text = ev["quote"] if n == 3 else f"虚构编号{n}的固定原文。"
                md.append(f"## 第 {n} 段\n\n{text}\n\n^e{n}\n")
                pid = db.execute("""INSERT INTO passages(sha256,evidence_number,text,source_path) VALUES (?,?,?,?)""",
                                 (sha_id, n, text, f"{source}#^e{n}")).lastrowid
                db.execute("INSERT INTO fts_passages VALUES (?,?,?,0)",
                           (fast_index._tokenize_for_fts(title + " " + text), sha_id, pid))
            (Path(vault) / source).write_text("\n".join(md))
            vp_id = db.execute("""INSERT INTO viewpoints(sha256,card_id,viewpoint_id,judgment,speaker,kind,stage,
                event_date,chain_node,company_claims_json,evidence_json) VALUES (?,1,?,?,?,?,?,?,?,?,?)""",
                (sha_id, ev["viewpoint_id"], ev["claim"], ev["origin"], ev["kind"], ev["stage"], ev["date"], "机柜",
                 encode([{"company": ev["company"], "ts_code": "000999.BJ", "stage": "L4"}]),
                 encode([{"number": 3, "quote": ev["quote"]}]))).lastrowid
            db.execute("INSERT INTO fts_viewpoints VALUES (?,?,?)",
                       (fast_index._tokenize_for_fts(title + " " + ev["claim"]), sha_id, vp_id))


def policy(root, versions, destination="OpenAI Codex", mode=0o600):
    path = Path(root) / "private-policy"
    if path.exists():
        path.chmod(0o600)
    path.write_text(json.dumps(dict(destination=destination, sha256=list(versions))))
    path.chmod(mode)
    return path


def bundle():
    books = list(column_layout.skeleton())
    data = {"columns": books, "evidence_store": {}, "daily_edition": {"title": "合成总编刊", "sections": []},
            "meta": {"approved_events_total": 5, "authorized_articles": 5}}
    for n, book in enumerate(books, 1):
        ev = event(n)
        data["evidence_store"][ev["id"]] = ev
        book["covered_topics"] = [dict(topic_id=f"k-{n}", short_title=f"合成机柜{n}",
                                       sample_evidence_ids=[ev["id"]])]
        ch = book["chapters"][0]
        ch["paragraphs"] = [{"num": 1, "text": f"保留基线正文{n}。", "bullets": ["按批核验"],
                              "evidence_ids": [ev["id"]]}]
        ch["ledger_table"] = {"title": "口径", "columns": ["分组", "数量"], "rows": [["同批", n]]}
    books[0]["chapters"][1]["ledger_table"] = books[0]["chapters"][0]["ledger_table"]
    books[0]["chapters"][0]["paragraphs"][0]["cross_links"] = [{
        "target_clause_id": "col4.c1.01", "target_column_code": "04", "label": "企业经营",
        "mechanism": "验收影响设备尾款到账时间"}]
    return data
