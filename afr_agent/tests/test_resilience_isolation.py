"""隔离会话、精准诊断、熔断保护、分层退避与无中断热重排回归测试。"""
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock, Thread
import time
import unittest
from unittest.mock import patch

from afr_agent import antigravity, curator, dashboard, knowledge, workflow
from afr_agent.library import RequestError


FAKE_DIAG_AGY = r"""#!__PYTHON__
import json
import os
from pathlib import Path
import signal
import sys
import time

mode = __MODE__
record_path = __RECORD__
args = sys.argv[1:]
log_file = None
schema_file = None
for idx, item in enumerate(args):
    if item == "--log-file" and idx + 1 < len(args):
        log_file = Path(args[idx + 1])
    elif item == "--json-schema" and idx + 1 < len(args):
        schema_file = Path(args[idx + 1])

if "models" in args:
    if record_path:
        Path(record_path).write_text(json.dumps({
            "home": os.environ.get("HOME"),
            "xdg": os.environ.get("XDG_DATA_HOME"),
        }), encoding="utf-8")
    # 故意在隔离 HOME 下写会话文件，验证不会落入真实用户目录且随 staging 销毁。
    conv_dir = Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "conversations"
    conv_dir.mkdir(parents=True, exist_ok=True)
    (conv_dir / "ephemeral.pb").write_text("temp", encoding="utf-8")
    sys.stdout.write("gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n")
    sys.exit(0)

if mode == "network_pre_init":
    if log_file is not None:
        sample_home = "/" + "Users" + "/sample_user/private.pdf"
        log_file.write_text(
            f"E1208 19:40:01.123 123 rpc.go:42] dial tcp 1.2.3.4:443: unexpected EOF "
            f"url=https://secret.example.com/v1 token=secret123 {sample_home} 研报机密正文\n",
            encoding="utf-8",
        )
    sys.stderr.write("TLS handshake timeout: unexpected EOF\n")
    sys.exit(1)

if mode == "crash_sigbus":
    if log_file is not None:
        log_file.write_text(
            "F1208 21:00:01.000 999 mmap.go:10] fatal error: unexpected signal SIGBUS\n",
            encoding="utf-8",
        )
    os.kill(os.getpid(), signal.SIGBUS)

if mode == "slow_ok":
    delay = float(os.environ.get("FAKE_DIAG_DELAY", "0.18"))
    time.sleep(delay)

schema = json.loads(schema_file.read_text(encoding="utf-8")) if schema_file else {"type": "object"}
conv = "conv-resilience-1"
print(json.dumps({
    "event": "init",
    "conversation_id": conv,
    "init": {
        "cwd": os.getcwd(),
        "model": "gemini-4-hydrogen",
        "permission_mode": "strict",
        "json_schema": schema,
    },
}), flush=True)
_ = sys.stdin.read()

home = os.environ.get("HOME", "")
keychains_link = (Path(home) / "Library" / "Keychains").is_symlink()
# 写入临时 HOME 的会话痕迹，结束后必须被清空且不污染真实 HOME。
conv_dir = Path(home) / ".gemini" / "antigravity-cli" / "conversations"
conv_dir.mkdir(parents=True, exist_ok=True)
(conv_dir / f"{conv}.pb").write_text("ephemeral", encoding="utf-8")

print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv,
        "status": "SUCCESS",
        "structured_output": {
            "ok": True,
            "home": home,
            "keychains_link": keychains_link,
        },
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    },
}), flush=True)
"""


def _install_fake_agy(directory: Path, *, name="fake_agy", mode="ok", record_path=None) -> Path:
    program = directory / name
    source = (
        FAKE_DIAG_AGY
        .replace("__PYTHON__", sys.executable)
        .replace("__MODE__", repr(mode))
        .replace("__RECORD__", repr(str(record_path) if record_path else None))
    )
    program.write_text(source, encoding="utf-8")
    program.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return program


