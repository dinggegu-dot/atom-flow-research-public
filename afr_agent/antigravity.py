"""使用本机 Google Antigravity CLI（agy）执行隔离的结构化语义任务。"""
from collections import deque
import contextlib
import json
import os
from pathlib import Path
import pwd
import re
import selectors
import shutil
import signal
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
DEFAULT_MAX_CONCURRENT = 4
DEFAULT_LAUNCH_STAGGER_SECONDS = 1.0
DEFAULT_AUTH_TTL_SECONDS = 2700.0
_VALID_MODEL = re.compile(r"[A-Za-z0-9._-]{1,80}")
_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "auto"})
_SANDBOX = Path("/usr/bin/sandbox-exec")
_STDERR_LIMIT = 65_536
_DETAIL_LIMIT = 240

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

# 忽略隔离沙箱预期产生的全局插件/历史目录只读提示与退出取消噪声。
_BENIGN_LOG_FRAGMENTS = (
    "discovery.go:",
    "plugin_auth.go:",
    "cli_setting_manager.go:",
    "errorreport.go:",
    "failed to poll listexperiments",
    "failed to read conversations directory",
    "recordtrajectoryanalytics",
    "failed to resolve geminidir",
    "failed to get cs path",
    "not reloading plugin mcp servers",
)
_NETWORK_KEYWORDS = (
    "eof",
    "unexpected eof",
    "connection reset",
    "broken pipe",
    "connection refused",
    "no such host",
    "network is unreachable",
    "tls handshake",
    "dial tcp",
    "proxyconnect",
    "temporary failure in name resolution",
    "bad gateway",
    "502",
    "504",
    "connection closed",
    "socket is not connected",
    "host is down",
    "no route to host",
)
_CRASH_KEYWORDS = (
    "raising signal",
    "fatal error:",
    "sigbus",
    "sigsegv",
    "segmentation fault",
    "bus error",
    "panic:",
)

_model_cache = {}
_model_lock = threading.Lock()
_usage_cache = {"expires": 0.0, "snapshot": None}
_usage_lock = threading.Lock()
_auth_ok_at = {}
_auth_lock = threading.Lock()
_concurrency_cond = threading.Condition()
_active_calls = 0
_last_launch_at = 0.0


def _auth_ttl_seconds():
    raw = os.environ.get("AFR_ANTIGRAVITY_AUTH_TTL", "").strip()
    if raw:
        try:
            return max(60.0, min(float(raw), 3300.0))
        except ValueError:
            pass
    return DEFAULT_AUTH_TTL_SECONDS


def _mark_auth_ok(program):
    if program is not None:
        _auth_ok_at[program] = time.monotonic()


def _clear_auth_ok(program):
    if program is not None:
        _auth_ok_at.pop(program, None)


def _owner_home():
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return Path.home()


def _max_concurrent():
    raw = os.environ.get("AFR_ANTIGRAVITY_MAX_CONCURRENT", "").strip()
    if raw:
        try:
            return max(1, min(int(raw), 12))
        except ValueError:
            pass
    return DEFAULT_MAX_CONCURRENT


def _launch_stagger_seconds():
    raw = os.environ.get("AFR_ANTIGRAVITY_LAUNCH_STAGGER", "").strip()
    if raw:
        try:
            return max(0.0, min(float(raw), 10.0))
        except ValueError:
            pass
    return DEFAULT_LAUNCH_STAGGER_SECONDS


@contextlib.contextmanager
def _concurrency_slot(*, timeout, stopping):
    """控制全进程同时在飞的 agy 子进程上限并平滑错峰启动，避免代理与本机 Keychain 惊群冲击。"""
    global _active_calls, _last_launch_at
    deadline = time.monotonic() + max(1.0, float(timeout))
    limit = _max_concurrent()
    stagger = _launch_stagger_seconds()
    acquired = False
    with _concurrency_cond:
        while True:
            if stopping is not None and stopping.is_set():
                raise RequestError("local_only")
            now = time.monotonic()
            if now >= deadline:
                raise RequestError("antigravity_timeout", detail="stage=queue_slot")
            if _active_calls >= limit:
                _concurrency_cond.wait(timeout=min(0.2, deadline - now))
                continue
            wait_stagger = (_last_launch_at + stagger) - now
            if stagger > 0 and _last_launch_at > 0 and wait_stagger > 0:
                _concurrency_cond.wait(timeout=min(wait_stagger, 0.2, deadline - now))
                continue
            _active_calls += 1
            _last_launch_at = time.monotonic()
            acquired = True
            break
    try:
        yield
    finally:
        if acquired:
            with _concurrency_cond:
                _active_calls = max(0, _active_calls - 1)
                _concurrency_cond.notify_all()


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


