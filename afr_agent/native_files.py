"""用目录描述符限定同卷不覆盖移动与同目录原子交换。"""
import ctypes
import errno
import os
import sys


def _rename(source, target, dir_fd, *, exchange, destination_fd=None):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin" and hasattr(libc, "renameatx_np"):
        rename = libc.renameatx_np
        flags = 2 if exchange else 4  # RENAME_SWAP / RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        flags = 2 if exchange else 1  # RENAME_EXCHANGE / RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    target_fd = dir_fd if destination_fd is None else destination_fd
    if rename(dir_fd, os.fsencode(source), target_fd, os.fsencode(target), flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def rename_exclusive(source, target, dir_fd, *, destination_fd=None):
    _rename(source, target, dir_fd, exchange=False, destination_fd=destination_fd)


def exchange(source, target, dir_fd):
    _rename(source, target, dir_fd, exchange=True)
