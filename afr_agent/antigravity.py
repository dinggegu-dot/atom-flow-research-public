"""使用本机 Google Antigravity CLI（agy）执行隔离的结构化语义任务。"""
from collections import deque
import json
import os
from pathlib import Path
import pwd
import re
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

from .codex import StructuredResult, _terminate_process_group
from .library import RequestError


DEFAULT_MODEL = "gemini-4-neon"
DEFAULT_EFFORT = "medium"
_VALID_MODEL = re.compile(r"[A-Za-z0-9._-]{1,80}")
_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "auto"})
_SANDBOX = Path("/usr/bin/sandbox-exec")
_STDERR_LIMIT = 65_536

GOOGLE_MODELS = {
    "gemini-4-neon": ("Gemini 4 Neon", ("low", "medium", "high", "xhigh")),
    "gemini-4-carbon": ("Gemini 4 Carbon", ("low", "medium", "high")),
    "gemini-4-hydrogen": ("Gemini 4 Hydrogen", ("low", "medium", "high", "xhigh")),
    "claude-sonnet-5-5": ("Claude Sonnet 5.5", ("low", "medium", "high", "auto")),
    "claude-opus-5-5": ("Claude Opus 5.5", ("low", "medium", "high", "auto")),
}
LEGACY_GOOGLE_MODELS = {
    "gemini-4-argon": ("Gemini 4 Argon", ("low", "medium", "high")),
    "gemini-3.8-flash": ("Gemini 3.8 Flash", ("low", "medium", "high")),
    "gpt-oss-120b": ("GPT-OSS 120B", ("medium",)),
    "claude-sonnet-4-6": ("Claude Sonnet 4.6（Thinking）", ("auto",)),
    "claude-opus-4-6": ("Claude Opus 4.6（Thinking）", ("auto",)),
}
MODEL_REGISTRY = {**GOOGLE_MODELS, **LEGACY_GOOGLE_MODELS}

_SETTINGS = {
    "agentMode": "",
    "toolPermission": "strict",
    "allowNonWorkspaceAccess": False,
    "disableSlashCommands": True,
    "useG1Credits": False,
    "trustedWorkspaces": [],
    "permissions": {
        "allow": [],
        "ask": [],
        "deny": [
            f"{tool}(*)"
            for tool in ("command", "unsandboxed", "read_file", "write_file", "read_url", "execute_url", "mcp")
        ],
    },
}

_model_cache = {}
_model_lock = threading.Lock()


def _owner_home():
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return Path.home()


def _validate_executable(candidate):
    if not candidate:
        return None
    path = Path(candidate).expanduser()
    if not path.is_absolute():
        return None
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        return None
    if info.st_uid not in (os.getuid(), 0) or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return None
    return resolved


def executable():
    """定位并校验本机 Antigravity CLI 可执行文件；macOS 强制要求 Seatbelt 沙箱可用。"""
    if sys.platform == "darwin" and not _SANDBOX.is_file():
        return None
    explicit = os.environ.get("AFR_ANTIGRAVITY_EXECUTABLE", "").strip()
    if explicit:
        return _validate_executable(explicit)
    home = _owner_home()
    candidates = [
        os.environ.get("AUTOLOOP_ANTIGRAVITY_EXECUTABLE", "").strip(),
        str(home / ".local/share/afr/antigravity/agy"),
        str(home / ".local/share/autoloop/antigravity/agy"),
        str(home / ".local/bin/agy"),
        shutil.which("agy") or "",
    ]
    for candidate in candidates:
        valid = _validate_executable(candidate)
        if valid is not None:
            return valid
    return None