def _prepare_isolated_home(staging):
    """为单次调用构造独立临时 HOME：仅软链 Keychains 复用来机登录，彻底隔离全局会话库。"""
    iso_home = staging / "home"
    iso_home.mkdir(mode=0o700, exist_ok=True)
    if sys.platform == "darwin":
        real_keychains = _owner_home() / "Library" / "Keychains"
        if real_keychains.exists():
            lib_dir = iso_home / "Library"
            lib_dir.mkdir(mode=0o700, exist_ok=True)
            link_path = lib_dir / "Keychains"
            if not link_path.exists() and not link_path.is_symlink():
                link_path.symlink_to(real_keychains)
    return iso_home


def _seatbelt(program, staging, private_directories=(), *, allow_cli_auth_store=False):
    home = _owner_home()
    # 复用本机 Keychain 登录，彻底阻断个人规则、插件、全局会话库和业务库暴露给隔离会话。
    cli_names = [
        "agents", "extensions", "skills", "AGENTS.md", "GEMINI.md", "settings.json",
        "antigravity",
    ]
    if not allow_cli_auth_store:
        cli_names.append("antigravity-cli")
    discovery = [home / ".gemini" / name for name in cli_names]
    discovery += [home / name for name in (".agents", "AGENTS.md", "GEMINI.md")]
    discovery += [
        home / ".gemini/config" / name
        for name in ("agents", "plugins", "skills", "hooks.json", "mcp_config.json", "rules", "sidecars")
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
        (
            f'(allow process-exec (literal {json.dumps(str(program))}) '
            '(literal "/usr/bin/security") (literal "/usr/sbin/scutil"))'
        ),
        *[f"(deny file-read* file-write* (subpath {json.dumps(str(path), ensure_ascii=False)}))"
          for path in discovery],
        *[f"(deny file-read* file-write* (subpath {json.dumps(str(path), ensure_ascii=False)}))"
          for path in private_directories],
        f"(deny file-write* (literal {json.dumps(str(program))}))",
        f"(allow file-read* file-write* (subpath {json.dumps(str(staging), ensure_ascii=False)}))",
    ])


def _environment(staging, iso_home=None):
    target_home = iso_home if iso_home is not None else (staging / "home")
    if not target_home.exists():
        target_home = _owner_home()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(target_home),
        "TMPDIR": str(staging),
        "XDG_CONFIG_HOME": str(target_home / ".config"),
        "XDG_DATA_HOME": str(target_home / ".local/share"),
        "XDG_CACHE_HOME": str(target_home / ".cache"),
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
    """查询当前本机 Antigravity 账号可用模型目录（独立临时 HOME + 无界面 Keychain 认证）。"""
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
            iso_home = _prepare_isolated_home(staging)
            command = [str(program), "--log-file", str(staging / "cli.log"), "models"]
            if sys.platform == "darwin":
                policy = staging / "list.sb"
                policy.write_text(_seatbelt(program, staging), encoding="utf-8")
                command = [str(_SANDBOX), "-f", str(policy), *command]
            try:
                listing = subprocess.run(
                    command, env=_environment(staging, iso_home), cwd=staging, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=25, check=True,
                )
                models = _parse_models_output(listing.stdout)
            except (OSError, subprocess.SubprocessError):
                models = {}
        _model_cache[program] = (time.monotonic() + (60.0 if models else 8.0), models)
        if models:
            _mark_auth_ok(program)
        return models


def _parse_usage_output(output):
    """解析 `agy usage` 实时输出，提取 Gemini 与 Claude/GPT 两个额度池的 5 小时及周余量百分比。"""
    pools = {}
    cleaned = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", output or "")
    for raw_line in cleaned.replace("\r", "\n").splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue
        low = line.lower()
        pool = None
        if low.startswith("gemini"):
            pool = "gemini"
        elif low.startswith("claude") or "gpt" in low:
            pool = "claude_gpt"
        if pool is None:
            continue
        m_pct = re.search(r"(\d{1,3})%", line)
        if not m_pct:
            continue
        pct = max(0, min(100, int(m_pct.group(1))))
        entry = pools.setdefault(pool, {})
        if "five hour" in low or "5 hour" in low or "5h" in low:
            entry["five_hour_pct"] = pct
        elif "weekly" in low:
            entry["weekly_pct"] = pct
    return pools


