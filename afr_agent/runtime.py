"""AFR 多运行时路由：支持自由选择 Codex、Google Antigravity 或按角色混搭。"""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil

from . import antigravity, codex
from .intake import private_json
from .library import RequestError


CODEX = "codex"
ANTIGRAVITY = "antigravity"
RUNTIMES = (CODEX, ANTIGRAVITY)
ROLES = ("article_reader", "article_reviewer", "knowledge_propose", "knowledge_review")
ARTICLE_ROLES = ("article_reader", "article_reviewer")
KNOWLEDGE_ROLES = ("knowledge_propose", "knowledge_review")
DESTINATIONS = {
    CODEX: "OpenAI Codex",
    ANTIGRAVITY: "Google Antigravity",
}
HARNESSES = {
    CODEX: "codex_exec",
    ANTIGRAVITY: "antigravity_cli",
}
ALLOWED_DESTINATIONS = frozenset(DESTINATIONS.values())
ALLOWED_HARNESSES = frozenset(HARNESSES.values())
_VALID_MODEL = re.compile(r"[A-Za-z0-9._-]{1,80}")


@dataclass(frozen=True)
class Route:
    runtime: str = CODEX
    model: str | None = None
    effort: str | None = None
    fallback_runtime: str | None = None
    fallback_model: str | None = None
    fallback_effort: str | None = None

    @property
    def destination(self):
        return DESTINATIONS[self.runtime]

    @property
    def harness(self):
        return HARNESSES[self.runtime]

    @property
    def resolved_model(self):
        if self.model is not None:
            return self.model
        return codex.configured_model() if self.runtime == CODEX else antigravity.configured_model()

    @property
    def resolved_effort(self):
        if self.effort is not None:
            return self.effort
        if self.runtime == CODEX:
            return codex.configured_reasoning_effort()
        return antigravity.configured_effort(self.resolved_model)

    @property
    def fallback_route(self):
        if self.fallback_runtime is None and self.fallback_model is None and self.fallback_effort is None:
            return None
        return Route(
            runtime=self.fallback_runtime or self.runtime,
            model=self.fallback_model,
            effort=self.fallback_effort,
        )

    @property
    def is_default_codex(self):
        return (self.runtime == CODEX and self.model is None and self.effort is None
                and self.fallback_route is None)

    def to_dict(self):
        data = {
            "runtime": self.runtime,
            "destination": self.destination,
            "harness": self.harness,
            "model": self.resolved_model,
            "effort": self.resolved_effort,
        }
        fb = self.fallback_route
        if fb is not None:
            data["fallback"] = fb.to_dict()
        return data


@dataclass(frozen=True)
class RuntimeConfig:
    default: Route = Route()
    roles: tuple[tuple[str, Route], ...] = ()

    def for_role(self, role):
        if role not in ROLES:
            raise RequestError("invalid_request")
        for name, route in self.roles:
            if name == role:
                return route
        return self.default

    def required_destinations(self, roles=ROLES):
        dests = set()
        for role in roles:
            route = self.for_role(role)
            dests.add(route.destination)
            fb = route.fallback_route
            if fb is not None:
                dests.add(fb.destination)
        return frozenset(dests)

    def resolve_for_role(self, role, *, min_five_hour_pct=10):
        """按本机实时额度状态解析角色路由：主池 5h 额度低于阈值且配置了备用池时平滑切换至备用池。"""
        route = self.for_role(role)
        fb = route.fallback_route
        if fb is None or route.runtime != ANTIGRAVITY:
            return route
        if antigravity.should_failover_model(route.resolved_model, min_five_hour_pct=min_five_hour_pct):
            return fb
        return route

    def is_default_codex(self, roles=ROLES):
        return all(self.for_role(role).is_default_codex for role in roles)

    def signature(self, roles=ROLES):
        """默认 Codex 路由返回 None 以完全复用历史缓存合同；其余路由返回确定性指纹载荷。"""
        if self.is_default_codex(roles):
            return None
        return [
            [role, route.runtime, route.resolved_model, route.resolved_effort]
            for role in roles
            for route in (self.for_role(role),)
        ]

    def to_dict(self):
        return {
            "default": self.default.to_dict(),
            "roles": {role: self.for_role(role).to_dict() for role in ROLES},
            "required_destinations": sorted(self.required_destinations()),
        }


