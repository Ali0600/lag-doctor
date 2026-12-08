"""Where the tests' windows go: off every monitor, and never in front.

The tests open real windows: LagLab, lag-doctor's own window (tests/app_harness.py) and tests/test_sysmon_windows.py's
own. Opened where Windows puts them, on the main screen, they covered whatever the owner was doing while the tests ran,
and LagLab took the keyboard focus. tests/conftest.py sets ENV to OFFSCREEN for the whole run, so every process a test
starts inherits it, and each of those windows then opens GAP pixels left of the leftmost monitor, shown but never
activated (pyglet's own activation included: never_activating). Outside the tests (scripts/e2e.py, which needs LagLab
in front, the overhead benchmark, the README's pictures) ENV is unset and they open as before: to watch a test's
window, run its program outside pytest.

Measured 2026-12-08 on this laptop: lag-doctor's window, created 10,000 px left of every monitor, ran the app harness
in 25.5 s (28.7 s on a monitor) and its page read document.visibilityState "visible" throughout, so WebView2 does not
treat a window off every monitor as a hidden one.
"""
from __future__ import annotations

import contextlib
import ctypes
import os
from ctypes import wintypes
from typing import Any, Iterator

ENV = "LAGDOCTOR_TEST_WINDOWS"
OFFSCREEN = "offscreen"
# Wider than any test window (LagLab's widest is 1,280 px, lag-doctor's window 1,180 px at 100 % and 3,540 at 300 %
# scaling, app/window.WINDOW_DIP), and small enough that the corner stays inside the 16-bit range WM_MOVE reports
# positions in while the leftmost monitor starts less than 24,000 px left of the main one.
GAP = 8000
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0001, 0x0004, 0x0010, 0x0040
# A window with this extended style gets no taskbar button and is not activated by a click or brought to the front
# when the window in front closes (winuser.h; Microsoft's Extended Window Styles page). Without it, the owner clicked an
# off-screen LagLab's taskbar button and the invisible window took the keyboard (2026-12-08).
GWL_EXSTYLE, WS_EX_NOACTIVATE = -20, 0x08000000

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int
_user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
_user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 wintypes.UINT]
_user32.SetWindowPos.restype = wintypes.BOOL


def wanted() -> bool:
    """Whether this process's windows go off every monitor: only under the tests (tests/conftest.py sets ENV)."""
    return os.environ.get(ENV) == OFFSCREEN


def origin() -> tuple[int, int]:
    """Where a window's top-left corner goes: GAP pixels left of the leftmost monitor, at the top of the highest.

    In this process's own DPI coordinates, so take it after the process has set its DPI awareness and use it in this
    process only."""
    return (_user32.GetSystemMetrics(SM_XVIRTUALSCREEN) - GAP, _user32.GetSystemMetrics(SM_YVIRTUALSCREEN))


@contextlib.contextmanager
def never_activating(user32: Any) -> Iterator[None]:
    """While it lasts, every SetWindowPos made through `user32` (a ctypes user32 of the caller's) leaves the window
    as active as it was. pyglet makes each window, its hidden shadow window too, with a SetWindowPos that activates
    it (pyglet 2.1.19, window/win32/__init__.py, _create), which took the foreground from the window in front, twice
    per LagLab start (measured 2026-12-08): so LagLab imports pyglet.gl and makes its window inside this."""
    real = user32.SetWindowPos

    def no_activate(hwnd, after, x, y, cx, cy, flags):
        return real(hwnd, after, x, y, cx, cy, flags | SWP_NOACTIVATE)
    user32.SetWindowPos = no_activate
    try:
        yield
    finally:
        user32.SetWindowPos = real


def quiet(user32: Any) -> contextlib.AbstractContextManager:
    """never_activating(user32) under the tests; outside them, nothing (LagLab's e2e run needs it in front)."""
    return never_activating(user32) if wanted() else contextlib.nullcontext()


def keep_inactive(hwnd: int) -> None:
    """Give a window of this process WS_EX_NOACTIVATE. Do it while the window is hidden: the taskbar gives a window its
    button when it is shown."""
    ctypes.set_last_error(0)
    style = _user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    if not style and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    ctypes.set_last_error(0)
    if not _user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE) and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())


def show(hwnd: int) -> None:
    """Move a hidden window of this process to origin() and show it there, never activated (keep_inactive)."""
    keep_inactive(hwnd)
    x, y = origin()
    if not _user32.SetWindowPos(hwnd, None, x, y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_SHOWWINDOW):
        raise ctypes.WinError(ctypes.get_last_error())
