#!/usr/bin/env python3
"""用独立的合成 Vault 对照 AFR 的空闲轮询与单篇签发增量刷新。

python -B scripts/benchmark_lowload.py --source-root <源码根目录> --rounds 20
默认保留已签发文件在投放目录，与原生收录后的状态一致。
加 --inbox-layout empty 可复测已清空投放目录的状态。全部输出为 JSON。
阶段四可直接导入 build_fixture，为 HTTP 实测准备同口径的大库。
"""

from __future__ import annotations

import argparse
from builtins import open as builtin_open
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from urllib.parse import unquote, urlsplit
from unittest.mock import patch


EVENTS_PER_ARTICLE = 4
SOURCE_DAY = date(2025, 1, 1)
TOPICS = (
    ("算力机柜", "computing"), ("先进封装", "semiconductors"),
    ("工业问答", "ai-application"), ("工业相机", "robot-investment"),
    ("精密丝杠", "robot-components"), ("物流搬运", "robot-deployment"),
    ("发酵反应器", "emerging-industry"), ("储能电池", "resources"),
    ("短久期债券", "money-credit"), ("区域电价", "assets-market"),
    ("园区改造", "public-finance"), ("跨境运价", "trade-policy"),
)
ASPECTS = ("模组验证", "交付进度", "投入约束", "连续运行", "后续排期")
STAGES = (("样件", "L2", "F"), ("定点", "L4", "O"), ("量产", "L5", "E"), ("交付", "L5", "C"))


@dataclass
class Fixture:
    """输入与库分离。folders 的键是相对 Vault 的已签发文章目录。"""

    root: Path
    vault: Path
    inbox: Path
    folders: dict[str, str] = field(default_factory=dict)

    @property
    def versions(self):
        return frozenset(self.folders.values())


def select_source(source_root):
    """每个 Python 进程只加载一套引擎，避免复用模块缓存污染对照。"""
    root = Path(source_root).resolve(strict=True)
    package = root / "afr_agent"
    if not (package / "__init__.py").is_file():
        raise ValueError("源码根目录缺少 afr_agent")
    existing = sys.modules.get("afr_agent")
    if existing is not None and Path(existing.__file__).resolve().parent != package:
        raise ValueError("请使用新的 Python 进程测量另一套源码")
    sys.path.insert(0, str(root))
    return root


@contextmanager
def isolated_environment(root):
    """用本次生成目录替换外部词表、金融上下文和模型配置入口。"""
    updates = {
        "AFR_SHARED_TAXONOMY_PATH": str(root / "synthetic-taxonomy.json"),
        "AFR_FINANCE_DATA_DIR": str(root / "synthetic-finance"),
        "AFR_MODEL_CONFIG": "",
        "AFR_RUNTIME": "",
        "AFR_MODEL": "",
        "AFR_EFFORT": "",
        "AFR_CODEX_MODEL": "",
        "AFR_CODEX_REASONING_EFFORT": "",
    }
    with patch.dict(os.environ, updates):
        yield


def _unexpected_model(*args, **kwargs):
    raise AssertionError("合成基准期间请求了真实模型")