DEFAULT_CONFIG = RuntimeConfig()


def _validate_route(route, *, error_code="invalid_model_config"):
    if route.runtime not in RUNTIMES:
        raise RequestError(error_code)
    if route.model is not None:
        if not isinstance(route.model, str) or not _VALID_MODEL.fullmatch(route.model):
            raise RequestError(error_code)
    if route.effort is not None:
        if not isinstance(route.effort, str):
            raise RequestError(error_code)
        valid_efforts = codex._VALID_EFFORTS if route.runtime == CODEX else antigravity._VALID_EFFORTS
        if route.effort not in valid_efforts:
            raise RequestError(error_code)
    if route.runtime == ANTIGRAVITY:
        resolved_model = route.resolved_model
        resolved_effort = route.resolved_effort
        if resolved_model in antigravity.MODEL_REGISTRY:
            if resolved_effort not in antigravity.MODEL_REGISTRY[resolved_model][1]:
                raise RequestError(error_code)
    return route


def _parse_route_dict(raw, *, fallback_runtime=CODEX, error_code="invalid_model_config", allow_fallback=True):
    if not isinstance(raw, dict):
        raise RequestError(error_code)
    allowed_keys = {"runtime", "model", "effort", "fallback"} if allow_fallback else {"runtime", "model", "effort"}
    if not raw or set(raw) - allowed_keys:
        raise RequestError(error_code)
    runtime_name = raw.get("runtime", fallback_runtime)
    if not isinstance(runtime_name, str):
        raise RequestError(error_code)
    runtime_name = runtime_name.strip().lower()
    model = raw.get("model")
    if model is not None:
        if not isinstance(model, str) or not model.strip():
            raise RequestError(error_code)
        model = model.strip()
    effort = raw.get("effort")
    if effort is not None:
        if not isinstance(effort, str) or not effort.strip():
            raise RequestError(error_code)
        effort = effort.strip().lower()
    fb_runtime = fb_model = fb_effort = None
    if allow_fallback and "fallback" in raw and raw["fallback"] is not None:
        fb = _parse_route_dict(raw["fallback"], fallback_runtime=runtime_name, error_code=error_code, allow_fallback=False)
        fb_runtime, fb_model, fb_effort = fb.runtime, fb.model, fb.effort
    return _validate_route(
        Route(
            runtime=runtime_name, model=model, effort=effort,
            fallback_runtime=fb_runtime, fallback_model=fb_model, fallback_effort=fb_effort,
        ),
        error_code=error_code,
    )


def _check_config_isolation(path, *, vault=None, inbox=None):
    for root in (vault, inbox):
        if root is None:
            continue
        root_path = Path(root).expanduser()
        if path.resolve().is_relative_to(root_path.resolve()) or path.absolute().is_relative_to(root_path.absolute()):
            raise RequestError("invalid_model_config")


def _load_file(config_path, *, vault=None, inbox=None):
    path = Path(config_path).expanduser()
    _check_config_isolation(path, vault=vault, inbox=inbox)
    try:
        raw = private_json(path, 256 * 1024)
    except (OSError, ValueError):
        raise RequestError("invalid_model_config") from None
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise RequestError("invalid_model_config")
    keys = set(raw) - {"version", "comment"}
    if "default" in keys and keys & {"runtime", "model", "effort"}:
        raise RequestError("invalid_model_config")
    if keys - {"default", "roles", "runtime", "model", "effort"}:
        raise RequestError("invalid_model_config")
    if "default" in raw:
        default_route = _parse_route_dict(raw["default"])
    elif keys & {"runtime", "model", "effort"}:
        shorthand = {k: raw[k] for k in ("runtime", "model", "effort") if k in raw}
        default_route = _parse_route_dict(shorthand)
    else:
        default_route = Route()
    role_entries = []
    if "roles" in raw:
        roles_raw = raw["roles"]
        if not isinstance(roles_raw, dict) or set(roles_raw) - set(ROLES):
            raise RequestError("invalid_model_config")
        for role_name in ROLES:
            if role_name in roles_raw:
                role_entries.append((
                    role_name,
                    _parse_route_dict(roles_raw[role_name], fallback_runtime=default_route.runtime),
                ))
    return RuntimeConfig(default=default_route, roles=tuple(role_entries))


