"""一次放入多篇不同的新材料，测量首次预览和整批收录。仅使用临时目录和本机模式。"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import platform
import resource
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

if __package__:
    from . import benchmark_lowload as bench
else:
    import benchmark_lowload as bench


class Output(io.TextIOBase):
    def __init__(self):
        self.emitted = 0
        self.last = None

    def write(self, text):
        self.emitted += len(text.encode("utf-8"))
        if text.strip().startswith("{"):
            self.last = json.loads(text)
        return len(text)


def run(root, count, summary=False, batch_size=None, *, busy_rounds=0):
    from afr_agent import __main__ as cli
    from afr_agent import workflow

    inbox, vault = root / "inbox", root / "vault"
    inbox.mkdir()
    vault.mkdir()
    sources = set()
    args = ["afr_agent", "watch", "--vault", str(vault), "--inbox", str(inbox),
            "--settle-seconds", "0", "--interval", "0.2", "--runtime", "codex"]
    if busy_rounds:
        workflow.seed_baseline(vault, inbox)
        policy = root / "synthetic-policy.json"
        policy.touch(mode=0o600)
        policy.write_text(json.dumps({"destination": "OpenAI Codex", "allow_new_articles": True}))
        args += ["--new-articles", "--approvals", str(policy), "--workers", "2"]
    for i in range(count):
        data = f"# 机柜试验记录第{i:05d}号\n\n本组试验温度为{i % 12 + 20}摄氏度，仅覆盖这一批样本。\n".encode()
        (inbox / f"试验-{i:05d}.md").write_bytes(data)
        sources.add(hashlib.sha256(data).hexdigest())
    if summary:
        args += ["--summary"]
    if batch_size is not None:
        args += ["--intake-batch-size", str(batch_size)]
    output = Output()
    normal_wait = workflow.WatchJobs.wait
    recorded = []
    samples = []
    resumed = None
    start = time.perf_counter()

    def hold_article(_vault, sha, approvals, **kwargs):
        if not busy_rounds or sha not in sources or not approvals.stopping.wait(timeout=180):
            raise AssertionError("模拟任务不在预期范围内")
        raise workflow.RequestError("local_only")

    def observe(jobs, seconds):
        nonlocal resumed
        if resumed is not None:
            samples.append((time.perf_counter() - resumed) * 1000)
            if len(jobs.articles) != min(2, count) or any(job.done() for job in jobs.articles):
                raise AssertionError("在途任务意外结束")
            if len(samples) == busy_rounds:
                raise KeyboardInterrupt
            resumed = time.perf_counter()
            return
        ms = round((time.perf_counter() - start) * 1000, 3)
        result = output.last
        if not result or any(result.get(key) for key in ("errors", "warning", "dashboard_error", "knowledge_view_error")):
            raise AssertionError("合成文件收录异常")
        if summary:
            rows = workflow.status(vault)["articles"] if not recorded or result["total"] == count else None
            if "articles" in result or (rows and result["total"] != len(rows)):
                raise AssertionError("监听摘要与实际队列不符")
            queued = result["total"]
        else:
            rows = result["articles"]
            queued = len(rows)
        if not recorded:
            folder = vault / rows[0]["folder"]
            if not (folder / "固定原文.md").is_file() or not (folder / "快速预览.md").is_file():
                raise AssertionError("首轮结束时预览不可读")
        recorded.append({"at_ms": ms, "queued": queued})
        if queued == count:
            if {row["sha256"] for row in rows} != sources or any(row["phase"] == "ready" for row in rows):
                raise AssertionError("投放版本与实际入队版本不一致或发生了未授权签发")
            if not busy_rounds:
                raise KeyboardInterrupt
            resumed = time.perf_counter()
            return
        if len(recorded) > count + 4:
            raise AssertionError("收录进度异常")
        normal_wait(jobs, seconds)

    with (
        patch.object(sys, "argv", args), redirect_stdout(output),
        patch.object(subprocess, "Popen", side_effect=AssertionError("本机收录不能调用外部程序")),
        patch.object(workflow, "process_article", new=hold_article),
        patch.object(workflow.WatchJobs, "wait", observe),
    ):
        status = cli.main()
    if status != 130 or not recorded or recorded[-1]["queued"] != count:
        raise AssertionError(f"watch 未完成，退出码 {status}")
    final = workflow.status(vault)
    if {row["sha256"] for row in final["articles"]} != sources:
        raise AssertionError("监听退出后队列不完整")
    for row in final["articles"]:
        if not (vault / row["folder"] / "快速预览.md").is_file():
            raise AssertionError("缺少预览")
    return {
        "new_distinct_markdown": count, "mode": "simulated_workers" if busy_rounds else "local_only",
        "busy_poll_ms_excluding_wait": bench._stats(samples) if samples else None,
        "settle_seconds": 0, "poll_seconds": 0.2,
        "ticks": len(recorded), "first_queue_size": recorded[0]["queued"],
        "first_readable_ms": recorded[0]["at_ms"], "all_readable_ms": recorded[-1]["at_ms"],
        "summary": summary, "batch_size_override": batch_size,
        "watch_output_bytes": output.emitted, "checkpoints": recorded,
        "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss /
                              (1024 ** 2 if sys.platform == "darwin" else 1024), 2),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--articles", type=int, default=200)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--summary", action="store_true", help="使用 watch --summary，仅测摘要日志")
    parser.add_argument("--busy-rounds", type=int, default=0, help="用两名模拟研读者占满并发，入队后单测在途轮询")
    parser.add_argument("--intake-batch-size", type=int, help="覆写连续监听每轮的收录上限")
    args = parser.parse_args()
    if args.articles < 1 or not 0 <= args.busy_rounds <= 1000:
        parser.error("文件数必须大于零，在途轮数须为 0–1000")
    bench.select_source(args.source_root)
    with TemporaryDirectory(prefix="afr-burst-") as temp, bench.isolated_environment(Path(temp)):
        report = run(Path(temp).resolve(), args.articles, args.summary, args.intake_batch_size,
                     busy_rounds=args.busy_rounds)
    print(json.dumps(dict(python=platform.python_version(), **report), ensure_ascii=False, indent=2))
    if args.check and args.articles > 32 and report["first_queue_size"] > 32:
        raise SystemExit("监听器未能提前交出首批文件")
    if args.check and args.intake_batch_size is not None:
        positions = [0, *(point["queued"] for point in report["checkpoints"])]
        if any(after - before > args.intake_batch_size for before, after in zip(positions, positions[1:])):
            raise SystemExit("单轮新增超过收录上限")


if __name__ == "__main__":
    main()