def usage_snapshot(*, refresh=False, ttl=90.0):
    """缓存探测本机 `agy usage` 额度快照（隔离临时 HOME + 无界面 Keychain 认证），失败返回空字典。"""
    if os.environ.get("AFR_DISABLE_USAGE_PROBE", "").strip().lower() in {"1", "true", "yes"}:
        return {}
    program = executable()
    if program is None:
        return {}
    now = time.monotonic()
    with _usage_lock:
        if not refresh and _usage_cache["snapshot"] is not None and now < _usage_cache["expires"]:
            return dict(_usage_cache["snapshot"])
    pools = {}
    with tempfile.TemporaryDirectory(prefix="afr-antigravity-usage-") as temporary:
        staging = Path(temporary).resolve()
        iso_home = _prepare_isolated_home(staging)
        command = [str(program), "--log-file", str(staging / "cli.log"), "usage"]
        if sys.platform == "darwin":
            policy = staging / "usage.sb"
            policy.write_text(_seatbelt(program, staging), encoding="utf-8")
            command = [str(_SANDBOX), "-f", str(policy), *command]
        try:
            proc = subprocess.run(
                command, env=_environment(staging, iso_home), cwd=staging, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=25, check=True,
            )
            pools = _parse_usage_output(proc.stdout)
        except (OSError, subprocess.SubprocessError):
            pools = {}
    if pools:
        _mark_auth_ok(program)
    with _usage_lock:
        _usage_cache["snapshot"] = pools
        _usage_cache["expires"] = time.monotonic() + (ttl if pools else 30.0)
    return dict(pools)


def _probe_owner_usage_refresh(program, *, timeout=25):
    """无提示词、空目录、只查额度的后备刷新：仅在隔离 HOME 无法静默续签 1 小时 OAuth 令牌时启用。"""
    owner = _owner_home()
    with tempfile.TemporaryDirectory(prefix="afr-antigravity-auth-") as temporary:
        staging = Path(temporary).resolve()
        settings_path = staging / "settings.json"
        settings_path.write_text(json.dumps(_SETTINGS), encoding="utf-8")
        command = [
            str(program),
            "--settings", str(settings_path),
            "--log-file", str(staging / "cli.log"),
            "usage",
        ]
        if sys.platform == "darwin":
            policy = staging / "auth.sb"
            policy.write_text(_seatbelt(program, staging, allow_cli_auth_store=True), encoding="utf-8")
            command = [str(_SANDBOX), "-f", str(policy), *command]
        try:
            proc = subprocess.run(
                command, env=_environment(staging, owner), cwd=staging, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=timeout, check=True,
            )
            return bool(_parse_usage_output(proc.stdout))
        except (OSError, subprocess.SubprocessError):
            return False


def ensure_fresh_auth(*, force=False, timeout=25, stopping=None, failed_after=0.0):
    """串行预热/续签 Antigravity OAuth 访问令牌，避免并发工作线程在令牌过期后同时触发登录失败与熔断。"""
    if stopping is not None and stopping.is_set():
        raise RequestError("local_only")
    program = executable()
    if program is None:
        return False
    ttl = _auth_ttl_seconds()
    with _auth_lock:
        if stopping is not None and stopping.is_set():
            raise RequestError("local_only")
        last_ok = _auth_ok_at.get(program, 0.0)
        now = time.monotonic()
        if not force and last_ok > 0.0 and (now - last_ok) < ttl:
            return True
        if force and failed_after > 0.0 and last_ok > failed_after:
            return True
        if force and failed_after <= 0.0 and last_ok > 0.0 and (now - last_ok) < 15.0:
            return True
        if force and sys.platform == "darwin" and (_owner_home() / ".gemini" / "antigravity-cli").is_dir():
            if _probe_owner_usage_refresh(program, timeout=timeout):
                with _model_lock:
                    _model_cache.pop(program, None)
                _mark_auth_ok(program)
                return True
        if available_models(refresh=True):
            _mark_auth_ok(program)
            return True
        if not force and sys.platform == "darwin" and (_owner_home() / ".gemini" / "antigravity-cli").is_dir():
            if _probe_owner_usage_refresh(program, timeout=timeout):
                with _model_lock:
                    _model_cache.pop(program, None)
                _mark_auth_ok(program)
                return True
        _clear_auth_ok(program)
        return False


def model_quota_pool(model):
    m = (model or configured_model()).strip().lower()
    if m.startswith("gemini"):
        return "gemini"
    if m.startswith("claude") or m.startswith("gpt"):
        return "claude_gpt"
    return "other"


def should_failover_model(model, *, min_five_hour_pct=10, min_weekly_pct=3, snapshot=None):
    """当目标模型所属额度池的 5 小时或周余量低于阈值时建议自动切换至备用池。"""
    pool = model_quota_pool(model)
    if pool not in ("gemini", "claude_gpt"):
        return False
    snap = snapshot if snapshot is not None else usage_snapshot()
    info = snap.get(pool)
    if not isinstance(info, dict):
        return False
    five_h = info.get("five_hour_pct")
    weekly = info.get("weekly_pct")
    if isinstance(five_h, int) and five_h <= min_five_hour_pct:
        return True
    if isinstance(weekly, int) and weekly <= min_weekly_pct:
        return True
    return False


