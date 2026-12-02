"""A file read without getting in its owner's way: opened with every share mode, delete included, so the program that
writes it may replace it meanwhile. Python's open() leaves FILE_SHARE_DELETE out, and while such a handle is open,
another program's ReplaceFile or MoveFileEx over the file fails: G-Helper saves its settings that way
(AppConfig.WriteAtomic, File.Replace) once, and does not try again, so a read at that moment would lose its save.

CreateFileW and its constants are fileapi.h's and winnt.h's (Windows SDK 10.0.26100.0). OSError as open() raises it
(FileNotFoundError for a file that is not there, PermissionError for one Windows refuses).
"""
from __future__ import annotations

import ctypes
import msvcrt
import os
from ctypes import wintypes
from typing import BinaryIO

GENERIC_READ = 0x80000000
FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_SHARE_DELETE = 0x1, 0x2, 0x4
SHARE_ALL = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                  wintypes.DWORD, wintypes.HANDLE]
_kernel32.CreateFileW.restype = wintypes.HANDLE
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


def open_shared(path: str | os.PathLike) -> BinaryIO:
    """`path` opened for reading, binary, with every share mode: closing the file closes its handle."""
    h = _kernel32.CreateFileW(os.fspath(path), GENERIC_READ, SHARE_ALL, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL,
                              None)
    if h is None or h == INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        raise OSError(None, ctypes.FormatError(err).strip(), os.fspath(path), err)
    try:
        fd = msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _kernel32.CloseHandle(h)
        raise
    return os.fdopen(fd, "rb")
