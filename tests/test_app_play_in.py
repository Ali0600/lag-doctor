"""Play in (lagdoctor/app/mode_switch.py, App's wiring of it): a game's G-Helper mode, switched to as Play or Record when
it starts begins the game, held while the game runs, and put back once it has closed. G-Helper here is
tests/fake_ghelper.py and the journal a real one under the test's home; nothing reaches this PC's keys or its own
G-Helper, and no game is started."""
from __future__ import annotations

import ast
import inspect
import threading
import time
import types

import pytest

from lagdoctor import control
from lagdoctor.app import library, mode_switch, play_in, recording, views
from lagdoctor.app import main as app_main
from lagdoctor.fixes import ghelper
from lagdoctor.fixes.journal import Journal
from lagdoctor.winapi import modekeys
from tests import app_demo, fake_fixes, fake_recorder
from tests.fake_ghelper import FakeGHelper

SILENT, BALANCED, TURBO = 2, 0, 1
F16, F17, F18 = 0x7F, 0x80, 0x81
WITHIN_S = 10.0
GAME_EXE, GAME_PID, MADE = "lanterndrift.exe", 9, 133_000_000_000_000_000
LANTERN = next(g for g in app_demo.INSTALLED if g.title == "Lantern Drift")
LANTERN_ID = library.game_id(f"store:{LANTERN.store}:{LANTERN.id}")


SWITCHES: list = []                  # every ModeSwitch a test made, stopped at its end


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(ghelper, "READBACK_S", 2.0)
    monkeypatch.setattr(ghelper, "READBACK_EVERY_S", 0.01)
    yield
    while SWITCHES:
        ms = SWITCHES.pop()
        ms.hold = None
        ms.wake.set()
        watcher = ms.watcher
        if watcher is not None:
            watcher.join(WITHIN_S)
            assert not watcher.is_alive(), "a Play in watch outlived its test"


def until(check, what: str) -> None:
    deadline = time.monotonic() + WITHIN_S
    while not check():
        assert time.monotonic() < deadline, f"{what} never happened"
        time.sleep(0.01)


def never(check, what: str, for_s: float = 0.2) -> None:
    deadline = time.monotonic() + for_s
    while time.monotonic() < deadline:
        assert not check(), what
        time.sleep(0.01)


class WaitedLock:
    """threading.Lock that notes each try to take it (`tries`: the thread's name, and whether the lock was held then),
    so a test knows a thread waits behind it."""

    def __init__(self) -> None:
        self.real = threading.Lock()
        self.tries: list = []

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self.tries.append((threading.current_thread().name, self.real.locked()))
        return self.real.acquire(blocking, timeout)

    def waited_on(self, since: int) -> bool:
        """Whether another thread than this one tried to take it while it was held, since try number `since`."""
        me = threading.current_thread().name
        return any(held and name != me for name, held in self.tries[since:])

    def release(self) -> None:
        self.real.release()

    def locked(self) -> bool:
        return self.real.locked()

    __enter__ = acquire

    def __exit__(self, *exc) -> None:
        self.release()


class WaitedEvent(threading.Event):
    """threading.Event that notes each wait (`waits`); `skip` waits return at once, as a wake would."""

    def __init__(self, skip: int = 0) -> None:
        super().__init__()
        self.waits: list = []
        self.skip = skip

    def wait(self, timeout=None) -> bool:
        self.waits.append(timeout)
        if len(self.waits) <= self.skip:
            return False
        return super().wait(timeout)


class World:
    """A ModeSwitch over a stand-in G-Helper and a real journal: `running` the programs it sees ({pid: (name, creation
    time)}), `active` whether the window records, `said` what each recording's screen was told."""

    def __init__(self, tmp_path, choice: str | None = "turbo", mode: int = SILENT, **kw) -> None:
        self.home = tmp_path / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.gh = kw.pop("gh", None) or FakeGHelper(tmp_path / "roaming", mode=mode)
        self.fixes = fake_fixes.StandInFixes(self.home)
        self.running: dict = {}
        self.active = True
        self.said: list = []
        self.logs: list = []
        self.fix_lock = WaitedLock()
        self.choice = choice
        self.switch = mode_switch.ModeSwitch(
            ghelper=self.gh, fixes=self.fixes, fix_lock=self.fix_lock, choice=lambda game: self.choice,
            active=lambda: self.active, told=lambda rec, text: self.said.append((rec, text)), log=self.logs.append,
            processes=lambda: dict(self.running), watch_s=0.01, **kw)
        SWITCHES.append(self.switch)

    def journal(self) -> Journal:
        return self.fixes.journal()

    def play(self, rec: str = "rec", goes_on=True) -> None:
        """The launch of a recording of `rec`'s: its game is chosen, and the switch runs (`goes_on`, or what it says,
        whether the recording was not stopped)."""
        self.active = True
        self.switch.switch(rec, LANTERN_ID, goes_on if callable(goes_on) else lambda: goes_on)

    def end(self, rec: str = "rec", running: bool = True, exited: bool = False, pid: int = GAME_PID) -> None:
        """The recording ends, as the window says it (before anything can see it ended); its game runs on
        (`running`) unless it closed."""
        if running:
            self.running[pid] = (GAME_EXE, MADE + pid)
        self.switch.ended(rec, pid, GAME_EXE, exited)
        self.active = False


def text(template: str, **kw) -> str:
    return template.format(**kw)


# ------------------------------------------------------------------------------------- the switch and its hold --

