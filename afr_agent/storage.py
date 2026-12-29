"""共用的本机 SQLite 连接配置与原子投影写入工具。"""
from dataclasses import dataclass
import errno
import hashlib
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from threading import RLock

from . import native_files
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


@dataclass(frozen=True)
class FileVersion:
    stamp: tuple
    checksum: bytes


def _check_version(name, expected, directory, moved):
    from .intake import _file_stamp

    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        before = _file_stamp(os.fstat(fd))
        if not moved:
            return before == expected.stamp
        # 交换会改变 ctime。必须再比较内容，才能识别原位等长另存且保留了原 mtime 的文件。
        if before[:4] != expected.stamp[:4]:
            return False
        hasher = hashlib.sha256()
        remaining = before[2]
        while remaining:
            chunk = stream.read(min(remaining, 256 * 1024))
            if not chunk:
                return False
            hasher.update(chunk)
            remaining -= len(chunk)
        return hasher.digest() == expected.checksum and _file_stamp(os.fstat(fd)) == before


def _verify(name, expected, directory, *, moved=False):
    from .intake import source_bytes

    try:
        if isinstance(expected, FileVersion):
            if _check_version(name, expected, directory, moved):
                return
        elif source_bytes(name, dir_fd=directory) == expected:
            return
    except (FileNotFoundError, IsADirectoryError, RequestError):
        pass
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
    raise RequestError("user_edit_conflict")


def _exchange(staged, path, directory):
    try:
        native_files.exchange(staged, path, directory)
    except FileNotFoundError as exc:
        raise RequestError("user_edit_conflict") from exc
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL):
            raise
        return False
    return True


def _generation(stat):
    # 同一代文件被改名后 ctime 可能变化。清理前至少比对设备、inode、长度和修改时间。
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _temporary_name():
    return ".afr-write-" + secrets.token_hex(12)


def _cleanup(directory, name, disposable):
    if disposable is not None:
        try:
            current = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if _generation(current) == disposable:
                os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


def _link(directory, source, name):
    try:
        os.link(source, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    except FileExistsError as exc:
        raise RequestError("user_edit_conflict") from exc


def _portable_install(staged, name, directory, original):
    """无原子交换时先取得旧件，再用不覆盖的硬链接发布。中间原路径可能短暂不可见。"""
    displaced = _temporary_name()
    # 先用本次生成物预留临时名，同时验证同卷硬链接可用；无法安全发布时不动旧件。
    _link(directory, staged, displaced)
    disposable = _generation(os.stat(staged, dir_fd=directory, follow_symlinks=False))
    try:
        try:
            os.replace(name, displaced, src_dir_fd=directory, dst_dir_fd=directory)
        except FileNotFoundError as exc:
            raise RequestError("user_edit_conflict") from exc
        previous = _generation(os.stat(displaced, dir_fd=directory, follow_symlinks=False))
        try:
            _verify(displaced, original, directory, moved=True)
            disposable = previous
            _link(directory, staged, name)
        except BaseException:
            # 有人占用了原路径时不能再覆盖。未核实的旧件交给发布检查报告。
            try:
                _link(directory, displaced, name)
                disposable = previous
            except RequestError:
                # 可能正好在硬链接成功后中断。原路径已被占用，保留最初的异常与未确认的文件。
                pass
            raise
    finally:
        _cleanup(directory, displaced, disposable)


def _install_existing(staged, name, directory, original, target, editable):
    """归还已核对、可以清理的旧代文件身份。发生冲突时调用方只清理自己生成的那一代。"""
    _verify(name, original, directory)
    if not editable:
        os.replace(staged, name, src_dir_fd=directory, dst_dir_fd=directory)
        return None
    if not _exchange(staged, name, directory):
        _verify(name, original, directory)
        _portable_install(staged, name, directory, original)
        return _generation(os.stat(staged, dir_fd=directory, follow_symlinks=False))

    # 交换后暂存名可能是用户最后一刻保存的版本。未经核实绝不能在 finally 中删除。
    try:
        previous = _generation(os.stat(staged, dir_fd=directory, follow_symlinks=False))
        _verify(staged, original, directory, moved=True)
    except (RequestError, OSError):
        # 第三次写入或回换失败，两个版本都保留。禁止用旧版盖掉后一次手改。
        _verify(name, target, directory, moved=True)
        if not _exchange(staged, name, directory):
            raise RequestError("user_edit_conflict") from None
        _verify(staged, target, directory, moved=True)
        raise
    return previous


def write_checked(path, original, prepare, *, content=None, checksum=None, editable=True):
    """prepare 将数据写入临时流，返回是否需要发布。返回实际安装的文件描述符状态。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # 创建、交换和清理全部使用同一个目录描述符，途中父目录被移动也不会串到其他目录。
        staged = _temporary_name()
        fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            try:
                changed = prepare(stream)
                stream.flush()
                if changed:
                    os.fsync(stream.fileno())
            except BaseException:
                _cleanup(directory, staged, _generation(os.fstat(stream.fileno())))
                raise

            generated = disposable = _generation(os.fstat(stream.fileno()))
            try:
                if not changed:
                    _verify(path.name, original, directory)
                    return None
                target = FileVersion(generated, checksum()) if checksum else content
                if original is None:
                    _link(directory, staged, path.name)
                else:
                    disposable = _install_existing(staged, path.name, directory, original, target, editable)
            finally:
                _cleanup(directory, staged, disposable)
            # 写后还可能原地修改同一 inode。只签收本次刷盘时的内容和身份。
            installed = os.fstat(stream.fileno())
            if _generation(installed) != generated:
                raise RequestError("user_edit_conflict")
            if checksum:
                _verify(path.name, target, directory, moved=True)
            return installed
    finally:
        os.close(directory)


def write_projection(path, original, target):
    """发布派生文件。对可编辑页面，交换后再核对实际换下的字节，发现抢先保存就换回。"""
    if original == target:
        return

    def prepare(stream):
        stream.write(target)
        return True

    write_checked(path, original, prepare, content=target, editable=path.suffix.lower() in (".md", ".canvas", ".base"))
