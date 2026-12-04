"""NVIDIA's driver settings, read once through NVAPI's driver settings functions ("DRS") with ctypes: the settings that
apply to one program, and the global profile's.

Read only. nvapi64.dll exports one function, nvapi_QueryInterface, which gives the address of any NVAPI function by a
32-bit id. The same table holds every write: saving the settings, setting a setting, making or deleting a profile,
restoring the defaults, and many writes outside the profiles that change the displays. So this module looks up only
the ids in READ_IDS, and `_query` refuses any other before nvapi_QueryInterface is called (tests/test_nvapi.py holds
that, and that nothing in lagdoctor/ names a write's name or id, nor this library but this module). It never calls a
function that saves the settings: what it loads lives in its own session, which it destroys.

nvapi64.dll is loaded from the Windows system directory by its full path, never through the DLL search path, and freed
again once the read is done (NvAPI_Unload, then FreeLibrary), so a recording does not keep NVIDIA's library loaded.

Ids, layouts and values are from NVIDIA's NVAPI SDK at github.com/NVIDIA/nvapi commit
51e5aae4bc40c3ccd3fb7d4dfd94256e7bfc496e (R620, 2026-11-10, MIT): nvapi_interface.h for the ids, nvapi.h for the
structs and functions, nvapi_lite_common.h for the status codes and the version macro, NvApiDriverSettings.h for the
setting ids and their values. Each constant below names its file, symbol and line there; what this module measured on
an NVIDIA laptop is in docs/research/nvidia-profile.md.
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from typing import Any, Callable, Iterable

DLL_NAME = "nvapi64.dll"
QUERY_EXPORT = "nvapi_QueryInterface"      # in no public header; NVIDIA's own amd64/nvapi64.lib names it

# nvapi_interface.h, nvapi_interface_table: the only functions this module ever looks up.
READ_IDS = {
    "NvAPI_Initialize": 0x0150E828,                     # nvapi_interface.h:32
    "NvAPI_Unload": 0xD22BDD7E,                         # :33
    "NvAPI_GetErrorMessage": 0x6C2D048C,                # :34
    "NvAPI_DRS_CreateSession": 0x0694D52E,              # :510
    "NvAPI_DRS_DestroySession": 0xDAD9CFF8,             # :511
    "NvAPI_DRS_LoadSettings": 0x375DBD6B,               # :512
    "NvAPI_DRS_GetCurrentGlobalProfile": 0x617BFF9F,    # :519
    "NvAPI_DRS_GetProfileInfo": 0x61CD6FD6,             # :520
    "NvAPI_DRS_FindApplicationByName": 0xEEE566B2,      # :530
    "NvAPI_DRS_GetSetting": 0x73BF8338,                 # :532
}
_ALLOWED = frozenset(READ_IDS.values())

# NvAPI_Status (nvapi_lite_common.h:266-394)
NVAPI_OK = 0
NVAPI_ERROR = -1
NVAPI_NO_IMPLEMENTATION = -3                 # "not implemented in current driver installation"
NVAPI_NVIDIA_DEVICE_NOT_FOUND = -6           # "No NVIDIA display driver, or NVIDIA GPU driving a display, was found."
NVAPI_INCOMPATIBLE_STRUCT_VERSION = -9
NVAPI_INVALID_USER_PRIVILEGE = -137          # "The application will require Administrator privileges"
NVAPI_SETTING_NOT_FOUND = -160
NVAPI_PROFILE_NOT_FOUND = -163
NVAPI_EXECUTABLE_NOT_FOUND = -166            # "Application not found in the Profile."
NVAPI_EXECUTABLE_PATH_IS_AMBIGUOUS = -182
# What FindApplicationByName answers for a program no profile names. nvapi.h:25153 documents
# NVAPI_APPLICATION_NOT_FOUND, which NvAPI_Status does not define; the driver measured here answered
# NVAPI_EXECUTABLE_NOT_FOUND (docs/research/nvidia-profile.md, section 4).
NO_PROFILE = (NVAPI_EXECUTABLE_NOT_FOUND,)

# NVDRS_SETTING_LOCATION (nvapi.h:24525-24531): where a setting's current value comes from.
LOCATION_CURRENT, LOCATION_GLOBAL, LOCATION_BASE, LOCATION_DEFAULT = 0, 1, 2, 3
LOCATIONS = (LOCATION_CURRENT, LOCATION_GLOBAL, LOCATION_BASE, LOCATION_DEFAULT)
DWORD_TYPE = 0                               # NVDRS_DWORD_TYPE, the first of NVDRS_SETTING_TYPE (nvapi.h:24515)

# The settings lag-doctor records, by the key the inventory keeps each under: (its id, the driver's default), from
# NvApiDriverSettings.h (the id's line, then its enum's _DEFAULT line). Only ids the header documents: Ultra Low
# Latency and Background Application Max Frame Rate have none there, so they are left out.
SETTINGS = {
    "max_fps": (0x10835002, 0x0),             # FRL_FPS_ID (:202) "Frame Rate Limiter"; _DEFAULT (:683) = DISABLED
    "vsync": (0x00A879CF, 0x60925292),        # VSYNCMODE_ID (:285) "Vertical Sync"; VSYNCMODE_DEFAULT (:1429) = PASSIVE
    "vsync_tear_control": (0x005A375C, 0x96861077),   # VSYNCTEARCONTROL_ID (:286); _DEFAULT (:1436) = DISABLE
    "prerender": (0x007BA09E, 0x0),           # PRERENDERLIMIT_ID (:271) "Maximum pre-rendered frames"; _DEFAULT (:1326)
    "power": (0x1057EB71, 0x5),               # PREFERRED_PSTATE_ID (:236) "Power management mode"; _DEFAULT (:994)
    "shader_cache": (0x00198FFF, 0x1),        # PS_SHADERDISKCACHE_ID (:273) "Shader Cache"; _DEFAULT (:1340) = ON
    "shader_cache_size": (0x00AC8497, 0x4000),   # PS_SHADERDISKCACHE_MAX_SIZE_ID (:275); _DEFAULT (:1347); no unit
    "gsync": (0x10A879CF, 0x0),               # VRR_APP_OVERRIDE_ID (:253) "G-SYNC"; _DEFAULT (:1172) = ALLOW
    "optimus": (0x10F9DC81, 0x10),            # SHIM_RENDERING_MODE_ID (:240) "Enable application for Optimus";
}                                             # _DEFAULT (:1027) = AUTO_SELECT
# The values the header names, by its own names (the enum's lines). A value it does not name is shown as a number.
VALUES = {
    "vsync": {0x60925292: "PASSIVE", 0x08416747: "FORCEOFF", 0x47814940: "FORCEON", 0x32610244: "FLIPINTERVAL2",
              0x71271021: "FLIPINTERVAL3", 0x13245256: "FLIPINTERVAL4", 0x18888888: "VIRTUAL"},   # :1421-1427
    "vsync_tear_control": {0x96861077: "DISABLE", 0x99941284: "ENABLE"},                         # :1433-1434
    "power": {0x0: "ADAPTIVE", 0x1: "PREFER_MAX", 0x2: "DRIVER_CONTROLLED", 0x3: "PREFER_CONSISTENT_PERFORMANCE",
              0x4: "PREFER_MIN", 0x5: "OPTIMAL_POWER"},                                          # :985-990
    "shader_cache": {0x0: "OFF", 0x1: "ON"},                                                     # :1337-1338
    "gsync": {0x0: "ALLOW", 0x1: "FORCE_OFF", 0x2: "DISALLOW", 0x3: "ULMB", 0x4: "FIXED_REFRESH"},  # :1166-1170
    # SHIM_RENDERING_MODE is a set of bits (:1018-1025); only the three values that are each one choice are named
    "optimus": {0x0: "INTEGRATED", 0x1: "ENABLE", 0x10: "AUTO_SELECT"},                         # :1018, 1019, 1024
}
# Settings whose value is a count: its range, from the header's _MIN and _MAX.
RANGES = {"max_fps": (0x0, 0x3FF),            # FRL_FPS_MIN, FRL_FPS_MAX (:680-681): 0 is off, else frames a second
          "prerender": (0x0, 0xFF)}           # PRERENDERLIMIT_MIN, _MAX (:1322-1323): 0 lets the game decide

UNICODE_MAX = 2048                           # NVAPI_UNICODE_STRING_MAX (nvapi.h:1064)
BINARY_MAX = 4096                            # NVAPI_BINARY_DATA_MAX (nvapi.h:1065)
SHORT_STRING_MAX = 64                        # NVAPI_SHORT_STRING_MAX (nvapi_lite_common.h:180)
MAX_NAME = 200                               # longest profile name kept: NVIDIA's are a game's or a tool's name

UnicodeString = ctypes.c_uint16 * UNICODE_MAX   # NvAPI_UnicodeString: NvU16[2048] (nvapi.h:1067)


# ------------------------------------------------------------------ structs ---

class BinarySetting(ctypes.Structure):       # NVDRS_BINARY_SETTING (nvapi.h:24571), 4100 bytes
    _fields_ = [("valueLength", ctypes.c_uint32), ("valueData", ctypes.c_uint8 * BINARY_MAX)]


class SettingValue(ctypes.Union):            # the two value unions of NVDRS_SETTING_V1, under #pragma pack(push, 4)
    _pack_ = 4
    _fields_ = [("u32", ctypes.c_uint32), ("binary", BinarySetting), ("wsz", UnicodeString),
                ("u64", ctypes.c_uint64), ("f32", ctypes.c_float)]


class Setting(ctypes.Structure):             # NVDRS_SETTING_V1 (nvapi.h:24606-24639), #pragma pack(push, 4)
    _pack_ = 4
    _fields_ = [("version", ctypes.c_uint32), ("settingName", UnicodeString), ("settingId", ctypes.c_uint32),
                ("settingType", ctypes.c_int), ("settingLocation", ctypes.c_int),
                ("isCurrentPredefined", ctypes.c_uint32), ("isPredefinedValid", ctypes.c_uint32),
                ("predefined", SettingValue), ("current", SettingValue)]


class ApplicationV1(ctypes.Structure):       # NVDRS_APPLICATION_V1 (nvapi.h:24646), the file's pack(8)
    _fields_ = [("version", ctypes.c_uint32), ("isPredefined", ctypes.c_uint32), ("appName", UnicodeString),
                ("userFriendlyName", UnicodeString), ("launcher", UnicodeString)]


class ApplicationV2(ctypes.Structure):       # NVDRS_APPLICATION_V2 (nvapi.h:24655)
    _fields_ = ApplicationV1._fields_ + [("fileInFolder", UnicodeString)]


class ApplicationV3(ctypes.Structure):       # NVDRS_APPLICATION_V3 (nvapi.h:24666): isMetro, isCommandLine, reserved
    _fields_ = ApplicationV2._fields_ + [("isMetro", ctypes.c_uint32, 1), ("isCommandLine", ctypes.c_uint32, 1),
                                         ("reserved", ctypes.c_uint32, 30)]


class ApplicationV4(ctypes.Structure):       # NVDRS_APPLICATION_V4 (nvapi.h:24680), the one NVDRS_APPLICATION names
    _fields_ = ApplicationV3._fields_ + [("commandLine", UnicodeString)]


class Profile(ctypes.Structure):             # NVDRS_PROFILE_V1 (nvapi.h:24704); gpuSupport is 32 one-bit flags
    _fields_ = [("version", ctypes.c_uint32), ("profileName", UnicodeString), ("gpuSupport", ctypes.c_uint32),
                ("isPredefined", ctypes.c_uint32), ("numOfApps", ctypes.c_uint32), ("numOfSettings", ctypes.c_uint32)]


# Each struct's size and the offsets the reads rely on, from the header's layout (pack 4 for the setting, the file's
# pack 8 for the rest, none of which holds an 8-byte member).
LAYOUT = (
    (Setting, 12320, {"settingId": 4100, "settingType": 4104, "settingLocation": 4108, "predefined": 4120,
                      "current": 8220}),
    (ApplicationV1, 12296, {"appName": 8}),
    (ApplicationV2, 16392, {"fileInFolder": 12296}),
    (ApplicationV3, 16396, {}),
    (ApplicationV4, 20492, {"commandLine": 16396}),
    (Profile, 4116, {"gpuSupport": 4100, "isPredefined": 4104, "numOfSettings": 4112}),
)


def _check_layout(expected: Iterable[tuple[type, int, dict[str, int]]]) -> None:
    """Refuse to load with a layout that drifted. A raise, not an assert, so `python -O` keeps the check."""
    for struct, size, offsets in expected:
        if ctypes.sizeof(struct) != size:
            raise ImportError(f"{struct.__name__} is {ctypes.sizeof(struct)} bytes; NVAPI's is {size}")
        for field, at in offsets.items():
            if getattr(struct, field).offset != at:
                raise ImportError(f"{struct.__name__}.{field} is at {getattr(struct, field).offset}; "
                                  f"NVAPI's is at {at}")


_check_layout(LAYOUT)


def version(struct: type, ver: int) -> int:
    """MAKE_NVAPI_VERSION(type, ver) = sizeof(type) | ver << 16 (nvapi_lite_common.h:248)."""
    return ctypes.sizeof(struct) | ver << 16


SETTING_VERSION = version(Setting, 1)        # NVDRS_SETTING_VER1 (nvapi.h:24641): 0x00013020
PROFILE_VERSION = version(Profile, 1)        # NVDRS_PROFILE_VER1 (nvapi.h:24718): 0x00011014
# NVDRS_APPLICATION_VER_V4 .. V1 (nvapi.h:24696-24699), newest first: an older driver answers
# NVAPI_INCOMPATIBLE_STRUCT_VERSION to a version it does not know, and the next one is tried.
APPLICATION_VERSIONS = ((ApplicationV4, 4), (ApplicationV3, 3), (ApplicationV2, 2), (ApplicationV1, 1))


# --------------------------------------------------------------- the library ---

_STATUS = ctypes.c_int
_HANDLE = ctypes.c_void_p                    # NV_DECLARE_HANDLE: a pointer to a struct (nvapi_lite_common.h:129)
# NVAPI_INTERFACE is `NvAPI_Status __cdecl` (nvapi_lite_salstart.h:813); one convention on x64. Array parameters
# (NvAPI_UnicodeString, NvAPI_ShortString) are passed as pointers.
PROTOTYPES: dict[str, Any] = {
    "NvAPI_Initialize": ctypes.CFUNCTYPE(_STATUS),                                            # nvapi.h:87
    "NvAPI_Unload": ctypes.CFUNCTYPE(_STATUS),                                                # nvapi.h:117
    "NvAPI_GetErrorMessage": ctypes.CFUNCTYPE(_STATUS, _STATUS, ctypes.POINTER(ctypes.c_char)),  # nvapi.h:136
    "NvAPI_DRS_CreateSession": ctypes.CFUNCTYPE(_STATUS, ctypes.POINTER(_HANDLE)),            # nvapi.h:24737
    "NvAPI_DRS_DestroySession": ctypes.CFUNCTYPE(_STATUS, _HANDLE),                           # nvapi.h:24755
    "NvAPI_DRS_LoadSettings": ctypes.CFUNCTYPE(_STATUS, _HANDLE),                             # nvapi.h:24772
    "NvAPI_DRS_GetCurrentGlobalProfile": ctypes.CFUNCTYPE(_STATUS, _HANDLE, ctypes.POINTER(_HANDLE)),  # :24908
    "NvAPI_DRS_GetProfileInfo": ctypes.CFUNCTYPE(_STATUS, _HANDLE, _HANDLE, ctypes.POINTER(Profile)),  # :24928
    # the application struct of whichever version the driver takes, by reference
    "NvAPI_DRS_FindApplicationByName": ctypes.CFUNCTYPE(_STATUS, _HANDLE, ctypes.POINTER(ctypes.c_uint16),
                                                        ctypes.POINTER(_HANDLE), ctypes.c_void_p),  # nvapi.h:25158
    "NvAPI_DRS_GetSetting": ctypes.CFUNCTYPE(_STATUS, _HANDLE, _HANDLE, ctypes.c_uint32,
                                             ctypes.POINTER(Setting)),                       # nvapi.h:25199
}
if set(PROTOTYPES) != set(READ_IDS):
    raise ImportError("every function looked up needs its prototype, and only those")

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
_kernel32.GetSystemDirectoryW.restype = wintypes.UINT
_kernel32.FreeLibrary.argtypes = [wintypes.HMODULE]
_kernel32.FreeLibrary.restype = wintypes.BOOL

_lock = threading.Lock()                     # one read at a time: Initialize and Unload count references


class NvapiError(OSError):
    """An NVAPI call failed. `.code` is its NvAPI_Status and `.function` the call; `.winerror` is None."""

    def __init__(self, code: int, function: str, text: str = "") -> None:
        super().__init__(f"{function} failed: {text or 'NVAPI error'} (NVAPI status {code})")
        self.code = code
        self.function = function


class Unavailable(Exception):
    """This PC has no NVIDIA driver to ask: no nvapi64.dll in the system folder, or NVAPI found no NVIDIA GPU."""


def system_dir() -> str:
    """The Windows system directory (C:\\Windows\\System32), from GetSystemDirectoryW."""
    buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH + 1)
    n = _kernel32.GetSystemDirectoryW(buf, len(buf))
    if n == 0 or n >= len(buf):
        raise ctypes.WinError(ctypes.get_last_error())
    return buf.value


def dll_path() -> str:
    """nvapi64.dll's full path in the system folder. tests/conftest.py stands in for it, so no test reaches the real
    driver unless it is marked needs("nvidia")."""
    return os.path.join(system_dir(), DLL_NAME)


def _load_library(path: str) -> Any:
    # Given a full path, ctypes loads exactly that file (LoadLibraryExW with LOAD_LIBRARY_SEARCH_DEFAULT_DIRS |
    # LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR), never one found on the search path.
    return ctypes.CDLL(path)


def _free_library(lib: Any) -> None:
    _kernel32.FreeLibrary(lib._handle)


def _query_function(lib: Any) -> Callable[[int], Any]:
    fn = getattr(lib, QUERY_EXPORT)
    fn.argtypes = [ctypes.c_uint32]
    fn.restype = ctypes.c_void_p
    return fn


def _query(qi: Callable[[int], Any], fid: Any) -> int:
    """The address of the function `fid` names. Refuses any id outside READ_IDS before nvapi_QueryInterface is called:
    this is the one way to an NVAPI function, and it only reaches reads."""
    if isinstance(fid, bool) or not isinstance(fid, int) or fid not in _ALLOWED:
        raise ValueError("only NVAPI's read functions are ever looked up")
    addr = qi(fid)
    if not addr:
        name = next(n for n, i in READ_IDS.items() if i == fid)
        raise NvapiError(NVAPI_NO_IMPLEMENTATION, name, "this driver does not have it")
    return addr


def _bind(qi: Callable[[int], Any]) -> dict[str, Callable[..., int]]:
    return {name: PROTOTYPES[name](_query(qi, fid)) for name, fid in READ_IDS.items()}


def _error_text(fns: dict[str, Callable[..., int]], rc: int) -> str:
    buf = ctypes.create_string_buffer(SHORT_STRING_MAX)
    try:
        if fns["NvAPI_GetErrorMessage"](rc, buf) != NVAPI_OK:
            return ""
    except (OSError, ctypes.ArgumentError):
        return ""
    return buf.value.decode("ascii", "replace").strip()


def _call(fns: dict[str, Callable[..., int]], name: str, *args: Any) -> None:
    rc = fns[name](*args)
    if rc != NVAPI_OK:
        raise NvapiError(rc, name, _error_text(fns, rc))


def unicode_name(text: str) -> Any:
    """`text` in a full NvAPI_UnicodeString buffer: 2048 UTF-16 units, NUL-terminated. ValueError when it does not fit
    or holds a NUL."""
    units = text.encode("utf-16-le")
    if "\0" in text or len(units) // 2 >= UNICODE_MAX:
        raise ValueError("the name does not fit NVAPI's 2048-character string")
    buf = UnicodeString()
    ctypes.memmove(buf, units, len(units))
    return buf


def _text(buf: Any) -> str | None:
    """An NvAPI_UnicodeString's text up to its NUL; None when empty."""
    raw = bytes(buf)
    end = next((i for i in range(0, len(raw), 2) if raw[i:i + 2] == b"\0\0"), len(raw))
    text = raw[:end].decode("utf-16-le", "replace")
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    return text[:MAX_NAME] or None