def test_a_game_is_played_in_its_mode_which_is_put_back_once_it_has_closed(tmp_path):
    w = World(tmp_path)
    w.play()
    assert w.gh.mode() == TURBO and w.gh.keys.pressed == [F18]
    assert w.said == [("rec", text(views.PLAY_IN_SWITCHED, mode="Turbo", before="Silent"))]
    [entry] = w.journal().outstanding()
    assert (entry.fix_id, entry.before, entry.after, entry.params) == ("ghelper_mode", SILENT, TURBO,
                                                                       {"mode": TURBO, "source": 1})
    never(lambda: w.gh.mode() != TURBO, "the mode went back while the recording ran")
    w.end()                                                   # the start key's window ended: the game plays on
    never(lambda: w.gh.mode() != TURBO, "the mode went back while the game ran")
    del w.running[GAME_PID]                                   # the player closed the game
    until(lambda: w.gh.mode() == SILENT, "the switch back")
    until(lambda: len(w.said) == 2, "the word of it")
    assert w.said[1] == ("rec", text(views.PLAY_IN_BACK, before="Silent"))
    assert w.gh.keys.pressed == [F18, F16] and w.journal().outstanding() == []


@pytest.mark.parametrize("how", ["exited", "no game"])
def test_a_game_that_closed_with_its_recording_or_never_came_is_put_back_at_once(tmp_path, how):
    w = World(tmp_path)
    w.play()
    if how == "exited":
        w.end(running=True, exited=True)                     # its process may still be listed for a moment
    else:
        w.switch.ended("rec", None, None, False)             # cancelled, or no program came: no game
        w.active = False
    until(lambda: w.gh.mode() == SILENT, "the switch back")
    until(lambda: len(w.said) == 2, "the word of it")
    back = views.PLAY_IN_BACK if how == "exited" else views.PLAY_IN_BACK_NO_GAME
    assert w.said[1] == ("rec", text(back, before="Silent"))


def test_a_game_followed_by_its_pid_alone_is_gone_once_another_program_holds_the_pid(tmp_path):
    w = World(tmp_path)
    w.play()
    w.end()
    until(lambda: w.switch.hold.games[0][2] == MADE + GAME_PID, "the game's creation time to be read")
    w.running[GAME_PID] = (GAME_EXE, MADE + 1)                # the same name and pid, a later process
    until(lambda: w.gh.mode() == SILENT, "the switch back")
    w2 = World(tmp_path / "2")
    w2.play()
    w2.end()
    until(lambda: w2.switch.hold.games[0][2] == MADE + GAME_PID, "the game's creation time to be read")
    w2.running[GAME_PID] = ("notepad.exe", MADE + GAME_PID)
    until(lambda: w2.gh.mode() == SILENT, "the switch back")


def test_a_list_of_programs_windows_would_not_give_keeps_the_mode_and_looks_again(tmp_path):
    w = World(tmp_path)
    w.play()
    w.end()
    calls = []

    def refuse():
        calls.append(1)
        raise OSError(0, "no snapshot")
    w.switch.processes = refuse
    until(lambda: len(calls) >= 3, "the watch to look again")
    assert w.gh.mode() == TURBO
    w.switch.processes = lambda: {}
    until(lambda: w.gh.mode() == SILENT, "the switch back")


def test_a_game_with_no_play_in_setting_is_played_in_whatever_mode_g_helper_is_in(tmp_path):
    w = World(tmp_path, choice=None)
    w.play()
    w.end()
    assert w.gh.keys.pressed == [] and w.said == [] and w.journal().outstanding() == [] and w.switch.hold is None


def test_a_recording_stopped_before_the_key_changes_nothing_and_says_nothing(tmp_path):
    w = World(tmp_path)
    w.play(goes_on=False)
    assert w.gh.keys.pressed == [] and w.said == [] and w.journal().outstanding() == []


@pytest.mark.parametrize("change, why", [
    (lambda w: setattr(w.gh.keys, "held_keys", set()), "G-Helper does not hold its mode keys"),
    (lambda w: setattr(w.gh, "running", False), "G-Helper is not running"),
    (lambda w: (w.gh.program_dir / "config.json").write_text("{}", encoding="utf-8"),
     "G-Helper keeps its settings beside its program, where lag-doctor does not read them"),
    (lambda w: w.gh.write({"performance_mode": SILENT, "modifier_keybind_alt": "win"}),
     "G-Helper's mode keys were changed in its settings"),
    (lambda w: w.gh.path().unlink(), "lag-doctor could not find G-Helper's settings"),
    (lambda w: w.gh.path().write_text("{", encoding="utf-8"),
     "lag-doctor could not read G-Helper's settings (its settings file could not be read)"),
    (lambda w: setattr(w.gh, "plugged_in", lambda: (_ for _ in ()).throw(OSError(0, "Windows would not say"))),
     "Windows would not say"),
    (lambda w: w.gh.write({"performance_mode": 6, "mode_base_6": 1, "mode_name_6": "Fans off"}),
     "G-Helper is in Fans off, which lag-doctor has no key to put back afterwards"),
])
def test_a_switch_that_cannot_be_made_leaves_the_mode_as_it_is_and_says_why(tmp_path, change, why):
    w = World(tmp_path)
    change(w)
    w.play()
    assert w.gh.keys.pressed == [] and w.journal().outstanding() == [] and w.switch.hold is None
    assert w.said == [("rec", text(views.PLAY_IN_LEFT, why=why))]


def test_a_mode_g_helper_has_no_more_is_not_switched_to(tmp_path):
    w = World(tmp_path, choice="custom2")
    w.play()
    assert w.gh.keys.pressed == [] and w.said == [("rec", text(views.PLAY_IN_LEFT, why="G-Helper has no Custom 2 "
                                                                                       "mode now"))]


def test_a_g_helper_already_in_the_mode_is_left_as_it_is_with_nothing_to_put_back(tmp_path):
    w = World(tmp_path, mode=TURBO)
    w.play()
    w.end(running=False, exited=True)
    assert w.gh.keys.pressed == [] and w.journal().outstanding() == [] and w.switch.hold is None
    assert w.said == [("rec", text(views.PLAY_IN_ALREADY, mode="Turbo"))]


def test_a_mode_the_player_chose_while_playing_is_kept(tmp_path):
    w = World(tmp_path)
    w.play()
    w.gh.switched(BALANCED)                                   # the player pressed G-Helper's own Balanced
    w.end(running=False, exited=True)
    until(lambda: len(w.said) == 2, "the word of it")
    assert w.said[1] == ("rec", views.PLAY_IN_CHANGED) and w.gh.mode() == BALANCED and w.gh.keys.pressed == [F18]


