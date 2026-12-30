"""从归档清单与固定原文读取历史迁移资料。"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import os
from pathlib import PurePosixPath
import re

from . import locations
from .intake import _file_stamp, digest, private_json, source_bytes
from .library import RequestError
from .reading_canvas import PARAGRAPHS


MANIFEST = ".afr/legacy-import-manifest.json"
SOURCE_NAME = "固定原文.md"
IDENTITY_KEYS = ("source_id", "snapshot", "version")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
ANCHOR = re.compile(r"^\^e(\d+)[ \t]*$", re.MULTILINE)
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class Article:
    sha: str
    title: str
    path: str
    parts: tuple[str, ...]


@contextmanager
def _parent(vault, path):
    # 逐层从已打开的目录读，避免祖先目录被换成软链后越出库边界。
    with ExitStack() as stack:
        fd = os.open(vault, DIRECTORY)
        stack.callback(os.close, fd)
        for name in path.parts[:-1]:
            fd = os.open(name, DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def record_stamp(vault, entry):
    """已读页复查身份，只看元数据，不读取之前页的正文。"""
    path = entry[2]
    try:
        with _parent(vault, path) as fd:
            return _file_stamp(os.stat(path.name, dir_fd=fd, follow_symlinks=False))
    except OSError:
        return None


def _fixed_note(vault, path):
    with _parent(vault, path) as fd:
        if os.stat(path.name, dir_fd=fd, follow_symlinks=False).st_nlink != 1:
            raise RequestError("invalid_path")
        return source_bytes(path.name, dir_fd=fd)


def _source_path(relative):
    if not isinstance(relative, str):
        return None
    path = PurePosixPath(relative)
    if (path.as_posix() != relative or path.name != SOURCE_NAME
            or not path.parts or path.parts[0] != locations.ARCHIVE_ROOT or re.search(r"[\\#\x00-\x1f]", relative)
            or any(part in (".", "..") for part in path.parts)):
        return None
    return path if locations._folder(path.parent.as_posix()) is not None else None


def records(vault):
    """先核对身份与迁移关系。阅读台只需读取命中路径的固定原文。"""
    return catalog(vault)[0]


def manifest_stamp(vault):
    try:
        return _file_stamp((vault / MANIFEST).lstat())
    except OSError:
        return None


def catalog(vault):
    """无清单和清单损坏分开报告。出错时不返回无法核对的文件名和版本。"""
    manifest = vault / MANIFEST
    if manifest.parent.is_symlink():
        return {}, "invalid_legacy_manifest"
    try:
        rows = private_json(manifest, 8 * 1024 * 1024)
        mapping = locations.load(vault)
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError, RecursionError):
        return {}, "invalid_legacy_manifest"
    if not isinstance(rows, list):
        return {}, "invalid_legacy_manifest"

    records = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("title"), str) or not row["title"].strip():
            continue
        identifiers = tuple(row.get(key) for key in IDENTITY_KEYS)
        if not all(isinstance(key, str) and UUID.fullmatch(key) for key in identifiers):
            continue
        # 重复的固定版本身份无法唯一指向来源，忽略这些条目以避免靠清单顺序取舍。
        records[identifiers] = None if identifiers in records else row

    resolved = {}
    for identifiers, row in records.items():
        if row is None:
            continue
        original = _source_path(row.get("source"))
        if original is None:
            continue
        path = _source_path(locations.resolve(original.as_posix(), mapping))
        if path is not None:
            name = path.as_posix()
            resolved[name] = None if name in resolved else (identifiers, row["title"], path)
    valid = {name: entry for name, entry in resolved.items() if entry}
    return valid, "partial_legacy_manifest" if len(valid) < len(rows) else None


def read_record(vault, entry):
    identifiers, title, path = entry
    try:
        raw = _fixed_note(vault, path)
        text = raw.decode("utf-8").replace("\r\n", "\n")
    except (OSError, ValueError, RequestError):
        return None
    blocks = list(PARAGRAPHS.finditer(text))
    anchors = ANCHOR.findall(text)
    if (not blocks or len(anchors) != len(blocks)
            or any((block[1] or block[2]) != str(index) or block[4] != str(index)
                   for index, block in enumerate(blocks, 1))
            or any(anchor != str(index) for index, anchor in enumerate(anchors, 1))):
        return None
    sha = digest(("afr-legacy\0" + "\0".join(identifiers) + "\0").encode("ascii") + raw)
    parts = tuple(block[3].strip("\n") for block in blocks)
    return Article(sha, title, path.as_posix(), parts)


def iter_articles(vault, entries=None):
    """只读取指定位置的固定原文。空页不能回退成全库。"""
    if entries is None:
        entries = records(vault).values()
    for entry in entries:
        article = read_record(vault, entry)
        if article is not None:
            yield article


def load(vault):
    """只读访问清单中的固定版本，标识绑定证据字节并可跨归档移动。"""
    return {article.sha: article for article in iter_articles(vault)}
