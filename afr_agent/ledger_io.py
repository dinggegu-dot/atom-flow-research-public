"""本机总账仍是一个标准 JSON 对象。按记录读写，避免上传文件的大小上限和整库字符串副本。"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import tempfile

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
    partial = False


def _encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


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


def _lines(stream, size):
    remaining = size
    while remaining:
        raw = stream.readline(min(_MAX_LINE, remaining) + 1)
        if not raw or len(raw) > remaining:
            raise RequestError("file_in_progress")
        if len(raw) > _MAX_LINE:
            raise ValueError("noncanonical")
        remaining -= len(raw)
        yield raw.removesuffix(b"\n")


def _field(line, more):
    if not line or line.startswith(b",") != more:
        raise ValueError("noncanonical")
    return line[1:] if more else line


def _entries(rows, table, state, select):
    if next(rows) != b"," + _encode(table) + b":{":
        raise ValueError("noncanonical")
    records = {}
    for line in rows:
        if line == b"}":
            return {} if select and table == "batches" else records
        line = _field(line, bool(records))
        paged = table == "topics" and line.endswith(_EVENT_START)
        fields = json.loads(b"{" + line + (b"]}" if paged else b"") + b"}")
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
                group = json.loads(b"[" + _field(page, bool(events)) + b"]")
                if keep is None:
                    events.extend(group)
                else:
                    events.extend({k: row[k] for k in keep if k in row} for row in group)
            else:
                raise ValueError("noncanonical")
        records[key] = None if select and table == "batches" else value
    raise ValueError("noncanonical")


def _segmented(stream, size, select):
    rows = _lines(stream, size)
    start = next(rows)
    if not start.startswith(_HEADER):
        raise ValueError("legacy")
    state = Snapshot(json.loads(start + b"}"))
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
    with _stable(path) as (stream, info):
        try:
            state = _segmented(stream, info.st_size, select)
        except RequestError:
            raise
        except (ValueError, KeyError, TypeError, StopIteration, RecursionError):
            # 兼容原有缩进、外部工具重排和非分段 JSON。结构不合规则由标准库再次完整校验。
            if info.st_size > _MAX_LEGACY:
                raise RequestError("knowledge_record_too_large") from None
            stream.seek(0)
            try:
                data = json.loads(stream.read(info.st_size + 1))
            except (ValueError, RecursionError):
                raise RequestError("invalid_review_receipt") from None
            if not isinstance(data, dict):
                raise RequestError("invalid_review_receipt")
            state = Snapshot(data)
        state.generation = _file_stamp(info)
        state.partial = select is not None
        return state


def _generation(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise RequestError("unsupported_file")
    return _file_stamp(info)


def _same(path, staged):
    if path.stat().st_size != staged.stat().st_size:
        return False
    with _stable(path) as (current, info), staged.open("rb") as candidate:
        remaining = info.st_size
        while remaining:
            chunk = current.read(min(remaining, 256 * 1024))
            if not chunk or chunk != candidate.read(len(chunk)):
                # 读到稳定文件末尾后再比对代次。
                current.seek(info.st_size)
                return False
            remaining -= len(chunk)
        return True


def save(path, state):
    if getattr(state, "partial", False):
        raise RequestError("invalid_knowledge_state")
    before = _generation(path)
    if isinstance(state, Snapshot) and state.generation != before:
        raise RequestError("user_edit_conflict")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".afr-write-", delete=False) as stream:
        staged = Path(stream.name)
        try:
            for line in _rows(state):
                if len(line) + 1 > _MAX_LINE:
                    raise RequestError("knowledge_record_too_large")
                stream.write(line)
                stream.write(b"\n")
            stream.flush()
            equal = before is not None and _same(path, staged)
            if not equal:
                os.fsync(stream.fileno())
            if _generation(path) != before:
                raise RequestError("user_edit_conflict")
            if equal:
                return
            if before is None:
                try:
                    os.link(staged, path)
                except FileExistsError as exc:
                    raise RequestError("user_edit_conflict") from exc
            else:
                os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)
    if isinstance(state, Snapshot):
        state.generation = _generation(path)
