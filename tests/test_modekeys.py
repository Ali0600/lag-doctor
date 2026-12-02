"""G-Helper's mode keys (lagdoctor/winapi/modekeys.py): only Ctrl+Shift+Alt with F16 to F20, sent only while a program
holds the key. Windows' own calls are stand-ins here: a real key would change this laptop's mode
(tests/conftest.py's _no_real_ghelper)."""
from __future__ import annotations

import ctypes

import pytest

from lagdoctor.fixes import ghelper
from lagdoctor.winapi import modekeys, ntquery

# The module's own calls, as they were before the autouse guard replaced them for each test (read at import).
REAL_REGISTER = modekeys._register
REAL_SEND = modekeys._send
REAL_DESKTOP = modekeys._desktop_name
F18 = modekeys.VK_F18


def seams(monkeypatch, err=modekeys.ERROR_HOTKEY_ALREADY_REGISTERED, taken=None):
    """Stand-ins for the module's two calls: `err`, what asking Windows for the key gives, and `taken`, how many events
    SendInput takes (all by default). Returns (asked, sent)."""
    asked, sent = [], []
    monkeypatch.setattr(modekeys, "_register", lambda vk: asked.append(vk) or err)
    monkeypatch.setattr(modekeys, "_send", lambda events: sent.append(list(events)) or
                        (len(events) if taken is None else taken))
    return asked, sent


@pytest.mark.parametrize("vk", [0x7E, 0x84, 0x41, 0x70, True, "F18", None, 0x81 + 0.0, -1])
def test_any_key_but_g_helpers_mode_keys_is_refused_before_windows_is_asked(monkeypatch, vk):
    asked, sent = seams(monkeypatch)
    for call in (modekeys.held, modekeys.press, modekeys.events):
        with pytest.raises(ValueError, match="only G-Helper's mode keys"):
            call(vk)
    assert asked == [] and sent == []


def test_the_mode_keys_are_g_helpers_own():
    # F16 Silent, F17 Balanced, F18 Turbo, F19 and F20 its custom modes 3 and 4 (InputDispatcher.cs at f4b1435)
    assert modekeys.KEYS == {0x7F, 0x80, 0x81, 0x82, 0x83} == set(ghelper.KEYS.values())
    assert ghelper.KEYS == {2: 0x7F, 0: 0x80, 1: 0x81, 3: 0x82, 4: 0x83}
    assert modekeys.MODIFIERS == 0x0007                       # MOD_ALT | MOD_CONTROL | MOD_SHIFT


def test_a_key_is_ctrl_shift_alt_down_then_up_in_the_opposite_order():
    up = modekeys.KEYEVENTF_KEYUP
    assert modekeys.events(F18) == [(0x11, 0), (0x10, 0), (0x12, 0), (F18, 0), (F18, up), (0x12, up), (0x10, up),
                                    (0x11, up)]


@pytest.mark.parametrize("err, held", [(modekeys.ERROR_HOTKEY_ALREADY_REGISTERED, True), (0, False)])
def test_a_key_is_held_when_windows_refuses_it_as_another_programs(monkeypatch, err, held):
    asked, _ = seams(monkeypatch, err=err)
    assert modekeys.held(F18) is held and asked == [F18]


def test_a_question_windows_would_not_answer_is_an_error_not_an_answer(monkeypatch):
    seams(monkeypatch, err=5)
    with pytest.raises(OSError, match="would not say"):
        modekeys.held(F18)


def test_a_key_no_program_holds_is_never_sent(monkeypatch):
    asked, sent = seams(monkeypatch, err=0)
    with pytest.raises(modekeys.NotSent, match="no program holds that key"):
        modekeys.press(F18)
    assert asked == [F18] and sent == []                      # it would have gone to the window in front


def test_a_held_key_is_sent_once_as_one_input(monkeypatch):
    asked, sent = seams(monkeypatch)
    modekeys.press(F18)
    assert asked == [F18] and sent == [modekeys.events(F18)]


def test_a_key_windows_took_only_part_of_leaves_no_modifier_down(monkeypatch):
    _, sent = seams(monkeypatch, taken=3)                     # Ctrl, Shift and Alt down, nothing more
    with pytest.raises(OSError, match="took 3 of the key's 8 events"):
        modekeys.press(F18)
    assert sent == [modekeys.events(F18), [e for e in modekeys.events(F18) if e[1] == modekeys.KEYEVENTF_KEYUP]]


def test_asking_windows_registers_the_hotkey_for_this_thread_and_gives_it_back_at_once(monkeypatch):
    calls = []
    monkeypatch.setattr(modekeys, "_RegisterHotKey", lambda hwnd, i, mods, vk: calls.append(("reg", hwnd, i, mods, vk))
                        or 1)
    monkeypatch.setattr(modekeys, "_UnregisterHotKey", lambda hwnd, i: calls.append(("unreg", hwnd, i)) or 1)
    assert REAL_REGISTER(F18) == 0
    assert calls == [("reg", None, modekeys.PROBE_ID, modekeys.MODIFIERS, F18), ("unreg", None, modekeys.PROBE_ID)]
    calls.clear()

    def taken(hwnd, i, mods, vk):
        ctypes.set_last_error(modekeys.ERROR_HOTKEY_ALREADY_REGISTERED)
        return 0
    monkeypatch.setattr(modekeys, "_RegisterHotKey", taken)
    assert REAL_REGISTER(F18) == modekeys.ERROR_HOTKEY_ALREADY_REGISTERED and calls == []     # nothing to give back