def test_a_switch_back_waits_for_the_power_source_it_was_made_on(tmp_path):
    w = World(tmp_path)
    w.play()
    w.gh.plugged = False                                      # unplugged mid-game: a key would set the battery's mode
    w.end(running=False, exited=True)
    until(lambda: len(w.said) == 2, "the word of it")
    assert w.said[1] == ("rec", text(views.PLAY_IN_WAITING, before="Silent", mode="Turbo",
                                     when="the PC is plugged in again"))
    never(lambda: len(w.said) > 2 or w.gh.keys.pressed != [F18], "it was said twice, or a key went out on battery")
    assert len(w.journal().outstanding()) == 1 and w.switch.hold is not None
    w.gh.plugged = True
    until(lambda: w.gh.mode() == SILENT, "the switch back once plugged in")
    until(lambda: len(w.said) == 3, "the word of it")
    assert w.said[2] == ("rec", text(views.PLAY_IN_BACK, before="Silent")) and w.journal().outstanding() == []


def test_a_switch_left_in_place_by_a_closed_window_is_taken_over_and_put_back(tmp_path):
    w = World(tmp_path)
    w.play()
    left = w.journal().outstanding()
    assert len(left) == 1                                     # the window closed while it held the mode
    again = World(tmp_path, gh=w.gh)                          # the next start of the window, the same home
    again.play(rec="next")
    assert again.gh.keys.pressed == [F18] and again.said == [
        ("next", text(views.PLAY_IN_SWITCHED, mode="Turbo", before="Silent"))]
    again.end(rec="next", running=False, exited=True)
    until(lambda: again.journal().outstanding() == [], "the switch back, written down")
    assert again.gh.mode() == SILENT


def test_a_game_started_while_a_mode_is_held_joins_it_when_it_asks_for_that_mode(tmp_path):
    w = World(tmp_path)
    w.play("first")
    w.end("first")                                           # the first game plays on
    w.play("second")
    assert w.said[-1] == ("second", text(views.PLAY_IN_JOINED, mode="Turbo", before="Silent"))
    w.end("second", pid=GAME_PID + 1)
    del w.running[GAME_PID]                                   # the first game closes, the second plays on
    never(lambda: w.gh.mode() != TURBO, "the mode went back while the second game ran")
    del w.running[GAME_PID + 1]
    until(lambda: w.gh.mode() == SILENT, "the switch back")
    until(lambda: len(w.said) == 3, "the word of it")
    assert w.said[-1][0] == "second" and w.gh.keys.pressed == [F18, F16]


def test_a_game_started_while_another_mode_is_held_leaves_it_as_it_is(tmp_path):
    w = World(tmp_path)
    w.play("first")
    w.end("first")
    w.choice = "balanced"
    w.play("second")
    assert w.said[-1] == ("second", text(views.PLAY_IN_LEFT, why=text(views.PLAY_IN_KEEPING, mode="Turbo",
                                                                        before="Silent")))
    assert w.gh.keys.pressed == [F18]


def test_a_switch_waits_out_another_change_and_gives_up_after_its_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(mode_switch, "LOCK_WAIT_S", 0.05)
    w = World(tmp_path)
    with w.fix_lock:                                          # Apply in Results, mid-change
        w.play()
    assert w.gh.keys.pressed == [] and w.said == [("rec", text(views.PLAY_IN_LEFT,
                                                                why="lag-doctor was changing another setting"))]


def test_a_switch_back_waits_while_the_window_records_again(tmp_path):
    w = World(tmp_path)
    w.play()
    w.switch.ended("rec", GAME_PID, GAME_EXE, True)          # the game closed as the next recording began
    w.switch.wake.set()
    never(lambda: w.gh.mode() != TURBO, "the mode went back during the next recording")
    w.active = False
    w.switch.wake.set()
    until(lambda: w.gh.mode() == SILENT, "the switch back")


def test_the_running_programs_are_read_from_a_handle_free_snapshot():
    me = mode_switch.processes()
    import os
    name, made = me[os.getpid()]
    assert name.casefold().startswith("python") and made > 0


# ------------------------------------------------------------------------------------- the window --

class Window:
    """What App uses of the window here, recorded: what it was given to do on its own thread runs at once."""

    def __init__(self) -> None:
        self.posted, self.timers = [], []
        self.view_hidden = False
        self.lock = threading.Lock()

    def post(self, obj):
        self.posted.append(obj)
        return True

    def call_soon(self, fn):
        with self.lock:
            fn()

    def after(self, ms, fn):
        self.timers.append((ms, fn))

    def __getattr__(self, name):
        return lambda *args, **kwargs: None                 # set_recording, minimize, attention: not looked at here


def app_for(tmp_path, ghelper=True, fixes=True, **kw):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    gh = FakeGHelper(tmp_path / "roaming") if ghelper is True else ghelper
    app = app_main.App(home=home, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None,
                       log=lambda s: None, play=lambda n: None, flash=lambda on: None, launcher=lambda *a, **k: None,
                       installed=lambda: list(app_demo.INSTALLED), forms_of=lambda folder: (folder,),
                       play_recorder=lambda folder: [str(fake_recorder.BASE_PY), "-I", "-c", "pass"],
                       fixes=fake_fixes.StandInFixes(home) if fixes else None, ghelper=gh, **kw)
    app.window = Window()
    if app.mode is not None:
        app.mode.watch_s = 0.01
        SWITCHES.append(app.mode)
    return app, gh


def playing(app, link: str | None = LANTERN.link, game: str = LANTERN_ID, opened: list | None = None):
    """The App following a recording it started for Play (with `link`) or Record when it starts (without)."""
    app.rec = types.SimpleNamespace(withdrawn=False)
    app.rec_state = recording.RecordingState(play={"game": game, "title": "Lantern Drift", "store": "Epic Games",
                                                   **({} if link else {"self": True})})
    app.rec_link = link
    app.open_link = lambda lk, should_go: (opened if opened is not None else []).append((lk, app_gh_mode(app)))
    return app.rec


