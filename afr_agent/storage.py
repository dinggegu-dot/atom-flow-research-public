"""共用的本机 SQLite 连接配置与原子投影写入工具。"""
import os
from pathlib import Path
import sqlite3
import tempfile

from .library import RequestError

SQLITE_TIMEOUT = 30.0
SQLITE_BUSY_TIMEOUT_MS = 30_000


def connect(path, *, readonly=False, immutable=False):
    """打开本机 SQLite 数据库并统一配置锁等待超时。"""
    target = Path(path)
    if readonly:
        query = "?mode=ro&immutable=1" if immutable else "?mode=ro"
        conn = sqlite3.connect(target.resolve().as_uri() + query, uri=True, timeout=SQLITE_TIMEOUT)
    else:
        conn = sqlite3.connect(target, timeout=SQLITE_TIMEOUT)
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
    return conn


def write_projection(path, original, target):
    """原子发布派生文件；若目标文件在读取后被外部修改则抛出 user_edit_conflict。"""
    from .intake import source_bytes

    if original == target:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(target)
            stream.flush()
            os.fsync(stream.fileno())
            if original is None:
                try:
                    os.link(staged, path)
                except FileExistsError as exc:
                    raise RequestError("user_edit_conflict") from exc
            else:
                try:
                    if source_bytes(path) != original:
                        raise RequestError("user_edit_conflict")
                except FileNotFoundError as exc:
                    raise RequestError("user_edit_conflict") from exc
                os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)
