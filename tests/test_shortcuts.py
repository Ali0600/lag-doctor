"""A game's desktop icon (lagdoctor/app/shortcuts.py) and the shell links it is (lagdoctor/winapi/shelllink.py).

Every icon here is written in the test's own folder, never on this PC's Desktop (conftest's _no_real_desktop), and read
back twice: through shelllink.read and through scripts/msi_check.read_shortcut, the reader CI checks on the installed
Start-menu shortcut.
"""
from __future__ import annotations

import dataclasses
import sys
import time
from pathlib import Path

import pytest

from lagdoctor.app import ICON, shortcuts
from lagdoctor.winapi import folders, shelllink
from scripts import msi_check

GAME = "g-0123456789abcdef"
OTHER = "g-fedcba9876543210"


def _maker(folder: Path, target: str | None = None) -> shortcuts.Shortcuts:
    return shortcuts.Shortcuts(desktop=lambda: str(folder), target=target or sys.executable)


# ------------------------------------------------------------------------------------------- the file name --

@pytest.mark.parametrize("name, want", [
    ("Ember Quest", "Ember Quest (lag-doctor).lnk"),
    ('A<b>c:d"e/f\\g|h?i*j', "A b c d e f g h i j (lag-doctor).lnk"),       # what a file name cannot hold
    ("Tab\tand\nnew line\x00", "Tab and new line (lag-doctor).lnk"),           # control characters
    ("Ends in dots...", "Ends in dots (lag-doctor).lnk"),                      # Windows drops a last dot
    ("  spaced   out  ", "spaced out (lag-doctor).lnk"),
    ("..", "game (lag-doctor).lnk"), ("", "game (lag-doctor).lnk"), ("?*", "game (lag-doctor).lnk"),
    ("a\u202eb", "a b (lag-doctor).lnk"),                                      # a right-to-left override, unseen
    ("COM1.Racing", "COM1 Racing (lag-doctor).lnk"),        # Windows 10 opens a device for the part before a dot
    ("Aux. Rally", "Aux Rally (lag-doctor).lnk"), ("nul.x", "nul x (lag-doctor).lnk"),
    ("lpt\u00b9.zone", "lpt\u00b9 zone (lag-doctor).lnk"), ("CON", "CON (lag-doctor).lnk"),
    ("Console.Wars", "Console.Wars (lag-doctor).lnk"),      # no device: left as it is
    ("COM1..Racing", "COM1 Racing (lag-doctor).lnk"), ("Aux. .Rally", "Aux Rally (lag-doctor).lnk"),   # every such dot
    ("nul. . x", "nul x (lag-doctor).lnk"), ("con.", "con (lag-doctor).lnk"),
])
def test_an_icons_file_name_is_the_games_name_as_a_windows_file_name_can_hold_it(name, want):
    assert shortcuts.file_name(name) == want


def test_an_icons_file_name_is_cut_to_a_short_line_and_never_ends_in_a_dot_or_space():
    got = shortcuts.file_name("x" * 79 + ". and more")
    assert got == "x" * 79 + shortcuts.SUFFIX
    assert len(shortcuts.file_name("y" * 500)) == shortcuts.MAX_NAME_CHARS + len(shortcuts.SUFFIX)


@pytest.mark.parametrize("bad", ["g-0123", "g-0123456789ABCDEF", "x-0123456789abcdef", "g-0123456789abcdef ",
                                 "g-0123456789abcdef --x", None, 5])
def test_an_icons_arguments_carry_only_a_game_id(bad):
    with pytest.raises(ValueError):
        shortcuts.arguments(bad)


# ----------------------------------------------------------------------------------------------- the spec --

def test_a_spec_starts_the_windows_program_for_the_games_play_under_an_id_of_its_own(tmp_path):
    spec = _maker(tmp_path).spec(GAME, "Ember Quest", "play", "Epic Games", None)
    assert spec.file_name == "Ember Quest (lag-doctor).lnk"
    assert spec.target == sys.executable and spec.working_dir == str(Path(sys.executable).parent)
    assert spec.arguments == f"-m lagdoctor app --play {GAME}"
    assert spec.app_id == "LagDoctor.Play.0123456789abcdef"
    assert spec.icon == str(ICON)                                   # no program of the game's: lag-doctor's own
    assert spec.description == "Starts Ember Quest from Epic Games and records it with lag-doctor."
    waiting = _maker(tmp_path).spec(GAME, "Ember Quest", "wait", "", "C:\\Games\\Ember\\ember.exe")
    deep = "C:\\" + "d" * 260 + "\\ember.exe"                 # a path a link cannot hold: lag-doctor's own icon
    assert _maker(tmp_path).spec(GAME, "Ember Quest", "wait", "", deep).icon == str(ICON)
    assert waiting.icon == "C:\\Games\\Ember\\ember.exe"
    assert waiting.description == "Has lag-doctor wait for Ember Quest to start, and record it."


