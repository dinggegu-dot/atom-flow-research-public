import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

from afr_agent import antigravity, codex, dashboard, intake, knowledge, mcp, runtime, semantic, workflow
from afr_agent.library import RequestError


FAKE_AGY_SCRIPT = r"""#!__PYTHON__
import json
import os
import sys
import time

mode = os.environ.get("FAKE_AGY_MODE", "ok")
args = sys.argv[1:]

if "models" in args:
    if mode == "auth_error":
        sys.stderr.write("authentication required\n")
        sys.exit(1)
    sys.stdout.write(
        "gemini-4-neon-medium\tGemini 4 Neon (Medium)\n"
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "claude-sonnet-5-5-thinking\tClaude Sonnet 5.5 Thinking\n"
    )
    sys.exit(0)

model = None
schema_path = None
for idx, item in enumerate(args):
    if item == "--model" and idx + 1 < len(args):
        model = args[idx + 1]
    elif item == "--json-schema" and idx + 1 < len(args):
        schema_path = args[idx + 1]

with open(schema_path, "r", encoding="utf-8") as fh:
    schema = json.load(fh)

if mode == "early_auth":
    print(json.dumps({"event": "result", "result": {"status": "ERROR", "error": "401 authentication required"}}), flush=True)
    sys.exit(1)

perm = "permissive" if mode == "bad_init" else "strict"
conv = "conv-test-1234"
print(json.dumps({
    "event": "init",
    "conversation_id": conv,
    "init": {"cwd": os.getcwd(), "model": model, "permission_mode": perm, "json_schema": schema},
}), flush=True)

raw_input = sys.stdin.read()
if mode == "hang":
    time.sleep(30)
    sys.exit(0)

if mode == "tool_call":
    print(json.dumps({
        "event": "step_update",
        "step_update": {"conversation_id": conv, "step_type": "tool_call", "tool_info": {"name": "read_file"}},
    }), flush=True)
    sys.exit(0)

print(json.dumps({
    "event": "step_update",
    "step_update": {"conversation_id": conv, "step_type": "user_input"},
}), flush=True)
print(json.dumps({
    "event": "step_update",
    "step_update": {"conversation_id": conv, "step_type": "agent_response"},
}), flush=True)

if mode == "rate_limit":
    print(json.dumps({
        "event": "result",
        "result": {"conversation_id": conv, "status": "ERROR", "error": "429 RESOURCE_EXHAUSTED rate limit"},
    }), flush=True)
    sys.exit(1)

if mode == "context_limit":
    print(json.dumps({
        "event": "result",
        "result": {"conversation_id": conv, "status": "ERROR", "error": "prompt is too long: maximum context length"},
    }), flush=True)
    sys.exit(1)

packet = json.loads(raw_input.splitlines()[0])
content_len = len(packet["message"]["content"])
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv,
        "status": "SUCCESS",
        "structured_output": {"ok": True, "received_chars": content_len, "model_seen": model},
        "usage": {
            "input_tokens": 1200,
            "output_tokens": 350,
            "cache_read_tokens": 400,
            "thinking_tokens": 180,
            "total_tokens": 1550,
        },
    },
}), flush=True)
"""


def _write_private_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    path.chmod(0o600)
    return path


def _make_fake_agy(directory, mode="ok"):
    script = directory / f"fake-agy-{mode}"
    body = FAKE_AGY_SCRIPT.replace("__PYTHON__", sys.executable)
    # Inject mode directly so clean subprocess env doesn't need FAKE_AGY_MODE passed through.
    body = body.replace('os.environ.get("FAKE_AGY_MODE", "ok")', repr(mode))
    script.write_text(body, encoding="utf-8")
    script.chmod(0o700)
    return script