def _seatbelt(program, staging, private_directories=()):
    home = _owner_home()
    # 复用本机 Keychain 登录，阻断个人规则、插件、本地目录和业务库暴露给隔离会话。
    discovery = [
        home / ".gemini" / name
        for name in ("agents", "extensions", "skills", "AGENTS.md", "GEMINI.md", "settings.json")
    ]
    discovery += [home / name for name in (".agents", "AGENTS.md", "GEMINI.md")]
    discovery += [
        home / ".gemini/config" / name
        for name in ("agents", "plugins", "skills", "hooks.json", "mcp_config.json", "rules", "sidecars")
    ]
    discovery += [
        home / ".gemini/antigravity-cli" / name
        for name in ("settings.json", "hooks.json", "mcp_config.json", "plugins", "skills", "rules", "agents")
    ]
    discovery += [
        home / name
        for name in (
            "Documents", "Desktop", "Downloads", ".codex", ".ssh", ".aws",
            ".agent-autoloop", "Library/Application Support/Autoloop",
            "Library/Application Support/AFR",
        )
    ]
    return "\n".join([
        "(version 1)",
        "(allow default)",
        "(deny process-exec)",
        f'(allow process-exec (literal {json.dumps(str(program))}) (literal "/usr/bin/security"))',
        *[f"(deny file-read* file-write* (subpath {json.dumps(str(path), ensure_ascii=False)}))"
          for path in discovery],
        *[f"(deny file-read* file-write* (subpath {json.dumps(str(path), ensure_ascii=False)}))"
          for path in private_directories],
        f"(deny file-write* (literal {json.dumps(str(program))}))",
        f"(allow file-read* file-write* (subpath {json.dumps(str(staging), ensure_ascii=False)}))",
    ])


def _environment(staging):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(_owner_home()),
        "TMPDIR": str(staging),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
    }
    if "LC_ALL" in os.environ:
        env["LC_ALL"] = os.environ["LC_ALL"]
    return env


def _parse_models_output(output):
    ids = {line.split("\t", 1)[0].strip() for line in (output or "").splitlines() if "\t" in line}
    ids.discard("")
    matched = set()
    result = {}
    for model, (_, efforts) in MODEL_REGISTRY.items():
        for effort in efforts:
            aliases = (f"{model}-thinking", model) if effort == "auto" else (f"{model}-{effort}",)
            slug = next((alias for alias in aliases if alias in ids), None)
            if slug:
                result.setdefault(model, {})[effort] = slug
                matched.add(slug)
    for slug in sorted(ids - matched):
        if _VALID_MODEL.fullmatch(slug):
            result.setdefault(slug, {})["auto"] = slug
    return result


def available_models(*, refresh=False):
    """查询当前本机 Antigravity 账号可用模型目录（支持后台无界面 Keychain 认证）。"""
    program = executable()
    if program is None:
        return {}
    with _model_lock:
        if not refresh:
            expires, cached = _model_cache.get(program, (0.0, {}))
            if time.monotonic() < expires:
                return cached
        with tempfile.TemporaryDirectory(prefix="afr-antigravity-models-") as temporary:
            staging = Path(temporary).resolve()
            command = [str(program), "--log-file", str(staging / "cli.log"), "models"]
            if sys.platform == "darwin":
                policy = staging / "list.sb"
                policy.write_text(_seatbelt(program, staging), encoding="utf-8")
                command = [str(_SANDBOX), "-f", str(policy), *command]
            try:
                listing = subprocess.run(
                    command, env=_environment(staging), cwd=staging, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=10, check=True,
                )
                models = _parse_models_output(listing.stdout)
            except (OSError, subprocess.SubprocessError):
                models = {}
        _model_cache[program] = (time.monotonic() + (60.0 if models else 8.0), models)
        return models


def configured_model():
    override = os.environ.get("AFR_ANTIGRAVITY_MODEL", "").strip()
    if override and _VALID_MODEL.fullmatch(override):
        return override
    return DEFAULT_MODEL


def configured_effort(model=None):
    override = os.environ.get("AFR_ANTIGRAVITY_EFFORT", "").strip().lower()
    if override in _VALID_EFFORTS:
        if model in MODEL_REGISTRY and override not in MODEL_REGISTRY[model][1]:
            return MODEL_REGISTRY[model][1][0]
        return override
    if model in MODEL_REGISTRY and DEFAULT_EFFORT not in MODEL_REGISTRY[model][1]:
        return MODEL_REGISTRY[model][1][0]
    return DEFAULT_EFFORT


def _resolve_model_flags(model, effort):
    resolved_model = model if (isinstance(model, str) and _VALID_MODEL.fullmatch(model)) else configured_model()
    resolved_effort = (
        effort.strip().lower()
        if (isinstance(effort, str) and effort.strip().lower() in _VALID_EFFORTS)
        else configured_effort(resolved_model)
    )
    if resolved_model in MODEL_REGISTRY and resolved_effort not in MODEL_REGISTRY[resolved_model][1]:
        raise RequestError("invalid_request")
    if resolved_effort == "auto":
        discovered = available_models().get(resolved_model, {}).get("auto")
        if discovered is None:
            if resolved_model in MODEL_REGISTRY:
                raise RequestError("antigravity_unavailable")
            cli_model = resolved_model
        else:
            cli_model = discovered
        return resolved_model, resolved_effort, ["--model", cli_model], {cli_model, resolved_model}
    return (
        resolved_model,
        resolved_effort,
        ["--model", resolved_model, "--effort", resolved_effort],
        {resolved_model, f"{resolved_model}-{resolved_effort}"},
    )