def _article(index):
    """每篇四张篇内论述卡，分别绑定独立的公司、事实与原文段落。"""
    day = (SOURCE_DAY + timedelta(days=index % 365)).isoformat()
    title = f"合成资料 {index:05d} 虚构企业分项调查 {day}"
    paragraphs = [f"# {title}"]
    groups, atoms = [], []
    for offset in range(EVENTS_PER_ARTICLE):
        ordinal = (index - 1) * EVENTS_PER_ARTICLE + offset
        product, category = TOPICS[(ordinal // len(ASPECTS)) % len(TOPICS)]
        aspect = ASPECTS[ordinal % len(ASPECTS)]
        stage, level, pfboec = STAGES[(index + offset) % len(STAGES)]
        company = f"虚构厂商{ordinal % 137 + 1:03d}"
        origin = f"合成调查小组{ordinal % 43 + 1:02d}"
        tag = f"样本{ordinal + 1:06d}"
        accepted, total = 12 + ordinal % 33, 55 + ordinal % 45
        claim = f"{company}在{tag}的{product}{aspect}达到{stage}阶段"
        quote = f"{company}的{product}{tag}完成{accepted}次合格试验，共执行{total}次。"
        context = "每次试验使用相同的环境温度与额定负荷，温度越界的批次未进入这一统计。"
        boundary = "替代材料批次尚须独立重复试验，当前数据仅涵盖同一产线。"
        start = 1 if offset == 0 else len(paragraphs) + 1
        paragraphs.extend((f"## {product}{aspect}", quote + context, boundary))
        number = len(paragraphs) - 1
        groups.append({
            "start": start, "end": len(paragraphs), "title": f"{product}{aspect}{tag}",
            "branch": product, "summary": quote + boundary, "argument": context + boundary,
            "viewpoints": [{
                "kind": "reported_fact", "judgment": claim, "speaker": origin,
                "grounds": [quote, context], "conditions": [boundary], "entities": [product, company],
                "event_date": day, "stage": stage, "chain_node": f"{level}_合成试验_{product}",
                "company_claims": [{
                    "company": company, "product": product, "stage": level, "pfboec": pfboec,
                    "claim": claim,
                }],
                "evidence": [{"number": number, "quote": quote}],
            }],
        })
        atoms.append({
            "product": product, "category": category, "aspect": aspect, "topic_id": offset + 1,
            "short_title": product + aspect, "evidence_number": number, "headline": claim,
            "claim": claim, "quote": quote, "origin": origin, "date": day, "stage": stage,
            "kind": "事实", "independence": "独立", "supersedes": "",
            "context": context, "estimate": f"合格率口径为 {accepted} / {total}。",
            "to_verify": boundary,
        })
    return title, "\n\n".join(paragraphs) + "\n", groups, atoms


def _compile_events(vault, documents):
    from afr_agent import anchor_views, knowledge, semantic

    updates = {}
    for sha, (title, _, atoms) in documents.items():
        plan = semantic.reviewed_plan(vault, sha)
        viewpoints = {item["topic_id"]: item["id"] for item in semantic.article_viewpoints(plan)}
        for atom in atoms:
            product, aspect = atom["product"], atom["aspect"]
            key = knowledge._topic_id(product, aspect)
            topic = updates.setdefault(key, {
                "object": product, "dimension": aspect, "category": atom["category"], "tier": "anchor",
                "short_title": atom["short_title"], "overview": f"按批次保留{product}{aspect}的合格数和样本量。",
                "main_judgment": f"{product}{aspect}的试验进展按口径可比的记录排期。",
                "events": [],
            })
            event = {key: value for key, value in atom.items()
                     if key not in {"product", "aspect", "category", "short_title"}}
            card, number = event["topic_id"], event["evidence_number"]
            event.update(sha256=sha, viewpoint_id=viewpoints[card])
            pointers = {(sha, card, number): (title, event["quote"], {viewpoints[card]: [event["quote"]]})}
            topic["events"].append(knowledge._validated_event(event, pointers, {}))

    state = {"contract": knowledge.CONTRACT, "view_mode": anchor_views.VIEW_MODE,
             "topics": {}, "projections": {}, "batches": {}}
    _, count, event_ids, _ = knowledge._apply(vault, state, updates, frozenset(documents))
    expected = len(documents) * EVENTS_PER_ARTICLE
    if count != expected or len(set(event_ids)) != expected:
        raise RuntimeError(f"期望 {expected} 条已审事件，实得 {count}")
    ledger = vault / knowledge.STATE / "ledger.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    knowledge._save(ledger, state)
    if protected := knowledge.refresh_views(vault):
        raise RuntimeError(f"合成知识投影有保护冲突 {protected}")
    return count


def _append_signed(fixture, first, count):
    from afr_agent import intake, runtime, semantic, workflow

    samples = {}
    for index in range(first, first + count):
        title, text, groups, atoms = _article(index)
        original = fixture.inbox / f"{title}.md"
        original.write_text(text, encoding="utf-8")
        stamp = datetime.combine(SOURCE_DAY + timedelta(days=index % 365), datetime.min.time(), timezone.utc).timestamp()
        os.utime(original, (stamp, stamp))
        samples[intake.digest(text.encode())] = (title, groups, atoms)
    intake_result = intake.scan(fixture.vault, fixture.inbox)
    if intake_result["errors"] or {item["sha256"] for item in intake_result["added"]} != set(samples):
        raise RuntimeError(f"合成收录数量或状态不符 {intake_result['errors']}")

    # 临时 0600 许可只用于通过签发契约。两种真实运行时在合成阶段都被替换。
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=fixture.root) as policy:
        json.dump({"destination": "OpenAI Codex", "sha256": sorted(samples)}, policy)
        policy.flush()
        for sha, (_, groups, _) in samples.items():
            with patch.object(semantic.codex, "run_structured",
                              side_effect=[{"groups": groups}, {"passed": True, "issues": []}]), \
                    patch.object(runtime.antigravity, "run_structured", side_effect=_unexpected_model):
                result = semantic.process(fixture.vault, sha, Path(policy.name))
            if result.get("state") != "published" or result.get("review") != "passed":
                raise RuntimeError("合成文章未通过签发")
            fixture.folders[Path(result["board"]).parent.as_posix()] = sha

    # 校读、签发和投影经原入口。此处填充等同监听成功回执的 ready 阶段，
    # 让调用方分别量度空闲轮询和刷新，避免新稿准备阶段提前刷新索引。
    by_sha = {sha: folder for folder, sha in fixture.folders.items()}
    admitted = int(datetime.combine(SOURCE_DAY, datetime.min.time(), timezone.utc).timestamp())
    with closing(workflow.database(fixture.vault)) as db, db:
        db.executemany(
            "INSERT INTO workflow(sha256,folder,admitted,phase,deferred,question_count) VALUES(?,?,?,'ready',?,0)",
            ((sha, by_sha[sha], admitted, json.dumps(list(range(1, 1 + EVENTS_PER_ARTICLE)))) for sha in samples),
        )
        for sha in samples:
            db.execute("INSERT INTO workflow_events(scope,kind,at) VALUES(?,'article_signed',?)", (sha, admitted))
    return samples


def build_fixture(root, *, article_count=500):
    """使用新建的空目录生成夹具，返回包含 vault、inbox 与版本集合的 Fixture。

    复用真实收录、签发、知识记录校验、主题投影及首轮出箱刷新。
    研读和独立校读返回确定性的合成结果。生成耗时不参与基准。
    HTTP 压测可在此返回后用同一个 Vault 执行所测版本的专栏同步。
    """
    from afr_agent import domain_index, runtime, workflow

    if article_count < 1:
        raise ValueError("文章数至少为 1")
    root = Path(root).resolve(strict=True)
    if not root.is_dir() or any(root.iterdir()):
        raise ValueError("夹具只能写入已创建的空目录")
    fixture = Fixture(root, root / "Synthetic-Vault", root / "Synthetic-Inbox")
    fixture.vault.mkdir()
    fixture.inbox.mkdir()
    (fixture.vault / workflow.CONTROL_QUEUE_DIR).mkdir(parents=True)
    with isolated_environment(root):
        domain_index.initialize(fixture.vault)
        documents = _append_signed(fixture, 1, article_count)
        _compile_events(fixture.vault, documents)
        with patch.object(runtime.codex, "run_structured", side_effect=_unexpected_model), \
                patch.object(runtime.antigravity, "run_structured", side_effect=_unexpected_model), \
                workflow.watcher_lock(fixture.vault), \
                workflow.WatchJobs(article_workers=2, knowledge_workers=1) as jobs:
            _run_idle_cycle(fixture, jobs)
        _check_index(fixture.vault, article_count, article_count * EVENTS_PER_ARTICLE)
    return fixture


def _check_index(vault, articles, events):
    from afr_agent import fast_index, storage

    with closing(storage.connect(vault / fast_index.INDEX_PATH, readonly=True)) as db:
        signed = db.execute("SELECT COUNT(*) FROM articles WHERE state='reviewed' AND is_legacy=0").fetchone()[0]
        viewpoints, distinct = db.execute("SELECT COUNT(*), COUNT(DISTINCT viewpoint_id) FROM viewpoints").fetchone()
        indexed_events = db.execute("SELECT SUM(json_array_length(events_json)) FROM topics_cache").fetchone()[0]
        company_claims = db.execute("SELECT SUM(json_array_length(company_claims_json)) FROM viewpoints").fetchone()[0]
    journal_modes = {}
    for relative in (fast_index.INDEX_PATH, ".afr/workflow.sqlite", ".afr/intake.sqlite"):
        with closing(storage.connect(vault / relative, readonly=True)) as db:
            journal_modes[Path(relative).name] = db.execute("PRAGMA journal_mode").fetchone()[0]
    if signed != articles or viewpoints != articles * EVENTS_PER_ARTICLE or distinct != viewpoints \
            or indexed_events != events or company_claims < viewpoints:
        raise RuntimeError(f"索引夹具数量不符 {(signed, viewpoints, distinct, indexed_events, company_claims)}")
    return {"signed_articles": signed, "viewpoints": viewpoints, "reviewed_events": indexed_events,
            "company_claims": company_claims, "journal_modes": journal_modes}


def _run_idle_cycle(fixture, jobs):
    from afr_agent import workflow

    start = time.perf_counter_ns()
    result = workflow.cycle(fixture.vault, fixture.inbox, settle_seconds=0,
                            preserve_original=True, knowledge_mode="curator", jobs=jobs)
    elapsed_ms = (time.perf_counter_ns() - start) / 1e6
    if result.get("errors") or result.get("warning") or result.get("collected") or result.get("settling"):
        raise RuntimeError(f"监听未处于稳定空闲状态 {result.get('errors') or result.get('warning')}")
    if jobs.articles or jobs._knowledge_lanes:
        raise RuntimeError("空闲周期出现意外待处理任务")
    # 旧版每轮可能发出空知识任务。等它退出后再启动下一轮，模拟轮询间隔，
    # 后台操作纳入 I/O 计数，不计进 cycle 本身的返回耗时。
    if jobs._knowledge is not None and jobs._knowledge.result(timeout=60) is not None:
        raise RuntimeError("空闲周期出现意外知识批次")
    return elapsed_ms


def _stats(samples):
    ordered = sorted(samples)
    return {
        "samples_ms": [round(value, 4) for value in samples],
        "p50_ms": round(statistics.median(samples), 4),
        "p95_ms": round(ordered[math.ceil(len(samples) * 0.95) - 1], 4),
        "max_ms": round(ordered[-1], 4),
    }


def _database_files(vault):
    """保留文件元数据和内容，用于比较最终 SQLite 状态及各页字节。"""
    state = {}
    for path in (vault / ".afr").glob("*.sqlite*"):
        info = path.stat()
        state[path.name] = ((info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns), path.read_bytes())
    return state


def _database_changes(before, after):
    changed = {}
    for name in sorted(before.keys() | after.keys()):
        old_meta, old_bytes = before.get(name, (None, b""))
        new_meta, new_bytes = after.get(name, (None, b""))
        if (old_meta, old_bytes) == (new_meta, new_bytes):
            continue
        info = {"present_before": old_meta is not None, "present_after": new_meta is not None,
                "bytes_before": len(old_bytes), "bytes_after": len(new_bytes),
                "metadata_changed": old_meta != new_meta, "contents_changed": old_bytes != new_bytes}
        contents = new_bytes or old_bytes
        if contents.startswith(b"SQLite format 3\x00"):
            page_size = int.from_bytes(contents[16:18], "big")
            if page_size == 1:
                page_size = 65536
            if page_size > 0:
                info["changed_main_db_pages"] = sum(
                    old_bytes[pos:pos + page_size] != new_bytes[pos:pos + page_size]
                    for pos in range(0, max(len(old_bytes), len(new_bytes)), page_size)
                )
        changed[name] = info
    return changed


def _caller_chain(frame):
    callers = []
    while frame is not None:
        name = frame.f_globals.get("__name__", "")
        if name.startswith("afr_agent."):
            callers.append(f"{name.removeprefix('afr_agent.')}.{frame.f_code.co_name}")
        frame = frame.f_back
    return " → ".join(reversed(callers)) or "(无 AFR 栈)"


class IOProbe:
    """记录 Python 层文件访问与 SQLite SQL 轨迹。SQLite 原生层由文件快照辅助核对。"""

    def __init__(self, fixture, *, new_sha=None):
        self.fixture = fixture
        self.new_sha = new_sha
        self.filesystem = Counter()
        self.archive_filesystem = Counter()
        self.json_files = Counter()
        self.json_callers = Counter()
        self.sql = {}

    def _vault_path(self, path):
        if path is None or isinstance(path, int):
            return ""
        name = os.fsdecode(path)
        prefix = str(self.fixture.vault) + os.sep
        if name.startswith(prefix):
            return name.removeprefix(prefix)
        return ""

    def _fs(self, operation, path):
        self.filesystem[operation] += 1
        relative = self._vault_path(path)
        if relative == "资料档案" or relative.startswith("资料档案/"):
            self.archive_filesystem[operation] += 1
        return relative

    def _article_sha(self, relative):
        if relative.startswith(".afr/analysis/"):
            sha = relative.split("/", 3)[2]
            if len(sha) == 64:
                return sha
        return self.fixture.folders.get(relative.rpartition("/")[0])

    def _opened(self, path, readable, frame):
        if isinstance(path, int):
            return
        relative = self._fs("open", path)
        if not readable or not relative.endswith(".json"):
            return
        sha = self._article_sha(relative)
        kind = "article" if sha else "global_ledger" if relative.endswith("/ledger.json") else "global_other"
        self.json_files[(kind, relative, sha)] += 1
        if sha:
            caller_file = relative.rsplit("/", 1)[-1]
            if caller_file.endswith("-reviewer.json") or caller_file.endswith("-repair_reviewer.json"):
                caller_file = "独立校读回执"
        else:
            caller_file = relative
        self.json_callers[(kind, caller_file, _caller_chain(frame))] += 1

    def _filesystem_wrapper(self, name):
        operation = getattr(os, name)

        def measured(path=".", *args, **kwargs):
            self._fs(name, path)
            return operation(path, *args, **kwargs)

        return measured

    def _stream_wrapper(self, opener):
        def measured(file, mode="r", *args, **kwargs):
            stream = opener(file, mode, *args, **kwargs)
            self._opened(file, "r" in mode or "+" in mode, sys._getframe(1))
            return stream

        return measured

    def _fd_wrapper(self):
        opener = os.open

        def measured(path, flags, *args, **kwargs):
            fd = opener(path, flags, *args, **kwargs)
            self._opened(path, flags & os.O_ACCMODE != os.O_WRONLY, sys._getframe(1))
            return fd

        return measured

    def _sql_wrapper(self):
        connect = sqlite3.connect

        def measured(database, *args, **kwargs):
            conn = connect(database, *args, **kwargs)
            name = os.fsdecode(database)
            if name.startswith("file:"):
                name = unquote(urlsplit(name).path)
            relative = self._vault_path(name)
            counts = self.sql.setdefault(relative or "<库外或内存>", Counter())
            counts["connections"] += 1
            changes = 0
            write_intent = False

            def trace(statement):
                nonlocal changes, write_intent
                words = statement.lstrip().split(None, 1)
                command = words[0].upper() if words else ""
                if command in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
                    counts["dml_attempts"] += 1
                    write_intent = True
                elif command in {"CREATE", "ALTER", "DROP"}:
                    counts["ddl_attempts"] += 1
                elif command in {"SELECT", "PRAGMA"}:
                    counts[command.lower()] += 1
                elif command == "BEGIN":
                    counts["begins"] += 1
                    write_intent = len(words) == 2 and words[1].upper() in {"IMMEDIATE", "EXCLUSIVE"}
                elif command in {"COMMIT", "ROLLBACK"}:
                    counts[command.lower()] += 1
                    if command == "COMMIT" and write_intent:
                        counts["write_intent_commits"] += 1
                        counts["changed_rows_at_commit"] += conn.total_changes - changes
                    changes = conn.total_changes
                    write_intent = False

            conn.set_trace_callback(trace)
            return conn

        return measured

    @contextmanager
    def record(self, *, sqlite_tracing=False):
        with ExitStack() as stack:
            for name in ("stat", "lstat", "fstat", "scandir", "listdir"):
                stack.enter_context(patch.object(os, name, self._filesystem_wrapper(name)))
            stack.enter_context(patch.object(os, "open", self._fd_wrapper()))
            stack.enter_context(patch.object(io, "open", self._stream_wrapper(io.open)))
            stack.enter_context(patch("builtins.open", self._stream_wrapper(builtin_open)))
            if sqlite_tracing:
                stack.enter_context(patch.object(sqlite3, "connect", self._sql_wrapper()))
            yield

    def json_summary(self):
        groups = {}
        for label in ("article", "new_article", "historical_article", "global_ledger", "global_other"):
            rows = [(path, sha, count) for (kind, path, sha), count in self.json_files.items()
                    if label == kind or (kind == "article" and (
                        (label == "new_article" and sha == self.new_sha)
                        or (label == "historical_article" and sha != self.new_sha)))]
            by_sha = Counter()
            for _, sha, count in rows:
                if sha:
                    by_sha[sha] += count
            opened = sum(count for _, _, count in rows)
            groups[label] = {"successful_read_opens": opened, "distinct_paths": len(rows),
                             "repeated_opens": opened - len(rows), "distinct_article_shas": len(by_sha),
                             "opens_per_sha_histogram": dict(sorted(Counter(by_sha.values()).items()))}
            if label in {"new_article", "global_ledger", "global_other"}:
                groups[label]["paths"] = {path: count for path, _, count in sorted(rows)}
        groups["callers"] = [
            {"kind": kind, "file": file, "afr_call_chain": call, "successful_read_opens": count}
            for (kind, file, call), count in sorted(self.json_callers.items())
        ]
        return groups

    def summary(self):
        return {"python_filesystem_calls": dict(self.filesystem),
                "archive_filesystem_calls_with_paths": dict(self.archive_filesystem),
                "sqlite_trace": {path: dict(counts) for path, counts in self.sql.items()},
                "json_reads": self.json_summary()}


def _measure_idle(fixture, rounds, probe_rounds):
    from afr_agent import workflow

    with workflow.watcher_lock(fixture.vault), workflow.WatchJobs(article_workers=2, knowledge_workers=1) as jobs:
        _run_idle_cycle(fixture, jobs)
        _run_idle_cycle(fixture, jobs)
        samples = [_run_idle_cycle(fixture, jobs) for _ in range(rounds)]
        probe = IOProbe(fixture)
        snapshots = [_database_files(fixture.vault)]
        changes = []
        for _ in range(probe_rounds):
            with probe.record(sqlite_tracing=True):
                _run_idle_cycle(fixture, jobs)
            snapshots.append(_database_files(fixture.vault))
            changes.append(_database_changes(snapshots[-2], snapshots[-1]))
            snapshots.pop(0)
    return {
        "latency": _stats(samples),
        "probe_rounds": probe_rounds,
        "sqlite_file_changes_per_probe_round": changes,
        "io_total": probe.summary(),
    }


def _delta(fixture, article_count, *, measure_opens):
    from afr_agent import fast_index

    previous = fixture.versions
    _append_signed(fixture, article_count + 1, 1)
    new_sha, = fixture.versions - previous
    probe = IOProbe(fixture, new_sha=new_sha)
    with ExitStack() as stack:
        if measure_opens:
            stack.enter_context(probe.record())
        started = time.perf_counter_ns()
        stamp = fast_index.refresh_all_outputs(fixture.vault)
        elapsed_ms = (time.perf_counter_ns() - started) / 1e6
    if stamp["signed_articles"] != article_count + 1 or stamp["index_cache_hit"]:
        raise RuntimeError("新增签发未触发真实索引增量")
    index = _check_index(fixture.vault, article_count + 1, article_count * EVENTS_PER_ARTICLE)
    result = {
        "elapsed_ms": round(elapsed_ms, 4),
        "engine_elapsed_ms": stamp["elapsed_ms"],
        "new_sha": new_sha,
        "after_refresh": index,
        "emitted": {key: stamp[key] for key in
                    ("logic_signals", "rotation_signals", "verifiable_claims", "tech_insights", "finance_events")},
    }
    if measure_opens:
        result["io"] = probe.summary()
    return result


def run_benchmark(root, article_count, rounds, probe_rounds, inbox_layout):
    from afr_agent import fast_index, runtime

    timed = build_fixture(root / "timed", article_count=article_count)
    if inbox_layout == "empty":
        for original in timed.inbox.iterdir():
            original.unlink()
    initial_index = _check_index(timed.vault, article_count, article_count * EVENTS_PER_ARTICLE)
    with isolated_environment(timed.root), \
            patch.object(runtime.codex, "run_structured", side_effect=_unexpected_model), \
            patch.object(runtime.antigravity, "run_structured", side_effect=_unexpected_model):
        idle = _measure_idle(timed, rounds, probe_rounds)

    # 对照副本在新增签发前建立。分别签发同一篇，确保两次刷新均经历同一增量。
    traced_root = shutil.copytree(timed.root, root / "traced")
    traced = Fixture(traced_root, traced_root / timed.vault.name, traced_root / timed.inbox.name, dict(timed.folders))
    # 两次签发及刷新使用同一个隔离词表路径，固定 fast-index 指纹口径。
    with isolated_environment(timed.root):
        # 副本有不同的库 inode。先刷新到与原夹具等价的稳定索引，避免
        # 在探针区间把换库后的冷恢复计入单篇签发增量。
        fast_index.refresh_all_outputs(traced.vault)
        if _check_index(traced.vault, article_count, article_count * EVENTS_PER_ARTICLE) != initial_index:
            raise RuntimeError("探针副本预热后与原夹具状态不一致")
        delta = _delta(timed, article_count, measure_opens=False)
        observed = _delta(traced, article_count, measure_opens=True)
    if any(delta[key] != observed[key] for key in ("new_sha", "after_refresh", "emitted")):
        raise RuntimeError("计时刷新和探针刷新结果不一致")
    delta["probe_elapsed_ms"] = observed["elapsed_ms"]
    delta["io"] = observed["io"]
    return {"fixture": {**initial_index, "inbox_layout": inbox_layout}, "idle": idle, "delta": delta}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="当前仓库或独立对照快照的源码根目录")
    parser.add_argument("--articles", type=int, default=500)
    parser.add_argument("--rounds", type=int, default=20, help="无探针计时轮数")
    parser.add_argument("--probe-rounds", type=int, default=3, help="单独记录 I/O 的空闲轮数")
    parser.add_argument("--inbox-layout", choices=("retained", "empty"), default="retained")
    parser.add_argument("--check", action="store_true", help="任一空闲轮达到 5 ms、出现归档扫盘、写页或额外 JSON 读取则失败")
    args = parser.parse_args()
    if min(args.articles, args.rounds, args.probe_rounds) < 1:
        parser.error("文章数和轮数必须为正整数")
    root = select_source(args.source_root)
    with tempfile.TemporaryDirectory(prefix="afr-lowload-") as directory:
        temporary = Path(directory).resolve()
        (temporary / "timed").mkdir()
        report = run_benchmark(temporary, args.articles, args.rounds, args.probe_rounds, args.inbox_layout)
    report["environment"] = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                             "system": platform.system(), "architecture": platform.machine()}
    report["source_files_sha256"] = {
        name: hashlib.sha256((root / "afr_agent" / name).read_bytes()).hexdigest()
        for name in ("workflow.py", "intake.py", "storage.py", "fast_index.py", "presentation.py", "semantic.py")
    }
    report["measurement_notes"] = {
        "latency": "预热后无探针实测。p95 使用最近秩。空闲耗时为 cycle 返回时长，不含后台空检查及轮询休眠。",
        "stat": "计数 Python os 调用，包括失败的 stat/lstat、无路径的 fstat。资料档案列仅统计可归属该目录的路径。",
        "sqlite": "记录 SQL 尝试、事务及持久文件元数据/字节差。变化页为前后字节不同的主库页，无法计量瞬态底层写入。",
        "json": "探针副本在签发前预热索引。计数成功以读方式打开的 Vault JSON，记录去重文件、重复打开、SHA 与调用链。",
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.check:
        idle = report["idle"]
        reads = report["delta"]["io"]["json_reads"]
        if (idle["latency"]["max_ms"] >= 5 or any(idle["sqlite_file_changes_per_probe_round"])
                or idle["io_total"]["archive_filesystem_calls_with_paths"] or idle["io_total"]["sqlite_trace"]
                or reads["new_article"]["successful_read_opens"] != 1
                or any(reads[name]["successful_read_opens"] for name in
                       ("historical_article", "global_ledger", "global_other"))):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
