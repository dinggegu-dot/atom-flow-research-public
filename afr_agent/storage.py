"""共用的本机 SQLite 连接配置与原子投影写入工具。"""
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import RLock

from .library import RequestError

SQLITE_TIMEOUT = 30.0
SQLITE_BUSY_TIMEOUT_MS = 30_000
_schema_lock = RLock()
_schemas = {}


def connect(path, *, readonly=False, immutable=False):
    """打开本机 SQLite 数据库并统一配置锁等待超时。"""
    target = Path(path)
    if readonly:
        query = "?mode=ro&immutable=1" if immutable else "?mode=ro"
        conn = sqlite3.connect(target.resolve().as_uri() + query, uri=True, timeout=SQLITE_TIMEOUT)
    else:
        conn = sqlite3.connect(target, timeout=SQLITE_TIMEOUT)
    try:
        conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        if not readonly:
            # 某些只读卷和网络文件系统不支持 WAL。保留原日志和耐久性，不降至 OFF。
            try:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            except sqlite3.OperationalError:
                mode = None
            if mode == "wal":
                conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
        return conn
    except BaseException:
        conn.close()
        raise


def initialize(conn, path, create):
    """每个库首次打开才做迁移，换库、外部 DDL 或事务回滚后重新检查。"""
    stat = path.stat()
    key = (os.getpid(), str(path.absolute()), stat.st_dev, stat.st_ino, create)
    with _schema_lock:
        version = conn.execute("PRAGMA schema_version").fetchone()[0]
        if version and _schemas.get(key) == version:
            return
        create(conn)
        if len(_schemas) >= 128:
            _schemas.clear()
        _schemas[key] = conn.execute("PRAGMA schema_version").fetchone()[0]


def replace_cache(path, data):
    """原子替换可再生的内部缓存，不能用于笔记、原件或手改投影。"""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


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
