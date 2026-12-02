"""G-Helper's direct-mode keys, the one kind of key lag-doctor ever sends: Ctrl+Shift+Alt with F16, F17, F18, F19 or
F20. G-Helper registers them as global hotkeys for its Silent, Balanced, Turbo and two custom modes (its
app/Input/InputDispatcher.cs at f4b1435: keybind_profile_0 to _4 and modifier_keybind_alt, at their defaults), and its
maintainer points other programs to them for choosing its mode. No keyboard has F16 to F20.

A key sent with SendInput goes to whichever window has the keyboard, unless a program holds it as a hotkey: Windows
then hands it to that program, and no window sees it. So `press` sends a key only once `held` says a program holds
it, and `held` asks Windows by trying to register the same hotkey for this thread: Windows refuses
(ERROR_HOTKEY_ALREADY_REGISTERED) while another program holds it, and a registration it grants is released at once.
Measured 2026-12-01 on the owner's laptop, with G-Helper running as administrator and the sender without: the key
switched G-Helper's mode, and Windows' power mode followed.

RegisterHotKey, UnregisterHotKey, SendInput, MapVirtualKeyW and the INPUT structures are winuser.h's (Windows SDK
10.0.26100.0). Any other key, or other modifiers, is refused here before Windows is called. Tests never reach the real
calls (tests/conftest.py's _no_real_ghelper): a sent key would change the PC's own mode.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

MOD_ALT, MOD_CONTROL, MOD_SHIFT = 0x0001, 0x0002, 0x0004
MODIFIERS = MOD_CONTROL | MOD_SHIFT | MOD_ALT
VK_SHIFT, VK_CONTROL, VK_MENU = 0x10, 0x11, 0x12           # VK_MENU is Alt
VK_F16, VK_F17, VK_F18, VK_F19, VK_F20 = 0x7F, 0x80, 0x81, 0x82, 0x83
KEYS = frozenset({VK_F16, VK_F17, VK_F18, VK_F19, VK_F20})
ERROR_HOTKEY_ALREADY_REGISTERED = 1409
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
MAPVK_VK_TO_VSC = 0
PROBE_ID = 0x6C64                     # this thread's own id for the question (an application's ids run to 0xBFFF)
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


_INPUT_SIZE = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
if ctypes.sizeof(INPUT) != _INPUT_SIZE:
    raise RuntimeError(f"INPUT is {ctypes.sizeof(INPUT)} bytes, expected {_INPUT_SIZE}; the ctypes layout no longer "
                       "matches winuser.h")

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_RegisterHotKey = _user32.RegisterHotKey
_RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
_RegisterHotKey.restype = wintypes.BOOL
_UnregisterHotKey = _user32.UnregisterHotKey
_UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
_UnregisterHotKey.restype = wintypes.BOOL
_SendInput = _user32.SendInput
_SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
_SendInput.restype = wintypes.UINT
_MapVirtualKeyW = _user32.MapVirtualKeyW
_MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
_MapVirtualKeyW.restype = wintypes.UINT
_OpenInputDesktop = _user32.OpenInputDesktop
_OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_OpenInputDesktop.restype = wintypes.HANDLE
_GetUserObjectInformationW = _user32.GetUserObjectInformationW
_GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                       ctypes.POINTER(wintypes.DWORD)]
_GetUserObjectInformationW.restype = wintypes.BOOL
_CloseDesktop = _user32.CloseDesktop
_CloseDesktop.argtypes = [wintypes.HANDLE]
_CloseDesktop.restype = wintypes.BOOL
DESKTOP_READOBJECTS = 0x0001
UOI_NAME = 2
USERS_DESKTOP = "default"            # the signed-in user's desktop; the sign-in screen and a prompt's are others


class NotSent(OSError):
    """A refusal made before anything was sent: no key reached Windows."""


def _check(vk: object) -> int:
    if not isinstance(vk, int) or isinstance(vk, bool) or vk not in KEYS:
        raise ValueError(f"lag-doctor sends only G-Helper's mode keys (F16 to F20), not {vk!r}")
    return vk


def _register(vk: int) -> int:
    """Ask Windows for Ctrl+Shift+Alt+vk as this thread's hotkey: 0 when it gave it (released again at once), else
    the error it gave (the tests replace this: the real one meets whatever this PC runs)."""
    if _RegisterHotKey(None, PROBE_ID, MODIFIERS, vk):
        _UnregisterHotKey(None, PROBE_ID)
        return 0
    return ctypes.get_last_error() or -1


def _send(events: list[tuple[int, int]]) -> int:
    """SendInput for (virtual key, flags) keyboard events, in one call; how many Windows took (the tests replace this:
    the real one types on this PC)."""
    arr = (INPUT * len(events))()
    for i, (vk, flags) in enumerate(events):
        arr[i].type = INPUT_KEYBOARD
        arr[i].u.ki = KEYBDINPUT(vk, _MapVirtualKeyW(vk, MAPVK_VK_TO_VSC) & 0xFFFF, flags, 0, 0)
    return _SendInput(len(events), arr, ctypes.sizeof(INPUT))


def _desktop_name() -> str | None:
    """The name of the desktop that takes input now, or None when this process may not open it (the sign-in screen
    and an elevation prompt's secure desktop are not the user's to open): only a desktop is opened, never a process
    (the tests replace this: the real one is the PC's)."""
    h = _OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD(0)
        if not _GetUserObjectInformationW(h, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return None
        return buf.value
    finally:
        _CloseDesktop(h)


def on_users_desktop() -> bool:
    """Whether the user's own desktop takes input now: a key sent while the sign-in screen or a prompt has it never
    reaches G-Helper."""
    name = _desktop_name()
    return name is not None and name.casefold() == USERS_DESKTOP


def events(vk: int) -> list[tuple[int, int]]:
    """The key's events: Ctrl, Shift, Alt and the key down, then the same up in the opposite order."""
    keys = (VK_CONTROL, VK_SHIFT, VK_MENU, _check(vk))
    return [(k, 0) for k in keys] + [(k, KEYEVENTF_KEYUP) for k in reversed(keys)]


def held(vk: int) -> bool:
    """Whether a program holds Ctrl+Shift+Alt+vk as a hotkey. OSError when Windows would not say."""
    err = _register(_check(vk))
    if err == 0:
        return False
    if err == ERROR_HOTKEY_ALREADY_REGISTERED:
        return True
    raise OSError(0, f"Windows would not say whether a program holds the key (error {err})")


def press(vk: int) -> None:
    """Send Ctrl+Shift+Alt+vk, only while a program holds it: OSError, and nothing sent, when none does (the key would
    reach the window in front: NotSent, as is any refusal before Windows took an event), and OSError when Windows took
    only part of it (the keys up are then sent again, so no modifier is left down)."""
    try:
        holds = held(vk)
    except OSError as exc:
        raise NotSent(0, exc.strerror or str(exc)) from exc
    if not holds:
        raise NotSent(0, "no program holds that key, so it was not sent")
    sent = events(vk)
    taken = _send(sent)
    if taken == 0:
        raise NotSent(0, "Windows took none of the key's events")
    if taken != len(sent):
        _send([e for e in sent if e[1] == KEYEVENTF_KEYUP])
        raise OSError(0, f"Windows took {taken} of the key's {len(sent)} events")