def load(config_path=None, *, runtime=None, model=None, effort=None, vault=None, inbox=None):
    """解析模型与运行时路由配置；未指定时保持原有 Codex 默认行为。"""
    if config_path is None:
        env_config = os.environ.get("AFR_MODEL_CONFIG", "").strip()
        if env_config:
            config_path = Path(env_config)
    cli_runtime = (runtime if runtime is not None else os.environ.get("AFR_RUNTIME", "")).strip().lower() or None
    cli_model = (model if model is not None else os.environ.get("AFR_MODEL", "")).strip() or None
    cli_effort = (effort if effort is not None else os.environ.get("AFR_EFFORT", "")).strip().lower() or None

    if config_path is None and cli_runtime is None and cli_model is None and cli_effort is None:
        return DEFAULT_CONFIG

    if config_path is not None:
        config = _load_file(config_path, vault=vault, inbox=inbox)
    else:
        config = DEFAULT_CONFIG

    if cli_runtime is None and cli_model is None and cli_effort is None:
        return config

    # 命令行或环境变量覆盖默认路由；切换 runtime 时自动清除旧 runtime 的模型/思考强度以免跨平台冲突。
    target_runtime = cli_runtime or config.default.runtime
    if cli_runtime is not None and cli_runtime != config.default.runtime:
        base_model = cli_model
        base_effort = cli_effort
    else:
        base_model = cli_model if cli_model is not None else config.default.model
        base_effort = cli_effort if cli_effort is not None else config.default.effort
    override_default = _validate_route(
        Route(runtime=target_runtime, model=base_model, effort=base_effort),
        error_code="invalid_request",
    )
    if config_path is None:
        return RuntimeConfig(default=override_default)
    return RuntimeConfig(default=override_default, roles=config.roles)


def ensure(config=None):
    return DEFAULT_CONFIG if config is None else config


def runner_for(route):
    return codex.run_structured if route.runtime == CODEX else antigravity.run_structured


def catalog(*, refresh=False):
    """返回本机可用的 Codex 与 Antigravity 运行时目录及无界面就绪状态。"""
    codex_bin = shutil.which("codex")
    agy_bin = antigravity.executable()
    agy_live = antigravity.available_models(refresh=refresh) if agy_bin is not None else {}
    return {
        "default_runtime": CODEX,
        "roles": list(ROLES),
        "runtimes": {
            CODEX: {
                "destination": DESTINATIONS[CODEX],
                "harness": HARNESSES[CODEX],
                "available": bool(codex_bin),
                "executable": codex_bin,
                "default_model": codex.configured_model(),
                "default_effort": codex.configured_reasoning_effort(),
                "efforts": sorted(codex._VALID_EFFORTS),
            },
            ANTIGRAVITY: {
                "destination": DESTINATIONS[ANTIGRAVITY],
                "harness": HARNESSES[ANTIGRAVITY],
                "available": agy_bin is not None,
                "executable": str(agy_bin) if agy_bin is not None else None,
                "headless_ready": bool(agy_live),
                "default_model": antigravity.configured_model(),
                "default_effort": antigravity.configured_effort(),
                "known_models": {
                    slug: {"label": label, "efforts": list(efforts)}
                    for slug, (label, efforts) in antigravity.MODEL_REGISTRY.items()
                },
                "available_models": agy_live,
            },
        },
    }
