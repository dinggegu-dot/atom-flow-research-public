"""用临时合成库、正式 Google Chrome 和已有 Playwright 执行阅读台交互验收。"""
from contextlib import ExitStack, closing
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from uuid import UUID

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from afr_agent import (column_layout, column_views, columns, fast_index, knowledge, legacy_mcp,
                       reading_notes, reality, storage, workbench)
from afr_agent.tests.reading_fixture import bundle, event, index, ledger, policy, topic
from scripts import make_synthetic_vault
from scripts.benchmark_lowload import isolated_environment


def contrast(root, vault):
    """实际签发流程，模型回复用合成数据替代。先已读，再佐证，最后引入分歧。"""
    for stage in ("baseline", "support", "full"):
        folder = root / stage
        folder.mkdir()
        make_synthetic_vault.build(folder, stage)
        shutil.copytree(folder / "vault", vault, dirs_exist_ok=True)
        path = vault / knowledge.STATE / "ledger.json"
        state = knowledge._state(path)
        topics = state["topics"]
        for t in topics.values():
            if stage == "baseline" and t["category"] == "computing":
                t["main_judgment"] = "首批24台机柜里，预计18台通过连续负载验收。"
            if t["category"] in {"computing", "business-model"}:
                t["chain_nodes"] = ["机柜试运行验收"]
        # 这份夹具来自原生签发，保留白板模式、投影边界与批次，避免降级为最小测试账本。
        knowledge._save(path, state)
        if stage == "baseline":
            columns.sync_columns(vault)
            column_views.watermark(vault, None, 1)
            reading_notes.save(vault, dict(title="霁湾液冷的验收数量会调整吗？",
                                          watch_terms=["霁湾液冷"], target_clause_id="col1.c1.01"))
        elif stage == "support":
            receipt = columns.sync_columns(vault)
            if receipt["global_rev"] != 1 or not receipt["hits"]:
                raise RuntimeError("佐证没有命中悬念，或误产生了新版本")
        else:
            versions = {s["sha256"] for t in topics.values() for e in t["events"]
                        for s in [e, *e.get("evidence_links", [])]}
            changed = {"body_text": "首批24台机柜里，预计12台通过连续负载验收。备件能否按时到位，影响剩余机柜的测试安排。",
                       "bullets": ["逐台核对运行记录，备件不计入验收台数。"]}
            with patch("afr_agent.codex.run_structured", return_value=changed) as model:
                columns.sync_columns(vault, policy(root, versions))
                model.assert_called_once()
            reality.import_snapshot(vault, {"metric_key": "rack_accept", "label": "模拟验收", "latest_value": 12,
                                            "asof_date": "2026-12-27", "unit": "台", "source": "合成数据"})


def large_projection(vault):
    """万篇规模的前端投影，逐篇生成账本、索引、原文段和倒排。全链路签发压测另见 benchmark_workbench。"""
    path = vault / fast_index.INDEX_PATH
    path.parent.mkdir()
    topics, categories = {}, list(column_layout.BY_CATEGORY)
    with closing(storage.connect(path)) as db, db:
        fast_index._init_index_schema(db)
        for i in range(100):
            events = [event(k) for k in range(100 * i + 1, 100 * i + 101)]
            topics[f"k-{i:04d}"] = topic(*events, category=categories[i % len(categories)],
                                         main_judgment=f"合成样本第 {i} 批。核对机柜验收。")
            for ev in events:
                sha, src, title = ev["sha256"], ev["source_path"], ev["article_title"]
                db.execute("INSERT INTO articles VALUES(?,?,?,?,?,0,'reviewed')",
                           (sha, title, "synthetic", src.split("#")[0], "test.canvas"))
                pid = db.execute("INSERT INTO passages(sha256,evidence_number,text,source_path) VALUES(?,?,?,?)",
                                 (sha, 3, ev["quote"], src)).lastrowid
                db.execute("INSERT INTO fts_passages VALUES(?,?,?,0)",
                           (fast_index._tokenize_for_fts(title + " " + ev["quote"]), sha, pid))
    ledger(vault, topics)
    report = columns.sync_columns(vault)
    if report["articles"] != 10000 or report["events"] != 10000:
        raise RuntimeError("合成规模与预期不符")