def test_the_events_go_to_windows_as_keyboard_inputs_with_their_scan_codes(monkeypatch):
    got = []

    def send_input(n, arr, size):
        got.append([(arr[i].type, arr[i].u.ki.wVk, arr[i].u.ki.wScan, arr[i].u.ki.dwFlags) for i in range(n)])
        assert size == ctypes.sizeof(modekeys.INPUT)
        return n
    monkeypatch.setattr(modekeys, "_SendInput", send_input)
    monkeypatch.setattr(modekeys, "_MapVirtualKeyW", lambda vk, how: 0x100 + vk if how == 0 else 0)
    assert REAL_SEND(modekeys.events(F18)) == 8
    assert got == [[(modekeys.INPUT_KEYBOARD, vk, 0x100 + vk, flags) for vk, flags in modekeys.events(F18)]]


def test_conftest_keeps_every_test_off_the_real_keys():
    # its guard is in place here too: asking reads as no program holding the key, and fails the test at its end
    assert (modekeys._register.__name__, modekeys._send.__name__) == ("no_register", "no_send")
    assert (ghelper._default_path.__name__, ghelper._program_folder.__name__) == ("no_settings", "no_program")
    assert modekeys._desktop_name.__name__ == "no_desktop"


def test_the_key_guard_fails_a_test_that_reached_windows():
    from tests.conftest import ghelper_guard
    mp = pytest.MonkeyPatch()
    windows = []
    # Below the guard's seams, Windows' own calls are stand-ins too: a guard that patched nothing (the autouse one
    # shares its code) then fails this test, and still presses no key on this PC.
    mp.setattr(modekeys, "_RegisterHotKey", lambda *a: windows.append("RegisterHotKey") or 1)
    mp.setattr(modekeys, "_UnregisterHotKey", lambda *a: windows.append("UnregisterHotKey") or 1)
    mp.setattr(modekeys, "_SendInput", lambda *a: windows.append("SendInput") or 8)
    mp.setattr(modekeys, "_OpenInputDesktop", lambda *a: windows.append("OpenInputDesktop") or 0)
    mp.setattr(modekeys, "_register", REAL_REGISTER)
    mp.setattr(modekeys, "_send", REAL_SEND)
    mp.setattr(modekeys, "_desktop_name", REAL_DESKTOP)
    mp.setattr(ntquery.Snapshotter, "snapshot", lambda self, *a: windows.append("snapshot") or {})
    try:
        guard = ghelper_guard(mp)
        caught = next(guard)
        assert modekeys.held(F18) is False
        with pytest.raises(OSError, match="no program holds"):
            modekeys.press(F18)
        assert modekeys._send(modekeys.events(F18)) == 0
        with pytest.raises(OSError, match="not in a test"):
            ghelper._default_path()
        assert ghelper._program_folder() is None
        assert modekeys.on_users_desktop() is False
        assert caught == ["a test asked Windows about this PC's key 0x81"] * 2 + [
            "a test pressed a key on this PC", "a test looked for this PC's own G-Helper settings",
            "a test looked for this PC's own G-Helper program", "a test looked at this PC's input desktop"]
        assert windows == []
        with pytest.raises(AssertionError, match="a test pressed a key on this PC"):
            next(guard)
    finally:
        mp.undo()


def test_a_refusal_before_windows_took_any_event_is_not_sent(monkeypatch):
    seams(monkeypatch, err=5)                                 # Windows would not say whether it is held
    with pytest.raises(modekeys.NotSent, match="would not say"):
        modekeys.press(F18)
    _, sent = seams(monkeypatch, taken=0)                     # held, but Windows took none of it
    with pytest.raises(modekeys.NotSent, match="none of the key's events"):
        modekeys.press(F18)
    assert sent == [modekeys.events(F18)]


def test_the_input_desktop_is_read_by_name_and_let_go(monkeypatch):
    calls = []

    def info(h, index, buf, size, needed):
        ctypes.memmove(buf, ctypes.create_unicode_buffer("Default"), 16)
        return 1
    monkeypatch.setattr(modekeys, "_OpenInputDesktop", lambda flags, inherit, access: calls.append("open") or 1234)
    monkeypatch.setattr(modekeys, "_GetUserObjectInformationW", info)
    monkeypatch.setattr(modekeys, "_CloseDesktop", lambda h: calls.append(("close", h)) or 1)
    assert REAL_DESKTOP() == "Default" and calls == ["open", ("close", 1234)]
    monkeypatch.setattr(modekeys, "_OpenInputDesktop", lambda *a: 0)          # the sign-in screen: not ours to open
    assert REAL_DESKTOP() is None
    for name, ours in [("Default", True), ("default", True), ("Winlogon", False), (None, False)]:
        monkeypatch.setattr(modekeys, "_desktop_name", lambda name=name: name)
        assert modekeys.on_users_desktop() is ours, name