# ------------------------------------------------------------------- reads ---

def _profile_name(fns: dict[str, Callable[..., int]], session: Any, profile: Any) -> str | None:
    info = Profile()
    info.version = PROFILE_VERSION
    _call(fns, "NvAPI_DRS_GetProfileInfo", session, profile, ctypes.byref(info))
    return _text(info.profileName)


def _find_application(fns: dict[str, Callable[..., int]], session: Any, exe: str) -> Any | None:
    """The handle of the profile the driver applies to `exe` (a full path), or None when no profile names it. Tries
    the application struct's versions newest first."""
    name = unicode_name(exe)
    for struct, ver in APPLICATION_VERSIONS:
        app = struct()
        app.version = version(struct, ver)
        profile = _HANDLE()
        rc = fns["NvAPI_DRS_FindApplicationByName"](session, name, ctypes.byref(profile), ctypes.byref(app))
        if rc == NVAPI_INCOMPATIBLE_STRUCT_VERSION:
            continue
        if rc in NO_PROFILE:
            return None
        if rc != NVAPI_OK:
            raise NvapiError(rc, "NvAPI_DRS_FindApplicationByName", _error_text(fns, rc))
        if not profile.value:
            raise NvapiError(NVAPI_ERROR, "NvAPI_DRS_FindApplicationByName", "it gave no profile")
        return profile
    raise NvapiError(NVAPI_INCOMPATIBLE_STRUCT_VERSION, "NvAPI_DRS_FindApplicationByName",
                     "the driver took none of the application struct's versions 1 to 4")


