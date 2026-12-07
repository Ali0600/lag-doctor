"""The signed-in user's own folders from SHGetKnownFolderPath (shell32): where Windows keeps Documents and the local
AppData, wherever they were moved (OneDrive moves Documents into its own folder, so %USERPROFILE%\\Documents can be
the wrong place). No admin rights. Also a path's long form (GetLongPathNameW), for paths Windows gives with 8.3 short
names, and Windows' own program folders (System32, SysWOW64, and the Windows folder itself, where Windows runs its
shell), which the system sampler compares programs' paths with.

FOLDERID values are from the SDK's um\\KnownFolders.h. The caller frees the returned string with CoTaskMemFree
whether the call succeeds or not (the function's documentation).
"""
from __future__ import annotations

import ctypes
import uuid
from ctypes import wintypes

FOLDERID_DESKTOP = "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"           # where the app makes a game's icon
FOLDERID_DOCUMENTS = "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}"
FOLDERID_LOCAL_APP_DATA = "{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}"
FOLDERID_PROGRAM_DATA = "{62AB5D82-FDC1-4DC3-A9DD-070D1D495D97}"     # where Epic's launcher keeps its manifests
FOLDERID_ROAMING_APP_DATA = "{3EB685DB-65F9-4CF6-A03A-E3EF65729F3D}"  # where G-Helper keeps its settings
KF_FLAG_DEFAULT = 0


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


if ctypes.sizeof(GUID) != 16:
    raise RuntimeError(f"GUID is {ctypes.sizeof(GUID)} bytes, expected 16; the ctypes layout no longer matches")

_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_shell32.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE,
                                          ctypes.POINTER(ctypes.c_void_p)]
_shell32.SHGetKnownFolderPath.restype = ctypes.c_long          # HRESULT
_ole32 = ctypes.WinDLL("ole32", use_last_error=True)
_ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
_ole32.CoTaskMemFree.restype = None
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.GetLongPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
_kernel32.GetLongPathNameW.restype = wintypes.DWORD
MAX_LONG_PATH_CHARS = 32767


def _guid(text: str) -> GUID:
    return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


def known_folder(folder_id: str) -> str:
    """The folder's path for this process's user. OSError (winerror = the HRESULT) when Windows cannot say."""
    guid = _guid(folder_id)
    out = ctypes.c_void_p()
    hr = _shell32.SHGetKnownFolderPath(ctypes.byref(guid), KF_FLAG_DEFAULT, None, ctypes.byref(out))
    try:
        path = ctypes.wstring_at(out.value) if hr == 0 and out.value else None
    finally:
        if out.value:
            _ole32.CoTaskMemFree(out)
    if hr != 0 or not path:
        err = OSError(0, f"SHGetKnownFolderPath({folder_id}) failed with HRESULT 0x{hr & 0xFFFFFFFF:08X}")
        err.winerror = hr & 0xFFFFFFFF
        raise err
    return path


def long_path(path: str) -> str | None:
    """`path` with every 8.3 short name in it written out long, as GetLongPathNameW gives it: it reads the folders'
    entries and opens no file. None when it cannot say (the path does not exist, or is not a path)."""
    if not isinstance(path, str) or not path or "\0" in path or len(path) > MAX_LONG_PATH_CHARS:
        return None
    size = 512
    for _ in range(3):
        buf = ctypes.create_unicode_buffer(size)
        got = _kernel32.GetLongPathNameW(path, buf, size)
        if got == 0:
            return None
        if got < size:
            return buf.value
        size = min(got + 1, MAX_LONG_PATH_CHARS + 1)       # too small: `got` is the size it needs
    return None


def desktop() -> str:
    return known_folder(FOLDERID_DESKTOP)


def documents() -> str:
    return known_folder(FOLDERID_DOCUMENTS)


def local_app_data() -> str:
    return known_folder(FOLDERID_LOCAL_APP_DATA)


def program_data() -> str:
    return known_folder(FOLDERID_PROGRAM_DATA)


def roaming_app_data() -> str:
    return known_folder(FOLDERID_ROAMING_APP_DATA)


_kernel32.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
_kernel32.GetSystemDirectoryW.restype = wintypes.UINT
_kernel32.GetSystemWow64DirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
_kernel32.GetSystemWow64DirectoryW.restype = wintypes.UINT
_kernel32.GetSystemWindowsDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
_kernel32.GetSystemWindowsDirectoryW.restype = wintypes.UINT


def system_folders() -> tuple[str, ...]:
    """Windows' own program folders: System32 (GetSystemDirectoryW) and, on 64-bit Windows, SysWOW64
    (GetSystemWow64DirectoryW, which fails on 32-bit Windows: then only System32). OSError when System32 cannot be
    read. Their paths as Windows gives them, never from an environment variable a caller could set."""
    out = []
    for call, required in ((_kernel32.GetSystemDirectoryW, True), (_kernel32.GetSystemWow64DirectoryW, False)):
        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH + 1)
        n = call(buf, len(buf))
        if 0 < n < len(buf):
            out.append(buf.value)
        elif required:
            raise ctypes.WinError(ctypes.get_last_error())
    return tuple(out)


def windows_folder() -> str:
    """The Windows folder itself, where Windows keeps its shell, explorer.exe: GetSystemWindowsDirectoryW, the folder
    every user shares (GetWindowsDirectoryW can give a private one per user on a multi-user PC). OSError when it cannot
    be read. As Windows gives it, never from an environment variable a caller could set."""
    buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH + 1)
    n = _kernel32.GetSystemWindowsDirectoryW(buf, len(buf))
    if 0 < n < len(buf):
        return buf.value
    raise ctypes.WinError(ctypes.get_last_error())