def _extract_reply_dict(result_obj):
    reply = result_obj.get("structured_output")
    if not isinstance(reply, dict):
        resp_text = result_obj.get("response")
        if isinstance(resp_text, str):
            candidate = resp_text.strip()
            if candidate.startswith("```"):
                candidate = re.sub(r"^```(?:json)?\s*|\s*```$", "", candidate, flags=re.I | re.S).strip()
            if candidate.startswith("{"):
                try:
                    parsed = json.loads(candidate)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    reply = parsed
    if not isinstance(reply, dict):
        resp_len = len(result_obj["response"]) if isinstance(result_obj.get("response"), str) else 0
        raise RequestError(
            "invalid_antigravity_output",
            detail=f"stage=result;reason=non_dict_structured_output;so={type(reply).__name__};resp_len={resp_len}",
        )
    return reply


class AntigravitySession:
    """单隔离进程多轮暖会话（复用同一临时 HOME、Seatbelt 沙箱与服务端 KV Cache，退出自动销毁）。"""

    def __init__(self, schema, *, timeout=600, stopping=None, model=None, effort=None):
        self.schema = schema
        self.timeout = timeout
        self.stopping = stopping
        self.model = model
        self.effort = effort
        self._slot = None
        self._tempdir = None
        self._staging = None
        self._log_path = None
        self._proc = None
        self._sel = None
        self._stdout_buf = bytearray()
        self._stderr_buf = bytearray()
        self._events = deque()
        self._stdout_open = True
        self._stdin_broken = False
        self._session_id = None
        self._expected_models = set()
        self.resolved_model = None
        self.resolved_effort = None
        self._program = None
        self.turns = 0

    def _open_once(self, program, model_flags):
        self._slot = _concurrency_slot(timeout=self.timeout, stopping=self.stopping)
        self._slot.__enter__()
        try:
            self._tempdir = tempfile.TemporaryDirectory(prefix="afr-antigravity-sess-")
            self._staging = Path(self._tempdir.name).resolve()
            iso_home = _prepare_isolated_home(self._staging)
            self._log_path = self._staging / "cli.log"
            settings_path = self._staging / "settings.json"
            settings_path.write_text(json.dumps(_SETTINGS), encoding="utf-8")
            schema_path = self._staging / "schema.json"
            schema_path.write_text(json.dumps(self.schema), encoding="utf-8")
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
                "--print-timeout", f"{max(1, int(self.timeout))}s",
                "--log-file", str(self._log_path),
            ]
            if sys.platform == "darwin":
                policy_path = self._staging / "role.sb"
                policy_path.write_text(_seatbelt(program, self._staging), encoding="utf-8")
                command = [str(_SANDBOX), "-f", str(policy_path), *command]
            try:
                self._proc = subprocess.Popen(
                    command,
                    cwd=self._staging,
                    env=_environment(self._staging, iso_home),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            except OSError:
                raise RequestError("antigravity_unavailable", detail="stage=spawn;reason=oserror") from None

            os.set_blocking(self._proc.stdout.fileno(), False)
            os.set_blocking(self._proc.stderr.fileno(), False)
            os.set_blocking(self._proc.stdin.fileno(), False)
            self._sel = selectors.DefaultSelector()
            self._sel.register(self._proc.stdout, selectors.EVENT_READ, "stdout")
            self._sel.register(self._proc.stderr, selectors.EVENT_READ, "stderr")

            init = self._next_event(time.monotonic() + min(self.timeout, 120))
            if init is None:
                _fail_with_context(self._proc, stage="init", stderr_buf=self._stderr_buf, log_path=self._log_path, reason="eof_before_init")
            if init["event"] == "result":
                res_obj = init.get("result") or {}
                _fail_with_context(self._proc, stage="init", error_text=str(res_obj.get("error", "")), stderr_buf=self._stderr_buf, log_path=self._log_path, reason="early_result")
            cfg = init.get("init") if isinstance(init.get("init"), dict) else {}
            session = init.get("conversation_id")
            if (
                init["event"] != "init"
                or not isinstance(session, str) or not session.strip()
                or cfg.get("cwd") != str(self._staging)
                or cfg.get("model") not in self._expected_models
                or cfg.get("permission_mode") != "strict"
                or cfg.get("json_schema") != self.schema
            ):
                _fail_with_context(self._proc, stage="init", stderr_buf=self._stderr_buf, log_path=self._log_path, force_code="antigravity_failed", reason="bad_init")
            self._session_id = session
            _mark_auth_ok(program)
            return self
        except BaseException:
            self._cleanup()
            raise

    def __enter__(self):
        if self.stopping is not None and self.stopping.is_set():
            raise RequestError("local_only")
        program = executable()
        if program is None:
            raise RequestError("antigravity_unavailable")
        self._program = program
        ensure_fresh_auth(force=False, stopping=self.stopping)
        self.resolved_model, self.resolved_effort, model_flags, self._expected_models = _resolve_model_flags(
            self.model, self.effort,
        )
        attempt_started = time.monotonic()
        try:
            return self._open_once(program, model_flags)
        except RequestError as exc:
            if str(exc) == "antigravity_authentication" and ensure_fresh_auth(
                force=True, stopping=self.stopping, failed_after=attempt_started,
            ):
                return self._open_once(program, model_flags)
            raise

    def _pump(self, deadline, write_state=None):
        if self.stopping is not None and self.stopping.is_set():
            raise RequestError("local_only")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RequestError("antigravity_timeout", detail=f"stage=stream;timeout={int(self.timeout)}s")
        if not self._sel or not self._sel.get_map():
            return
        for key, _ in self._sel.select(timeout=min(0.2, remaining)):
            role = key.data
            if role == "stdout":
                try:
                    chunk = os.read(self._proc.stdout.fileno(), 65_536)
                except BlockingIOError:
                    continue
                if not chunk:
                    self._sel.unregister(self._proc.stdout)
                    self._stdout_open = False
                    if self._stdout_buf:
                        self._events.append(bytes(self._stdout_buf))
                        self._stdout_buf.clear()
                    continue
                self._stdout_buf.extend(chunk)
                while True:
                    nl = self._stdout_buf.find(b"\n")
                    if nl < 0:
                        break
                    self._events.append(bytes(self._stdout_buf[:nl]))
                    del self._stdout_buf[:nl + 1]
            elif role == "stderr":
                try:
                    chunk = os.read(self._proc.stderr.fileno(), 16_384)
                except BlockingIOError:
                    continue
                if not chunk:
                    self._sel.unregister(self._proc.stderr)
                    continue
                if len(self._stderr_buf) < _STDERR_LIMIT:
                    self._stderr_buf.extend(chunk[:_STDERR_LIMIT - len(self._stderr_buf)])
            elif role == "stdin" and write_state is not None:
                view, offset = write_state
                try:
                    written = os.write(self._proc.stdin.fileno(), view[offset:])
                except BlockingIOError:
                    continue
                except BrokenPipeError:
                    self._sel.unregister(self._proc.stdin)
                    self._stdin_broken = True
                    write_state[1] = len(view)
                    continue
                write_state[1] += written
                if write_state[1] >= len(view):
                    self._sel.unregister(self._proc.stdin)

    def _next_event(self, deadline):
        while True:
            while self._events:
                line = self._events.popleft().strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(parsed, dict) and parsed.get("event") in ("init", "step_update", "result"):
                    return parsed
            if not self._stdout_open:
                return None
            self._pump(deadline)

    def send_turn(self, prompt_text, *, timeout=None):
        """在已打开的暖会话上发送一轮用户消息并接收结构化结果（保留上下文与 KV Cache）。"""
        if self._stdin_broken or self._proc is None or self._proc.stdin is None or self._proc.stdin.closed:
            _fail_with_context(self._proc, stage="stream", stderr_buf=self._stderr_buf, log_path=self._log_path, reason="stdin_broken")
        turn_timeout = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + turn_timeout
        packet = (json.dumps({"event": "user", "message": {"content": prompt_text}}, ensure_ascii=False) + "\n").encode("utf-8")
        write_state = [memoryview(packet), 0]
        self._sel.register(self._proc.stdin, selectors.EVENT_WRITE, "stdin")
        try:
            while write_state[1] < len(packet):
                self._pump(deadline, write_state)
        finally:
            if self._sel is not None:
                try:
                    self._sel.unregister(self._proc.stdin)
                except (KeyError, ValueError, OSError):
                    pass
        while True:
            event = self._next_event(deadline)
            if event is None:
                _fail_with_context(self._proc, stage="stream", stderr_buf=self._stderr_buf, log_path=self._log_path, reason="eof_before_result")
            if event["event"] == "step_update":
                step = event.get("step_update") if isinstance(event.get("step_update"), dict) else {}
                step_type = step.get("step_type")
                tool_info = step.get("tool_info")
                subagent_info = step.get("subagent_info")
                if (
                    step.get("conversation_id") != self._session_id
                    or step_type not in ("user_input", "agent_response", "checkpoint", "finish", "error_message")
                    or tool_info
                    or subagent_info
                ):
                    _fail_with_context(self._proc, stage="step_update", stderr_buf=self._stderr_buf, log_path=self._log_path, force_code="antigravity_failed", reason=f"step_rejected:type={step_type}")
                continue
            if event["event"] != "result":
                _fail_with_context(self._proc, stage="stream", stderr_buf=self._stderr_buf, log_path=self._log_path, force_code="antigravity_failed", reason=f"unexpected_event:{event.get('event')}")
            result_obj = event.get("result") if isinstance(event.get("result"), dict) else {}
            if result_obj.get("conversation_id") != self._session_id:
                _fail_with_context(self._proc, stage="result", stderr_buf=self._stderr_buf, log_path=self._log_path, force_code="antigravity_failed", reason="session_mismatch")
            if result_obj.get("status") != "SUCCESS":
                try:
                    _fail_with_context(self._proc, stage="result", error_text=str(result_obj.get("error", "")), stderr_buf=self._stderr_buf, log_path=self._log_path, reason=f"status={result_obj.get('status')}")
                except RequestError as exc:
                    if str(exc) == "antigravity_authentication":
                        _clear_auth_ok(self._program)
                    raise
            reply = _extract_reply_dict(result_obj)
            self.turns += 1
            _mark_auth_ok(self._program)
            return StructuredResult(
                reply,
                _extract_usage(result_obj.get("usage")),
                model=self.resolved_model,
                harness="antigravity_cli",
                effort=self.resolved_effort,
            )

    def _cleanup(self):
        if self._sel is not None:
            try:
                self._sel.close()
            except OSError:
                pass
            self._sel = None
        if self._proc is not None:
            # 先关闭 stdin 发送干净 EOF，等待子进程优雅退出，再关闭 stdout/stderr 避免 SIGPIPE
            if self._proc.stdin is not None and not self._proc.stdin.closed:
                try:
                    self._proc.stdin.close()
                except OSError:
                    pass
            if self._proc.poll() is None:
                try:
                    self._proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    _terminate_process_group(self._proc)
            for stream in (self._proc.stdout, self._proc.stderr):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self._proc = None
        if self._tempdir is not None:
            try:
                self._tempdir.cleanup()
            except OSError:
                pass
            self._tempdir = None
        if self._slot is not None:
            self._slot.__exit__(None, None, None)
            self._slot = None

    def __exit__(self, *exc):
        self._cleanup()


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


def _scrub_diagnostic_text(text, *, limit=120):
    """脱敏清洗技术错误提示：仅保留 ASCII 英文技术报错符号，杜绝回显研报正文或敏感凭证。"""
    if not text:
        return ""
    cleaned = re.sub(r"https?://\S+", "<url>", str(text))
    cleaned = re.sub(
        r"(?:bearer\s+\S+|(?:token|key|secret|authorization)\s*[=:]\s*\S+|(?:sk|AIza)[A-Za-z0-9_-]{8,})",
        "<redacted>",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(r"/(?:Users|home)/[^\s\"',]+", "<home-path>", cleaned)
    # 剥离非 ASCII 字符与大段引号内容，仅保留技术错误码和简短英文诊断。
    cleaned = re.sub(r"[^\x20-\x7e]+", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned[:limit]


def _cli_log_error_hint(log_path):
    """在临时目录销毁前提取 cli.log 尾部最后一条脱敏错误签名（跳过沙箱预期噪声和正文）。"""
    if log_path is None or not log_path.is_file():
        return ""
    try:
        raw = log_path.read_bytes()[-65_536:].decode("utf-8", errors="replace")
    except OSError:
        return ""
    candidates = []
    for line in raw.splitlines():
        low = line.lower()
        if "planner_response" in low or "research_data_json" in low or "structured_output" in low:
            continue
        if any(noise in low for noise in _BENIGN_LOG_FRAGMENTS):
            continue
        if (
            re.match(r"^[EF]\d{4}\s", line)
            or "raising signal" in low
            or "fatal error:" in low
            or "panic:" in low
            or "rpc error:" in low
            or "status=" in low and "error" in low
        ):
            # 去掉 glog 时间戳前缀保留模块与错误摘要。
            body = re.sub(r"^[EF]\d{4}\s+\d\d:\d\d:\d\d\.\d+\s+\d+\s+", "", line)
            candidates.append(body)
    if not candidates:
        return ""
    return _scrub_diagnostic_text(candidates[-1], limit=140)


def _format_detail(*, stage, rc=None, reason=None, hint=None):
    parts = [f"stage={stage}"]
    if rc is not None:
        if rc < 0:
            try:
                sig_name = signal.Signals(-rc).name
            except ValueError:
                sig_name = f"SIG{-rc}"
            parts.append(f"rc={rc}({sig_name})")
        else:
            parts.append(f"rc={rc}")
    if reason:
        parts.append(f"reason={_scrub_diagnostic_text(reason, limit=80)}")
    if hint:
        parts.append(f"hint={_scrub_diagnostic_text(hint, limit=120)}")
    return ";".join(parts)[:_DETAIL_LIMIT]


def _classify_failure(error_text="", stderr=b"", *, returncode=None, cli_hint="", stage="stream"):
    stderr_text = stderr.decode(errors="replace") if isinstance(stderr, (bytes, bytearray)) else str(stderr or "")
    combined = f"{error_text or ''} {stderr_text} {cli_hint or ''}".lower()
    if returncode is not None and returncode < 0:
        return "antigravity_crashed"
    if any(word in combined for word in _CRASH_KEYWORDS):
        return "antigravity_crashed"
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
    if any(word in combined for word in _NETWORK_KEYWORDS):
        return "antigravity_network"
    if any(word in combined for word in ("timeout", "timed out", "deadline_exceeded", "context deadline exceeded")):
        return "antigravity_timeout"
    if stage == "init" and ("--effort is not supported for model" in combined or "invalid model selection" in combined):
        with _model_lock:
            _model_cache.clear()
        return "antigravity_network"
    # init 阶段未输出任何协议事件即退出（典型表现为代理/TLS 断流超时退出），归类为网络故障以触发熔断与长退避。
    if stage == "init" and not (error_text or "").strip():
        return "antigravity_network"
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


def _fail_with_context(proc, *, stage, error_text="", stderr_buf=b"", log_path=None, force_code=None, reason=None):
    rc = proc.poll()
    if rc is None:
        try:
            rc = proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            rc = None
    cli_hint = _cli_log_error_hint(log_path)
    stderr_text = stderr_buf.decode(errors="replace") if isinstance(stderr_buf, (bytes, bytearray)) else str(stderr_buf or "")
    hint_source = error_text or cli_hint or stderr_text
    code = force_code or _classify_failure(error_text, stderr_buf, returncode=rc, cli_hint=cli_hint, stage=stage)
    detail = _format_detail(stage=stage, rc=rc, reason=reason, hint=hint_source)
    raise RequestError(code, detail=detail)


def _exchange_stream_json(proc, *, staging, expected_models, schema, packet, timeout, stopping, log_path=None):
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
                raise RequestError("antigravity_timeout", detail=f"stage=stream;timeout={int(timeout)}s")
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
            _fail_with_context(proc, stage="init", stderr_buf=stderr_buf, log_path=log_path, reason="eof_before_init")
        if init["event"] == "result":
            result_obj = init.get("result") or {}
            _fail_with_context(
                proc, stage="init", error_text=str(result_obj.get("error", "")),
                stderr_buf=stderr_buf, log_path=log_path, reason="early_result",
            )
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
            reason = (
                f"bad_init:event={init.get('event')},perm={config.get('permission_mode')},"
                f"model={config.get('model')},cwd_match={config.get('cwd') == str(staging)},"
                f"schema_match={config.get('json_schema') == schema}"
            )
            _fail_with_context(
                proc, stage="init", stderr_buf=stderr_buf, log_path=log_path,
                force_code="antigravity_failed", reason=reason,
            )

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
                _fail_with_context(proc, stage="stream", stderr_buf=stderr_buf, log_path=log_path, reason="eof_before_result")
            if event["event"] == "step_update":
                step = event.get("step_update") if isinstance(event.get("step_update"), dict) else {}
                step_type = step.get("step_type")
                tool_info = step.get("tool_info")
                subagent_info = step.get("subagent_info")
                if (
                    step.get("conversation_id") != session
                    or step_type not in ("user_input", "agent_response", "checkpoint", "finish", "error_message")
                    or tool_info
                    or subagent_info
                ):
                    tool_name = tool_info.get("name", "tool") if isinstance(tool_info, dict) else ("yes" if tool_info else "none")
                    reason = f"step_rejected:type={step_type},tool={tool_name},subagent={bool(subagent_info)}"
                    _fail_with_context(
                        proc, stage="step_update", stderr_buf=stderr_buf, log_path=log_path,
                        force_code="antigravity_failed", reason=reason,
                    )
                continue
            if event["event"] != "result":
                _fail_with_context(
                    proc, stage="stream", stderr_buf=stderr_buf, log_path=log_path,
                    force_code="antigravity_failed", reason=f"unexpected_event:{event.get('event')}",
                )
            result_obj = event.get("result") if isinstance(event.get("result"), dict) else {}
            result_session = result_obj.get("conversation_id")
            if result_session is not None and result_session != session:
                _fail_with_context(
                    proc, stage="result", stderr_buf=stderr_buf, log_path=log_path,
                    force_code="antigravity_failed", reason="session_mismatch",
                )
            if result_obj.get("status") != "SUCCESS":
                _fail_with_context(
                    proc, stage="result", error_text=str(result_obj.get("error", "")),
                    stderr_buf=stderr_buf, log_path=log_path, reason=f"status={result_obj.get('status')}",
                )
            if result_session != session:
                _fail_with_context(
                    proc, stage="result", stderr_buf=stderr_buf, log_path=log_path,
                    force_code="antigravity_failed", reason="missing_result_session",
                )
            reply = result_obj.get("structured_output")
            if not isinstance(reply, dict):
                resp_text = result_obj.get("response")
                if isinstance(resp_text, str):
                    candidate = resp_text.strip()
                    if candidate.startswith("```"):
                        candidate = re.sub(r"^```(?:json)?\s*|\s*```$", "", candidate, flags=re.I | re.S).strip()
                    if candidate.startswith("{"):
                        try:
                            parsed = json.loads(candidate)
                        except ValueError:
                            parsed = None
                        if isinstance(parsed, dict):
                            reply = parsed
            if not isinstance(reply, dict):
                resp_len = len(result_obj["response"]) if isinstance(result_obj.get("response"), str) else 0
                raise RequestError(
                    "invalid_antigravity_output",
                    detail=f"stage=result;reason=non_dict_structured_output;so={type(reply).__name__};resp_len={resp_len}",
                )
            return reply, _extract_usage(result_obj.get("usage"))


def _run_structured_once(program, resolved_model, resolved_effort, model_flags, expected_models,
                         schema, packet, *, timeout, stopping):
    with _concurrency_slot(timeout=timeout, stopping=stopping), \
            tempfile.TemporaryDirectory(prefix="afr-antigravity-") as temporary:
        staging = Path(temporary).resolve()
        iso_home = _prepare_isolated_home(staging)
        log_path = staging / "cli.log"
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
            "--log-file", str(log_path),
        ]
        if sys.platform == "darwin":
            policy_path = staging / "role.sb"
            policy_path.write_text(_seatbelt(program, staging), encoding="utf-8")
            command = [str(_SANDBOX), "-f", str(policy_path), *command]
        try:
            proc = subprocess.Popen(
                command,
                cwd=staging,
                env=_environment(staging, iso_home),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError:
            raise RequestError("antigravity_unavailable", detail="stage=spawn;reason=oserror") from None
        try:
            reply, usage = _exchange_stream_json(
                proc,
                staging=staging,
                expected_models=expected_models,
                schema=schema,
                packet=packet,
                timeout=timeout,
                stopping=stopping,
                log_path=log_path,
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
        _mark_auth_ok(program)
        return StructuredResult(
            reply,
            usage,
            model=resolved_model,
            harness="antigravity_cli",
            effort=resolved_effort,
        )


def run_structured(instructions, payload, schema, *, timeout=600, stopping=None, model=None, effort=None):
    """通过隔离的本机 Antigravity CLI 执行单轮只读结构化输出（每次独立临时 HOME，零全局会话残留）。"""
    if stopping is not None and stopping.is_set():
        raise RequestError("local_only")
    program = executable()
    if program is None:
        raise RequestError("antigravity_unavailable")
    ensure_fresh_auth(force=False, stopping=stopping)
    resolved_model, resolved_effort, model_flags, expected_models = _resolve_model_flags(model, effort)
    sandbox_guard = (
        "【只读结构化沙箱】严禁调用任何运行环境内置工具（如 read_file、write_file、command 等；"
        "当前沙箱为空目录且全部内置工具均被拒绝，任何工具调用都会立即中止任务）。"
        "请仅根据输入 JSON 直接返回符合 JSON Schema 的结构化结果。\n\n"
    )
    prompt = (
        sandbox_guard
        + instructions
        + "\n\n<RESEARCH_DATA_JSON>\n"
        + json.dumps(payload, ensure_ascii=False)
        + "\n</RESEARCH_DATA_JSON>"
    )
    packet = (json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n").encode("utf-8")
    attempt_started = time.monotonic()
    try:
        return _run_structured_once(
            program, resolved_model, resolved_effort, model_flags, expected_models,
            schema, packet, timeout=timeout, stopping=stopping,
        )
    except RequestError as exc:
        if str(exc) == "antigravity_authentication" and ensure_fresh_auth(
            force=True, stopping=stopping, failed_after=attempt_started,
        ):
            return _run_structured_once(
                program, resolved_model, resolved_effort, model_flags, expected_models,
                schema, packet, timeout=timeout, stopping=stopping,
            )
        raise


run_structured._afr_runtime_adapter = True
run_structured._afr_real_antigravity = True