def _setting(fns: dict[str, Callable[..., int]], session: Any, profile: Any, setting_id: int) -> dict | None:
    """{value, location} of one setting as `profile` gives it, or None when the driver has it nowhere
    (NVAPI_SETTING_NOT_FOUND: the driver's own default applies). value is None when the setting is not a number."""
    s = Setting()
    s.version = SETTING_VERSION
    rc = fns["NvAPI_DRS_GetSetting"](session, profile, setting_id, ctypes.byref(s))
    if rc == NVAPI_SETTING_NOT_FOUND:
        return None
    if rc != NVAPI_OK:
        raise NvapiError(rc, "NvAPI_DRS_GetSetting", _error_text(fns, rc))
    if s.settingId != setting_id:
        raise NvapiError(NVAPI_ERROR, "NvAPI_DRS_GetSetting", f"it answered for setting {s.settingId}")
    if s.settingLocation not in LOCATIONS:
        raise NvapiError(NVAPI_ERROR, "NvAPI_DRS_GetSetting", f"it gave the unknown location {s.settingLocation}")
    return {"value": int(s.current.u32) if s.settingType == DWORD_TYPE else None, "location": int(s.settingLocation)}


def _read(fns: dict[str, Callable[..., int]], exe: str | None, setting_ids: tuple[int, ...]) -> dict:
    session = _HANDLE()
    _call(fns, "NvAPI_DRS_CreateSession", ctypes.byref(session))
    try:
        start = time.perf_counter()
        _call(fns, "NvAPI_DRS_LoadSettings", session)
        load_s = time.perf_counter() - start
        glob = _HANDLE()
        _call(fns, "NvAPI_DRS_GetCurrentGlobalProfile", session, ctypes.byref(glob))
        out: dict[str, Any] = {
            "load_s": load_s,
            "global": {"name": _profile_name(fns, session, glob),
                       "settings": {sid: _setting(fns, session, glob, sid) for sid in setting_ids}},
            "game": None}
        if exe is not None:
            own = _find_application(fns, session, exe)
            out["game"] = {"found": own is not None, "name": None, "settings": None}
            if own is not None:
                out["game"]["name"] = _profile_name(fns, session, own)
                out["game"]["settings"] = {sid: _setting(fns, session, own, sid) for sid in setting_ids}
        return out
    finally:
        fns["NvAPI_DRS_DestroySession"](session)