def test_the_window_program_is_pythonw_beside_the_running_one_when_there_is_one(tmp_path, monkeypatch):
    exe = tmp_path / "python.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(shortcuts.sys, "executable", str(exe))
    assert shortcuts.window_program() == str(exe)                   # no pythonw.exe there: the running one
    (tmp_path / "pythonw.exe").write_bytes(b"")
    assert shortcuts.window_program() == str(tmp_path / "pythonw.exe")
    assert shortcuts.Shortcuts(desktop=lambda: str(tmp_path)).spec(GAME, "E", "play", "Steam", None).target == \
        str(tmp_path / "pythonw.exe")


# ------------------------------------------------------------------------------------------------ the icon --

def test_an_icon_is_written_in_the_desktop_and_reads_back_as_its_spec(tmp_path):
    maker = _maker(tmp_path)
    spec = maker.spec(GAME, "Ember Quest", "play", "Steam", None)
    made = maker.make(spec)
    assert made == shortcuts.Made(path=tmp_path / spec.file_name, file_name=spec.file_name, replaced=False)
    assert sorted(p.name for p in tmp_path.iterdir()) == [spec.file_name]
    # Read by CI's own reader of the installed shortcut, not only by the module that wrote it.
    back = msi_check.read_shortcut(made.path)
    assert {k: back[k] for k in ("target", "arguments", "working_dir", "icon", "icon_index", "app_id")} == {
        "target": spec.target, "arguments": spec.arguments, "working_dir": spec.working_dir, "icon": spec.icon,
        "icon_index": 0, "app_id": spec.app_id}


def test_lag_doctors_own_icon_for_the_same_game_is_written_again(tmp_path):
    maker = _maker(tmp_path)
    old = maker.make(maker.spec(GAME, "Ember Quest", "play", "Steam", None))
    old_bytes = old.path.read_bytes()
    # The same game's icon from another lag-doctor (its program elsewhere): written again over the old one.
    elsewhere = _maker(tmp_path, target=str(tmp_path / "elsewhere" / "pythonw.exe"))
    made = elsewhere.make(elsewhere.spec(GAME, "Ember Quest", "play", "Steam", None))
    assert made.replaced is True and made.path == old.path
    assert old.path.read_bytes() != old_bytes
    assert shelllink.read(made.path)["target"] == str(tmp_path / "elsewhere" / "pythonw.exe")


def test_a_file_of_the_icons_name_that_is_not_lag_doctors_icon_for_the_game_is_left_as_it_is(tmp_path):
    maker = _maker(tmp_path)
    spec = maker.spec(GAME, "Ember Quest", "play", "Steam", None)
    # A file that is no link at all, untouched to the byte.
    (tmp_path / spec.file_name).write_bytes(b"the player's own file")
    with pytest.raises(shortcuts.Taken) as caught:
        maker.make(spec)
    assert caught.value.name == spec.file_name
    assert (tmp_path / spec.file_name).read_bytes() == b"the player's own file"
    # lag-doctor's icon for another game under the same name: also left.
    (tmp_path / spec.file_name).unlink()
    other = maker.make(maker.spec(OTHER, "Ember Quest", "play", "Steam", None))
    kept = other.path.read_bytes()
    with pytest.raises(shortcuts.Taken):
        maker.make(spec)
    assert other.path.read_bytes() == kept
    # A folder of that name: left too.
    other.path.unlink()
    (tmp_path / spec.file_name).mkdir()
    with pytest.raises(shortcuts.Taken):
        maker.make(spec)
    assert (tmp_path / spec.file_name).is_dir()


def test_a_junction_of_the_icons_name_leading_nowhere_is_left_and_never_written_through(tmp_path):
    import _winapi
    desk, gone = tmp_path / "desk", tmp_path / "gone"
    desk.mkdir()
    gone.mkdir()
    maker = _maker(desk)
    spec = maker.spec(GAME, "Ember Quest", "play", "Steam", None)
    _winapi.CreateJunction(str(gone), str(desk / spec.file_name))
    gone.rmdir()                                     # the junction now leads nowhere: it is there, yet nothing is
    with pytest.raises(shortcuts.Taken):
        maker.make(spec)
    assert not gone.exists() and [p.name for p in desk.iterdir()] == [spec.file_name]


