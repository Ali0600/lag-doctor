"""Shell links (.lnk files): written and read back through Windows' own ShellLink object.

lag-doctor's desktop icons (app/shortcuts.py) are shell links: an Internet shortcut (.url) holds a link and no
arguments, and IShellLink makes no link to a URL. A link is written through IShellLinkW (target, arguments, working
folder, icon, description), the link's property store (System.AppUserModel.ID) and IPersistFile::Save, and read back
the same way. Each call opens COM for its own thread while it runs and leaves the thread as it was.

Interfaces and vtable slots are from the Windows SDK's ShObjIdl_core.h, ObjIdl.h and propsys.h, in declaration order
(IUnknown's three first): IShellLinkW's GetPath 3, SetDescription 7, GetWorkingDirectory 8, SetWorkingDirectory 9,
GetArguments 10, SetArguments 11, GetIconLocation 16, SetIconLocation 17 and SetPath 20; IPersistFile's Load 5 and
Save 6; IPropertyStore's GetValue 5, SetValue 6 and Commit 7. PKEY_AppUserModel_ID is propkey.h's. The reads are the
same as scripts/msi_check.py's, which CI checks on the installed Start-menu shortcut.
"""
from __future__ import annotations

import ctypes
import uuid
from ctypes import wintypes
from pathlib import Path

_ole32 = ctypes.WinDLL("ole32", use_last_error=True)

CLSID_SHELL_LINK = "00021401-0000-0000-C000-000000000046"
IID_ISHELL_LINK_W = "000214F9-0000-0000-C000-000000000046"
IID_IPERSIST_FILE = "0000010B-0000-0000-C000-000000000046"
IID_IPROPERTY_STORE = "886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"
PKEY_APP_USER_MODEL_ID = ("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3", 5)

QUERY_INTERFACE, RELEASE = 0, 2
LINK_GET_PATH, LINK_SET_DESCRIPTION, LINK_GET_WORKING_DIRECTORY, LINK_SET_WORKING_DIRECTORY = 3, 7, 8, 9
LINK_GET_ARGUMENTS, LINK_SET_ARGUMENTS, LINK_GET_ICON_LOCATION, LINK_SET_ICON_LOCATION = 10, 11, 16, 17
LINK_SET_PATH = 20
PERSIST_FILE_LOAD, PERSIST_FILE_SAVE = 5, 6
STORE_GET_VALUE, STORE_SET_VALUE, STORE_COMMIT = 5, 6, 7

CLSCTX_INPROC_SERVER = 0x1
COINIT_APARTMENTTHREADED = 0x2
RPC_E_CHANGED_MODE = -0x7FFEFEFA            # 0x80010106: the thread is in the other apartment model already
STGM_READ = 0
VT_EMPTY, VT_LPWSTR = 0, 31
MAX_TEXT = 32768                            # a buffer for any one string the link holds
# What IShellLinkW keeps: INFOTIPSIZE (1024) for the description, MAX_PATH (260) for each path, and the arguments a
# command line can carry. Longer text is refused before anything is written, never cut.
MAX_DESCRIPTION, MAX_PATH_CHARS, MAX_ARGUMENTS = 1023, 259, 1024


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]


class PROPVARIANT(ctypes.Structure):
    """The PROPVARIANT: its type, three reserved words, then the value (a VT_LPWSTR's pointer first)."""
    _fields_ = [("vt", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3), ("ptr", ctypes.c_void_p),
                ("ptr2", ctypes.c_void_p)]


assert ctypes.sizeof(GUID) == 16
assert ctypes.sizeof(PROPVARIANT) == (24 if ctypes.sizeof(ctypes.c_void_p) == 8 else 16)


def _bind(dll, name, restype, *argtypes):
    fn = getattr(dll, name)
    fn.restype = restype
    fn.argtypes = list(argtypes)
    return fn


