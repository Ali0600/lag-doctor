"""laglab/out_of_sight.py: the tests' windows open off every monitor and never take the focus.

Under the tests, LagLab, lag-doctor's own window (tests/app_harness.py, checked in tests/test_app_page.py) and
tests/test_sysmon_windows.py's windows open off every monitor, so a run never covers the owner's screen or takes the
keyboard. Where a window is, is read back from Windows (GetWindowRect) and judged against every monitor's rectangle
(EnumDisplayMonitors), both read here, never from the module's own numbers.
"""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
import types
import uuid
from ctypes import wintypes
from pathlib import Path

import pytest

from lagdoctor.winapi import windows
from laglab import app as laglab_app
from laglab import out_of_sight

ROOT = Path(__file__).resolve().parents[1]
WS_OVERLAPPEDWINDOW = 0x00CF0000
WIDEST = 3540                  # lag-doctor's window at 300 % scaling (1,180 px at 96 DPI), the widest a test opens
SHORT_MIN, SHORT_MAX = -32768, 32767   # WM_MOVE reports a window's corner in 16 bits

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
MONITORENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT),
                                     wintypes.LPARAM)
_user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), MONITORENUMPROC, wintypes.LPARAM]
_user32.EnumDisplayMonitors.restype = wintypes.BOOL
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = wintypes.BOOL
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsWindowVisible.restype = wintypes.BOOL
_user32.GetActiveWindow.argtypes = []
_user32.GetActiveWindow.restype = wintypes.HWND
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                    wintypes.HINSTANCE, wintypes.LPVOID]
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.DefWindowProcW.restype = ctypes.c_ssize_t
_user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
GWL_EXSTYLE, WS_EX_NOACTIVATE = -20, 0x08000000              # winuser.h
_user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
_user32.UnregisterClassW.restype = wintypes.BOOL
_k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_k32.GetModuleHandleW.restype = wintypes.HMODULE


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", ctypes.c_void_p), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


_user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
_user32.RegisterClassW.restype = wintypes.ATOM


def monitors() -> list[tuple[int, int, int, int]]:
    found: list[tuple[int, int, int, int]] = []

    def each(_hmon, _hdc, rc, _lp):
        found.append((rc.contents.left, rc.contents.top, rc.contents.right, rc.contents.bottom))
        return True
    assert _user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(each), 0), ctypes.get_last_error()
    assert found, "no monitor at all"
    return found


def rect_of(hwnd: int) -> tuple[int, int, int, int]:
    rc = wintypes.RECT()
    assert _user32.GetWindowRect(hwnd, ctypes.byref(rc)), ctypes.get_last_error()
    return rc.left, rc.top, rc.right, rc.bottom


def never_activated_by_windows(hwnd: int) -> bool:
    """WS_EX_NOACTIVATE, as Windows has it: no taskbar button, and no click or closing window brings it to the front."""
    return bool(_user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & WS_EX_NOACTIVATE)


def on_a_monitor(rect: tuple[int, int, int, int], screens: list[tuple[int, int, int, int]]) -> list:
    """The monitors `rect` shows on, by any pixel."""
    left, top, right, bottom = rect
    return [m for m in screens if left < m[2] and right > m[0] and top < m[3] and bottom > m[1]]


@pytest.fixture
def hidden_window():
    """A plain top-level window of this process, created hidden, where Windows would put it."""
    hinst = _k32.GetModuleHandleW(None)
    cls_name = f"LagDoctorOutOfSight_{uuid.uuid4().hex[:12]}"
    wc = WNDCLASSW(lpfnWndProc=ctypes.cast(_user32.DefWindowProcW, ctypes.c_void_p).value, hInstance=hinst,
                   lpszClassName=cls_name)
    assert _user32.RegisterClassW(ctypes.byref(wc)), ctypes.get_last_error()
    hwnd = _user32.CreateWindowExW(0, cls_name, "lag-doctor out-of-sight test", WS_OVERLAPPEDWINDOW, 0, 0, 320, 200,
                                   None, None, hinst, None)
    assert hwnd, ctypes.get_last_error()
    try:
        yield hwnd
    finally:
        _user32.DestroyWindow(hwnd)
        _user32.UnregisterClassW(cls_name, hinst)