class AntigravityAdapterTests(unittest.TestCase):
    def test_executable_permission_and_path_guards(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            binary = _make_fake_agy(root, "ok")
            with patch.object(antigravity.sys, "platform", "linux"):
                with patch.dict(os.environ, {"AFR_ANTIGRAVITY_EXECUTABLE": str(binary)}, clear=False):
                    self.assertEqual(antigravity.executable(), binary)
                # Relative path must be rejected.
                with patch.dict(os.environ, {"AFR_ANTIGRAVITY_EXECUTABLE": "relative/agy"}, clear=False):
                    self.assertIsNone(antigravity.executable())
                # Group/world-writable binary must be rejected.
                binary.chmod(0o777)
                with patch.dict(os.environ, {"AFR_ANTIGRAVITY_EXECUTABLE": str(binary)}, clear=False):
                    self.assertIsNone(antigravity.executable())
                binary.chmod(0o700)

    def test_parse_models_and_seatbelt_policy(self):
        parsed = antigravity._parse_models_output(
            "gemini-4-neon-medium\tGemini 4 Neon\n"
            "gemini-4-neon-high\tGemini 4 Neon High\n"
            "claude-sonnet-5-5-thinking\tClaude Sonnet 5.5\n"
            "future-model-alpha\tFuture Model\n"
        )
        self.assertEqual(parsed["gemini-4-neon"]["medium"], "gemini-4-neon-medium")
        self.assertEqual(parsed["gemini-4-neon"]["high"], "gemini-4-neon-high")
        self.assertEqual(parsed["claude-sonnet-5-5"]["auto"], "claude-sonnet-5-5-thinking")
        self.assertEqual(parsed["future-model-alpha"]["auto"], "future-model-alpha")

        policy = antigravity._seatbelt(Path("/opt/agy"), Path("/tmp/afr-stage"))
        self.assertIn("(deny process-exec)", policy)
        self.assertIn('(literal "/usr/bin/security")', policy)
        self.assertIn("Library/Application Support/AFR", policy)
        self.assertIn('(allow file-read* file-write* (subpath "/tmp/afr-stage"))', policy)

    def test_stream_json_handshake_large_payload_and_usage_mapping(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake = _make_fake_agy(root, "ok")
            antigravity._model_cache.clear()
            schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
            big_payload = {"text": "研报正文" * 25_000}
            with patch.object(antigravity.sys, "platform", "linux"), \
                    patch.dict(os.environ, {"AFR_ANTIGRAVITY_EXECUTABLE": str(fake)}, clear=False):
                result, timing = codex.measured(
                    antigravity.run_structured, "返回结构化结果", big_payload, schema,
                    model="gemini-4-neon", effort="high",
                )
            self.assertIsInstance(result, codex.StructuredResult)
            self.assertTrue(result["ok"])
            self.assertGreater(result["received_chars"], 90_000)
            self.assertEqual(result["model_seen"], "gemini-4-neon")
            self.assertEqual(result.harness, "antigravity_cli")
            self.assertEqual(result.model, "gemini-4-neon")
            self.assertEqual(result.effort, "high")
            self.assertEqual(result.usage, {
                "input_tokens": 1200,
                "output_tokens": 350,
                "cached_input_tokens": 400,
                "reasoning_output_tokens": 180,
                "total_tokens": 1550,
            })
            self.assertEqual(timing["harness"], "antigravity_cli")
            self.assertEqual(timing["model"], "gemini-4-neon")

    def test_claude_thinking_auto_effort_uses_discovered_slug(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake = _make_fake_agy(root, "ok")
            antigravity._model_cache.clear()
            schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
            with patch.object(antigravity.sys, "platform", "linux"), \
                    patch.dict(os.environ, {"AFR_ANTIGRAVITY_EXECUTABLE": str(fake)}, clear=False):
                result = antigravity.run_structured(
                    "分析研报", {"a": 1}, schema, model="claude-sonnet-5-5", effort="auto",
                )
            self.assertEqual(result["model_seen"], "claude-sonnet-5-5-thinking")
            self.assertEqual(result.model, "claude-sonnet-5-5")
            self.assertEqual(result.effort, "auto")

    def test_rejects_bad_init_tool_calls_and_classifies_errors(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            schema = {"type": "object", "properties": {}}
            cases = (
                ("bad_init", "antigravity_failed"),
                ("tool_call", "antigravity_failed"),
                ("early_auth", "antigravity_authentication"),
                ("rate_limit", "antigravity_rate_limited"),
                ("context_limit", "antigravity_context_too_large"),
            )
            for mode, expected_code in cases:
                fake = _make_fake_agy(root, mode)
                with self.subTest(mode=mode), \
                        patch.object(antigravity.sys, "platform", "linux"), \
                        patch.dict(os.environ, {"AFR_ANTIGRAVITY_EXECUTABLE": str(fake)}, clear=False):
                    with self.assertRaises(RequestError) as ctx:
                        antigravity.run_structured("分析", {}, schema)
                    self.assertEqual(str(ctx.exception), expected_code)

    def test_stopping_event_interrupts_hanging_antigravity_process(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake = _make_fake_agy(root, "hang")
            stop = Event()

            def trigger():
                time.sleep(0.25)
                stop.set()

            thread = Thread(target=trigger)
            thread.start()
            started = time.monotonic()
            try:
                with patch.object(antigravity.sys, "platform", "linux"), \
                        patch.dict(os.environ, {"AFR_ANTIGRAVITY_EXECUTABLE": str(fake)}, clear=False):
                    with self.assertRaises(RequestError) as ctx:
                        antigravity.run_structured("分析", {}, {}, timeout=20, stopping=stop)
                self.assertEqual(str(ctx.exception), "local_only")
                self.assertLess(time.monotonic() - started, 4.0)
            finally:
                thread.join()


class RuntimeRouterAndConsentTests(unittest.TestCase):
    def test_default_is_codex_and_loads_antigravity_or_mixed_configs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            inbox = root / "inbox"
            vault.mkdir()
            inbox.mkdir()

            with patch.dict(os.environ, {}, clear=False):
                for key in ("AFR_MODEL_CONFIG", "AFR_RUNTIME", "AFR_MODEL", "AFR_EFFORT"):
                    os.environ.pop(key, None)
                default_cfg = runtime.load()
            self.assertTrue(default_cfg.is_default_codex())
            self.assertIsNone(default_cfg.signature())
            self.assertEqual(default_cfg.required_destinations(), frozenset({"OpenAI Codex"}))

            agy_cfg_path = _write_private_json(root / "agy.json", {
                "version": 1,
                "default": {"runtime": "antigravity", "model": "gemini-4-neon", "effort": "medium"},
                "roles": {
                    "article_reviewer": {"runtime": "antigravity", "model": "gemini-4-neon", "effort": "high"},
                    "knowledge_review": {"runtime": "antigravity", "model": "claude-sonnet-5-5", "effort": "auto"},
                },
            })
            agy_cfg = runtime.load(agy_cfg_path, vault=vault, inbox=inbox)
            self.assertFalse(agy_cfg.is_default_codex())
            self.assertIsNotNone(agy_cfg.signature())
            self.assertEqual(agy_cfg.required_destinations(), frozenset({"Google Antigravity"}))
            self.assertEqual(agy_cfg.for_role("article_reader").effort, "medium")
            self.assertEqual(agy_cfg.for_role("article_reviewer").effort, "high")
            self.assertEqual(agy_cfg.for_role("knowledge_review").model, "claude-sonnet-5-5")

            # Non-0600 or inside-vault model config must be rejected.
            agy_cfg_path.chmod(0o644)
            with self.assertRaises(RequestError) as ctx:
                runtime.load(agy_cfg_path, vault=vault, inbox=inbox)
            self.assertEqual(str(ctx.exception), "invalid_model_config")

            inside_vault = _write_private_json(vault / "model.json", {
                "version": 1, "runtime": "antigravity",
            })
            with self.assertRaises(RequestError) as ctx:
                runtime.load(inside_vault, vault=vault, inbox=inbox)
            self.assertEqual(str(ctx.exception), "invalid_model_config")

            # Invalid effort for legacy Claude 4.6 Thinking must fail immediately.
            with self.assertRaises(RequestError) as ctx:
                runtime.load(runtime="antigravity", model="claude-sonnet-4-6", effort="high")
            self.assertEqual(str(ctx.exception), "invalid_request")

            # Omitting effort for legacy Claude 4.6 Thinking auto-resolves to "auto".
            claude_cfg = runtime.load(runtime="antigravity", model="claude-sonnet-4-6")
            self.assertEqual(claude_cfg.for_role("article_reader").resolved_effort, "auto")

    def test_per_provider_consent_isolation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sha = "a" * 64
            codex_only = _write_private_json(root / "codex.json", {"destination": "OpenAI Codex", "sha256": [sha]})
            agy_only = _write_private_json(root / "agy.json", {"destination": "Google Antigravity", "sha256": [sha]})
            both = _write_private_json(root / "both.json", {
                "destinations": ["OpenAI Codex", "Google Antigravity"], "sha256": [sha],
            })
            conflict = _write_private_json(root / "conflict.json", {
                "destination": "OpenAI Codex",
                "destinations": ["Google Antigravity"],
                "sha256": [sha],
            })
            unknown = _write_private_json(root / "unknown.json", {
                "destinations": ["OpenAI Codex", "Unknown Provider"],
                "sha256": [sha],
            })

            self.assertTrue(semantic.allowed(sha, codex_only, destination="OpenAI Codex"))
            self.assertFalse(semantic.allowed(sha, codex_only, destination="Google Antigravity"))

            self.assertFalse(semantic.allowed(sha, agy_only, destination="OpenAI Codex"))
            self.assertTrue(semantic.allowed(sha, agy_only, destination="Google Antigravity"))

            self.assertTrue(semantic.allowed(sha, both, destination="OpenAI Codex"))
            self.assertTrue(semantic.allowed(sha, both, destination="Google Antigravity"))
            self.assertTrue(semantic.allowed(sha, both, destination={"OpenAI Codex", "Google Antigravity"}))

            self.assertFalse(semantic.allowed(sha, conflict, destination="OpenAI Codex"))
            self.assertFalse(semantic.allowed(sha, unknown, destination="OpenAI Codex"))


class MultiRuntimeEndToEndTests(unittest.TestCase):
    def setUp(self):
        # 结构化回执已由各测试构造。调度前的额度检查也必须使用合成数据。
        self.enterContext(patch.object(antigravity, "usage_snapshot", return_value={}))

    def _sample_article_group(self, quote):
        return {
            "start": 1,
            "end": 1,
            "title": "HBM 产能扩张与封装瓶颈",
            "branch": "存储与封装产能",
            "summary": "厂商上调 2026 年 HBM 资本开支，但先进封装 CoWoS 仍是阶段性约束。",
            "argument": "保留固定原文",
            "viewpoints": [{
                "judgment": quote,
                "speaker": "合成调研组" if "供应链" in quote else "合成法说会",
                "kind": "reported_fact",
                "grounds": ["多家存储厂商在二季度法说会调高全年资本开支指引"],
                "conditions": ["假设 CoWoS 扩产节奏维持当前规划"],
                "evidence": [{"number": 1, "quote": quote}],
            }],
        }

    def _sample_knowledge_proposal(self, articles):
        events = []
        for idx, (sha, quote) in enumerate(articles):
            # 两篇材料的来源与主张必须沿用各自签发的观点。
            signed = self._sample_article_group(quote)["viewpoints"][0]
            events.append({
                "sha256": sha,
                "topic_id": 1,
                "evidence_number": 1,
                "quote": quote,
                "origin": signed["speaker"],
                "independence": "独立",
                "stage": "实际建设",
                "date": "2026-06-01",
                "kind": "事实",
                "claim": signed["judgment"],
                "supersedes": "",
                "relation": "新增" if idx == 0 else "进展",
                "related_event": "" if idx == 0 else "r-1",
                "ref": f"r-{idx + 1}",
                "viewpoint_id": "",
                "headline": signed["judgment"],
                "context": "先进封装良率与设备交付周期共同限制出货节奏。",
                "estimate": "",
                "to_verify": "",
            })
        return {
            "topics": [{
                "topic_id": "",
                "object": "HBM 先进封装",
                "dimension": "资本开支与供给瓶颈",
                "category": "semiconductors",
                "main_judgment": "HBM 扩产需求旺盛但 CoWoS 仍是核心瓶颈",
                "overview": "跟踪 HBM 资本开支上调与 CoWoS 先进封装产能匹配情况。",
                "follow_up": "关注三季度封装厂设备到货与良率爬坡数据。",
                "change_summary": "两篇独立研报确认资本开支上调与封装约束。",
                "reading_branches": [],
                "events": events,
            }],
        }

    def test_full_antigravity_workflow_and_dashboard_and_mcp(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            inbox = root / "inbox"
            vault.mkdir()
            inbox.mkdir()
            text1 = "多家存储厂商在二季度法说会调高2026年HBM资本开支指引，但CoWoS先进封装产能仍是主要瓶颈。"
            text2 = "封装供应链调研显示CoWoS新增产线要到2026年下半年才显著放量，短期内HBM出货受限。"
            (inbox / "2026-06-01-HBM资本开支.md").write_text(text1, encoding="utf-8")
            (inbox / "2026-06-03-CoWoS封装瓶颈.md").write_text(text2, encoding="utf-8")

            scanned = intake.scan(vault, inbox, settle_seconds=0)
            shas = [row["sha256"] for row in scanned["versions"]]
            self.assertEqual(len(shas), 2)

            # Codex-only policy MUST block Antigravity run.
            codex_policy = _write_private_json(root / "codex-policy.json", {
                "destination": "OpenAI Codex", "sha256": shas,
            })
            agy_config = runtime.load(runtime="antigravity", model="gemini-4-neon", effort="medium")
            with patch.object(antigravity, "run_structured", side_effect=AssertionError("should not egress")):
                with self.assertRaises(RequestError) as ctx:
                    semantic.process(vault, shas[0], codex_policy, preserve_original=True, runtime_config=agy_config)
            self.assertEqual(str(ctx.exception), "local_only")

            # Authorize Google Antigravity and run complete workflow cycle (articles + knowledge).
            agy_policy = _write_private_json(root / "agy-policy.json", {
                "destination": "Google Antigravity", "sha256": shas,
            })
            quotes = {
                intake.digest(text1.encode("utf-8")): text1,
                intake.digest(text2.encode("utf-8")): text2,
            }
            calls = []

            def fake_agy(instructions, payload, schema, *, timeout=600, stopping=None, model=None, effort=None):
                calls.append((model, effort))
                if "groups" in payload and "evidence" in payload:
                    out = {"passed": True, "issues": []}
                elif "evidence" in payload:
                    quote = payload["evidence"][0]["text"]
                    out = {"groups": [self._sample_article_group(quote)]}
                else:
                    ordered = [(art["sha256"], quotes[art["sha256"]]) for art in payload["articles"]]
                    out = self._sample_knowledge_proposal(ordered)
                return codex.StructuredResult(
                    out,
                    {"input_tokens": 500, "output_tokens": 200, "cached_input_tokens": 100},
                    model=model or "gemini-4-neon",
                    harness="antigravity_cli",
                    effort=effort or "medium",
                )

            fake_agy._afr_runtime_adapter = True

            with patch.object(antigravity, "run_structured", side_effect=fake_agy), \
                    patch.object(semantic.codex, "run_structured", side_effect=AssertionError("codex should not run")):
                result = workflow.cycle(
                    vault, inbox, agy_policy, settle_seconds=0,
                    preserve_original=True, runtime_config=agy_config,
                )

            self.assertTrue(all(row["phase"] == "ready" for row in result["articles"]))
            self.assertEqual(
                result["knowledge_summary"]["state"], "ready",
                msg=json.dumps(result["knowledge_summary"], ensure_ascii=False),
            )
            self.assertEqual(result["knowledge_summary"]["result"]["added_events"], 2)
            self.assertGreaterEqual(len(calls), 6)  # 2 articles * (reader + review) + knowledge (propose + review)

            # Verify stage receipts record antigravity_cli harness and reviewed_plan validates cleanly.
            for sha in shas:
                plan = semantic.reviewed_plan(vault, sha)
                self.assertEqual(plan["sha256"], sha)
                review_receipts = list((vault / f".afr/analysis/{sha}").glob("*-reviewer.json"))
                self.assertEqual(len(review_receipts), 1)
                saved = json.loads(review_receipts[0].read_text(encoding="utf-8"))
                self.assertEqual(saved["harness"], "antigravity_cli")
                self.assertEqual(saved["timing"]["model"], "gemini-4-neon")

            # Verify Obsidian dashboard displays Antigravity model and token usage cleanly.
            with workflow.database(vault) as db:
                home_md = dashboard.render(vault, db).decode("utf-8")
            self.assertIn("gemini-4-neon", home_md)
            self.assertIn("1,400", home_md)
            dashboard.refresh_canvas(vault)

            # Verify MCP with Google Antigravity destination exposes articles & knowledge; Codex destination blocks.
            agy_tools = mcp.ResearchTools(vault, agy_policy, destination="Google Antigravity")
            self.assertEqual(len(agy_tools.call("list_articles", {})["articles"]), 2)
            topics = agy_tools.call("list_knowledge_topics", {})["topics"]
            self.assertEqual(len(topics), 1)

            codex_tools = mcp.ResearchTools(vault, agy_policy, destination="OpenAI Codex")
            self.assertEqual(codex_tools.call("list_articles", {})["articles"], [])
            self.assertEqual(codex_tools.call("list_knowledge_topics", {})["topics"], [])

            # Run release link-integrity validator on the Antigravity-generated vault.
            checker = Path(__file__).resolve().parents[2] / "scripts/check_vault_release.py"
            check = subprocess.run(
                [sys.executable, str(checker), "--vault", str(vault)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(check.returncode, 0, msg=check.stdout + check.stderr)

    def test_mixed_routing_and_codex_antigravity_vault_coexistence(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            inbox = root / "inbox"
            vault.mkdir()
            inbox.mkdir()
            text_codex = "传统周期研究指出半导体资本开支具备显著库存周期波动特征。"
            text_mixed = "新纪要指出AI服务器电源与液冷需求带动数据中心资本开支结构性抬升。"
            (inbox / "2026-05-01-周期研究.md").write_text(text_codex, encoding="utf-8")
            (inbox / "2026-05-02-液冷需求.md").write_text(text_mixed, encoding="utf-8")

            scanned = intake.scan(vault, inbox, settle_seconds=0)
            sha_codex = intake.digest(text_codex.encode("utf-8"))
            sha_mixed = intake.digest(text_mixed.encode("utf-8"))

            # 1. Process first article with default Codex.
            codex_policy = _write_private_json(root / "codex.json", {
                "destination": "OpenAI Codex", "sha256": [sha_codex],
            })
            with patch.object(semantic.codex, "run_structured", side_effect=[
                codex.StructuredResult({"groups": [self._sample_article_group(text_codex)]},
                                       {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 50},
                                       model="gpt-6.1-terra", harness="codex_exec"),
                codex.StructuredResult({"passed": True, "issues": []},
                                       {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 20},
                                       model="gpt-6.1-terra", harness="codex_exec"),
            ]):
                res1 = semantic.process(vault, sha_codex, codex_policy, preserve_original=True)
            self.assertEqual(res1["state"], "published")

            # 2. Mixed routing config: Antigravity reads, Codex reviews.
            mixed_cfg_file = _write_private_json(root / "mixed.json", {
                "version": 1,
                "default": {"runtime": "antigravity", "model": "gemini-4-neon", "effort": "medium"},
                "roles": {
                    "article_reviewer": {"runtime": "codex", "model": "gpt-6.2-sol", "effort": "high"},
                },
            })
            mixed_cfg = runtime.load(mixed_cfg_file, vault=vault, inbox=inbox)
            self.assertEqual(
                mixed_cfg.required_destinations(runtime.ARTICLE_ROLES),
                frozenset({"Google Antigravity", "OpenAI Codex"}),
            )

            # Antigravity-only policy fails when reviewer tries to call Codex!
            agy_only_policy = _write_private_json(root / "agy-only.json", {
                "destination": "Google Antigravity", "sha256": [sha_mixed],
            })
            agy_reader_called = []

            def agy_reader(instructions, payload, schema, *, timeout=600, stopping=None, model=None, effort=None):
                agy_reader_called.append((model, effort))
                return codex.StructuredResult(
                    {"groups": [self._sample_article_group(text_mixed)]},
                    {"input_tokens": 200, "output_tokens": 80},
                    model=model, harness="antigravity_cli", effort=effort,
                )

            agy_reader._afr_runtime_adapter = True

            with patch.object(antigravity, "run_structured", side_effect=agy_reader), \
                    patch.object(semantic.codex, "run_structured", side_effect=AssertionError("codex unapproved")):
                with self.assertRaises(RequestError) as ctx:
                    semantic.process(vault, sha_mixed, agy_only_policy, preserve_original=True, runtime_config=mixed_cfg)
            self.assertEqual(str(ctx.exception), "local_only")
            self.assertEqual(agy_reader_called, [("gemini-4-neon", "medium")])

            # Multi-destination policy allows both reader (already cached!) and Codex reviewer.
            dual_policy = _write_private_json(root / "dual.json", {
                "destinations": ["OpenAI Codex", "Google Antigravity"],
                "sha256": [sha_codex, sha_mixed],
            })
            codex_reviewer_called = []

            def codex_reviewer(instructions, payload, schema, *, timeout=600, stopping=None, model=None, effort=None):
                codex_reviewer_called.append((model, effort))
                return codex.StructuredResult(
                    {"passed": True, "issues": []},
                    {"input_tokens": 220, "cached_input_tokens": 0, "output_tokens": 30},
                    model=model, harness="codex_exec", effort=effort,
                )

            codex_reviewer._afr_runtime_adapter = True

            with patch.object(antigravity, "run_structured", side_effect=AssertionError("reader should reuse cache")), \
                    patch.object(semantic.codex, "run_structured", side_effect=codex_reviewer):
                res2 = semantic.process(vault, sha_mixed, dual_policy, preserve_original=True, runtime_config=mixed_cfg)
            self.assertEqual(res2["state"], "published")
            self.assertEqual(codex_reviewer_called, [("gpt-6.2-sol", "high")])

            # Both Codex-signed article and mixed-signed article coexist and validate cleanly.
            self.assertEqual(semantic.reviewed_plan(vault, sha_codex)["sha256"], sha_codex)
            self.assertEqual(semantic.reviewed_plan(vault, sha_mixed)["sha256"], sha_mixed)


class CLIAndInstallerTests(unittest.TestCase):
    def test_models_subcommand_runs_without_vault(self):
        repo = Path(__file__).resolve().parents[2]
        proc = subprocess.run(
            [sys.executable, "-m", "afr_agent", "models"],
            env={**os.environ, "AFR_ANTIGRAVITY_EXECUTABLE": "disabled-in-test"},
            cwd=repo, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["default_runtime"], "codex")
        self.assertIn("codex", data["runtimes"])
        self.assertIn("antigravity", data["runtimes"])
        self.assertFalse(data["runtimes"]["antigravity"]["available"])
        self.assertIn("gemini-4-neon", data["runtimes"]["antigravity"]["known_models"])

    def test_install_afr_watch_plan_validates_consent_and_generates_headless_plist(self):
        repo = Path(__file__).resolve().parents[2]
        installer = repo / "scripts/install_afr_watch.py"
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            inbox = root / "inbox"
            vault = root / "vault"
            inbox.mkdir()
            vault.mkdir()
            fake_agy = _make_fake_agy(root, "ok")
            model_cfg = _write_private_json(root / "antigravity-model.json", {
                "version": 1,
                "default": {"runtime": "antigravity", "model": "gemini-4-neon", "effort": "medium"},
            })

            # 1. Codex-only approvals must fail preflight for Antigravity watcher.
            bad_approvals = _write_private_json(root / "bad-approvals.json", {
                "destination": "OpenAI Codex", "allow_new_articles": True,
            })
            fail_proc = subprocess.run(
                [
                    sys.executable, str(installer), "--plan",
                    "--inbox", str(inbox), "--vault", str(vault),
                    "--approvals", str(bad_approvals),
                    "--model-config", str(model_cfg),
                    "--antigravity-bin", str(fake_agy),
                    "--new-articles", "--skip-live-probe",
                ],
                cwd=repo, capture_output=True, text=True, check=False,
            )
            self.assertEqual(fail_proc.returncode, 2)
            fail_plan = json.loads(fail_proc.stdout)
            self.assertFalse(fail_plan["ok"])
            self.assertTrue(any("approvals_destination_mismatch" in err for err in fail_plan["errors"]))

            # 2. Valid Antigravity approvals passes preflight and generates headless LaunchAgent plist.
            venv_bin = root / "venv/bin"
            venv_bin.mkdir(parents=True)
            venv_python = venv_bin / "python"
            venv_python.symlink_to(sys.executable)
            good_approvals = _write_private_json(root / "good-approvals.json", {
                "destination": "Google Antigravity", "allow_new_articles": True,
            })
            ok_proc = subprocess.run(
                [
                    sys.executable, str(installer), "--plan",
                    "--python", str(venv_python),
                    "--inbox", str(inbox), "--vault", str(vault),
                    "--approvals", str(good_approvals),
                    "--model-config", str(model_cfg),
                    "--antigravity-bin", str(fake_agy),
                    "--new-articles", "--rename-generic", "--skip-live-probe", "--intake-batch-size", "48",
                ],
                cwd=repo, capture_output=True, text=True, check=False,
            )
            self.assertEqual(ok_proc.returncode, 0, msg=ok_proc.stdout + ok_proc.stderr)
            ok_plan = json.loads(ok_proc.stdout)
            self.assertTrue(ok_plan["ok"])
            plist = ok_plan["plist"]
            self.assertEqual(plist["ProgramArguments"][0], str(venv_python))
            self.assertTrue(plist["RunAtLoad"])
            self.assertTrue(plist["KeepAlive"])
            self.assertEqual(plist["Umask"], 63)
            self.assertEqual(plist["EnvironmentVariables"]["AFR_ANTIGRAVITY_EXECUTABLE"], str(fake_agy))
            self.assertIn("--model-config", plist["ProgramArguments"])
            self.assertIn(str(model_cfg), plist["ProgramArguments"])
            self.assertIn("--new-articles", plist["ProgramArguments"])
            self.assertIn("--rename-generic", plist["ProgramArguments"])
            args = plist["ProgramArguments"]
            self.assertIn("--summary", args)
            self.assertEqual(args[args.index("--intake-batch-size") + 1], "48")
            explicit = subprocess.run([*ok_proc.args, "--full-status"], cwd=repo, capture_output=True, text=True)
            self.assertEqual(explicit.returncode, 0)
            self.assertNotIn("--summary", json.loads(explicit.stdout)["plist"]["ProgramArguments"])
            invalid = subprocess.run([*ok_proc.args, "--interval", "0", "--intake-batch-size", "0"],
                                     cwd=repo, capture_output=True, text=True)
            self.assertEqual(invalid.returncode, 2)
            errors = json.loads(invalid.stdout)["errors"]
            self.assertTrue(any("invalid_batch_size" in e for e in errors))
            self.assertTrue(any("invalid_watch_timing" in e for e in errors))


    def test_retry_delays_and_dashboard_labels_cover_antigravity_errors(self):
        self.assertEqual(workflow._retry_delay("antigravity_rate_limited", 1), 120)
        self.assertEqual(workflow._retry_delay("antigravity_rate_limited", 2), 240)
        self.assertEqual(workflow._retry_delay("antigravity_authentication", 1), 300)
        for code in (
            "antigravity_timeout",
            "antigravity_authentication",
            "antigravity_rate_limited",
            "antigravity_context_too_large",
            "antigravity_unavailable",
            "invalid_antigravity_output",
            "antigravity_failed",
        ):
            self.assertIn(code, dashboard.ERRORS)

    def test_mcp_cli_enforces_runtime_destination(self):
        repo = Path(__file__).resolve().parents[2]
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            inbox = root / "inbox"
            vault.mkdir()
            inbox.mkdir()
            (inbox / "2026-06-05-样报.md").write_text("样报正文内容用于验证 MCP 目的地隔离。", encoding="utf-8")
            sha = intake.scan(vault, inbox, settle_seconds=0)["versions"][0]["sha256"]
            agy_policy = _write_private_json(root / "agy.json", {
                "destination": "Google Antigravity", "sha256": [sha],
            })
            requests = "\n".join([
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2025-11-25"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": "list_articles", "arguments": {}}}),
            ]) + "\n"

            # With --runtime antigravity, Antigravity-authorized article is visible.
            ok_proc = subprocess.run(
                [sys.executable, "-m", "afr_agent.mcp", "--vault", str(vault),
                 "--approvals", str(agy_policy), "--runtime", "antigravity"],
                input=requests, cwd=repo, capture_output=True, text=True, check=False,
            )
            self.assertEqual(ok_proc.returncode, 0, msg=ok_proc.stderr)
            reply = json.loads(ok_proc.stdout.splitlines()[-1])
            payload = json.loads(reply["result"]["content"][0]["text"])
            self.assertEqual([item["sha256"] for item in payload["articles"]], [sha])

            # Without --runtime (defaults to OpenAI Codex), Antigravity-only policy returns empty list.
            codex_proc = subprocess.run(
                [sys.executable, "-m", "afr_agent.mcp", "--vault", str(vault),
                 "--approvals", str(agy_policy)],
                input=requests, cwd=repo, capture_output=True, text=True, check=False,
            )
            self.assertEqual(codex_proc.returncode, 0, msg=codex_proc.stderr)
            reply2 = json.loads(codex_proc.stdout.splitlines()[-1])
            payload2 = json.loads(reply2["result"]["content"][0]["text"])
            self.assertEqual(payload2["articles"], [])


if __name__ == "__main__":
    unittest.main()