def _classify_failure(error_text="", stderr=b""):
    stderr_text = stderr.decode(errors="replace") if isinstance(stderr, (bytes, bytearray)) else str(stderr or "")
    combined = f"{error_text or ''} {stderr_text}".lower()
    if any(word in combined for word in (
        "401", "unauthorized", "unauthenticated", "authentication", "log in", "login",
        "sign in", "credential", "keychain", "token expired", "permission_denied",
    )):
        return "antigravity_authentication"
    if any(word in combined for word in (
        "429", "rate limit", "rate_limit", "resource_exhausted", "too many requests",
        "quota", "overloaded", "capacity", "503",
    )):
        return "antigravity_rate_limited"
    if any(word in combined for word in (
        "context_length_exceeded", "maximum context length", "too many tokens",
        "prompt is too long", "request too large", "input_budget", "exceeds the maximum number of tokens",
    )):
        return "antigravity_context_too_large"
    if any(word in combined for word in ("timeout", "timed out", "deadline_exceeded")):
        return "antigravity_timeout"
    return "antigravity_failed"


def _extract_usage(counts):
    if not isinstance(counts, dict):
        return None
    mapping = (
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("cached_input_tokens", "cache_read_tokens"),
        ("reasoning_output_tokens", "thinking_tokens"),
        ("total_tokens", "total_tokens"),
    )
    usage = {}
    for target, source in mapping:
        value = counts.get(source)
        if type(value) is int and value >= 0:
            usage[target] = value
    return usage or None


