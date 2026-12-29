"""用目录描述符限定同一目录内的移动与原子交换。"""
import ctypes
import errno
import os
import sys


def _rename(source, target, dir_fd, *, exchange):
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
    if rename(dir_fd, os.fsencode(source), dir_fd, os.fsencode(target), flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def rename_exclusive(source, target, dir_fd):
    _rename(source, target, dir_fd, exchange=False)


def exchange(source, target, dir_fd):
    _rename(source, target, dir_fd, exchange=True)
