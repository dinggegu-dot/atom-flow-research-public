"""直接从当前知识库读取，不复制研究正文到外部检索服务。"""
from bisect import insort
from collections import Counter
import hashlib
import os
from pathlib import Path
import re
import stat
from urllib.parse import quote

from . import evidence_quality, locations


class RequestError(ValueError):
    def __init__(self, code, *, detail=None):
        super().__init__(code)
        self.code = code
        self.detail = detail


_TOPIC_ROOTS = {"知识总结", "研究话题", "待确认研究问题"}
_ARCHIVE_ROOTS = {"资料档案", "资料库"}
_KINDS = {"固定原文.md": "source", "完整阅读.md": "article", "完整阅读（本轮校读）.md": "article"}
_HEADING = re.compile(r"^#{1,6}[ \t]+([^\r\n]+)", re.MULTILINE)
_BLOCK = re.compile(r"(?:^|[ \t])\^([a-zA-Z0-9-]+)[ \t]*$", re.MULTILINE)
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def notes(vault: Path, *, scope="all"):
    if not vault.is_dir():
        raise RequestError("invalid_vault")
    roots = {"source": _ARCHIVE_ROOTS, "article": _ARCHIVE_ROOTS, "topic": _TOPIC_ROOTS}.get(scope)
    for parent, dirs, files in os.walk(vault):
        if roots and parent == os.fspath(vault):
            dirs[:] = [d for d in dirs if d in roots]
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not Path(parent, d).is_symlink())
        for name in sorted(files):
            if not name.endswith(".md") or name.startswith("."):
                continue
            if scope in ("source", "article") and _KINDS.get(name) != scope:
                continue
            path = Path(parent, name)
            if scope != "all" and note_kind(vault, path) != scope:
                continue
            if not path.is_symlink() and path.is_file():
                yield path


def _current_text(vault, relative):
    """定向回读与普通搜索走同一入口。始终相对已打开的库逐层读取，避免路径在检查后被换成软链接。"""
    parts = relative.split("/")
    if (not relative.endswith(".md") or any(not part or part.startswith(".") or "\x00" in part for part in parts)):
        raise RequestError("invalid_path")
    directory = os.open(vault, _DIRECTORY)
    try:
        for name in parts[:-1]:
            child = os.open(name, _DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise OSError("not a note")
        with os.fdopen(fd, "r", encoding="utf-8-sig", closefd=False) as stream:
            text = stream.read()
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise OSError("note changed during read")
        return text
    finally:
        os.close(fd)


def _sections(vault, path, skipped, reverse, *, required=(), target=None):
    relative = path.relative_to(vault).as_posix()
    try:
        source = _current_text(vault, relative)
    except (OSError, UnicodeError):
        skipped.append(relative)
        return
    # 未命中的文档无须逐段计算版本与链接。超长文件避免再分配一份完整的折叠文本。
    if required and len(source) <= 1024**2:
        folded = source.casefold()
        if not all(word in folded for word in required):
            return
        del folded
    logical_path = locations.resolve(relative, reverse)
    marks = list(_HEADING.finditer(source))
    starts = [0] + [m.start() for m in marks if m.start() > 0] + [len(source)]
    counts = {}
    titles = anchors = None
    line = 1
    for start, end in zip(starts, starts[1:]):
        current_line = line
        line += source.count("\n", start, end)
        body = source[start:end].strip()
        if not body:
            continue
        title = _HEADING.match(body)
        heading = title[1].strip() if title else ""
        ordinal = counts.get(heading, 0)
        counts[heading] = ordinal + 1
        # 同名标题即使未命中也要参与编号，否则回读会落到另一段。
        if required:
            folded = body.casefold()
            if not all(word in folded for word in required):
                continue
        identity = f"{logical_path}\0{heading}\0{ordinal}".encode()
        ref = hashlib.sha256(identity).hexdigest()
        if target is not None and ref != target:
            continue
        revision = hashlib.sha256(body.encode()).hexdigest()
        anchor = ""
        if titles is None:
            titles = Counter(m[1].strip() for m in marks)
        if heading and titles[heading] == 1:
            anchor = "#" + heading
        elif block := _BLOCK.search(body):
            if anchors is None:
                anchors = Counter(_BLOCK.findall(source))
            if anchors[block[1]] == 1:
                anchor = "#^" + block[1]
        uri = "obsidian://open?vault=" + quote(vault.name, safe="") + "&file=" + quote(relative + anchor, safe="")
        yield dict(ref=ref, revision=revision, path=relative, heading=heading, line=current_line, uri=uri), body


def _reverse(mapping):
    return {new: old for old, new in mapping.items()}


def sections(vault, path, skipped, mapping=None):
    mapping = locations.load(vault) if mapping is None else mapping
    yield from _sections(vault, path, skipped, _reverse(mapping))


def note_kind(vault, path):
    root = path.relative_to(vault).parts[0]
    if root in _TOPIC_ROOTS:
        return "topic"
    if root in _ARCHIVE_ROOTS:
        return _KINDS.get(path.name, "note")
    return "note"


def search(vault, query, limit, scope="all"):
    with locations.stable(vault):
        return _search(vault, query, limit, scope)


def _search(vault, query, limit, scope):
    words = query.casefold().split()
    if not words or not 1 <= limit <= 100 or scope not in {"all", "article", "topic", "source", "note"}:
        raise RequestError("invalid_request")
    matches = []
    skipped = []
    reverse = _reverse(locations.load(vault))
    for path in notes(vault, scope=scope):
        kind = note_kind(vault, path) if scope == "all" else scope
        label = path.stem.casefold()
        required = tuple(word for word in words if word not in label)
        for record, body in _sections(vault, path, skipped, reverse, required=required):
            record["kind"] = kind
            title = record["heading"].casefold()
            rank = sum(3 * (w in title) + 2 * (w in label) for w in words)
            key = (-rank, record["path"], record["ref"])
            if len(matches) == limit and key >= matches[-1][:3]:
                continue
            folded = body.casefold()
            where = next((folded.index(w) for w in words if w in folded), 0)
            record["excerpt"] = evidence_quality.hit_excerpt(body, folded, where)
            insort(matches, (*key, record))
            if len(matches) > limit:
                matches.pop()
    return {"hits": [item[-1] for item in matches], "skipped_notes": len(skipped)}


def read(vault, ref, revision, *, path=None):
    with locations.stable(vault):
        return _read(vault, ref, revision, path)


def _read(vault, ref, revision, path):
    if not all(re.fullmatch(r"[0-9a-f]{64}", v) for v in (ref, revision)):
        raise RequestError("invalid_request")
    if not vault.is_dir():
        raise RequestError("invalid_vault")
    skipped = []
    mapping = locations.load(vault)
    reverse = _reverse(mapping)
    if path is None:
        candidates = notes(vault)
    else:
        if not isinstance(path, str) or not path or Path(path).is_absolute() or Path(path).as_posix() != path:
            raise RequestError("invalid_path")
        candidates = (vault / locations.resolve(path, mapping),)
    for candidate in candidates:
        for record, body in _sections(vault, candidate, skipped, reverse, target=ref):
            if record["revision"] != revision:
                raise RequestError("revision_changed")
            return {**record, "text": body}
    raise RequestError("not_found")
