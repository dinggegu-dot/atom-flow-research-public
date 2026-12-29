"""同一批独立合成原件，测本机命令使用的检索函数和 MCP 文章工具。无真实模型。"""
import argparse
import hashlib
import inspect
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

if __package__:
    from . import benchmark_lowload as bench
else:
    import benchmark_lowload as bench


def measure(root, size, paragraphs, rounds, *, relocated=False):
    from afr_agent import intake, library, locations, mcp, presentation

    inbox, vault = root / "inbox", root / "vault"
    inbox.mkdir()
    vault.mkdir()
    needle = "专属批次Z472"
    expected = None
    for i in range(size):
        rows = [f"# 附录{i:05d}"] + [
            f"第{j + 1}条，样本{i:05d}取相同口径，运输时长为{j + 7}天。合成观测值不作为预测。"
            for j in range(paragraphs)]
        if i == size - 1:
            rows[-1] += needle
        payload = "\n\n".join(rows).encode()
        (inbox / f"{i:05d}.md").write_bytes(payload)
        if i == size - 1:
            expected = hashlib.sha256(payload).hexdigest()
    if relocated:
        # 重现旧式平铺档案的身份。只在造数时替换最初的目录布局，实际核验使用正常映射。
        with patch.object(locations, "archive_folder", side_effect=lambda _, name: f"资料档案/{name}"):
            receipts = intake.scan(vault, inbox)
    else:
        receipts = intake.scan(vault, inbox)
    ids = sorted(item["sha256"] for item in receipts["added"])
    if len(ids) != size or receipts["errors"]:
        raise RuntimeError("合成收录数量不符")
    if relocated:
        mapping = {}
        for i, receipt in enumerate(receipts["added"]):
            folder = receipt["folder"]
            target = f'资料档案/综合研究/重归档{i:05d} · {receipt["sha256"][:16]}'
            (vault / target).parent.mkdir(parents=True, exist_ok=True)
            (vault / folder).rename(vault / target)
            fixed = vault / target / "固定原文.md"
            fixed.write_text(locations.rewrite(fixed.read_text(), {folder: target}))
            mapping[folder] = target
        (vault / locations.MANIFEST).write_text(json.dumps({"version": 1, "folders": mapping}, ensure_ascii=False))
    policy = root / "approval.json"
    policy.touch(mode=0o600)
    policy.write_text(json.dumps(dict(destination="OpenAI Codex", sha256=ids)))
    tool = mcp.ResearchTools(vault, policy)
    samples = {}

    def timed(label, fn):
        readings = []
        for _ in range(rounds):
            start = time.perf_counter_ns()
            result = fn()
            readings.append((time.perf_counter_ns() - start) / 1e6)
        samples[label] = bench._stats(readings)
        return result

    found = timed("find_source", lambda: library.search(vault, needle, 10, "source"))
    hit, = found["hits"]
    read = timed("open_hit", lambda: library.read(vault, hit["ref"], hit["revision"]))
    if "path" in inspect.signature(library.read).parameters:
        direct = timed("open_hit_by_path",
                       lambda: library.read(vault, hit["ref"], hit["revision"], path=hit["path"]))
        if read != direct:
            raise RuntimeError("按路径回读与按固定标识回读不一致")
    if needle not in hit["excerpt"] or needle not in read["text"] or found["skipped_notes"]:
        raise RuntimeError("原文或段落内容与命中不符")
    response = timed("mcp_find_source", lambda: tool.call("search_articles", {"scope": "source", "query": needle}))
    match, = response["hits"]
    if (match["sha256"] != expected or needle not in match["matched_sources"][0]["snippet"]
            or response["searched_articles"] != size):
        raise RuntimeError("MCP 未返回最后一份材料中的原文")
    listing = timed("mcp_list_first", lambda: tool.call("list_articles", {}))
    original_reader = "source_digest" if hasattr(presentation, "source_digest") else "source_bytes"
    with patch.object(presentation, original_reader, wraps=getattr(presentation, original_reader)) as probe:
        page = tool.call("list_articles", {})
    first_reads = sum(Path(call.args[0]).name == "原件.md" for call in probe.call_args_list)
    if page != listing:
        raise RuntimeError("首页结果不稳定")
    seen, pages = [], 0
    start = time.perf_counter_ns()
    while True:
        seen.extend(item["sha256"] for item in page["articles"])
        pages += 1
        if not page.get("next"):
            break
        if pages >= size:
            raise RuntimeError("文章目录未收敛")
        page = tool.call("list_articles", page["next"])
    rest_ms = (time.perf_counter_ns() - start) / 1e6
    if ids != seen:
        raise RuntimeError("文章版本遗漏、次序改变或重复")
    return dict(articles=size, relocated=relocated, paragraphs=paragraphs, latency_ms=samples, pages=pages,
                first_count=len(listing["articles"]), first_reply_bytes=len(json.dumps(listing, ensure_ascii=False).encode()),
                confirmed_original_reads=first_reads, remaining_pages_ms=round(rest_ms, 3),
                source_hit=dict(revision=hit["revision"], line=hit["line"], sha256=expected))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--articles", type=int, default=500)
    parser.add_argument("--paragraphs", type=int, default=80)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--relocated", action="store_true", help="先通过归档映射更换合成材料的目录和标题")
    args = parser.parse_args()
    if min(args.articles, args.paragraphs, args.rounds) < 1 or args.articles > 10000:
        parser.error("正整数参数，最多 10,000 篇")
    bench.select_source(args.source_root)
    with TemporaryDirectory(prefix="afr-lookup-") as folder, bench.isolated_environment(Path(folder)):
        report = measure(Path(folder).resolve(), args.articles, args.paragraphs, args.rounds,
                         relocated=args.relocated)
    print(json.dumps(report, indent=2))
    if args.check and not report["first_count"] == min(args.articles, 50) == report["confirmed_original_reads"]:
        raise SystemExit("文章首页展开了过多原件或未核对原件")


if __name__ == "__main__":
    main()