def legacy_projection(vault):
    relative = "资料档案/综合研究/合成旧稿 · 01234567/固定原文.md"
    path = vault / relative
    path.parent.mkdir(parents=True)
    path.write_text("# 合成旧稿\n\n## e1\n\n历史样本包含月桥试验。\n\n^e1\n", encoding="utf-8")
    manifest = vault / legacy_mcp.MANIFEST
    manifest.parent.mkdir()
    row = {"title": "合成旧稿", "source": relative}
    row.update({key: str(UUID(int=i)) for i, key in enumerate(legacy_mcp.IDENTITY_KEYS, 1)})
    manifest.write_text(json.dumps([row], ensure_ascii=False), encoding="utf-8")
    manifest.chmod(0o600)
    articles = legacy_mcp.load(vault)
    if len(articles) != 1:
        raise RuntimeError("合成历史归档未加载")
    db, _ = fast_index.ensure_index(vault, frozenset(), articles)
    db.close()


def prepare(root):
    vaults = {k: root / k for k in ("empty", "single", "v2", "rich", "contrast", "many", "legacy")}
    for vault in vaults.values():
        vault.mkdir()
    single = vaults["single"]
    sample = event()
    sample["support_paths"] = [sample["source_path"].replace("^e3", "^e5")]
    index(single, [sample])
    # 页面展示用合成页码。真实 PDF 的页码提取另由 test_genre_reading 独立验证。
    with closing(storage.connect(single / fast_index.INDEX_PATH)) as db, db:
        db.execute("INSERT INTO article_reading VALUES (?,?,?)",
                   (sample["sha256"], "industrial_report", json.dumps({3: 42, 5: 43})))
    ledger(single, {"k-1": topic(sample)})
    columns.sync_columns(single)
    data = bundle()
    data["columns"][0]["chapters"][0]["paragraphs"][0]["text"] = '测试 <img src=x onerror="alert(137)">。'
    data["columns"][2]["chapters"][0]["paragraphs"][0]["text"] = "A" * 240
    citations = [event(i) for i in range(30, 64)]
    for record in citations:
        data["evidence_store"][record["id"]] = record
    data["daily_edition"]["sections"] = [{
        "id": "synthetic-citations", "roman": "I", "heading": "合成引用校验",
        "paragraphs": [{"num": 1, "text": "总编刊多条引用。", "evidence_ids": [e["id"] for e in citations]}],
    }]
    columns.import_bundle(vaults["v2"], data)
    rich = vaults["rich"]
    articles = [event(i) for i in range(1, 53)]
    index(rich, articles)
    ledger(rich, {"k-1": topic(*articles, chain_nodes=["共同环节"]),
                  "k-2": topic(event(54), category="business-model", chain_nodes=["共同环节"])})
    columns.sync_columns(rich)
    contrast(root, vaults["contrast"])
    subprocess.run([sys.executable, "-B", str(REPO / "scripts" / "check_vault_release.py"),
                    "--vault", str(vaults["contrast"]), "--expected-topics", "5", "--expected-events", "6"],
                   check=True)
    large_projection(vaults["many"])
    legacy_projection(vaults["legacy"])
    return vaults


def main():
    if not shutil.which("node"):
        raise SystemExit("需要已有 Node、Playwright 和正式 Google Chrome。")
    with TemporaryDirectory(prefix="afr-chrome-") as tmp, ExitStack() as stack:
        root = Path(tmp).resolve()
        stack.enter_context(isolated_environment(root))
        ports = {}
        for name, vault in prepare(root).items():
            server = stack.enter_context(workbench.Workbench(vault, 0))
            worker = Thread(target=server.serve_forever, args=(.05,))
            worker.start()
            stack.callback(worker.join)
            stack.callback(server.shutdown)
            ports[name] = server.origin
        print("仅合成验收", ports, flush=True)
        subprocess.run(["node", str(Path(__file__).with_suffix(".cjs")), json.dumps(ports)], check=True)
    print("合成阅读台全部退出。")


if __name__ == "__main__":
    main()
