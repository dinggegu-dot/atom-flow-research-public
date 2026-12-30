"""本机总账仍是一个标准 JSON 对象。按记录读写，避免上传文件的大小上限和整库字符串副本。"""
from contextlib import contextmanager
import hashlib
import json
import math
import os
import stat

from . import storage
from .intake import _file_stamp
from .library import RequestError


_TABLES = ("topics", "batches", "projections")
_HEADER = b'{\t"contract":'
_EVENT_START = b'"events":['
_PAGE_SIZE = 256
# 限制单行和旧版一次性解码的内存，分段账本不设总字节上限。
_MAX_LINE = 128 * 1024**2
_MAX_LEGACY = 512 * 1024**2


class Snapshot(dict):
    """签名跟随读出的这一代，不能以旧快照覆盖其他进程已更新的账本。"""

    generation = None
    checksum = None
    partial = False

    def copy(self):
        other = Snapshot(self)
        other.generation = self.generation
        other.checksum = self.checksum
        other.partial = self.partial
        return other


def _invalid_number(value):
    raise ValueError("invalid JSON number")


def _finite_number(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("number out of range")
    return result


def _decode(data):
    return json.loads(data, parse_constant=_invalid_number, parse_float=_finite_number)


def _encode(data):
    try:
        return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise RequestError("invalid_knowledge_state") from None


def _rows(state):
    header = {"contract": state["contract"], **{k: v for k, v in state.items() if k not in _TABLES}}
    yield b"{\t" + _encode(header)[1:-1]
    for table in _TABLES:
        yield b"," + _encode(table) + b":{"
        for index, (key, value) in enumerate(state[table].items()):
            prefix = (b"," if index else b"") + _encode(key) + b":"
            if table != "topics" or not isinstance(value.get("events"), list):
                yield prefix + _encode(value)
                continue
            fields = {k: v for k, v in value.items() if k != "events"}
            yield prefix + _encode(fields)[:-1] + (b"," if fields else b"") + _EVENT_START
            events = value["events"]
            for start in range(0, len(events), _PAGE_SIZE):
                yield (b"," if start else b"") + _encode(events[start:start + _PAGE_SIZE])[1:-1]
            yield b"]}"
        yield b"}"
    yield b"}"


def _lines(stream, size, hasher):
    remaining = size
    while remaining:
        raw = stream.readline(min(_MAX_LINE, remaining) + 1)
        if not raw or len(raw) > remaining:
            raise RequestError("file_in_progress")
        if len(raw) > _MAX_LINE:
            raise ValueError("noncanonical")
        remaining -= len(raw)
        if hasher is not None:
            hasher.update(raw)
        yield raw.removesuffix(b"\n")


def _field(line, more):
    if not line or line.startswith(b",") != more:
        raise ValueError("noncanonical")
    return line[1:] if more else line


def _selected(group, keep):
    if keep is None:
        return group
    if any(not isinstance(row, dict) for row in group):
        raise RequestError("invalid_knowledge_state")
    return [{k: row[k] for k in keep if k in row} for row in group]


def _entries(rows, table, state, select):
    if next(rows) != b"," + _encode(table) + b":{":
        raise ValueError("noncanonical")
    records = {}
    for line in rows:
        if line == b"}":
            return {} if select and table == "batches" else records
        line = _field(line, bool(records))
        paged = table == "topics" and line.endswith(_EVENT_START)
        fields = _decode(b"{" + line + (b"]}" if paged else b"") + b"}")
        if len(fields) != 1:
            raise ValueError("noncanonical")
        key, value = fields.popitem()
        if key in records:
            raise ValueError("noncanonical")
        if paged:
            keep = select(state, key) if select else None
            events = value["events"]
            for page in rows:
                if page == b"]}":
                    break
                group = _decode(b"[" + _field(page, bool(events)) + b"]")
                events.extend(_selected(group, keep))
            else:
                raise ValueError("noncanonical")
        records[key] = None if select and table == "batches" else value
    raise ValueError("noncanonical")


def _segmented(stream, size, select, hasher):
    rows = _lines(stream, size, hasher)
    start = next(rows)
    if not start.startswith(_HEADER):
        raise ValueError("legacy")
    state = Snapshot(_decode(start + b"}"))
    for table in _TABLES:
        state[table] = _entries(rows, table, state, select)
    if next(rows) != b"}" or next(rows, None) is not None:
        raise ValueError("noncanonical")
    return state


@contextmanager
def _stable(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RequestError("unsupported_file")
        yield stream, info
        if stream.tell() != info.st_size or _file_stamp(info) != _file_stamp(os.fstat(fd)):
            raise RequestError("file_in_progress")


def read(path, *, select=None):
    """select 为某个母题指定必需的事件字段。裁剪后的快照永远不能回写。"""
    hasher = hashlib.sha256() if select is None else None
    with _stable(path) as (stream, info):
        try:
            state = _segmented(stream, info.st_size, select, hasher)
        except RequestError:
            raise
        except (ValueError, KeyError, TypeError, StopIteration, RecursionError):
            # 兼容原有缩进、外部工具重排和非分段 JSON。结构不合规则由标准库再次完整校验。
            if info.st_size > _MAX_LEGACY:
                raise RequestError("knowledge_record_too_large") from None
            stream.seek(0)
            try:
                raw = stream.read(info.st_size + 1)
                if hasher is not None:
                    hasher = hashlib.sha256(raw)
                data = _decode(raw)
                del raw
            except (ValueError, RecursionError):
                raise RequestError("invalid_review_receipt") from None
            if not isinstance(data, dict):
                raise RequestError("invalid_review_receipt")
            state = Snapshot(data)
            if select is not None and isinstance(state.get("topics"), dict):
                if isinstance(state.get("batches"), dict):
                    state["batches"] = {}
                for key, topic in state["topics"].items():
                    if isinstance(topic, dict) and isinstance(topic.get("events"), list):
                        topic["events"] = _selected(topic["events"], select(state, key))
        state.generation = _file_stamp(info)
        state.checksum = hasher.digest() if hasher is not None else None
        state.partial = select is not None
        return state


def _check_interrupted(path):
    # 不支持交换的文件系统上，若旧件刚被取走就断电，绝不能误认空库并从头写入。
    if any(path.parent.glob(".afr-write-*")):
        raise RequestError("knowledge_write_interrupted")


def present(path):
    """只有没有未完成写入的空目录才能当新库。入口和发布检查共用判断。"""
    if path.is_file():
        return True
    if path.is_symlink() or path.exists():
        raise RequestError("invalid_knowledge_state")
    _check_interrupted(path)
    return False


def _generation(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        _check_interrupted(path)
        return None
    if not stat.S_ISREG(info.st_mode):
        raise RequestError("unsupported_file")
    return _file_stamp(info)


def _encoded_rows(state, hasher):
    for line in _rows(state):
        if len(line) + 1 > _MAX_LINE:
            raise RequestError("knowledge_record_too_large")
        row = line + b"\n"
        hasher.update(row)
        yield row


def _copy_prefix(current, target, remaining):
    current.seek(0)
    while remaining:
        chunk = current.read(min(remaining, 256 * 1024))
        if not chunk:
            raise RequestError("file_in_progress")
        target.write(chunk)
        remaining -= len(chunk)


def _write_changes(path, before, rows, target):
    # 无变化重放不重写整份总账。遇到第一处变化再复制已匹配的前缀。
    with _stable(path) as (current, info):
        if _file_stamp(info) != before:
            raise RequestError("user_edit_conflict")
        matched = 0
        for row in rows:
            if current.read(len(row)) == row:
                matched += len(row)
                continue
            _copy_prefix(current, target, matched)
            target.write(row)
            target.writelines(rows)
            current.seek(info.st_size)
            return True
        if matched == info.st_size:
            return False
        _copy_prefix(current, target, matched)
        current.seek(info.st_size)
        return True


def require_current(path, state):
    if getattr(state, "partial", False):
        raise RequestError("invalid_knowledge_state")
    before = _generation(path)
    # 普通字典只可用于创建。既有文件必须由同一代完整快照更新。
    if getattr(state, "generation", None) != before:
        raise RequestError("user_edit_conflict")
    return before


def save(path, state):
    before = require_current(path, state)
    expected = storage.FileVersion(before, state.checksum) if before is not None else None
    hasher = hashlib.sha256()

    def prepare(stream):
        rows = _encoded_rows(state, hasher)
        if before is not None:
            try:
                return _write_changes(path, before, rows, stream)
            except FileNotFoundError as exc:
                raise RequestError("user_edit_conflict") from exc
            except RequestError as exc:
                if str(exc) == "file_in_progress":
                    raise RequestError("user_edit_conflict") from exc
                raise
        stream.writelines(rows)
        return True

    installed = storage.write_checked(path, expected, prepare, checksum=hasher.digest)
    committed = before if installed is None else _file_stamp(installed)
    if committed != _generation(path):
        raise RequestError("user_edit_conflict")
    if isinstance(state, Snapshot):
        state.generation = committed
        state.checksum = hasher.digest()