def _exchange_stream_json(proc, *, staging, expected_models, schema, packet, timeout, stopping):
    deadline = time.monotonic() + timeout
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    events = deque()
    stdout_open = True
    stdin_open = True
    write_view = memoryview(packet)
    write_offset = 0
    stdin_registered = False

    os.set_blocking(proc.stdout.fileno(), False)
    os.set_blocking(proc.stderr.fileno(), False)

    with selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ, "stdout")
        sel.register(proc.stderr, selectors.EVENT_READ, "stderr")

        def pump():
            nonlocal stdout_open, stdin_open, write_offset, stdin_registered
            if stopping is not None and stopping.is_set():
                raise RequestError("local_only")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RequestError("antigravity_timeout")
            if not sel.get_map():
                return
            ready = sel.select(timeout=min(0.2, remaining))
            for key, _ in ready:
                role = key.data
                if role == "stdout":
                    try:
                        chunk = os.read(proc.stdout.fileno(), 65_536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        sel.unregister(proc.stdout)
                        stdout_open = False
                        if stdout_buf:
                            events.append(bytes(stdout_buf))
                            stdout_buf.clear()
                        continue
                    stdout_buf.extend(chunk)
                    while True:
                        newline = stdout_buf.find(b"\n")
                        if newline < 0:
                            break
                        events.append(bytes(stdout_buf[:newline]))
                        del stdout_buf[:newline + 1]
                elif role == "stderr":
                    try:
                        chunk = os.read(proc.stderr.fileno(), 16_384)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        sel.unregister(proc.stderr)
                        continue
                    if len(stderr_buf) < _STDERR_LIMIT:
                        stderr_buf.extend(chunk[:_STDERR_LIMIT - len(stderr_buf)])
                elif role == "stdin":
                    try:
                        written = os.write(proc.stdin.fileno(), write_view[write_offset:])
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        sel.unregister(proc.stdin)
                        stdin_registered = False
                        stdin_open = False
                        proc.stdin.close()
                        continue
                    write_offset += written
                    if write_offset >= len(write_view):
                        sel.unregister(proc.stdin)
                        stdin_registered = False
                        stdin_open = False
                        proc.stdin.close()

        def next_event():
            while True:
                while events:
                    line = events.popleft().strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if isinstance(parsed, dict) and parsed.get("event") in ("init", "step_update", "result"):
                        return parsed
                if not stdout_open:
                    return None
                pump()

        # 1. 先核验 Antigravity CLI 的 init 回执，确认严格模式、工作目录和 JSON Schema 已生效。
        init = next_event()
        if init is None:
            raise RequestError(_classify_failure("", stderr_buf))
        if init["event"] == "result":
            result_obj = init.get("result") or {}
            raise RequestError(_classify_failure(str(result_obj.get("error", "")), stderr_buf))
        config = init.get("init") if isinstance(init.get("init"), dict) else {}
        session = init.get("conversation_id")
        if (
            init["event"] != "init"
            or not isinstance(session, str) or not session.strip()
            or config.get("cwd") != str(staging)
            or config.get("model") not in expected_models
            or config.get("permission_mode") != "strict"
            or config.get("json_schema") != schema
        ):
            raise RequestError("antigravity_failed")

        # 2. 通过非阻塞多路复用发送单轮用户消息并关闭 stdin（EOF 结束输入）。
        os.set_blocking(proc.stdin.fileno(), False)
        sel.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
        stdin_registered = True
        while stdin_open and stdin_registered:
            pump()

        # 3. 逐条验证执行步骤（禁止任何工具或子 Agent 调用），直到收到最终结构化结果。
        while True:
            event = next_event()
            if event is None:
                raise RequestError(_classify_failure("", stderr_buf))
            if event["event"] == "step_update":
                step = event.get("step_update") if isinstance(event.get("step_update"), dict) else {}
                if (
                    step.get("conversation_id") != session
                    or step.get("step_type") not in ("user_input", "agent_response", "checkpoint", "finish", "error_message")
                    or step.get("tool_info")
                    or step.get("subagent_info")
                ):
                    raise RequestError("antigravity_failed")
                continue
            if event["event"] != "result":
                raise RequestError("antigravity_failed")
            result_obj = event.get("result") if isinstance(event.get("result"), dict) else {}
            result_session = result_obj.get("conversation_id")
            if result_session is not None and result_session != session:
                raise RequestError("antigravity_failed")
            if result_obj.get("status") != "SUCCESS":
                raise RequestError(_classify_failure(str(result_obj.get("error", "")), stderr_buf))
            if result_session != session:
                raise RequestError("antigravity_failed")
            reply = result_obj.get("structured_output")
            if not isinstance(reply, dict):
                raise RequestError("invalid_antigravity_output")
            return reply, _extract_usage(result_obj.get("usage"))


def run_structured(instructions, payload, schema, *, timeout=600, stopping=None, model=None, effort=None):
    """通过隔离的本机 Antigravity CLI 执行单轮只读结构化输出。"""
    if stopping is not None and stopping.is_set():
        raise RequestError("local_only")
    program = executable()
    if program is None:
        raise RequestError("antigravity_unavailable")
    resolved_model, resolved_effort, model_flags, expected_models = _resolve_model_flags(model, effort)
    prompt = (
        instructions
        + "\n\n<RESEARCH_DATA_JSON>\n"
        + json.dumps(payload, ensure_ascii=False)
        + "\n</RESEARCH_DATA_JSON>"
    )
    packet = (json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n").encode("utf-8")
    with tempfile.TemporaryDirectory(prefix="afr-antigravity-") as temporary:
        staging = Path(temporary).resolve()
        settings_path = staging / "settings.json"
        settings_path.write_text(json.dumps(_SETTINGS), encoding="utf-8")
        schema_path = staging / "schema.json"
        schema_path.write_text(json.dumps(schema), encoding="utf-8")
        command = [
            str(program),
            "--settings", str(settings_path),
            "--sandbox",
            "--disable-slash-commands",
            *model_flags,
            "--print=",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--json-schema", str(schema_path),
            "--print-timeout", f"{max(1, int(timeout))}s",
            "--log-file", str(staging / "cli.log"),
        ]
        if sys.platform == "darwin":
            policy_path = staging / "role.sb"
            policy_path.write_text(_seatbelt(program, staging), encoding="utf-8")
            command = [str(_SANDBOX), "-f", str(policy_path), *command]
        try:
            proc = subprocess.Popen(
                command,
                cwd=staging,
                env=_environment(staging),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError:
            raise RequestError("antigravity_unavailable") from None
        try:
            reply, usage = _exchange_stream_json(
                proc,
                staging=staging,
                expected_models=expected_models,
                schema=schema,
                packet=packet,
                timeout=timeout,
                stopping=stopping,
            )
        except BaseException:
            if proc.poll() is None:
                _terminate_process_group(proc)
            raise
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    _terminate_process_group(proc)
        return StructuredResult(
            reply,
            usage,
            model=resolved_model,
            harness="antigravity_cli",
            effort=resolved_effort,
        )


run_structured._afr_runtime_adapter = True