def app_gh_mode(app) -> int:
    return app.ghelper.mode()


RUN = [{"t": "hello", "v": control.VERSION, "pid": 7}, {"t": "elevate", "argv": ["x"], "cwd": "c"},
       {"t": "prompt", "how": "approved"}, {"t": "launch"}, {"t": "waiting"},
       {"t": "target", "name": GAME_EXE, "pid": GAME_PID, "how": "folder"},
       {"t": "recording", "duration_s": 600.0, "hotkey": True, "frames": True, "network": True}]
DONE = {"t": "done", "reason": "game_exited", "code": 0, "session": "20261202-120000-lanterndrift"}


def test_a_window_built_without_g_helper_has_no_play_in_and_only_run_passes_the_real_one(tmp_path):
    for app, _ in (app_for(tmp_path / "a", ghelper=None), app_for(tmp_path / "b", fixes=False)):
        assert app.mode is None and app.do_game(LANTERN_ID)["play_in"] is None
        with pytest.raises(app_main.Gone, match="not available"):
            app.do_play_in(LANTERN_ID, "turbo")
    params = inspect.signature(app_main.App).parameters
    assert params["ghelper"].default is None and params["processes"].default is None
    calls = [n for n in ast.walk(ast.parse(inspect.getsource(app_main.run)))
             if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "App"]
    keywords = {k.arg: ast.unparse(k.value) for k in calls[0].keywords}
    assert keywords["ghelper"] == "ghelper.GHelper()" and keywords["processes"] == "mode_switch.processes"


def test_a_games_page_offers_play_in_and_keeps_what_the_player_picks(tmp_path):
    app, gh = app_for(tmp_path)
    gh.write({"performance_mode": SILENT, "mode_base_3": 1, "mode_name_3": "Night run"})
    view = app.do_game(LANTERN_ID)["play_in"]
    assert view == {"modes": [["", views.PLAY_IN_LEAVE], ["silent", "Silent"], ["balanced", "Balanced"],
                              ["turbo", "Turbo"], ["custom1", "Night run"]],
                    "chosen": "", "text": views.PLAY_IN_TEXT, "note": "", "off": False}
    assert app.do_play_in(LANTERN_ID, "turbo") == {"game": LANTERN_ID, "mode": "turbo"}
    assert play_in.load(app.home) == ({LANTERN_ID: "turbo"}, []) and app.do_game(LANTERN_ID)["play_in"]["chosen"] == \
        "turbo"
    app.do_play_in(LANTERN_ID, "")
    assert play_in.load(app.home) == ({}, []) and app.do_game(LANTERN_ID)["play_in"]["chosen"] == ""


def test_play_in_is_offered_only_for_a_game_lag_doctor_can_start_and_a_g_helper_it_can_switch(tmp_path):
    app, gh = app_for(tmp_path)
    with pytest.raises(app_main.Gone, match="cannot start that game"):
        app.do_play_in(library.game_id("store:steam:0"), "turbo")
    gh.write({"performance_mode": SILENT, "skip_hotkeys": 1})
    view = app.do_game(LANTERN_ID)["play_in"]
    assert view["off"] and view["note"] == "G-Helper's mode keys are turned off in its settings"
    gh.path().write_text("[", encoding="utf-8")
    view = app.do_game(LANTERN_ID)["play_in"]
    assert view["off"] and view["note"] == "lag-doctor could not read G-Helper's settings"
    gh.path().unlink()
    assert app.do_game(LANTERN_ID)["play_in"] is None          # no G-Helper on this PC
    app.do_play_in(LANTERN_ID, "custom2")
    gh.write({"performance_mode": SILENT})
    view = app.do_game(LANTERN_ID)["play_in"]
    assert view["note"] == text(views.PLAY_IN_GONE, mode="Custom 2") and view["chosen"] == "custom2"
    assert view["modes"][-1] == ["custom2", text(views.PLAY_IN_GONE_OPTION, mode="Custom 2")]   # so Leave clears it


def test_play_switches_g_helper_before_the_store_link_opens_and_says_so(tmp_path):
    app, gh = app_for(tmp_path)
    app.do_play_in(LANTERN_ID, "turbo")
    opened = []
    rec = playing(app, opened=opened)
    for m in RUN[:3]:
        app.on_recorder(rec, m)
    never(lambda: gh.keys.pressed, "a key went out before launch")      # the prompt and the checks first
    app.on_recorder(rec, RUN[3])
    until(lambda: opened, "the store link to open")
    assert opened == [(LANTERN.link, TURBO)]                  # the game starts in its mode
    # Explorer is timed from once the switch is made, not with it
    assert [ms for ms, _ in app.window.timers] == [int(app_main.LAUNCH_SLOW_S * 1000)]
    assert text(views.PLAY_IN_SWITCHED, mode="Turbo", before="Silent") in app.recording_view()["notes"]
    app.on_recorder(rec, RUN[3])                              # said twice: switched once
    for m in RUN[4:] + [DONE]:
        app.on_recorder(rec, m)
    until(lambda: gh.mode() == SILENT, "the switch back")     # the game closed with its recording
    until(lambda: text(views.PLAY_IN_BACK, before="Silent") in app.recording_view()["notes"], "the word of it")
    assert gh.keys.pressed == [F18, F16]


def test_record_when_it_starts_switches_on_a_thread_of_its_own_with_no_link(tmp_path):
    app, gh = app_for(tmp_path)
    app.do_play_in(LANTERN_ID, "balanced")
    opened = []
    rec = playing(app, link=None, opened=opened)
    app.on_recorder(rec, RUN[3])
    until(lambda: gh.mode() == BALANCED, "the switch")
    assert opened == []
    app.on_recorder(rec, {"t": "done", "reason": "no_game", "code": 2, "session": None})
    until(lambda: gh.mode() == SILENT, "the switch back")