class ResilienceIsolationTests(unittest.TestCase):
    def setUp(self):
        antigravity._model_cache.clear()
        antigravity._auth_ok_at.clear()
        antigravity._active_calls = 0
        antigravity._last_launch_at = 0.0

    def test_ephemeral_isolated_home_and_seatbelt_blocks_global_cli_store(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            record_path = root / "models_record.json"
            program = _install_fake_agy(root, mode="ok", record_path=record_path)
            fake_owner = root / "owner_home"
            (fake_owner / "Library" / "Keychains").mkdir(parents=True)
            real_cli_dir = fake_owner / ".gemini" / "antigravity-cli" / "conversations"
            real_cli_dir.mkdir(parents=True)

            policy = antigravity._seatbelt(program, root / "staging")
            self.assertIn(".gemini/antigravity-cli", policy)
            self.assertIn(".gemini/antigravity", policy)

            env_patch = {
                "AFR_ANTIGRAVITY_EXECUTABLE": str(program),
                "AFR_ANTIGRAVITY_LAUNCH_STAGGER": "0",
            }
            with patch.dict(os.environ, env_patch, clear=False), \
                 patch.object(antigravity, "_owner_home", return_value=fake_owner), \
                 patch.object(antigravity, "_SANDBOX", Path("/usr/bin/true")), \
                 patch.object(sys, "platform", "linux"):
                # 强制不走真实 sandbox-exec（因 fake_agy 是 python 脚本），直接验证隔离 HOME 行为。
                models = antigravity.available_models(refresh=True)
                self.assertIn("gemini-4-hydrogen", models)
                recorded = json.loads(record_path.read_text(encoding="utf-8"))
                self.assertNotEqual(recorded["home"], str(fake_owner))
                self.assertIn("afr-antigravity-models-", recorded["home"])

                result = antigravity.run_structured(
                    "prompt",
                    {"text": "hello"},
                    {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                    model="gemini-4-hydrogen",
                    effort="high",
                )
                self.assertTrue(result["ok"])
                self.assertNotEqual(result["home"], str(fake_owner))
                self.assertIn("afr-antigravity-", result["home"])
                # 单次调用结束后临时目录必须已回收，真实用户目录零新增。
                self.assertFalse(Path(result["home"]).exists())
                self.assertEqual(list(real_cli_dir.iterdir()), [])

            # 单独验证 darwin 下会仅软链 Keychains。
            with patch.object(antigravity, "_owner_home", return_value=fake_owner), \
                 patch.object(sys, "platform", "darwin"):
                staging = root / "darwin_staging"
                staging.mkdir()
                iso_home = antigravity._prepare_isolated_home(staging)
                link = iso_home / "Library" / "Keychains"
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.resolve(), (fake_owner / "Library" / "Keychains").resolve())

    def test_network_and_crash_classification_with_scrubbed_detail(self):
        sample_path = "/" + "Users" + "/sample_user/docs/report.pdf"
        scrubbed = antigravity._scrub_diagnostic_text(
            f"dial https://api.internal.test/v1 Bearer eyJsecret999 token=abc123 "
            f"{sample_path} 研报核心结论"
        )
        self.assertIn("<url>", scrubbed)
        self.assertIn("<redacted>", scrubbed)
        self.assertIn("<home-path>", scrubbed)
        self.assertNotIn("secret999", scrubbed)
        self.assertNotIn("abc123", scrubbed)
        self.assertNotIn("sample_user", scrubbed)
        self.assertNotIn("机密", scrubbed)
        self.assertNotIn("研报", scrubbed)

        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            net_program = _install_fake_agy(root, name="fake_net", mode="network_pre_init")
            crash_program = _install_fake_agy(root, name="fake_crash", mode="crash_sigbus")
            fake_owner = root / "owner"
            fake_owner.mkdir()

            with patch.dict(os.environ, {
                "AFR_ANTIGRAVITY_EXECUTABLE": str(net_program),
                "AFR_ANTIGRAVITY_LAUNCH_STAGGER": "0",
            }, clear=False), \
                 patch.object(antigravity, "_owner_home", return_value=fake_owner), \
                 patch.object(sys, "platform", "linux"):
                with self.assertRaises(RequestError) as net_ctx:
                    antigravity.run_structured(
                        "prompt", {"text": "hello"}, {"type": "object"}, model="gemini-4-hydrogen", effort="high",
                    )
                self.assertEqual(str(net_ctx.exception), "antigravity_network")
                self.assertIsNotNone(net_ctx.exception.detail)
                self.assertIn("stage=init", net_ctx.exception.detail)
                self.assertNotIn("secret123", net_ctx.exception.detail)
                self.assertNotIn("研报", net_ctx.exception.detail)

            with patch.dict(os.environ, {
                "AFR_ANTIGRAVITY_EXECUTABLE": str(crash_program),
                "AFR_ANTIGRAVITY_LAUNCH_STAGGER": "0",
            }, clear=False), \
                 patch.object(antigravity, "_owner_home", return_value=fake_owner), \
                 patch.object(sys, "platform", "linux"):
                with self.assertRaises(RequestError) as crash_ctx:
                    antigravity.run_structured(
                        "prompt", {"text": "hello"}, {"type": "object"}, model="gemini-4-hydrogen", effort="high",
                    )
                self.assertEqual(str(crash_ctx.exception), "antigravity_crashed")
                self.assertIn("SIGBUS", crash_ctx.exception.detail)

    def test_concurrency_cap_and_launch_stagger_and_stopping(self):
        lock = Lock()
        active = 0
        peak = 0
        starts = []
        barrier = Barrier(4)

        def worker():
            nonlocal active, peak
            barrier.wait()
            with antigravity._concurrency_slot(timeout=5, stopping=None):
                with lock:
                    starts.append(time.monotonic())
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.12)
                with lock:
                    active -= 1

        with patch.dict(os.environ, {
            "AFR_ANTIGRAVITY_MAX_CONCURRENT": "2",
            "AFR_ANTIGRAVITY_LAUNCH_STAGGER": "0.06",
        }, clear=False):
            threads = [Thread(target=worker) for _ in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5)
            self.assertEqual(peak, 2)
            self.assertEqual(len(starts), 4)
            starts.sort()
            self.assertGreaterEqual(starts[1] - starts[0], 0.045)

        stop = Event()
        stop.set()
        with self.assertRaises(RequestError) as ctx:
            with antigravity._concurrency_slot(timeout=5, stopping=stop):
                pass
        self.assertEqual(str(ctx.exception), "local_only")

    def test_schema_migration_and_tiered_retry_and_circuit_breaker(self):
        with TemporaryDirectory() as temp:
            vault = Path(temp)
            state = vault / ".afr"
            state.mkdir()
            # 模拟缺少 detail 列的旧版 workflow_events 表，验证自动平滑迁移。
            raw = sqlite3.connect(state / "workflow.sqlite")
            raw.execute("""CREATE TABLE workflow_events (
                id INTEGER PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL,
                at REAL NOT NULL, error TEXT, retry_at INTEGER
            )""")
            raw.commit()
            raw.close()

            db = workflow.database(vault)
            self.addCleanup(db.close)
            cols = {row[1] for row in db.execute("PRAGMA table_info(workflow_events)")}
            self.assertIn("detail", cols)

            sha = "a" * 64
            with db:
                db.execute("INSERT INTO workflow(sha256,folder,admitted) VALUES(?,?,100)", (sha, "测试文章"))
            row = db.execute("SELECT * FROM workflow WHERE sha256=?", (sha,)).fetchone()
            err, detail = workflow.record_failure(
                db, row, RequestError("antigravity_network", detail="stage=init;rc=1;hint=EOF"),
            )
            self.assertEqual(err, "antigravity_network")
            self.assertIn("stage=init", detail)
            ev = db.execute("SELECT error, detail FROM workflow_events WHERE scope=? ORDER BY id DESC LIMIT 1", (sha,)).fetchone()
            self.assertEqual(ev["error"], "antigravity_network")
            self.assertIn("stage=init", ev["detail"])

        # 分层重试预算验证。
        self.assertEqual(workflow.retry_limit_for("antigravity_network"), workflow.TRANSIENT_RETRY_LIMIT)
        self.assertEqual(workflow.retry_limit_for("antigravity_crashed"), workflow.TRANSIENT_RETRY_LIMIT)
        self.assertEqual(workflow.retry_limit_for("invalid_viewpoints"), workflow.RETRY_LIMIT)

        # 熔断器状态机：连续 2 次基建失败 -> OPEN -> 冷却到期 HALF_OPEN 仅放 1 探路 -> 探路失败加倍冷却 -> 成功清零。
        breaker = workflow.RuntimeCircuitBreaker(threshold=2, base_cooldown=45, max_cooldown=300)
        self.assertTrue(breaker.allow_dispatch(active_count=0, now=100))
        self.assertFalse(breaker.record_failure("antigravity_network", now=100))
        self.assertIsNone(breaker.snapshot(now=100))
        self.assertTrue(breaker.record_failure("antigravity_network", now=105))
        self.assertEqual(breaker.snapshot(now=110)["state"], "open")
        self.assertFalse(breaker.allow_dispatch(active_count=0, now=120))
        # 冷却到期进入 half_open，只允许放行 1 个探路任务。
        self.assertEqual(breaker.snapshot(now=151)["state"], "half_open")
        self.assertTrue(breaker.allow_dispatch(active_count=0, now=151))
        breaker.mark_probe_dispatched()
        self.assertFalse(breaker.allow_dispatch(active_count=0, now=151))
        self.assertFalse(breaker.allow_dispatch(active_count=1, now=151))
        # 探路失败立即重新打开并翻倍冷却（90s）。
        self.assertTrue(breaker.record_failure("antigravity_network", now=160))
        self.assertEqual(breaker.open_until, 250)
        # 成功后彻底复位。
        breaker.record_success()
        self.assertIsNone(breaker.snapshot(now=251))
        self.assertTrue(breaker.allow_dispatch(active_count=0, now=251))
        # 认证失败 1 次即立即熔断。
        self.assertTrue(breaker.record_failure("antigravity_authentication", now=300))
        self.assertEqual(breaker.snapshot(now=301)["state"], "open")

    def test_live_hot_retry_control_queue_and_12char_scope(self):
        with TemporaryDirectory() as temp:
            vault = Path(temp)
            db = workflow.database(vault)
            self.addCleanup(db.close)
            sha_failed = "1" * 64
            sha_running = "2" * 64
            sha_human = "3" * 64
            scope_failed = "fe995446202f"
            scope_running = "d898db1499f6"
            with db:
                db.executemany(
                    "INSERT INTO workflow(sha256,folder,admitted,phase,error,attempts,next_at) VALUES(?,?,100,'admitted',?,3,999999)",
                    [
                        (sha_failed, "失败文章", "antigravity_failed"),
                        (sha_running, "运行中文章", "antigravity_network"),
                        (sha_human, "需人工文章", "review_requires_human"),
                    ],
                )
                db.executemany(
                    "INSERT INTO knowledge_batches(scope,state,error,attempts,next_at,result) VALUES(?,'pending','antigravity_failed',3,999999,'{}')",
                    [(scope_failed,), (scope_running,)],
                )

            # 在监听器持锁在线时调用 retry --all-failed：不报错，原子写入热控制队列。
            with workflow.watcher_lock(vault):
                queued = workflow.retry(vault, all_failed=True)
                self.assertEqual(queued["state"], "queued_live")
                self.assertTrue(queued["all_failed"])

            breaker = workflow.RuntimeCircuitBreaker(threshold=1, base_cooldown=60)
            breaker.record_failure("antigravity_network", now=100)
            self.assertIsNotNone(breaker.snapshot(now=110))

            consumed = workflow.drain_control_queue(
                vault, db,
                running_articles=frozenset({sha_running}),
                running_knowledge=frozenset({scope_running}),
                breaker=breaker,
            )
            self.assertEqual(consumed, 1)
            self.assertIsNone(breaker.snapshot(now=110))
            self.assertEqual(list((vault / ".afr/control-queue").glob("*.json")), [])

            rows = {r["sha256"]: dict(r) for r in db.execute("SELECT * FROM workflow")}
            self.assertIsNone(rows[sha_failed]["error"])
            self.assertEqual(rows[sha_failed]["attempts"], 0)
            self.assertEqual(rows[sha_running]["error"], "antigravity_network")
            self.assertEqual(rows[sha_human]["error"], "review_requires_human")

            kbs = {r["scope"]: dict(r) for r in db.execute("SELECT * FROM knowledge_batches")}
            self.assertIsNone(kbs[scope_failed]["error"])
            self.assertEqual(kbs[scope_failed]["attempts"], 0)
            self.assertEqual(kbs[scope_running]["error"], "antigravity_failed")

            # 离线按 12 位 hex scope 单独重排知识批次。
            res = workflow.retry(vault, scope=scope_running)
            self.assertEqual(res, {"scope": scope_running, "state": "queued"})
            kb_after = db.execute("SELECT error, attempts FROM knowledge_batches WHERE scope=?", (scope_running,)).fetchone()
            self.assertIsNone(kb_after["error"])
            self.assertEqual(kb_after["attempts"], 0)

    def test_dashboard_renders_circuit_breaker_and_unsupported_and_new_errors(self):
        with TemporaryDirectory() as temp:
            vault = Path(temp)
            db = workflow.database(vault)
            self.addCleanup(db.close)
            sha1, sha2 = "c" * 64, "d" * 64
            with db:
                db.execute(
                    "INSERT INTO workflow(sha256,folder,admitted,phase,error,attempts,next_at) "
                    "VALUES(?,'网络失败篇',100,'admitted','antigravity_network',6,0)",
                    (sha1,),
                )
                db.execute(
                    "INSERT INTO workflow(sha256,folder,admitted,phase,error,attempts,next_at) "
                    "VALUES(?,'进程崩溃篇',101,'admitted','antigravity_crashed',6,0)",
                    (sha2,),
                )
            dashboard.refresh(
                vault,
                circuit={"state": "open", "reason": "antigravity_network", "resume_at": int(time.time()) + 60, "trips": 1},
                unsupported=["2026数据模型.xls", "行业演示.pptx"],
            )
            text = (vault / dashboard.HOME).read_text(encoding="utf-8")
            self.assertIn("已熔断保护", text)
            self.assertIn("自动探路恢复", text)
            self.assertIn("网络或代理连接中断（Antigravity）", text)
            self.assertIn("Antigravity 进程异常退出", text)
            self.assertIn("暂不支持格式的文件已跳过", text)
            self.assertIn(".xls", text)
            self.assertIn(".pptx", text)

    def test_curator_evidence_links_repost_no_typeerror_and_strip_paths_and_exc_location(self):
        old_sha = "a" * 64
        new_sha = "b" * 64
        state = {
            "topics": {
                "k-testtopic00000000000001": {
                    "object": "测试对象",
                    "dimension": "测试维度",
                    "category": "tech_industry",
                    "main_judgment": "主判断",
                    "events": [
                        {
                            "id": "e-prior000000000000000001",
                            "sha256": old_sha,
                            "topic_id": 1,
                            "evidence_number": 1,
                            "date": "2026-12-01",
                            "stage": "其他",
                            "kind": "观点",
                            "origin": "机构甲",
                            "independence": "独立",
                            "claim": "原判断",
                            "supersedes": "",
                            "relation": "新增",
                            "related_event": "",
                            "evidence_links": [
                                {"sha256": old_sha, "relation": "佐证", "origin": "机构乙"},
                            ],
                        }
                    ],
                }
            }
        }
        catalog = curator._authorized_catalog(state, frozenset({old_sha, new_sha}))
        ev_links = catalog["k-testtopic00000000000001"]["recent_events"][0]["evidence_links"]
        self.assertIsInstance(ev_links, list)
        self.assertEqual(ev_links[0]["origin"], "机构乙")

        permitted = {ev["id"]: ev for ev in catalog["k-testtopic00000000000001"]["recent_events"]}
        pointers = {(new_sha, 1, 1): ("新研报", "这是完整引文用于佐证测试。")}
        raw_events = [
            {
                "sha256": new_sha,
                "topic_id": 1,
                "evidence_number": 1,
                "quote": "这是完整引文用于佐证测试。",
                "origin": "机构丙",
                "independence": "独立",
                "stage": "其他",
                "date": "2026-12-08",
                "kind": "观点",
                "claim": "独立佐证原判断",
                "supersedes": "",
                "relation": "佐证",
                "related_event": "e-prior000000000000000001",
                "ref": "",
            }
        ]
        resolved, issues = knowledge._related_events_isolated(raw_events, pointers, permitted, frozenset({new_sha}))
        self.assertEqual(issues, [])
        self.assertEqual(len(resolved), 1)

        stripped = curator._strip_vault_paths({
            "topic_id": "k-1",
            "note_path": "知识总结/a.md",
            "events": [{"id": "e-1", "source_path": "资料库/a/原文.md#^e1", "claim": "ok"}],
        })
        self.assertNotIn("note_path", stripped)
        self.assertNotIn("source_path", stripped["events"][0])
        self.assertEqual(stripped["events"][0]["claim"], "ok")

        try:
            raise TypeError("boom")
        except TypeError as exc:
            detail = workflow._exception_detail(exc)
        self.assertTrue(detail.startswith("TypeError@test_resilience_isolation.py:"))

    def test_rate_limit_tiered_backoff_and_effort_model_fallback_classification(self):
        self.assertEqual(workflow._retry_delay("antigravity_rate_limited", 1), 120)
        self.assertEqual(workflow._retry_delay("antigravity_rate_limited", 2), 240)
        self.assertEqual(workflow._retry_delay("antigravity_rate_limited", 3), 1200)
        self.assertEqual(workflow._retry_delay("antigravity_rate_limited", 6), 5400)
        self.assertEqual(
            antigravity._classify_failure(
                'invalid model selection (--model "gemini-4-hydrogen" --effort "high"): --effort is not supported for model "gemini-4-hydrogen"',
                stage="init",
            ),
            "antigravity_network",
        )

    def test_auth_keepalive_serializes_probes_and_recovers_expired_print_session(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            fake = root / "fake_agy"
            state_file = root / "auth_state.json"
            state_file.write_text(json.dumps({"refreshed": False, "model_calls": 0, "usage_calls": 0, "print_calls": 0}))
            script = (
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                f"state_path = Path({str(state_file)!r})\n"
                "st = json.loads(state_path.read_text())\n"
                "args = sys.argv[1:]\n"
                "if 'models' in args:\n"
                "    st['model_calls'] += 1\n"
                "    st['refreshed'] = True\n"
                "    state_path.write_text(json.dumps(st))\n"
                "    sys.stdout.write('gemini-4-hydrogen-medium\\tGemini 4 Hydrogen (Medium)\\n')\n"
                "    sys.exit(0)\n"
                "if 'usage' in args:\n"
                "    st['usage_calls'] += 1\n"
                "    st['refreshed'] = True\n"
                "    state_path.write_text(json.dumps(st))\n"
                "    sys.stdout.write('Gemini Models\\tFive Hour Limit Remaining\\t95%\\t2026-12-13\\n')\n"
                "    sys.exit(0)\n"
                "st['print_calls'] += 1\n"
                "if not st['refreshed']:\n"
                "    state_path.write_text(json.dumps(st))\n"
                "    print(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'authentication failed or timed out'}}), flush=True)\n"
                "    sys.exit(1)\n"
                "state_path.write_text(json.dumps(st))\n"
                "schema_file = args[args.index('--json-schema') + 1]\n"
                "schema = json.loads(Path(schema_file).read_text())\n"
                "print(json.dumps({'event': 'init', 'conversation_id': 'c1', 'init': {'cwd': os.getcwd(), 'model': 'gemini-4-hydrogen', 'permission_mode': 'strict', 'json_schema': schema}}), flush=True)\n"
                "_ = sys.stdin.readline()\n"
                "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': 'SUCCESS', 'structured_output': {'ok': True}}}), flush=True)\n"
            )
            fake.write_text(script, encoding="utf-8")
            fake.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)

            policy_default = antigravity._seatbelt(fake, root / "stage")
            policy_auth = antigravity._seatbelt(fake, root / "stage", allow_cli_auth_store=True)
            self.assertIn("antigravity-cli", policy_default)
            self.assertNotIn("antigravity-cli", policy_auth)
            self.assertIn('/usr/sbin/scutil', policy_default)

            # 1. 并发预热：4 个线程同时唤醒，只触发 1 次模型探测续签。
            barrier = Barrier(4)
            results = []
            with patch.dict(os.environ, {"AFR_ANTIGRAVITY_EXECUTABLE": str(fake), "AFR_ANTIGRAVITY_LAUNCH_STAGGER": "0"}), \
                 patch.object(antigravity, "_owner_home", return_value=root), \
                 patch.object(sys, "platform", "linux"):
                def probe():
                    barrier.wait()
                    results.append(antigravity.ensure_fresh_auth())
                threads = [Thread(target=probe) for _ in range(4)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=5)
                self.assertEqual(results, [True, True, True, True])
                st = json.loads(state_file.read_text())
                self.assertEqual(st["model_calls"], 1)

                # 2. 模拟令牌在 TTL 内过期导致首轮 --print 报 authentication failed or timed out：
                #    AntigravitySession 与 run_structured 均自动单飞续签并透明重试成功。
                st["refreshed"] = False
                state_file.write_text(json.dumps(st))
                res = antigravity.run_structured(
                    "prompt", {"text": "hi"}, {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
                    model="gemini-4-hydrogen", effort="medium",
                )
                self.assertTrue(res["ok"])
                st = json.loads(state_file.read_text())
                self.assertEqual(st["model_calls"], 2)
                self.assertEqual(st["print_calls"], 2)

                st["refreshed"] = False
                state_file.write_text(json.dumps(st))
                schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
                with antigravity.AntigravitySession(schema, model="gemini-4-hydrogen", effort="medium") as sess:
                    turn = sess.send_turn("hello")
                    self.assertTrue(turn["ok"])
                st = json.loads(state_file.read_text())
                self.assertEqual(st["model_calls"], 3)
                self.assertEqual(st["print_calls"], 4)

                # 3. 若底层账号彻底退出（models/usage 均失败），仍准确抛出 antigravity_authentication。
                antigravity._auth_ok_at.clear()
                fail_fake = root / "fail_agy"
                fail_fake.write_text(
                    f"#!{sys.executable}\nimport json, sys\n"
                    "if 'models' in sys.argv[1:] or 'usage' in sys.argv[1:]:\n    sys.exit(1)\n"
                    "print(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'authentication failed or timed out'}}), flush=True)\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                fail_fake.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
                with patch.dict(os.environ, {"AFR_ANTIGRAVITY_EXECUTABLE": str(fail_fake)}), \
                     self.assertRaises(RequestError) as ctx:
                    antigravity.run_structured("prompt", {"text": "hi"}, schema, model="gemini-4-hydrogen", effort="medium")
                self.assertEqual(str(ctx.exception), "antigravity_authentication")


if __name__ == "__main__":
    unittest.main()
