"""自动处理的历史排除名单。不保存供应商许可或本轮允许发送的版本。"""
from dataclasses import dataclass, field
import json
import re

from .intake import private_bytes


_SHA = re.compile(r"[0-9a-f]{64}")
_LIMIT = 100 * 1024 * 1024


def approved_hashes(policy, field):
    versions = policy.get(field)
    if not isinstance(versions, list) or not all(isinstance(x, str) and _SHA.fullmatch(x) for x in versions):
        return frozenset()
    return frozenset(versions)


@dataclass(frozen=True)
class Historical:
    raw: bytes = field(repr=False)
    binding: tuple[str, int, int] = field(repr=False)
    versions: frozenset[str] = field(repr=False)


def read(path, previous=None):
    """每次核对文件所有者、模式和内容。逐字节相等时仅跳过 JSON 解码和历史编号解析。"""
    raw = private_bytes(path, _LIMIT)
    if previous is not None and raw == previous.raw:
        return previous
    state = json.loads(raw)
    if not isinstance(state, dict) or type(state.get("version")) is not int or state.get("version") != 1:
        raise ValueError("invalid_baseline")
    binding = state.get("inbox")
    versions = approved_hashes(state, "sha256")
    if (not isinstance(binding, list) or len(binding) != 3 or not isinstance(binding[0], str)
            or any(type(value) is not int or value < 0 for value in binding[1:])
            or not isinstance(state.get("sha256"), list) or len(versions) != len(state["sha256"])):
        raise ValueError("invalid_baseline")
    return Historical(raw, tuple(binding), versions)
