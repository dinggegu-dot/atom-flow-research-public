#!/usr/bin/env python3
"""从空库与真实 watch 命令验收持续投放、默认退避、增量知识和重启。只替换模型响应。"""
import argparse
from collections import Counter, defaultdict
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock
import time
from unittest.mock import patch

from make_synthetic_vault import (
    FIXTURE_MODEL, FREE_NOTE, SOURCES, TOPICS, FixtureReplies, model_result,
    protect_handwriting, reject_external_call, require,
)
from afr_agent import __main__ as cli
from afr_agent import anchor_views, curator, domain_index, intake, knowledge, runtime, semantic, workflow


INITIAL = ("water", "cooling", "robot")
KEYS = (*INITIAL, "rotation", "support", "dispute")
LONG_TEXT = ("从同月的计量记录核对厂区清单。停产期间没有取水，"
             "纳入清单会改变平均值。换季后要重新核对参与统计的厂区范围。")
COOLING = knowledge._topic_id(TOPICS["cooling"].subject, TOPICS["cooling"].dimension)


class LiveTrial:
    def __init__(self, output):
        self.vault, self.inbox = output / "vault", output / "inbox"
        self.vault.mkdir()
        self.inbox.mkdir()
        workflow.seed_baseline(self.vault, self.inbox)
        self.replies = FixtureReplies(self.vault)
        state = knowledge._state(self.replies.ledger)
        state["view_mode"] = anchor_views.VIEW_MODE
        knowledge._save(self.replies.ledger, state)
        self.raw = {key: SOURCES[key].raw() for key in KEYS}
        self.raw["water"] += ("\n" + (LONG_TEXT * 16 + "\n\n") * 144).encode()
        self.sha = {key: intake.digest(data) for key, data in self.raw.items()}
        self.keys = {sha: key for key, sha in self.sha.items()}
        self.replies.by_sha.update({sha: SOURCES[key] for sha, key in self.keys.items()})
        self.index = None
        self.missing = output / "held-index.md"
        self.times, self.actions = defaultdict(dict), []
        self.calls, self.call_ms = Counter(), Counter()
        self.lock, self.release = Lock(), Event()
        self.notes = None
        self.retry_at = self.start = None
        self.finished = False
        self.polls = 0

    def now(self):
        return round((time.monotonic() - self.start) * 1000, 2) if self.start is not None else 0

    def put(self, key):
        target = self.inbox / f"{KEYS.index(key):02d}-{key}.md"
        self.times[key]["put"] = self.now()
        target.write_bytes(self.raw[key])

    def article(self, instructions, payload, schema):
        if schema == semantic.OUTLINE_SCHEMA:
            key, role = "water", "outline"
        else:
            evidence = payload["evidence"]
            texts = {part["text"] for part in evidence}
            match = next((k for k in KEYS if SOURCES[k].quote in texts), None)
            key = match or "water"
            role = "review" if schema == semantic.REVIEW_SCHEMA else "extract"
        start = self.now()
        with self.lock:
            self.calls[key, role] += 1
        try:
            if role == "outline":
                require(self.release.wait(65), "等待自动续跑超时")
                return model_result({"canonical_branches": [TOPICS["water"].dimension]})
            if match:
                result = self.replies.article(instructions, payload, schema)
            elif schema == semantic.REVIEW_SCHEMA:
                result = model_result({"passed": True, "issues": []})
            else:
                require(schema == semantic.EXTRACTION_SCHEMA and LONG_TEXT in evidence[0]["text"],
                        "无法辨认长文分区")
                result = model_result({"domain": SOURCES["water"].domain, "groups": [{
                    "start": evidence[0]["n"], "end": evidence[-1]["n"],
                    "title": "分厂名录与计量记录核对", "branch": TOPICS["water"].dimension,
                    "argument": LONG_TEXT, "summary": LONG_TEXT, "viewpoints": [],
                }]})
            if role == "review":
                with self.lock:
                    self.times[key]["reviewed"] = self.now()
            return result
        finally:
            with self.lock:
                self.call_ms[key, role] += self.now() - start

    def record(self, scope, kind, error, retry_at):
        if scope not in self.keys:
            self.actions.append({"stage": kind, "ms": self.now(), "error": error})
            require(kind != "knowledge_failed", f"合成知识调度出错 {error}")
            return
        key = self.keys[scope]
        row = self.times[key]
        if kind == "article_failed":
            require(key == "robot" and error == "codex_timeout" and not self.retry_at,
                    f"非预期返工 {key} {error}")
            self.retry_at = retry_at
        if kind == "article_started" and kind in row:
            require(key == "robot" and time.time() >= self.retry_at, "提前重跑或重复调度")
            kind = "auto_retry"
        require(kind not in row, f"重复事件 {key} {kind}")
        row[kind] = self.now()

    def check_index(self, key, folder):
        paths = semantic.publication_paths(self.vault, self.sha[key], folder)
        article = Path(paths["reading"]).parent
        root, domain, _ = article.parts
        text = domain_index.index_path(self.vault, domain, root).read_text(encoding="utf-8")
        for path in (paths["canvas"], paths["reading"], str(article / "固定原文.md")):
            require(text.count("[[" + path + "|") == 1 and (self.vault / path).is_file(),
                    f"{key} 的领域索引重复或不可读")
        require(json.loads((self.vault / paths["canvas"]).read_bytes())["nodes"], "白板没有正文")
        require(SOURCES[key].quote in (self.vault / article / "固定原文.md").read_text(encoding="utf-8"),
                "固定原文缺少引用段")
        self.times[key].setdefault("readable", self.now())

    def observe(self, jobs):
        self.polls += 1
        if self.start is None:
            self.start = time.monotonic()
            for key in INITIAL:
                self.put(key)
            return
        require(self.now() < 100_000, f"监听未收敛 {dict(self.times)} {self.actions}")
        current = workflow.status(self.vault)
        folders = {self.keys[a["sha256"]]: a["folder"] for a in current["articles"]}
        for key, folder in folders.items():
            row = self.times[key]
            if "article_indexed" in row and "readable" not in row:
                self.check_index(key, folder)
        if self.retry_at and "rotation" not in self.times:
            self.put("rotation")
        if self.missing.is_file() and "article_signed" in self.times["rotation"]:
            require("article_indexed" not in self.times["rotation"], "领域索引缺失却提前标为已可读")
            self.missing.rename(self.index)
            self.times["rotation"]["index_restored"] = self.now()
        if "readable" in self.times["robot"] and not self.release.is_set():
            require("readable" in self.times["cooling"] and "readable" in self.times["rotation"]
                    and any(row["sha256"] == self.sha["water"] for row in jobs.articles.values()),
                    "长文占用名额期间其他材料未能独立完成")
            self.times["water"]["released"] = self.now()
            self.release.set()
        if (len(folders) < 4 or any("readable" not in item for item in self.times.values())
                or jobs.articles or jobs._knowledge_lanes or jobs._knowledge is not None):
            return
        topics = knowledge._state(self.replies.ledger)["topics"]
        if len(topics) < 4 or current["knowledge_summary"]["state"] != "ready":
            return
        if self.notes is None:
            self.times["water"]["initial_knowledge"] = self.now()
            self.notes = protect_handwriting(
                self.vault, self.sha["cooling"], folders["cooling"], {COOLING: topics[COOLING]})
            self.put("support")
            return
        events = topics[COOLING]["events"]
        original, = (e for e in events if e["relation"] == "新增")
        if not original.get("evidence_links"):
            return
        require([link["sha256"] for link in original["evidence_links"]] == [self.sha["support"]],
                "佐证重复或未附到首条判断")
        if "dispute" not in self.times:
            self.times["support"]["knowledge"] = self.now()
            self.put("dispute")
            return
        if len(events) < 2:
            return
        dispute, = (e for e in events if e["relation"] == "分歧")
        require(dispute["related_event"] == original["id"] and dispute["sha256"] == self.sha["dispute"],
                "新分歧没有指向旧判断")
        self.times["dispute"]["knowledge"] = self.now()
        self.finished = True
        raise KeyboardInterrupt

    def watch(self, policy, *, replay=False):
        normal_event = workflow._event
        normal_schedule = workflow.WatchJobs.schedule_articles
        normal_wait = workflow.WatchJobs.wait
        normal_exit = workflow.WatchJobs.__exit__

        def finish(jobs, *exc):
            self.release.set()
            return normal_exit(jobs, *exc)

        def event(db, scope, kind, error=None, retry_at=None, detail=None):
            normal_event(db, scope, kind, error, retry_at, detail)
            if kind == "article_signed" and scope == self.sha["rotation"]:
                folder, = db.execute("SELECT folder FROM workflow WHERE sha256=?", (scope,)).fetchone()
                reading = semantic.publication_paths(self.vault, scope, folder)["reading"]
                root, domain, _ = Path(reading).parent.parts
                self.index = domain_index.index_path(self.vault, domain, root)
                self.index.rename(self.missing)
            self.record(scope, kind, error, retry_at)

        def schedule(jobs, vault, db, *args, **kwargs):
            for sha, in db.execute("SELECT sha256 FROM workflow"):
                self.times[self.keys[sha]].setdefault("admitted", self.now())
            return normal_schedule(jobs, vault, db, *args, **kwargs)

        def wait(jobs, seconds):
            try:
                self.observe(jobs)
            except BaseException:
                self.release.set()
                raise
            normal_wait(jobs, seconds)

        args = ["afr_agent", "watch", "--vault", str(self.vault), "--inbox", str(self.inbox),
                "--approvals", str(policy), "--new-articles", "--interval", "0.2", "--workers", "2",
                "--knowledge-workers", "1", "--runtime", "codex", "--model", FIXTURE_MODEL]
        if replay:
            args += ["--once", "--settle-seconds", "0"]
        output = StringIO()
        with (
            patch.object(sys, "argv", args), redirect_stdout(output),
            patch.object(workflow, "_event", event),
            patch.object(workflow.WatchJobs, "schedule_articles", schedule),
            patch.object(workflow.WatchJobs, "wait", wait),
            patch.object(workflow.WatchJobs, "__exit__", finish),
        ):
            status = cli.main()
        require(status == (0 if replay else 130) and self.finished, f"watch 意外退出 {output.getvalue()[-500:]}")
        for line in output.getvalue().splitlines():
            data = json.loads(line)
            require(not any(data.get(k) for k in ("errors", "warning", "unsupported",
                                                   "dashboard_error", "knowledge_view_error")),
                    f"监听发生错误 {data.get('errors')}")

    def verify(self):
        current = workflow.status(self.vault)
        require(len(current["articles"]) == len(KEYS), "重放后文章数量不符")
        for row in current["articles"]:
            key = self.keys[row["sha256"]]
            require(row["phase"] == "ready", f"{key} 未完成")
            self.check_index(key, row["folder"])
        note, board, manual = self.notes
        require(board.read_bytes() == manual and note.read_text(encoding="utf-8").endswith(FREE_NOTE + "\n"),
                "手改白板或自由笔记被覆盖")
        require(self.calls["water", "outline"] == 1 and self.calls["water", "extract"] >= 3, "长文未分区")
        require(self.calls["robot", "extract"] == self.calls["rotation", "extract"] == 1
                and self.calls["robot", "review"] == 2, "重试未复用初稿")
        retry = self.times["robot"]
        require(retry["article_failed"] < self.times["rotation"]["readable"] < retry["auto_retry"],
                "退避期间新稿未及时可读")
        for key, row in self.times.items():
            row["queue_ms"] = round(row["article_started"] - row["admitted"], 2)
            row["mock_calls"] = {role: n for (k, role), n in self.calls.items() if k == key}
            row["mock_ms"] = {role: round(ms, 2) for (k, role), ms in self.call_ms.items() if k == key}
        return {
            "clock": "monotonic, ms since first drop", "articles": self.times, "knowledge": self.actions,
            "polls": self.polls,
            "first_readable_ms": min(row["readable"] for row in self.times.values()),
            "initial_four_signed_ms": max(self.times[k]["article_signed"] for k in KEYS[:4]),
            "backoff_ms": round(retry["auto_retry"] - retry["article_failed"], 2),
            "long_chars": len(self.raw["water"].decode()), "real_model_calls": 0,
            "mock_knowledge_calls": {k: n for k, n in self.replies.calls.items() if k.startswith("knowledge")},
            "verified": ["inbox", "long_article", "index_recovery", "auto_retry", "support",
                         "dispute", "handwritten", "replay"],
        }