_PG = ctypes.POINTER(GUID)
_PP = ctypes.POINTER(ctypes.c_void_p)
_CoInitializeEx = _bind(_ole32, "CoInitializeEx", ctypes.c_long, ctypes.c_void_p, wintypes.DWORD)
_CoUninitialize = _bind(_ole32, "CoUninitialize", None)
_CoCreateInstance = _bind(_ole32, "CoCreateInstance", ctypes.c_long, _PG, ctypes.c_void_p, wintypes.DWORD, _PG, _PP)
_PropVariantClear = _bind(_ole32, "PropVariantClear", ctypes.c_long, ctypes.POINTER(PROPVARIANT))


class ComError(OSError):
    def __init__(self, what: str, hr: int) -> None:
        super().__init__(f"{what} failed: HRESULT 0x{hr & 0xFFFFFFFF:08X}")
        self.hr = hr & 0xFFFFFFFF


def guid(text: str) -> GUID:
    return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


_PROTOS: dict = {}


def _vcall(this: int, slot: int, argtypes: tuple, *args, restype=ctypes.c_long):
    """Call vtable slot `slot` of the COM object at `this`."""
    key = (restype, argtypes)
    proto = _PROTOS.get(key)
    if proto is None:
        proto = _PROTOS[key] = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    vtbl = ctypes.cast(ctypes.c_void_p(this), ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return proto(vtbl[slot])(this, *args)


def _check(hr: int, what: str) -> None:
    if hr < 0:
        raise ComError(what, hr)


class _Link:
    """A new ShellLink object and the interfaces got from it, each released when the block ends, with COM open on this
    thread meanwhile (single-threaded, as the shell's objects want; one already open is used as it is)."""

    def __enter__(self) -> "_Link":
        hr = _CoInitializeEx(None, COINIT_APARTMENTTHREADED)
        if hr < 0 and hr != RPC_E_CHANGED_MODE:
            raise ComError("CoInitializeEx", hr)
        self.owned = hr >= 0
        self.held: list[int] = []
        try:
            out = ctypes.c_void_p()
            _check(_CoCreateInstance(ctypes.byref(guid(CLSID_SHELL_LINK)), None, CLSCTX_INPROC_SERVER,
                                     ctypes.byref(guid(IID_ISHELL_LINK_W)), ctypes.byref(out)), "CoCreateInstance")
            if not out.value:
                raise ComError("CoCreateInstance returned nothing", -0x7FFFBFFD)
            self.held.append(out.value)
            self.link = out.value
            self.persist = self.query(IID_IPERSIST_FILE, "IPersistFile")
            self.store = self.query(IID_IPROPERTY_STORE, "IPropertyStore")
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def query(self, iid: str, name: str) -> int:
        out = ctypes.c_void_p()
        _check(_vcall(self.link, QUERY_INTERFACE, (_PG, _PP), ctypes.byref(guid(iid)), ctypes.byref(out)),
               f"QueryInterface({name})")
        if not out.value:
            raise ComError(f"QueryInterface({name}) returned nothing", -0x7FFFBFFE)
        self.held.append(out.value)
        return out.value

    def __exit__(self, *exc) -> None:
        while self.held:
            _vcall(self.held.pop(), RELEASE, (), restype=ctypes.c_ulong)
        if self.owned:
            _CoUninitialize()


def _text(value: str, limit: int, what: str) -> str:
    if not isinstance(value, str) or "\0" in value or len(value) > limit:
        raise ValueError(f"the link's {what} is not text of at most {limit} characters")
    return value


def write(path: str | Path, *, target: str, arguments: str, working_dir: str, icon: str, icon_index: int,
          description: str, app_id: str) -> None:
    """Write a shell link at `path` (replacing a file there: the caller decides whether one may be replaced)."""
    target = _text(target, MAX_PATH_CHARS, "target")
    arguments = _text(arguments, MAX_ARGUMENTS, "arguments")
    working_dir = _text(working_dir, MAX_PATH_CHARS, "working folder")
    icon = _text(icon, MAX_PATH_CHARS, "icon")
    description = _text(description, MAX_DESCRIPTION, "description")
    app_id = _text(app_id, 128, "AppUserModel ID")
    with _Link() as link:
        w = wintypes.LPCWSTR
        _check(_vcall(link.link, LINK_SET_PATH, (w,), target), "IShellLinkW::SetPath")
        _check(_vcall(link.link, LINK_SET_ARGUMENTS, (w,), arguments), "IShellLinkW::SetArguments")
        _check(_vcall(link.link, LINK_SET_WORKING_DIRECTORY, (w,), working_dir), "IShellLinkW::SetWorkingDirectory")
        _check(_vcall(link.link, LINK_SET_ICON_LOCATION, (w, ctypes.c_int), icon, int(icon_index)),
               "IShellLinkW::SetIconLocation")
        _check(_vcall(link.link, LINK_SET_DESCRIPTION, (w,), description), "IShellLinkW::SetDescription")
        key = PROPERTYKEY(guid(PKEY_APP_USER_MODEL_ID[0]), PKEY_APP_USER_MODEL_ID[1])
        text = ctypes.create_unicode_buffer(app_id)            # the store copies it; kept alive across the call
        value = PROPVARIANT()
        value.vt = VT_LPWSTR
        value.ptr = ctypes.cast(text, ctypes.c_void_p).value
        _check(_vcall(link.store, STORE_SET_VALUE, (ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)),
                      ctypes.byref(key), ctypes.byref(value)), "IPropertyStore::SetValue")
        # Save writes the value without it (measured), yet Microsoft's own sample commits before saving: kept.
        _check(_vcall(link.store, STORE_COMMIT, ()), "IPropertyStore::Commit")
        _check(_vcall(link.persist, PERSIST_FILE_SAVE, (w, wintypes.BOOL), str(path), True), "IPersistFile::Save")