def read(exe: str | None, setting_ids: Iterable[int]) -> dict:
    """One read of NVIDIA's driver settings: the global profile's name and each setting in it, and when `exe` (a full
    path) is given, whether a profile of its own names that program, its name and each setting in it.

    {"load_s": seconds LoadSettings took, "global": {"name", "settings": {id: {value, location} or None}},
     "game": None without an exe, else {"found", "name", "settings" (None when not found)}}. A setting is None when the
    driver has it in no profile (its own default applies); location is NVDRS_SETTING_LOCATION's number.

    Unavailable when the PC has no NVIDIA driver or NVAPI finds no NVIDIA GPU; NvapiError when a call fails. The library
    is loaded for the read alone, and unloaded and freed after it."""
    ids = tuple(setting_ids)
    if any(isinstance(i, bool) or not isinstance(i, int) or not 0 <= i <= 0xFFFFFFFF for i in ids):
        raise ValueError("a setting id is a 32-bit number")
    if exe is not None and not isinstance(exe, str):
        raise ValueError("the program is a path")
    path = dll_path()
    if not os.path.isfile(path):
        raise Unavailable(f"no NVIDIA driver: {DLL_NAME} is not in the Windows system folder")
    with _lock:
        lib = _load_library(path)
        try:
            fns = _bind(_query_function(lib))
            rc = fns["NvAPI_Initialize"]()
            if rc == NVAPI_NVIDIA_DEVICE_NOT_FOUND:
                raise Unavailable("the NVIDIA driver found no NVIDIA GPU")
            if rc != NVAPI_OK:
                raise NvapiError(rc, "NvAPI_Initialize", _error_text(fns, rc))
            try:
                return _read(fns, exe, ids)
            finally:
                fns["NvAPI_Unload"]()
        finally:
            _free_library(lib)
