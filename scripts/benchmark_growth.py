"""测量持续投放时新增、复投、后台处理与首页刷新。全程使用合成资料。

python -B scripts/benchmark_growth.py --articles 500 --rounds 10 --check
python -B scripts/benchmark_growth.py --source-root /path/to/baseline --articles 500 --rounds 10
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import platform
import resource
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from unittest.mock import patch

if __package__:
    from . import benchmark_lowload as bench
else:
    import benchmark_lowload as bench


def _peak():
    size = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(size / (1024**2 if sys.platform == "darwin" else 1024), 2)


def _fixture(root, source, articles, separate):
    if not separate:
        return bench.build_fixture(root, article_count=articles)
    command = [sys.executable, "-B", str(Path(__file__).resolve()), "--source-root", str(source),
               "--prepare", str(root), "--articles", str(articles)]
    with subprocess.Popen(command) as child:
        print(f"合成资料生成进程 PID {child.pid}", file=sys.stderr, flush=True)
        status = child.wait()
        print(f"合成资料生成进程 PID {child.pid} 已退出，状态 {status}", file=sys.stderr, flush=True)
        if status:
            raise SystemExit(status)
    root = root.resolve()
    fixture = bench.Fixture(root, root / "Synthetic-Vault", root / "Synthetic-Inbox")
    path = fixture.vault / ".afr/workflow.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        fixture.folders = dict(db.execute("SELECT folder,sha256 FROM workflow WHERE phase='ready'"))
    if len(fixture.versions) != articles:
        raise RuntimeError("生成进程没有交付指定数量的签发稿")
    return fixture


def measure(fixture, *, rounds, copies, legacy=0, bound=False, rename_generic=False, interleaved=False, summary=False):
    from afr_agent import curator, dashboard, intake, knowledge, runtime, workflow

    vault, inbox = fixture.vault, fixture.inbox
    sample = next(inbox.glob("*.md")).read_bytes()
    for i in range(copies):
        name = f"2000年01月01日-{i + 1:05d}.md" if rename_generic else f"保留的同字节副本-{i:05d}.md"
        (inbox / name).write_bytes(sample)
    if legacy:
        imported = vault / "合成迁入"
        imported.mkdir()
        originals = []
        for i in range(legacy):
            file = imported / f"历史归档-{i:05d}.md"
            file.write_text(f"旧清单的合成原件 {i:05d}。")
            originals.append(file.relative_to(vault).as_posix())
        (vault / "资料导入清单.json").write_text(json.dumps([{"originals": originals}]))
    if bound:
        workflow.seed_baseline(vault, inbox)
    samples = defaultdict(list)
    counts = Counter()
    renames = 0
    lost_snapshots = 0
    policy = fixture.root / "synthetic-approval.json"
    policy.touch(mode=0o600)
    policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": []}))
    cache = {"cache": dashboard.DashboardCache()} if hasattr(dashboard, "DashboardCache") else {}

    def cycle():
        options = {"compact": True} if summary else {}
        return workflow.cycle(vault, inbox, policy, settle_seconds=0, preserve_original=True,
                              knowledge_mode="curator", jobs=jobs, new_articles=bound,
                              rename_generic=rename_generic, **options)

    def home():
        return dashboard.refresh_canvas(vault, **cache)

    def timed(label, fn=cycle, expected=0):
        nonlocal renames, lost_snapshots
        start = time.perf_counter_ns()
        result = fn()
        elapsed = (time.perf_counter_ns() - start) / 1e6
        if label in ("append", "after_append", "duplicate") and getattr(jobs, "inventory", False) is None:
            lost_snapshots += 1
        if (result.get("errors") or result.get("warning") or result.get("protected_paths")
                or result.get("settling") or result.get("collected", 0) != expected):
            raise RuntimeError(f"{label} 的工作流结果异常 {result!r}")
        if rename_generic and label in ("append", "probe_append"):
            if result.get("renamed") != 1:
                raise RuntimeError("本轮未实际触发一次日期改名")
            renames += 1
        samples[label].append(elapsed)
        return elapsed

    def append(i):
        text = f"# 合成投放样本 {i:05d}\n\n在同样的温度下，第 {i:05d} 批试验有 2 台设备达到标准。\n"
        path = inbox / (f"export-{i:05d}.md" if rename_generic else f"新增-{i:05d}.md")
        path.write_text(text)
        return text.encode()

    def counted(key, func):
        def wrapped(*args, **kwargs):
            counts[key] += 1
            return func(*args, **kwargs)
        return wrapped

    def filesystem_probe(fn):
        def measured(path, *args, **kwargs):
            if not isinstance(path, int) and str(path).endswith("/publication.json"):
                counts["publication_stats"] += 1
            counts["python_stat_or_lstat"] += 1
            return fn(path, *args, **kwargs)
        return measured

    def blocked(*args, **kwargs):
        started.set()
        if not release.wait(timeout=180):
            raise RuntimeError("模拟在途任务超时")
        raise workflow.RequestError("local_only")

    with ExitStack() as stack:
        for module in (runtime.codex, runtime.antigravity, knowledge, curator):
            stack.enter_context(patch.object(module, "run_structured", new=bench._unexpected_model))
        stack.enter_context(bench.isolated_environment(fixture.root))
        stack.enter_context(workflow.watcher_lock(vault))
        jobs = stack.enter_context(workflow.WatchJobs(article_workers=2, knowledge_workers=1))
        peaks = {"prepared": _peak()}
        timed("first_scan")
        peaks["first_scan"] = _peak()
        timed("first_dashboard", home)
        peaks["first_dashboard"] = _peak()
        for i in range(rounds):
            timed("idle")
            payload = append(i)
            elapsed = timed("append", expected=1)
            elapsed += timed("dashboard_after_append", home)
            samples["append_and_dashboard"].append(elapsed)
            timed("after_append")
            (inbox / f"复投-{i:05d}.md").write_bytes(payload)
            timed("duplicate")
        # 时间与工作量分开测。计数器不记录路径和正文。
        append(rounds)
        with ExitStack() as probe:
            counts["publication_stats"] = counts["python_stat_or_lstat"] = 0
            for name in ("stat", "lstat"):
                probe.enter_context(patch.object(os, name, new=filesystem_probe(getattr(os, name))))
            for module, name in ((intake, "initial_state"), (knowledge, "_projections"),
                                 (dashboard, "_signed_board"), (intake, "remember"),
                                 (knowledge, "_text_node")):
                counts[name] = 0
                probe.enter_context(patch.object(module, name, new=counted(name, getattr(module, name))))
            timed("probe_append", expected=1)
            timed("probe_dashboard", home)

        expected = len(fixture.versions) + rounds + 1
        with closing(workflow.database(vault)) as db:
            state = dict(db.execute("SELECT phase,count(*) FROM workflow GROUP BY phase"))
            originals = db.execute("SELECT count(*) FROM workflow WHERE phase='ready'").fetchone()[0]
        if sum(state.values()) != expected or originals != len(fixture.versions):
            raise RuntimeError("复投重复入队，或已签发状态改变")

        # 真实调度一项阻塞任务，替代耗时模型。开始后只计监听器反应，不含等待模型时间。
        started, release = Event(), Event()
        payload = "合成材料，模拟一篇仍在研读的文章。".encode()
        (inbox / "在途.md").write_bytes(payload)
        policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [intake.digest(payload)]}))
        with patch.object(workflow, "process_article", new=blocked):
            try:
                timed("dispatch", expected=1)
                if not started.wait(timeout=10):
                    raise RuntimeError("模拟任务未能被调度")
                for _ in range(rounds):
                    timed("in_flight")
                if interleaved:
                    # 第二个连接保持打开，每轮先提交事件，再测监听响应。写入耗时另计。
                    with closing(workflow.database(vault)) as peer:
                        for i in range(rounds + 1):
                            with peer:
                                workflow._event(peer, f"sample-{i}", "knowledge_finished")
                            if i < rounds:
                                timed("after_peer_commit")
                            else:
                                with patch.object(intake, "initial_state", new=counted(
                                        "old_articles_after_peer_commit", intake.initial_state)):
                                    timed("probe_peer_commit")
                        counts.setdefault("old_articles_after_peer_commit", 0)
            finally:
                release.set()

    peaks["all"] = _peak()
    return {
        "latency_ms": {label: bench._stats(values) for label, values in samples.items()},
        "append_probe_calls": dict(counts),
        "confirmed_renames_including_probe": renames,
        "lost_snapshots": lost_snapshots if hasattr(jobs, "inventory") else None,
        "workflow_before_dispatch": state,
        "cumulative_peak_rss_mib": peaks,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--articles", type=int, default=500)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--retained-copies", type=int, default=0,
                        help="额外保留的同字节文件，仅用于测量大目录，不能算作独立稿件")
    parser.add_argument("--legacy-originals", type=int, default=0, help="既有导入清单中的独立原件数")
    parser.add_argument("--bound", action="store_true", help="使用真实投放目录绑定与历史基线，仍不允许真实模型")
    parser.add_argument("--interleaved", action="store_true", help="在途轮询前由第二个连接提交知识事件")
    parser.add_argument("--summary", action="store_true", help="以持续监听的进度摘要模式测量")
    parser.add_argument("--separate-setup", action="store_true", help="另起进程造数，避免把造数峰值计入监听")
    parser.add_argument("--prepare", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--rename-generic", action="store_true", help="每轮使用无标题导出名并验证已改名，额外副本用日期名占位")
    parser.add_argument("--check", action="store_true", help="检测全库扫描、重画历史母题和重复入队")
    args = parser.parse_args()
    if min(args.articles, args.rounds) < 1 or min(args.retained_copies, args.legacy_originals) < 0:
        parser.error("文章数和轮数必须为正整数，副本数量不能为负")
    root = bench.select_source(args.source_root)
    if args.prepare:
        # build_fixture 只接受现有空目录。此分支不读取任意既有资料库。
        bench.build_fixture(args.prepare, article_count=args.articles)
        return
    with TemporaryDirectory(prefix="afr-growth-") as temp:
        fixture = _fixture(Path(temp), root, args.articles, args.separate_setup)
        report = measure(fixture, rounds=args.rounds, copies=args.retained_copies, legacy=args.legacy_originals,
                         bound=args.bound, rename_generic=args.rename_generic, interleaved=args.interleaved,
                         summary=args.summary)
    field = "peak_rss_mib_excluding_setup" if args.separate_setup else "peak_rss_mib_including_fixture"
    report[field] = report["cumulative_peak_rss_mib"]["all"]
    report["input"] = {"signed": args.articles, "events": args.articles * bench.EVENTS_PER_ARTICLE,
                       "additional_duplicate_files": args.retained_copies, "rounds": args.rounds,
                       "bound": args.bound, "rename_generic": args.rename_generic, "legacy": args.legacy_originals,
                       "interleaved": args.interleaved, "summary": args.summary, "separate_setup": args.separate_setup}
    report["measurement_notes"] = (
        "耗时不带探针，probe 单独运行。统计 Python os.stat/lstat（不含 DirEntry.stat 和系统内部调用）、"
        "导航回执元数据查询、卡片构造及部分处理函数的调用次数。"
    ) + ("峰值内存排除造数子进程。" if args.separate_setup else "峰值内存含夹具生成。")
    report["environment"] = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                             "system": platform.system(), "architecture": platform.machine()}
    report["source_files_sha256"] = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((root / "afr_agent").glob("*.py"))
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    counts = report["append_probe_calls"]
    if args.check and (report["lost_snapshots"] or counts["_projections"] or counts.get("old_articles_after_peer_commit", 0) > 2
                       or counts["initial_state"] > 8 or counts["remember"] > 40
                       or counts["_signed_board"] > 8 or counts["publication_stats"] > 64
                       or counts["_text_node"] > max(150, (args.articles + args.rounds) // 8 + 40)):
        raise SystemExit("单篇追加触发了过量的历史工作，请核对探针计数。")


if __name__ == "__main__":
    main()
