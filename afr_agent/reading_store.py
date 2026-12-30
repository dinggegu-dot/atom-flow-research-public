"""阅读台的私有文件边界。没有 HTTP 路径能决定文件名。"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from . import storage
from .intake import inside
from .library import RequestError


BOOKS = ".afr/columns.sqlite"
NOTES = ".afr/workbench-notes.sqlite"
REALITY = ".afr/reality-cache.sqlite"
INDEX = ".afr/search-index.sqlite"
SHA = re.compile(r"[a-f0-9]{64}")
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")


def require(ok, code="invalid_request"):
    if not ok:
        raise RequestError(code)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_path(vault, name):
    vault = Path(vault)
    require(vault.is_dir() and not vault.is_symlink(), "invalid_vault")
    require(re.fullmatch(r"\.afr/[a-z-]+\.sqlite", name), "invalid_path")
    path = inside(vault, name)
    # SQLite 会自己打开相邻文件。不能只检查主库的符号链接。
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            sidecar = Path(str(path) + suffix)
            st = sidecar.lstat()
            if suffix and stat.S_ISREG(st.st_mode) and st.st_nlink == 0:
                # 最后一个写连接正好关闭时，macOS 可返回刚被移除的 WAL 的元数据。
                # 重新检查目录项，不能把其后替换进来的符号链接或硬链接视为合法。
                st = sidecar.lstat()
        except FileNotFoundError:
            continue
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "invalid_path")
    return path


def _new_file(path):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return
    os.close(fd)


def open_snapshot(path):
    """只读连接由调用方关闭。静态副本不建旁文件，有活跃 WAL 时必须读到已提交页。"""
    def size(ext):
        try:
            return Path(str(path) + ext).stat().st_size
        except FileNotFoundError:
            return 0

    # 即便 mode=ro，遇到空 WAL 的 SQLite 也可能创建 -shm。孤立的非空 WAL 不能
    # 直接忽略，否则会返回旧页。让写入方先完成检查点或提供完整的一致性快照。
    wal = size("-wal")
    if wal and not size("-shm"):
        wal = size("-wal")
        require(not wal or size("-shm"), "incomplete_wal_snapshot")
    immutable = not (wal or size("-journal"))
    db = storage.connect(path, readonly=True, immutable=immutable)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA cache_size=-384")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        return db
    except BaseException:
        db.close()
        raise


@contextmanager
def reader(vault, name):
    path = local_path(vault, name)
    if not path.exists():
        yield None
        return
    with closing(open_snapshot(path)) as db:
        db.row_factory = sqlite3.Row
        yield db


@contextmanager
def writer(vault, name, schema, *, dry_run=False):
    require(name in (BOOKS, NOTES, REALITY), "invalid_path")
    path = local_path(vault, name)
    if not dry_run:
        _new_file(path)
        local_path(vault, name)
    with closing(sqlite3.connect(":memory:") if dry_run else storage.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        if name == NOTES:
            db.execute("PRAGMA cache_size=-384")
        if dry_run:
            with reader(vault, name) as source:
                if source is not None:
                    source.backup(db)
            schema(db)
        else:
            storage.initialize(db, path, schema)
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def tables(db):
    if db is None:
        return set()
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def signed_versions(vault):
    with reader(vault, ".afr/workflow.sqlite") as db:
        if "workflow" not in tables(db):
            return None
        return frozenset(row[0] for row in db.execute(
            "SELECT sha256 FROM workflow WHERE phase='ready'") if SHA.fullmatch(row[0] or ""))


def signed_articles(vault, index, versions=None):
    """MCP 的缓存也可包含待校读稿。阅读台只展示已签发的正文与观点。"""
    signed = signed_versions(vault)
    return {sha: title for sha, title in index.execute(
        "SELECT sha256,title FROM articles WHERE is_legacy=0 AND state='reviewed'")
        if (signed is None or sha in signed) and (versions is None or sha in versions)}


def placeholders(values):
    return ",".join("?" for _ in values)


def batches(values, size=400):
    values = list(values)
    for i in range(0, len(values), size):
        yield values[i:i + size]