def run(output):
    output.mkdir(mode=0o700)
    with (
        TemporaryDirectory(dir=output) as temporary,
        patch.dict(os.environ, {"AFR_SHARED_TAXONOMY_PATH": str(output / "synthetic-taxonomy.json"),
                                "AFR_FINANCE_DATA_DIR": str(output / "synthetic-finance")}),
        patch.object(subprocess, "Popen", side_effect=reject_external_call),
    ):
        for name in ("AFR_RUNTIME", "AFR_MODEL_CONFIG"):
            os.environ.pop(name, None)
        trial = LiveTrial(output)
        policy = Path(temporary) / "approvals.json"
        policy.touch(mode=0o600)
        policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": list(trial.keys)}))
        with (
            patch.object(runtime.codex, "run_structured", trial.article),
            patch.object(curator, "run_structured", trial.replies.curate),
            patch.object(knowledge, "run_structured", reject_external_call),
            patch.object(runtime.antigravity, "run_structured", reject_external_call),
        ):
            trial.watch(policy)
            topics = knowledge._state(trial.replies.ledger)["topics"]
            before = trial.calls.copy(), trial.replies.calls.copy()
            (trial.inbox / "duplicate.md").write_bytes(trial.raw["cooling"])
            trial.watch(policy, replay=True)
            require((trial.calls, trial.replies.calls) == before and
                    knowledge._state(trial.replies.ledger)["topics"] == topics,
                    "重启复投后再次调用模型或重复写入知识")
            return trial.verify()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="指定新的合成测试目录")
    print(json.dumps(run(parser.parse_args().output.resolve()), ensure_ascii=False, indent=2))