def test_an_icon_that_reads_back_otherwise_is_removed_and_said_as_not_made(tmp_path, monkeypatch):
    maker = _maker(tmp_path)
    spec = maker.spec(GAME, "Ember Quest", "play", "Steam", None)
    real = shelllink.read
    monkeypatch.setattr(shelllink, "read", lambda path: dict(real(path), arguments="something else"))
    with pytest.raises(OSError, match="reads back otherwise"):
        maker.make(spec)
    assert list(tmp_path.iterdir()) == []


def test_an_icon_never_leaves_the_desktop_folder(tmp_path):
    maker = _maker(tmp_path / "desk")
    (tmp_path / "desk").mkdir()
    spec = maker.spec(GAME, "Ember Quest", "play", "Steam", None)
    for name in ("..\\escape.lnk", "sub\\x.lnk", "C:\\x.lnk"):
        with pytest.raises(shortcuts.Taken):
            maker.make(dataclasses.replace(spec, file_name=name))
    assert list((tmp_path / "desk").iterdir()) == [] and not (tmp_path / "escape.lnk").exists()


# ------------------------------------------------------------------------------------------- shell links --

@pytest.mark.parametrize("field, value", [("target", "C:\\x\0.exe"), ("arguments", "a" * 1025),
                                          ("description", "d" * 1024), ("app_id", "A" * 129),
                                          ("icon", "C:\\" + "i" * 300)])
def test_a_link_with_text_it_cannot_hold_is_refused_before_anything_is_written(tmp_path, field, value):
    args = dict(target="C:\\x.exe", arguments="", working_dir="C:\\", icon="C:\\x.exe", icon_index=0, description="",
                app_id="LagDoctor.Play.0123456789abcdef")
    args[field] = value
    with pytest.raises(ValueError):
        shelllink.write(tmp_path / "x.lnk", **args)
    assert list(tmp_path.iterdir()) == []


def test_a_file_that_is_no_link_reads_as_an_error(tmp_path):
    (tmp_path / "junk.lnk").write_bytes(b"not a shell link")
    with pytest.raises(OSError):
        shelllink.read(tmp_path / "junk.lnk")
    with pytest.raises(OSError):
        shelllink.read(tmp_path / "missing.lnk")


# ------------------------------------------------------------------------------------------- the guard --

def test_conftest_keeps_every_test_off_the_real_desktop():
    assert shortcuts._desktop.__name__ == "refuse"


def test_the_desktop_guard_fails_a_test_that_reached_the_players_desktop(tmp_path):
    from tests.conftest import desktop_guard
    mp = pytest.MonkeyPatch()
    asked = []
    # Below the guard's seam, Windows' own answer is a stand-in too: a guard that patched nothing (the autouse one
    # shares its code) then fails this test, and still writes nothing on this PC's Desktop.
    mp.setattr(folders, "desktop", lambda: asked.append("desktop") or str(tmp_path))
    try:
        guard = desktop_guard(mp)
        caught = next(guard)
        maker = shortcuts.Shortcuts(target=sys.executable)              # no desktop of its own: the player's
        with pytest.raises(PermissionError):
            maker.make(maker.spec(GAME, "Ember Quest", "play", "Steam", None))
        assert caught == ["a test reached this PC's own Desktop"] and asked == []
        assert list(tmp_path.iterdir()) == []
        with pytest.raises(AssertionError, match="a test reached this PC's own Desktop"):
            next(guard)
    finally:
        mp.undo()


def test_two_icons_of_one_name_made_at_once_give_one_icon_and_one_refusal(tmp_path, monkeypatch):
    import threading
    maker = _maker(tmp_path)
    real = shelllink.write

    def slow(path, **fields):                        # a Desktop that is slow to write: both would pass the check
        time.sleep(0.3)
        real(path, **fields)
    monkeypatch.setattr(shelllink, "write", slow)
    results = []

    def make(game):
        try:
            results.append(maker.make(maker.spec(game, "Ember Quest", "play", "Steam", None)).file_name)
        except shortcuts.Taken as exc:
            results.append(("taken", exc.name))
    threads = [threading.Thread(target=make, args=(g,)) for g in (GAME, OTHER)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(results, key=str) == sorted(["Ember Quest (lag-doctor).lnk", ("taken", "Ember Quest (lag-doctor).lnk")],
                                              key=str)
    assert shelllink.read(tmp_path / "Ember Quest (lag-doctor).lnk")["arguments"] in (shortcuts.arguments(GAME),
                                                                                    shortcuts.arguments(OTHER))
