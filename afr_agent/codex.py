"""使用现有 Codex 登录执行隔离的结构化语义任务。"""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time

from .library import RequestError


MODEL = "gpt-6.1-terra"
REASONING_EFFORT = "medium"
_VALID_MODEL = re.compile(r"[A-Za-z0-9._-]{1,80}")
_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


class StructuredResult(dict):
    def __init__(self, output, usage, *, model=None, harness="codex_exec", effort=None):
        super().__init__(output)
        self.usage = usage
        self.model = model or MODEL
        self.harness = harness
        self.effort = effort


def configured_model():
    override = os.environ.get("AFR_CODEX_MODEL", "").strip()
    if override and _VALID_MODEL.fullmatch(override):
        return override
    return MODEL


def configured_reasoning_effort():
    override = os.environ.get("AFR_CODEX_REASONING_EFFORT", "").strip().lower()
    if override in _VALID_EFFORTS:
        return override
    return REASONING_EFFORT


def _completed_usage(events):
    keys = ("input_tokens", "cached_input_tokens", "output_tokens")
    for line in reversed((events or b"").splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "turn.completed":
            usage = event.get("usage")
            if isinstance(usage, dict) and all(type(usage.get(key)) is int and usage[key] >= 0 for key in keys):
                return {key: usage[key] for key in keys}
            break
    return None


def _event_error_text(events):
    messages = []
    for line in (events or b"").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") in {"error", "turn.failed", "response.failed"} or "error" in event:
            error = event.get("error")
            if isinstance(error, dict):
                messages.extend(str(error.get(field, "")) for field in ("code", "type", "message") if error.get(field))
            elif isinstance(error, str):
                messages.append(error)
            if isinstance(event.get("message"), str):
                messages.append(event["message"])
    return " ".join(messages)


def _classify_failure(stdout, stderr):
    combined = ((stderr or b"").decode(errors="replace") + " " + _event_error_text(stdout)).lower()
    if any(word in combined for word in ("401", "unauthorized", "authentication", "log in", "login required",
                                         "invalid api key")):
        return "codex_authentication"
    if any(word in combined for word in ("429", "rate limit", "rate_limit", "too many requests",
                                         "quota", "overloaded", "capacity", "503")):
        return "codex_rate_limited"
    if any(word in combined for word in ("context_length_exceeded", "maximum context length",
                                         "too many tokens", "prompt is too long", "request too large")):
        return "codex_context_too_large"
    return "codex_failed"


def _terminate_process_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except OSError:
            proc.kill()
        proc.wait(timeout=2)


def _run_interruptible(argv, *, cwd, env, prompt_bytes, timeout, stopping, base):
    if stopping.is_set():
        raise RequestError("local_only")
    prompt_path = base / "prompt.txt"
    stdout_path = base / "stdout.log"
    stderr_path = base / "stderr.log"
    prompt_path.write_bytes(prompt_bytes)
    with prompt_path.open("rb") as stdin_fp, stdout_path.open("wb") as stdout_fp, stderr_path.open("wb") as stderr_fp:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=stdin_fp, stdout=stdout_fp, stderr=stderr_fp,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        try:
            while True:
                if proc.poll() is not None:
                    break
                if stopping.is_set():
                    _terminate_process_group(proc)
                    raise RequestError("local_only")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _terminate_process_group(proc)
                    raise RequestError("codex_timeout")
                try:
                    proc.wait(timeout=min(0.2, remaining))
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            if proc.poll() is None:
                _terminate_process_group(proc)
            raise
    return subprocess.CompletedProcess(
        argv, proc.returncode, stdout=stdout_path.read_bytes(), stderr=stderr_path.read_bytes(),
    )


def measured(runner, instructions, payload, schema, *, stopping=None, model=None, effort=None):
    """给回执记录完成的模型调用耗时和输入大小，省去正文日志。"""
    size = len((instructions + "\n" + json.dumps(payload, ensure_ascii=False)).encode())
    start = time.monotonic()
    kwargs = {}
    if stopping is not None:
        kwargs["stopping"] = stopping
    if model is not None:
        kwargs["model"] = model
    if effort is not None:
        kwargs["effort"] = effort
    if kwargs and getattr(runner, "_afr_runtime_adapter", False):
        result = runner(instructions, payload, schema, **kwargs)
    else:
        result = runner(instructions, payload, schema)
    timing = {"elapsed_ms": round((time.monotonic() - start) * 1000), "input_bytes": size}
    if isinstance(result, StructuredResult):
        timing["model"] = result.model
        timing["harness"] = result.harness
        if result.effort is not None:
            timing["effort"] = result.effort
        if result.usage is not None:
            timing["usage"] = result.usage
    return result, timing


def run_structured(instructions, payload, schema, *, timeout=600, stopping=None, model=None, effort=None):
    binary = shutil.which("codex")
    if not binary:
        raise RequestError("codex_unavailable")
    resolved_model = model if (isinstance(model, str) and _VALID_MODEL.fullmatch(model)) else configured_model()
    resolved_effort = effort if (isinstance(effort, str) and effort in _VALID_EFFORTS) else configured_reasoning_effort()
    with tempfile.TemporaryDirectory(prefix="afr-codex-") as temporary:
        base = Path(temporary)
        schema_file = base / "schema.json"
        schema_file.write_text(json.dumps(schema))
        output = base / "result.json"
        argv = [binary, "exec", "--model", resolved_model, "--ignore-user-config", "--ignore-rules", "--ephemeral",
                "--skip-git-repo-check", "--sandbox", "read-only", "-c", 'approval_policy="never"',
                "-c", "mcp_servers={}", "-c", 'web_search="disabled"', "-c", 'model_provider="openai"',
                "-c", f'model_reasoning_effort="{resolved_effort}"']
        for feature in ("shell_tool", "unified_exec", "multi_agent", "multi_agent_v2", "hooks", "apps",
                        "plugins", "browser_use", "browser_use_external", "in_app_browser",
                        "skill_mcp_dependency_install"):
            argv.extend(["--disable", feature])
        argv.extend(["--json", "--output-schema", str(schema_file), "--output-last-message", str(output), "-"])
        prompt = (
            instructions
            + "\n\n<RESEARCH_DATA_JSON>\n"
            + json.dumps(payload, ensure_ascii=False)
            + "\n</RESEARCH_DATA_JSON>"
        )
        # 复用本机登录，隔离项目配置、第三方端点和其他凭据。
        environment = {key: os.environ[key] for key in ("HOME", "PATH", "LANG", "LC_ALL",
                       "TMPDIR", "USER", "LOGNAME", "CODEX_HOME") if key in os.environ}
        try:
            if stopping is not None:
                proc = _run_interruptible(
                    argv, cwd=base, env=environment, prompt_bytes=prompt.encode(),
                    timeout=timeout, stopping=stopping, base=base,
                )
            else:
                proc = subprocess.run(argv, cwd=base, env=environment, input=prompt.encode(),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RequestError("codex_timeout") from None
        except OSError:
            raise RequestError("codex_unavailable") from None
        if proc.returncode or not output.is_file():
            raise RequestError(_classify_failure(proc.stdout, proc.stderr))
        try:
            result = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise RequestError("invalid_codex_output") from None
        if not isinstance(result, dict):
            raise RequestError("invalid_codex_output")
        return StructuredResult(result, _completed_usage(proc.stdout), model=resolved_model,
                                harness="codex_exec", effort=resolved_effort)


run_structured._afr_runtime_adapter = True