def test_a_recording_that_ends_while_its_game_plays_on_keeps_the_mode_until_the_game_closes(tmp_path):
    running = {GAME_PID: (GAME_EXE, MADE)}
    app, gh = app_for(tmp_path, processes=lambda: dict(running))
    app.do_play_in(LANTERN_ID, "turbo")
    rec = playing(app)
    # The recording ends before its switch is made (held here until then): its game is still the hold's.
    gate, real = threading.Event(), app.mode.switch
    app.mode.switch = lambda *args: (gate.wait(WITHIN_S), real(*args))
    for m in RUN + [{"t": "done", "reason": "completed", "code": 0, "session": "20261202-120000-lanterndrift"}]:
        app.on_recorder(rec, m)
    gate.set()
    until(lambda: gh.mode() == TURBO, "the switch")
    never(lambda: gh.mode() != TURBO, "the mode went back while the game ran")
    running.clear()
    until(lambda: gh.mode() == SILENT, "the switch back")
    until(lambda: text(views.PLAY_IN_BACK, before="Silent") in app.recording_view()["notes"], "the word of it")


def test_a_setup_save_holds_its_games_mode_until_the_game_closes_as_a_recording_does(tmp_path):
    # watch --setup-only (DECISIONS 2026-12-08) ends once the setup is saved, with the game still running: the mode is
    # switched at its launch as for a recording, and held until the game has closed.
    running = {GAME_PID: (GAME_EXE, MADE)}
    app, gh = app_for(tmp_path, processes=lambda: dict(running))
    app.do_play_in(LANTERN_ID, "turbo")
    rec = playing(app)
    app.rec_state.play["setup"] = True
    saved = "20261208-120000-lanterndrift"
    for m in [RUN[0]] + RUN[3:6] + [{"t": "saving", "frames": 0}, {"t": "saved", "session": saved},   # no prompt
                                     {"t": "done", "reason": "completed", "code": 0, "session": saved}]:
        app.on_recorder(rec, m)
    assert app.rec_state.reason == "completed" and app.rec_state.session == saved
    until(lambda: gh.mode() == TURBO, "the switch")
    never(lambda: gh.mode() != TURBO, "the mode went back while the game ran")
    running.clear()
    until(lambda: gh.mode() == SILENT, "the switch back")
    until(lambda: text(views.PLAY_IN_BACK, before="Silent") in app.recording_view()["notes"], "the word of it")


def test_a_recording_stopped_before_its_launch_switches_nothing(tmp_path):
    app, gh = app_for(tmp_path)
    app.do_play_in(LANTERN_ID, "turbo")
    rec = playing(app)
    rec.withdrawn = True
    app.on_recorder(rec, RUN[3])
    never(lambda: gh.keys.pressed, "a key was pressed")
    other, gh2 = app_for(tmp_path / "record")
    other.do_play_in(LANTERN_ID, "turbo")
    other.rec, other.rec_state = types.SimpleNamespace(withdrawn=False), recording.RecordingState()   # Record
    other.on_recorder(other.rec, RUN[3])
    never(lambda: gh2.keys.pressed, "a key was pressed for the game that's running")


def test_settings_lists_a_switch_still_in_place_with_an_undo_and_undo_all_takes_it(tmp_path):
    app, gh = app_for(tmp_path)
    journal = app.fixes.journal()
    mine = journal.begin("ghelper_mode", "G-Helper's mode while plugged in", {"mode": TURBO, "source": 1},
                         fake_fixes.BEFORE, fake_fixes.AFTER)          # in the stand-in fix's own values
    journal.set_state(mine.id, "applied")
    sweep = journal.begin("game_setting", "a game's settings file", {"key": "x"}, "1", "2")
    journal.set_state(sweep.id, "applied")
    rows = {r["id"]: r for r in app.do_changes()["rows"]}
    assert rows[mine.id]["undo"] and not rows[mine.id]["note"]           # undone like any other change
    assert not rows[sweep.id]["undo"] and rows[sweep.id]["note"] == views.SWEEP_CHANGE
    app.fixes.store["ghelper_mode"] = fake_fixes.AFTER                   # the stand-in shows the change in place
    done = app.do_undo_all([mine.id, sweep.id])
    assert done["done"] == 1 and [e.id for e in journal.outstanding()] == [sweep.id]


def test_a_game_lag_doctor_cannot_start_has_no_play_in(tmp_path, monkeypatch):
    app, gh = app_for(tmp_path)
    real = app_main.views.game_view
    monkeypatch.setattr(app_main.views, "game_view",
                        lambda *a, **kw: dict(real(*a, **kw), play=None, wait=None))     # a game with neither
    assert app.do_game(LANTERN_ID)["play_in"] is None
    with pytest.raises(app_main.Gone, match="cannot start that game"):
        app.do_play_in(LANTERN_ID, "turbo")
    assert play_in.load(app.home) == ({}, [])


def test_a_window_without_a_list_of_programs_puts_the_mode_back_as_its_recording_ends(tmp_path):
    app, gh = app_for(tmp_path)                               # processes=None: no game can be followed
    app.do_play_in(LANTERN_ID, "turbo")
    rec = playing(app)
    app.on_recorder(rec, RUN[3])
    until(lambda: gh.mode() == TURBO, "the switch")
    for m in RUN[4:] + [{"t": "done", "reason": "completed", "code": 0, "session": "20261202-120000-lanterndrift"}]:
        app.on_recorder(rec, m)
    until(lambda: gh.mode() == SILENT, "the switch back")


def test_a_word_about_an_older_recording_never_lands_on_a_newer_ones_screen(tmp_path):
    app, _ = app_for(tmp_path)
    older = playing(app)
    newer = playing(app)
    app.mode_said(older, "about the older one")
    app.mode_said(newer, "about this one")
    assert app.rec_state.mode_notes == ["about this one"]


