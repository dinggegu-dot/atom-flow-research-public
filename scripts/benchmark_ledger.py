"""用含长引文的合成事件核对总账容量。只验证存储，不代表签发吞吐量或模型质量。"""
import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import resource
import sys
from tempfile import TemporaryDirectory
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from afr_agent import anchor_views, intake, knowledge, ledger_io
from afr_agent.library import RequestError


def fixture(topics, events):
    records = {f"k-{i:024x}": {"object": f"合成对象{i}", "dimension": "投产",
                               "color_index": i, "events": []} for i in range(topics)}
    keys = list(records)
    note = "只统计已经投产的设备，不含技改与检修。" * 9
    for i in range(events):
        sha = hashlib.sha256(f"synthetic-{i}".encode()).hexdigest()
        records[keys[i % topics]]["events"].append({
            "id": f"e-{i:024x}", "sha256": sha, "source_modified_ns": 1750000000000000000 + i,
            "quote": note, "claim": f"设备 {i} 的开机率为 80%，分母为 10 台。",
            "context": note, "to_verify": note, "estimate": note, "headline": f"第 {i} 组",
            "source_path": f"资料档案/样本-{i}/固定原文.md#^e2",
            "card_path": f"资料档案/样本-{i}/完整阅读.md#^topic-1",
        })
    return {"contract": knowledge.CONTRACT, "view_mode": anchor_views.VIEW_MODE,
            "view_revision": knowledge.VIEW_REVISION, "topics": records, "batches": {}, "projections": {}}


def measure(root, topics, events, verify_standard):
    path = root / knowledge.STATE / "ledger.json"
    sample = fixture(topics, events)
    output = {"events": events, "topics": topics, "latency_ms": {}, "cumulative_peak_rss_mib": {}}

    @contextmanager
    def timed(name):
        start = time.perf_counter_ns()
        yield
        output["latency_ms"][name] = round((time.perf_counter_ns() - start) / 1e6, 2)
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        output["cumulative_peak_rss_mib"][name] = round(rss / (1024**2 if sys.platform == "darwin" else 1024), 2)

    with timed("save"):
        knowledge._save(path, sample)
    size = output["bytes"] = path.stat().st_size
    if size > intake.MAX_BYTES:
        try:
            intake.source_bytes(path)
        except RequestError as exc:
            if str(exc) != "unsupported_file":
                raise
        else:
            raise RuntimeError("原件读取不再受原有文件上限保护")
        output["exceeds_upload_limit"] = True
    with timed("dates"):
        dates = knowledge._date_snapshot(root, path)
        if not dates or sum(len(topic["events"]) for topic in dates["topics"].values()) != events:
            raise RuntimeError("日期投影漏掉事件")
        if any("quote" in event for topic in dates["topics"].values() for event in topic["events"]):
            raise RuntimeError("日期投影仍持有原文")
        del dates
    with timed("full"):
        loaded = ledger_io.read(path)
        if loaded != sample:
            raise RuntimeError("完整重读与写入前的合成账本不一致")
    identity = path.stat()
    with timed("replay"):
        knowledge._save(path, loaded)
    if (identity.st_ino, identity.st_mtime_ns) != (path.stat().st_ino, path.stat().st_mtime_ns):
        raise RuntimeError("重放替换了未修改的账本")
    del loaded
    if verify_standard:
        with timed("stdlib_json_load"):
            with path.open(encoding="utf-8") as stream:
                if json.load(stream) != sample:
                    raise RuntimeError("通用 JSON 读取与实际数据不一致")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=50000)
    parser.add_argument("--topics", type=int, default=50)
    parser.add_argument("--verify-standard", action="store_true", help="另外用标准库整库解码，需更多内存")
    parser.add_argument("--check", action="store_true", help="确认样本超过原件大小上限且可完整重读")
    args = parser.parse_args()
    if not 1 <= args.topics <= args.events:
        parser.error("母题数须为正且不超过事件数")
    with TemporaryDirectory(prefix="afr-ledger-") as temp:
        result = measure(Path(temp).resolve(), args.topics, args.events, args.verify_standard)
    print(json.dumps(result, indent=2))
    if args.check and not result.get("exceeds_upload_limit"):
        raise SystemExit("样本尚未超过原件大小上限，请增加事件条数")


if __name__ == "__main__":
    main()
