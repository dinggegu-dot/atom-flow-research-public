"""在真实 CLI 子进程上测环回 HTTP。不接受已有 Vault，只使用临时的合成签发数据。"""
import argparse
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import math
from pathlib import Path
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode, urlsplit


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from scripts.benchmark_lowload import build_fixture, isolated_environment
from afr_agent import columns
from afr_agent.reading_store import BOOKS, reader


@contextmanager
def serve(vault):
    """启动零模型 CLI，退出时仅给本次实例发正常中断信号。"""
    cmd = [sys.executable, "-B", "-m", "afr_agent", "workbench", "--vault", str(vault), "--port", "0"]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, cwd=REPO) as proc:
        print(f"合成阅读台 PID {proc.pid}", file=sys.stderr, flush=True)
        try:
            address = json.loads(proc.stdout.readline())
            if not address.get("ok") or not address["url"].startswith("http://127.0.0.1:"):
                raise RuntimeError("阅读台未启动")
            yield address["url"], proc.pid
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
            status = proc.wait(timeout=20)
            print(f"合成阅读台 PID {proc.pid} 已退出，状态 {status}", file=sys.stderr)
            if status not in (0, 130, -signal.SIGINT):
                raise RuntimeError("阅读台异常退出")


def fetch(url, path, data=None):
    port = urlsplit(url).port
    headers = {"Origin": url, "Content-Type": "application/json", "X-AFR-Local": "1"}
    t = time.perf_counter_ns()
    with closing(HTTPConnection("127.0.0.1", port, timeout=15)) as client:
        client.request("GET" if data is None else "POST", "/api/" + path,
                       json.dumps(data).encode() if data is not None else None, headers)
        response = client.getresponse()
        body = response.read()
    elapsed = (time.perf_counter_ns() - t) / 1e6
    if response.status != 200:
        raise RuntimeError(f"测试路由未返回 200，状态为 {response.status}")
    return elapsed, len(body), json.loads(body)


def latency(values):
    return {"rounds": len(values), "p50_ms": round(statistics.median(values), 3),
            "p95_ms": round(sorted(values)[math.ceil(len(values) * .95) - 1], 3), "max_ms": round(max(values), 3)}


def rss(pid):
    # macOS 与 Linux 上 ps 的 rss 均以 KiB 为单位。单列服务进程，不含造数器和浏览器。
    return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)]))


def measure(vault, rounds):
    with reader(vault, BOOKS) as db:
        cid, count = db.execute("SELECT clause_id,count(*) n FROM source_items GROUP BY clause_id ORDER BY n DESC LIMIT 1").fetchone()
    report = {"deepest_clause": cid, "items": count}
    with serve(vault) as (url, pid):
        report["rss_start_kib"] = rss(pid)
        for name, path in [("bootstrap", "bootstrap"), ("depth", "clauses/" + cid + "/depth"),
                           ("search", "search?" + urlencode({"q": "虚构厂商"})),
                           ("unique_search", "search?" + urlencode({"q": "样本000001"}))]:
            first, size, payload = fetch(url, path)
            if name == "depth" and not payload["events"] or name.endswith("search") and not payload["items"]:
                raise RuntimeError("基准未命中真实数据")
            times = [fetch(url, path)[0] for _ in range(rounds)]
            report[name] = {**latency(times), "first_ms": round(first, 3), "bytes": size}
        report["rss_read_kib"] = rss(pid)
        for name, query in [("targeted", "虚构厂商023"), ("all", "虚构厂商")]:
            note = fetch(url, "notes", {"title": query})[2]
            path = "suspense/" + note["note_id"] + "/deep-dive"
            first, size, hits = fetch(url, path, {})
            times = [fetch(url, path, {})[0] for _ in range(min(10, rounds))]
            report[name] = {**latency(times), "articles": hits["articles"], "rows": hits["total"],
                            "first_ms": round(first, 3), "bytes": size}
        report["rss_after_dossiers_kib"] = rss(pid)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--articles", type=int, default=500)
    parser.add_argument("--rounds", type=int, default=30)
    args = parser.parse_args()
    if min(args.articles, args.rounds) < 1:
        parser.error("文章数与轮数均须大于零")
    with tempfile.TemporaryDirectory(prefix="afr-bench-") as temp:
        root = Path(temp).resolve()
        with isolated_environment(root):
            fixture = build_fixture(root, article_count=args.articles)
            receipt = columns.sync_columns(fixture.vault)
            report = {"coverage": receipt, **measure(fixture.vault, args.rounds)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not (receipt["events"] == receipt["L1"] + receipt["L2"] == 4 * args.articles
            and report["bootstrap"]["bytes"] < 200000 and report["all"]["articles"] == args.articles
            and max(report[k]["p95_ms"] for k in ("search", "unique_search", "depth")) < 30
            and max(report[k]["p95_ms"] for k in ("targeted", "all")) < 100):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