def test_a_g_helper_that_ignores_the_key_holds_nothing_and_says_so(tmp_path):
    w = World(tmp_path)
    w.gh.keys.takes = False
    w.play()
    assert w.switch.hold is None and w.journal().outstanding() == []
    assert w.said == [("rec", text(views.PLAY_IN_LEFT, why=views.PLAY_IN_APPLY_WHY["failed"]))]


def test_a_change_left_in_place_for_another_mode_is_not_taken_over(tmp_path):
    w = World(tmp_path, choice="balanced")
    w.play()                                                  # left in place by a closed window: Balanced
    w.gh.switched(TURBO)                                      # the player chose Turbo since
    again = World(tmp_path, gh=w.gh)                          # the next start, for a game played in Turbo
    again.play(rec="next")
    assert again.switch.hold is None and again.said == [("next", text(views.PLAY_IN_ALREADY, mode="Turbo"))]


def test_a_switch_back_never_runs_while_the_window_records(tmp_path):
    w = World(tmp_path)
    w.play()
    hold = w.switch.hold
    w.active = True                                           # a recording began as the watch looked
    w.switch._back(hold, 0)
    assert w.switch.hold is hold and w.gh.mode() == TURBO


def test_the_watch_follows_a_hold_made_as_it_was_ending(tmp_path):
    w = World(tmp_path)
    looks = []

    def tick():
        looks.append(1)
        if len(looks) == 1:                                   # nothing held, and a switch holds a mode just then
            w.switch.hold = mode_switch.Hold(["0123456789ab"], TURBO, SILENT, 1, "rec")
            return True
        w.switch.hold = None
        return True
    w.switch.tick = tick
    w.switch.watcher = threading.current_thread()
    w.switch._watch()
    assert len(looks) == 2 and w.switch.watcher is None


def test_a_switch_to_another_mode_over_one_left_in_place_puts_back_the_mode_before_both(tmp_path):
    w = World(tmp_path)
    w.play()                                                  # Turbo, left in place: the window closed
    again = World(tmp_path, gh=w.gh, choice="balanced")       # the next start, for a game played in Balanced
    again.play(rec="next")
    assert again.said == [("next", text(views.PLAY_IN_SWITCHED, mode="Balanced", before="Silent"))]
    again.end(rec="next", running=False, exited=True)
    until(lambda: again.journal().outstanding() == [], "both put back")
    assert again.gh.mode() == SILENT and again.gh.keys.pressed == [F18, F17, F18, F16]


def test_a_change_left_in_place_on_the_other_power_source_is_not_taken_over(tmp_path):
    w = World(tmp_path, mode=TURBO)
    journal = w.journal()
    other = journal.begin("ghelper_mode", "G-Helper's mode while on battery", {"mode": TURBO, "source": 0}, SILENT,
                          TURBO)
    journal.set_state(other.id, "applied")
    w.play()                                                  # plugged in, already in Turbo
    assert w.switch.hold is None and w.said == [("rec", text(views.PLAY_IN_ALREADY, mode="Turbo"))]


def test_a_game_that_joins_while_the_watch_looks_keeps_the_mode(tmp_path):
    w = World(tmp_path)
    w.play("first")
    w.end("first")                                           # the first game plays on
    joined = []

    def snapshot():
        if not joined:                                        # as the watch looks, a second recording ends
            joined.append(1)
            w.switch.ended("second", GAME_PID + 1, GAME_EXE, False)
            w.running = {GAME_PID + 1: (GAME_EXE, MADE)}      # the first game has closed, the second plays on
            return {}
        return dict(w.running)
    w.switch.processes = snapshot
    until(lambda: joined, "the watch to look")
    never(lambda: w.gh.mode() != TURBO, "the mode went back while the second game ran")
    w.running = {}
    until(lambda: w.gh.mode() == SILENT, "the switch back")


def test_a_switch_back_checks_for_a_recording_once_it_holds_the_lock(tmp_path):
    w = World(tmp_path)
    w.play()
    hold = w.switch.hold
    w.switch.ended("rec", None, None, False)
    since = len(w.fix_lock.tries)
    w.fix_lock.acquire()                                      # another change is being made
    w.active = False
    t = threading.Thread(target=lambda: w.switch._back(hold, 0))
    t.start()
    until(lambda: w.fix_lock.waited_on(since), "an undo to wait for the lock")
    w.active = True                                           # a recording began while the undo waited
    w.fix_lock.release()
    t.join(WITHIN_S)
    assert w.gh.mode() == TURBO and w.switch.hold is hold


def test_a_switch_checks_the_recording_was_not_stopped_once_it_holds_the_lock(tmp_path):
    w = World(tmp_path)
    goes_on = [True]
    since = len(w.fix_lock.tries)
    w.fix_lock.acquire()                                      # another change is being made
    t = threading.Thread(target=lambda: w.play(goes_on=lambda: goes_on[0]))
    t.start()
    until(lambda: w.fix_lock.waited_on(since), "the switch to wait for the lock")
    goes_on[0] = False                                        # the player cancelled while the switch waited
    w.fix_lock.release()
    t.join(WITHIN_S)
    assert w.gh.keys.pressed == [] and w.said == [] and w.journal().outstanding() == []


def test_a_switch_whose_journal_failed_once_it_was_made_says_the_mode_may_have_changed(tmp_path, monkeypatch):
    w = World(tmp_path)
    real = Journal.set_state

    def refuse(self, entry_id, state, note=""):
        if state == "applied":
            raise OSError(0, "the disk refused")
        return real(self, entry_id, state, note)
    monkeypatch.setattr(Journal, "set_state", refuse)
    w.play()
    assert w.gh.keys.pressed == [F18] and w.switch.hold is None
    assert w.said == [("rec", text(views.PLAY_IN_UNSURE, why=views.PLAY_IN_UNSURE_WHY["unsure"], before="Silent"))]