def test_every_process_a_test_starts_puts_its_windows_out_of_sight():
    assert out_of_sight.wanted()
    child = subprocess.run([sys.executable, "-c", "from laglab import out_of_sight; print(out_of_sight.wanted())"],
                           cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert child.returncode == 0 and child.stdout.strip() == "True", child.stderr[-1000:]


@pytest.mark.parametrize("value", [None, "", "1", "OFFSCREEN", "onscreen"])
def test_windows_open_where_windows_puts_them_unless_the_tests_ask(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(out_of_sight.ENV, raising=False)
    else:
        monkeypatch.setenv(out_of_sight.ENV, value)
    assert out_of_sight.wanted() is False


def test_the_widest_test_window_at_the_origin_is_off_every_monitor():
    x, y = out_of_sight.origin()
    assert SHORT_MIN <= x and x + WIDEST <= SHORT_MAX and SHORT_MIN <= y <= SHORT_MAX
    screens = monitors()
    for w, h in ((1, 1), (WIDEST, 2400)):
        assert on_a_monitor((x, y, x + w, y + h), screens) == [], ((x, y, w, h), screens)


def test_show_puts_a_hidden_window_off_every_monitor_shown_and_not_activated(hidden_window):
    assert not _user32.IsWindowVisible(hidden_window) and not never_activated_by_windows(hidden_window)
    out_of_sight.show(hidden_window)
    assert _user32.IsWindowVisible(hidden_window) and never_activated_by_windows(hidden_window)
    rect = rect_of(hidden_window)
    assert (rect[2] - rect[0], rect[3] - rect[1]) == (320, 200)                     # moved, never resized
    assert on_a_monitor(rect, monitors()) == [], rect
    assert hidden_window in {w["hwnd"] for w in windows.top_windows()}             # still a shown window to Windows
    assert _user32.GetActiveWindow() != hidden_window and _user32.GetForegroundWindow() != hidden_window


class _FakeUser32:
    """A ctypes user32 stand-in that keeps the flags of every SetWindowPos made through it."""

    def __init__(self) -> None:
        self.flags: list[int] = []
        self.SetWindowPos = self._set_window_pos

    def _set_window_pos(self, hwnd, after, x, y, cx, cy, flags) -> int:
        self.flags.append(flags)
        return 1


SWP_NOMOVE, SWP_FRAMECHANGED = 0x0002, 0x0020


def test_never_activating_adds_no_activate_to_every_set_window_pos_and_lets_go_after():
    user32 = _FakeUser32()
    real = user32.SetWindowPos
    with out_of_sight.never_activating(user32):
        assert user32.SetWindowPos(1, None, 0, 0, 640, 360, SWP_NOMOVE | SWP_FRAMECHANGED) == 1   # pyglet's own call
        user32.SetWindowPos(1, None, 0, 0, 0, 0, out_of_sight.SWP_NOACTIVATE)
    assert user32.flags == [SWP_NOMOVE | SWP_FRAMECHANGED | out_of_sight.SWP_NOACTIVATE, out_of_sight.SWP_NOACTIVATE]
    assert user32.SetWindowPos == real
    user32.SetWindowPos(1, None, 0, 0, 0, 0, SWP_NOMOVE)
    assert user32.flags[-1] == SWP_NOMOVE                                                     # untouched after


def test_never_activating_lets_go_when_making_the_window_fails():
    user32 = _FakeUser32()
    real = user32.SetWindowPos
    with pytest.raises(RuntimeError), out_of_sight.never_activating(user32):
        raise RuntimeError("no OpenGL 3.3")
    assert user32.SetWindowPos == real


def test_quiet_guards_only_under_the_tests(monkeypatch):
    user32 = _FakeUser32()
    with out_of_sight.quiet(user32):
        user32.SetWindowPos(1, None, 0, 0, 0, 0, SWP_NOMOVE)
    monkeypatch.delenv(out_of_sight.ENV)
    with out_of_sight.quiet(user32):
        user32.SetWindowPos(1, None, 0, 0, 0, 0, SWP_NOMOVE)
    assert user32.flags == [SWP_NOMOVE | out_of_sight.SWP_NOACTIVATE, SWP_NOMOVE]


class _FakeWindow:
    def __init__(self, *args, **kwargs) -> None:
        self.args, self.kwargs, self._hwnd = args, kwargs, 4242


def _args() -> types.SimpleNamespace:
    return types.SimpleNamespace(width=480, height=270, mode="smooth", vsync=False)


def test_laglab_opens_hidden_and_shows_itself_off_every_monitor_under_the_tests():
    shown: list[int] = []
    window = laglab_app.open_window(_FakeWindow, _args(), show=shown.append)
    assert window.args == (480, 270)
    assert window.kwargs == {"caption": "LagLab - smooth", "vsync": False, "visible": False}
    assert shown == [4242]


def test_laglab_opens_as_pyglet_shows_it_outside_the_tests(monkeypatch):
    monkeypatch.delenv(out_of_sight.ENV)
    shown: list[int] = []
    window = laglab_app.open_window(_FakeWindow, _args(), show=shown.append)
    assert window.kwargs["visible"] is True and shown == []


@pytest.mark.needs("gpu")
def test_a_real_laglab_draws_off_every_monitor_and_is_never_in_front(tmp_path):
    pid_file, log_path = tmp_path / "laglab.pid", tmp_path / "laglab.json"
    lab = subprocess.Popen([sys.executable, "-m", "laglab", "--mode", "smooth", "--duration", "4", "--width", "480",
                            "--height", "270", "--pid-file", str(pid_file), "--log", str(log_path)],
                           cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 20
        while not pid_file.exists() and time.monotonic() < deadline and lab.poll() is None:
            time.sleep(0.05)
        assert pid_file.exists(), f"LagLab never started: {lab.stderr.read().decode(errors='replace')[-500:]}"
        lab_pid = json.loads(pid_file.read_text())["pid"]
        mine = [w for w in windows.top_windows() if w["pid"] == lab_pid]
        assert len(mine) == 1 and mine[0]["title"] == "LagLab - smooth", mine
        assert on_a_monitor(rect_of(mine[0]["hwnd"]), monitors()) == [] and never_activated_by_windows(mine[0]["hwnd"])
        fronts = []
        while lab.poll() is None and time.monotonic() < deadline:
            fronts.append(windows.foreground_pid())
            time.sleep(0.05)
        assert fronts and lab_pid not in fronts
    finally:
        lab.wait(timeout=20)
    assert lab.returncode == 0
    log = json.loads(log_path.read_text(encoding="utf-8"))
    assert len(log["frames"]) > 30 and [front for _t, front in log["front"]] == [False]