def read(path: str | Path) -> dict:
    """A shell link read back: its target, arguments, working folder, icon and icon index, and the
    System.AppUserModel.ID in its property store (None when it has none). OSError when it cannot be read as one."""
    with _Link() as link:
        _check(_vcall(link.persist, PERSIST_FILE_LOAD, (wintypes.LPCWSTR, wintypes.DWORD), str(path), STGM_READ),
               "IPersistFile::Load")
        buf = ctypes.create_unicode_buffer(MAX_TEXT)
        out: dict = {}
        _check(_vcall(link.link, LINK_GET_PATH, (wintypes.LPWSTR, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD),
                      buf, len(buf), None, 0), "IShellLinkW::GetPath")
        out["target"] = buf.value
        _check(_vcall(link.link, LINK_GET_ARGUMENTS, (wintypes.LPWSTR, ctypes.c_int), buf, len(buf)),
               "IShellLinkW::GetArguments")
        out["arguments"] = buf.value
        _check(_vcall(link.link, LINK_GET_WORKING_DIRECTORY, (wintypes.LPWSTR, ctypes.c_int), buf, len(buf)),
               "IShellLinkW::GetWorkingDirectory")
        out["working_dir"] = buf.value
        index = ctypes.c_int()
        _check(_vcall(link.link, LINK_GET_ICON_LOCATION, (wintypes.LPWSTR, ctypes.c_int, ctypes.POINTER(ctypes.c_int)),
                      buf, len(buf), ctypes.byref(index)), "IShellLinkW::GetIconLocation")
        out["icon"], out["icon_index"] = buf.value, index.value
        key = PROPERTYKEY(guid(PKEY_APP_USER_MODEL_ID[0]), PKEY_APP_USER_MODEL_ID[1])
        value = PROPVARIANT()
        _check(_vcall(link.store, STORE_GET_VALUE, (ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)),
                      ctypes.byref(key), ctypes.byref(value)), "IPropertyStore::GetValue")
        try:
            if value.vt == VT_LPWSTR and value.ptr:
                out["app_id"] = ctypes.wstring_at(value.ptr)
            elif value.vt == VT_EMPTY:
                out["app_id"] = None
            else:
                out["app_id"] = f"<a value of type {value.vt}, not text>"
        finally:
            _PropVariantClear(ctypes.byref(value))
        return out