def test_a_failure_in_play_in_never_keeps_the_game_from_starting(tmp_path):
    app, gh = app_for(tmp_path)
    app.do_play_in(LANTERN_ID, "turbo")
    opened = []
    rec = playing(app, opened=opened)

    def broken(*args):
        raise RuntimeError("a bug")
    app.mode.switch = broken
    app.on_recorder(rec, RUN[3])
    until(lambda: opened, "the store link to open")
    assert text(views.PLAY_IN_LEFT, why="lag-doctor hit an error switching it") in app.recording_view()["notes"]


def test_a_recordings_start_waits_while_a_mode_is_being_put_back(tmp_path):
    app, gh = app_for(tmp_path)
    app.mode.idle = WaitedEvent()                             # Play in is putting a mode back
    started = []
    t = threading.Thread(target=lambda: started.append(app.do_play(LANTERN_ID)))
    t.start()
    until(lambda: app.mode.idle.waits, "the start to wait")
    never(lambda: app.rec is not None, "the recording started while the mode was being put back")
    app.mode.idle.set()
    t.join(WITHIN_S)
    assert started and app.rec is not None
    app.rec.proc.wait(WITHIN_S)


def test_a_mode_is_put_back_only_once_no_recording_holds_the_capture_lock(tmp_path):
    app, _ = app_for(tmp_path)
    assert app.mode.active is not None and app.mode_waits() is False
    app.other_recording = lambda *a: "Another lag-doctor recording is running"     # a terminal's watch records
    assert app.mode_waits() is True


def test_an_undo_g_helper_does_not_show_says_the_mode_may_still_be_on(tmp_path):
    w = World(tmp_path)
    w.play()
    w.gh.keys.takes = False                                   # G-Helper ignores the key back
    w.end(running=False, exited=True)
    until(lambda: len(w.said) == 2, "the word of it")
    assert w.said[1] == ("rec", text(views.PLAY_IN_MAYBE_NOT_BACK, mode="Turbo", before="Silent",
                                     why=views.PLAY_IN_MAYBE_WHY["no_readback"]))


def test_a_mode_being_put_back_holds_a_new_recordings_start_off(tmp_path):
    w = World(tmp_path)
    w.play()
    seen, real = [], w.gh.keys.press

    def press(vk):
        seen.append((vk, w.switch.idle.is_set()))
        real(vk)
    w.gh.keys.press = press
    w.end(running=False, exited=True)
    until(lambda: w.gh.mode() == SILENT, "the switch back")
    until(lambda: w.switch.idle.is_set(), "the put-back to end")
    assert seen == [(F16, False)]


def test_a_put_back_waiting_for_one_power_source_never_holds_up_play_in_on_the_other(tmp_path):
    w = World(tmp_path)
    w.play("first")                                           # plugged in: Silent to Turbo
    w.gh.plugged = False
    w.gh.switched(SILENT)                                     # on battery G-Helper applies the battery's mode
    w.end("first", running=False, exited=True)
    until(lambda: len(w.said) == 2, "the wait to be said")
    w.choice = "balanced"
    w.play("second")                                          # on battery: a hold of its own
    assert w.said[-1] == ("second", text(views.PLAY_IN_SWITCHED, mode="Balanced", before="Silent"))
    w.end("second", running=False, exited=True)
    until(lambda: w.gh.read().get("performance_0") == SILENT and len(w.switch.holds) == 1, "the battery's back")
    w.gh.plugged = True
    until(lambda: w.gh.read().get("performance_1") == SILENT and not w.switch.holds, "the plugged-in mode back")


def test_a_game_that_joins_while_the_undo_waits_for_the_lock_keeps_the_mode(tmp_path):
    w = World(tmp_path)
    w.play()
    hold = w.switch.hold
    since = len(w.fix_lock.tries)
    w.fix_lock.acquire()                                      # another change is being made
    t = threading.Thread(target=lambda: w.switch._back(hold, 0))
    t.start()
    until(lambda: w.fix_lock.waited_on(since), "an undo to wait for the lock")
    w.end()                                                   # the recording ends as it waits: its game plays on
    w.fix_lock.release()
    t.join(WITHIN_S)
    assert w.gh.mode() == TURBO and w.switch.hold is hold and hold.games


def test_an_undo_that_goes_out_of_reach_midway_waits_and_then_puts_back_the_mode_before_both(tmp_path):
    w = World(tmp_path)
    w.play()                                                  # Turbo, left in place: the window closed
    again = World(tmp_path, gh=w.gh, choice="balanced")
    again.play(rec="next")                                    # Balanced on top
    real = again.gh.keys.press

    def press(vk):
        real(vk)
        if vk == F18:                                         # the first undo's key back to Turbo, then unplugged
            again.gh.plugged = False
    again.gh.keys.press = press
    again.end(rec="next", running=False, exited=True)
    until(lambda: len(again.said) == 2, "the wait to be said")
    assert again.said[1] == ("next", text(views.PLAY_IN_WAITING, before="Silent", mode="Turbo",
                                          when="the PC is plugged in again"))
    assert len(again.journal().outstanding()) == 1
    again.gh.plugged = True
    until(lambda: again.journal().outstanding() == [], "the rest put back once plugged in")
    assert again.gh.mode() == SILENT and again.gh.keys.pressed == [F18, F17, F18, F16]


def test_a_put_back_behind_the_sign_in_screen_waits_until_it_can_reach_g_helper(tmp_path):
    w = World(tmp_path)
    w.play()
    w.gh.keys.locked = True                                   # the player locked the PC as the game closed
    w.end(running=False, exited=True)
    until(lambda: len(w.said) == 2, "the wait to be said")
    assert w.said[1] == ("rec", text(views.PLAY_IN_WAITING, before="Silent", mode="Turbo",
                                     when="lag-doctor can reach it again (Windows' sign-in screen or a prompt is "
                                          "in front)"))
    never(lambda: w.gh.keys.pressed != [F18], "a key went out behind the sign-in screen")
    w.gh.keys.locked = False
    until(lambda: w.gh.mode() == SILENT, "the switch back once signed in")


def test_a_recordings_start_waits_out_play_ins_own_change_whenever_it_looks(tmp_path):
    app, gh = app_for(tmp_path)
    app.mode.idle = WaitedEvent(skip=1)                       # the first wait wakes as another change begins
    app.fix_lock.acquire()                                    # Play in's change holds the lock
    started = []
    t = threading.Thread(target=lambda: started.append(app.do_play(LANTERN_ID)))
    t.start()
    until(lambda: len(app.mode.idle.waits) >= 2, "the start to wait again")
    app.fix_lock.release()
    app.mode.idle.set()
    t.join(WITHIN_S)
    assert started and app.rec is not None
    app.rec.proc.wait(WITHIN_S)


def test_the_window_holds_a_mode_while_another_recording_holds_the_capture_lock(tmp_path):
    app, gh = app_for(tmp_path)
    app.other_recording = lambda *a: "Another lag-doctor recording is running"     # a terminal's watch records
    app.do_play_in(LANTERN_ID, "turbo")
    rec = playing(app)
    for m in RUN + [DONE]:
        app.on_recorder(rec, m)
    until(lambda: gh.mode() == TURBO, "the switch")
    never(lambda: gh.mode() != TURBO, "the mode went back during the other recording")
    app.other_recording = lambda *a: None
    until(lambda: gh.mode() == SILENT, "the switch back once it has ended")


def test_explorer_is_timed_only_once_the_switch_is_made(tmp_path):
    app, gh = app_for(tmp_path)
    app.do_play_in(LANTERN_ID, "turbo")
    opened = []
    rec = playing(app, opened=opened)
    gate, real = threading.Event(), app.mode.switch
    app.mode.switch = lambda *args: (gate.wait(WITHIN_S), real(*args))
    app.on_recorder(rec, RUN[3])
    never(lambda: app.window.timers, "Explorer was timed while the switch was being made")
    gate.set()
    until(lambda: opened, "the store link to open")
    assert [ms for ms, _ in app.window.timers] == [int(app_main.LAUNCH_SLOW_S * 1000)]


def test_a_recordings_end_reaches_play_in_before_anything_sees_it_ended(tmp_path):
    running = {GAME_PID: (GAME_EXE, MADE)}
    app, gh = app_for(tmp_path, processes=lambda: dict(running))
    app.do_play_in(LANTERN_ID, "turbo")
    rec = playing(app)
    for m in RUN:
        app.on_recorder(rec, m)
    until(lambda: gh.mode() == TURBO and app.mode.hold is not None, "the switch")
    app.window.set_recording = lambda on: app.mode.tick()    # a look right after the window has the end
    app.on_recorder(rec, {"t": "done", "reason": "completed", "code": 0, "session": "20261202-120000-lanterndrift"})
    assert gh.mode() == TURBO and gh.keys.pressed == [F18]   # the game plays on


def test_a_switch_being_made_holds_a_new_recordings_start_off(tmp_path):
    w = World(tmp_path)
    seen, real = [], w.gh.keys.press

    def press(vk):
        seen.append((vk, w.switch.idle.is_set()))
        real(vk)
    w.gh.keys.press = press
    w.play()
    assert seen == [(F18, False)] and w.switch.idle.is_set()


def test_a_game_whose_recording_ends_as_its_switch_is_made_beside_another_sources_hold_keeps_its_mode(tmp_path):
    w = World(tmp_path)
    w.play("first")                                           # plugged in: a hold, waiting below
    w.gh.plugged = False
    w.gh.switched(SILENT)
    w.end("first", running=False, exited=True)
    until(lambda: len(w.said) == 2, "the wait to be said")
    w.switch.begin("second")                                  # on battery, the launch of a second game
    w.running[GAME_PID + 1] = (GAME_EXE, MADE)
    w.switch.ended("second", GAME_PID + 1, GAME_EXE, False)  # its recording ends before its switch is made
    w.active = False
    w.switch.switch("second", LANTERN_ID, lambda: True)
    assert w.gh.read()["performance_0"] == TURBO
    never(lambda: w.gh.read()["performance_0"] != TURBO, "the battery's mode went back while the game ran")
    del w.running[GAME_PID + 1]
    until(lambda: w.gh.read()["performance_0"] == SILENT, "the battery's mode back once the game closed")


def test_an_undo_whose_key_windows_took_none_of_waits_and_is_made_again(tmp_path):
    w = World(tmp_path)
    w.play()
    real, refuse = w.gh.keys.press, [True]

    def press(vk):
        if refuse[0]:
            raise modekeys.NotSent(0, "Windows took none of the key's events")   # a window as administrator in front
        real(vk)
    w.gh.keys.press = press
    w.end(running=False, exited=True)
    until(lambda: len(w.said) == 2, "the wait to be said")
    assert w.said[1] == ("rec", text(views.PLAY_IN_WAITING, before="Silent", mode="Turbo",
                                     when=views.PLAY_IN_REFUSED))
    never(lambda: w.switch.hold is None or w.gh.mode() != TURBO, "the hold was dropped")
    refuse[0] = False
    until(lambda: w.gh.mode() == SILENT, "the switch back once Windows takes the key")


def test_a_recordings_start_is_refused_at_once_during_another_change_and_after_its_bound(tmp_path, monkeypatch):
    app, _ = app_for(tmp_path)
    app.fix_lock.acquire()                                    # Apply in Results, mid-change: not Play in's
    out = []

    def start():
        try:
            out.append(app.do_play(LANTERN_ID))
        except app_main.Gone as exc:
            out.append(str(exc))
    t = threading.Thread(target=start)
    t.start()
    t.join(1.0)
    assert out == ["lag-doctor is changing a setting: record once it is done."]
    monkeypatch.setattr(app_main, "PUT_BACK_WAIT_S", 0.2)
    app.mode.idle.clear()                                     # Play in's own change, which outlives the bound
    out.clear()
    t = threading.Thread(target=start)
    t.start()
    t.join(WITHIN_S)
    app.mode.idle.set()
    assert not t.is_alive() and out == ["lag-doctor is changing a setting: record once it is done."]
    app.fix_lock.release()
