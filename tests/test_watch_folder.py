"""watch --wait-folder: Play's folder wait from the console (docs/LAUNCHER-PLAN.md, M6e).

The order is Play's: the folder's forms and what already runs from it, then the UAC prompt, then the wait. These tests
pin what the wait is given with the relay and without it, and how each way of ending is said.

The relay's launch, the wait and the session are stand-ins here (test_cli's fake_world, a PlayLink, a stand-in
target.wait_for_game). The exception is the last test: it runs the real wait on test_folder_wait's made-up machine,
with a link whose aim asks the relay's own check (target.check_proposed). Nothing raises a UAC prompt, starts a game
or opens a store link. Games and folders are made up.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid

import pytest

from lagdoctor import cli, control
from lagdoctor.capture import session as sess
from lagdoctor.capture import target as tgt
from lagdoctor.relay import client, protocol
from lagdoctor.winapi import elevation, windows
from tests.test_cli import FakeLink, P, _session_now, _this_tokens_trace_lock, fake_world  # noqa: F401 - a fixture
from tests import test_control as tc
from tests import test_folder_wait as fw

GAME_DIR = "C:\\Games\\Lantern Drift"
FORMS = (GAME_DIR,)
SECOND = 10_000_000
NOW = 133_000_000_000_000_000                   # the pre-flight's moment, as a create time
RELAY_CT = NOW + 40 * SECOND                    # the relay started after it, once the prompt was approved
FOUND = {"pid": 4242, "create_time": NOW + 90 * SECOND, "name": "lantern_.exe", "exe": GAME_DIR + "\\lantern_.exe",
         "window_title": "Lantern Drift", "monitor_device": None, "adapter_luid": None, "how": "folder",
         "candidates": [], "folder": GAME_DIR, "folders": FORMS, "judged_by": "3d"}
REAL_WAIT_FOR_GAME = tgt.wait_for_game
REAL_RUNNING_FROM = tgt.running_from


@pytest.fixture(autouse=True)
def _private_capture_lock(monkeypatch):
    monkeypatch.setattr(sess, "CAPTURE_LOCK_NAME", f"Local\\lagdoctor-test-{uuid.uuid4().hex}")


@pytest.fixture(autouse=True)
def _no_real_uac(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the real elevated launch")
    monkeypatch.setattr(elevation, "_ShellExecuteExW", refuse)
    monkeypatch.setattr(elevation, "is_elevated", lambda: False)


class PlayLink(FakeLink):
    """What relay/client.launch returns for a folder: a relay approved for its forms that takes each game aim names,
    unless the test lined up what aim raises first (`fails`)."""

    def __init__(self, folders, events, fails, wait_s):
        super().__init__(True, events)
        self.create_time, self.folders, self.recorder = RELAY_CT, folders, (os.getpid(), 555)
        self.since = RELAY_CT                   # a relay's games start after its own start
        self.aim_by = time.monotonic() + wait_s + client._game_slack() - client.AIM_S      # as launch works it out
        self.ended = threading.Event()
        self.fails, self.aimed = list(fails), []

    def own(self):
        return (self.recorder, (self.pid, self.create_time))

    def failure(self):
        return client.RelayFailed("the relay ended: it stopped on an error it did not expect", protocol.EXIT_CRASH)

    def aim(self, game):
        self.aimed.append(game)
        self.events.append("aim")
        if self.fails:
            raise self.fails.pop(0)


@pytest.fixture
def play(monkeypatch, fake_world, tmp_path):
    """Frame timing needs the prompt here; the folder's forms are the folder; nothing runs from it; the launch, the
    wait and the pre-flight's readers are stand-ins that record what they were given. The stand-in wait names its
    game to the relay (`aim`) `state["aims"]` times, keeping each answer, then returns FOUND (or raises
    state["wait_raises"])."""
    state = {"events": [], "launches": [], "waits": [], "aims": 1, "answers": [], "link": None, "raise": None,
             "fails": [], "running": [], "windows": [], "wait_raises": None, "said": [], "resolves": [],
             "in_wait": None, "windows_seq": []}
    session = _session_now()
    monkeypatch.setattr(cli, "_presentmon_exe", lambda: (tmp_path / "PresentMon-2.6.0-x64.exe", ""))
    monkeypatch.setattr(elevation, "can_trace", lambda: False)
    monkeypatch.setattr(sess, "_snapshot", lambda threads_for=(): {os.getpid(): P(os.getpid(), 4, 555, session)})
    monkeypatch.setattr(tgt, "folder_forms", lambda folder: (tgt.check_folder(folder),))
    monkeypatch.setattr(tgt, "filetime_now", lambda: NOW)
    def running_from(forms, resolve=True):
        state["resolves"].append(resolve)
        return {"running": state["running"].pop(0) if state["running"] else [], "unreadable": []}
    monkeypatch.setattr(tgt, "running_from", running_from)
    monkeypatch.setattr(windows, "top_windows",
                        lambda: list(state["windows_seq"].pop(0) if state["windows_seq"] else state["windows"]))

    def launch(target, **kw):
        state["events"].append("prompt")
        state["launches"].append(dict(kw, target=target))
        if state.get("during_prompt") is not None:
            state["during_prompt"]()
        if state["raise"] is not None:
            raise state["raise"]
        state["link"] = PlayLink(kw["folders"], state["events"], state["fails"], kw["wait_s"])
        return state["link"]
    monkeypatch.setattr(client, "launch", launch)

    def wait_for_game(folder, **kw):
        state["events"].append("wait")
        state["waits"].append(dict(kw, folder=folder))
        if state["in_wait"] is not None:
            state["in_wait"]()
        if state["wait_raises"] is not None:
            raise state["wait_raises"]
        for _ in range(state["aims"] if kw.get("aim") else 0):
            state["answers"].append(kw["aim"](dict(FOUND)))
        return dict(FOUND)
    monkeypatch.setattr(tgt, "wait_for_game", wait_for_game)
    return state


def _args(tmp_path, *extra):
    return cli.build_parser().parse_args(["watch", "--wait-folder", GAME_DIR, "--duration", "0.2", "--no-network",
                                          "--hotkey", "none", "--start-key", "none", "--out", str(tmp_path / "out"),
                                          *extra])


def _watch(play, tmp_path, *extra, cancel=None):
    observers = sess.Observers(on_event=lambda kind, data: play["events"].append(kind))
    return cli.cmd_watch(_args(tmp_path, *extra), say=play["said"].append, observers=observers, cancel=cancel)


def _said(play) -> str:
    return "\n".join(play["said"])


PLAY_STEPS = ("prompt", "already_running", "launch", "waiting", "wait", "aim", "target", "recording")


def _steps(play) -> list[str]:
    """Play's order as it happened: the stand-ins' prompt, wait and aim among the events the observers were told."""
    return [e for e in play["events"] if e in PLAY_STEPS]


# ---------------------------------------------------------------- with the relay ---

def test_the_prompt_comes_first_then_the_wait_judges_as_the_relay_does_and_names_the_game_to_it(play, fake_world,
                                                                                                   tmp_path):
    assert _watch(play, tmp_path, "--elevate") == 0
    assert _steps(play) == ["prompt", "launch", "waiting", "wait", "aim", "target", "recording"]
    (launch,) = play["launches"]
    assert launch["target"] is None and launch["folders"] == FORMS and launch["wait_s"] == 300.0
    link = play["link"]
    (kw,) = play["waits"]
    assert kw["folder"] == GAME_DIR and kw["folders"] == FORMS
    assert kw["since"] == RELAY_CT and kw["own"] == link.own() and kw["resolve"] is False
    assert kw["expand_short"] is True and play["resolves"] == [True, True]     # the pre-flight and the second look
    assert not kw["cancel"].is_set()                                            # the relay's end, or a cancel
    assert 299.0 < kw["deadline_s"] <= 300.0 and kw["hold_s"] == tgt.REARM_HOLD_S
    assert link.aimed == [(FOUND["pid"], FOUND["create_time"])] and play["answers"] == [None]
    (session,) = fake_world["sessions"]
    assert session["target"]["pid"] == FOUND["pid"] and session["opts"].relay is link
    assert "Waiting up to 5 minutes for the game to start from C:\\Games\\Lantern Drift" in _said(play)
    assert "a store that first downloads an update can take longer: give it --wait-s" in _said(play)
    assert "Watching lantern_.exe (pid 4242, chosen by folder)." in play["said"]


def test_the_wait_ends_where_the_relays_own_does_less_its_slack(play, monkeypatch, tmp_path):
    real = PlayLink.__init__

    def shorter(self, *a):
        real(self, *a)
        self.aim_by = time.monotonic() + 100 + client._game_slack() - client.AIM_S     # 200 s went on something else
    monkeypatch.setattr(PlayLink, "__init__", shorter)
    assert _watch(play, tmp_path, "--elevate") == 0
    assert 99.0 < play["waits"][0]["deadline_s"] <= 100.0


def test_a_relay_whose_wait_is_over_before_this_one_begins_waits_for_nothing(play, monkeypatch, tmp_path):
    real = PlayLink.__init__

    def over(self, *a):
        real(self, *a)
        self.aim_by = time.monotonic() + client._game_slack() - client.AIM_S - 1
    monkeypatch.setattr(PlayLink, "__init__", over)
    assert _watch(play, tmp_path, "--elevate") == 1
    assert play["waits"] == [] and not any(line.startswith("Waiting up to") for line in play["said"])
    assert _steps(play) == ["prompt"]                   # no store link opened for a wait that cannot take the game
    assert play["said"][-1] == ("Not recorded: the relay's wait for the game was over before this one began. Run the "
                                "same `lagdoctor watch` again.")


def test_wait_s_is_both_how_long_the_relay_is_approved_for_and_how_long_watch_waits(play, tmp_path):
    assert _watch(play, tmp_path, "--elevate", "--wait-s", "1234.567") == 0
    assert play["launches"][0]["wait_s"] == 1234.567
    assert 1234.0 < play["waits"][0]["deadline_s"] <= 1234.567
    assert "Waiting up to 20 minutes 35 seconds for the game" in _said(play)


def test_wait_s_and_wait_folder_are_checked_before_anything_starts(play, tmp_path):
    p = cli.build_parser()
    assert p.parse_args(["watch", "--wait-folder", "c:/games/lantern drift"]).wait_folder == "C:\\games\\lantern drift"
    for bad in (["--wait-s", "0"], ["--wait-s", "3601"], ["--wait-s", "10.1234"], ["--wait-s", "nan"],
                ["--wait-s", "1e3"]):
        with pytest.raises(SystemExit):
            p.parse_args(["watch", "--wait-folder", GAME_DIR, *bad])
    for bad in (["--wait-folder", GAME_DIR, "--pid", "4"], ["--wait-folder", GAME_DIR, "--auto"],
                ["--wait-folder", "C:\\"], ["--wait-folder", "Games\\Lantern"]):
        with pytest.raises(SystemExit):
            p.parse_args(["watch", *bad])
    args = p.parse_args(["watch", "--pid", "4", "--wait-s", "30", "--hotkey", "none", "--start-key", "none"])
    assert cli.cmd_watch(args, say=play["said"].append) == cli.EXIT_BAD_ARGS
    assert play["said"] == ["--wait-s goes with --wait-folder: it is how long watch waits for the game to start from "
                            "its folder."]
    assert play["launches"] == [] and play["waits"] == []


def test_the_waits_numbers_are_the_folder_waits_own():
    assert (cli.WAIT_DEFAULT_S, cli.WAIT_MAX_S) == (tgt.WAIT_DEADLINE_S, tgt.MAX_WAIT_S)


def test_a_refused_game_re_arms_the_wait_and_never_reads_as_the_relay_failing(play, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_relay_failure", lambda *a, **k: pytest.fail("a refusal read as the relay failing"))
    play["fails"].append(client.GameRefused("it is not in the game's folder", retry=False, sent=True))
    play["fails"].append(client.GameRefused("it could not be checked", retry=True, sent=True))
    play["aims"] = 3
    assert _watch(play, tmp_path, "--elevate") == 0
    assert play["answers"] == [("it is not in the game's folder", False), ("it could not be checked", True), None]


def test_once_the_relay_takes_no_more_games_the_wait_ends_as_one_that_found_none(play, tmp_path):
    play["fails"].append(client.RelayFailed("the relay takes at most 8 games for one recording"))
    assert _watch(play, tmp_path, "--elevate") == cli.EXIT_BAD_ARGS
    assert "No game was found: the relay takes at most 8 games for one recording." in play["said"]
    assert play["link"].closed >= 1 and "recording" not in play["events"]


def test_a_link_that_ended_while_a_game_was_named_is_the_relay_failing_in_plays_words(play, monkeypatch, tmp_path):
    real = PlayLink.aim

    def ended(self, game):
        self.ended.set()
        return real(self, game)
    monkeypatch.setattr(PlayLink, "aim", ended)
    play["fails"].append(client.RelayFailed("the relay ended: its pipe broke", protocol.EXIT_TARGET))
    assert _watch(play, tmp_path, "--elevate") == 1
    text = _said(play)
    assert "this window was not running as it approved" in text and "while the UAC prompt was up" not in text
    assert play["link"].closed >= 1 and "recording" not in play["events"]


def test_a_relay_that_could_not_start_for_a_folder_is_said_in_plays_words(play, tmp_path):
    play["raise"] = client.RelayFailed("the relay ended before it answered (exit code 3)", protocol.EXIT_TARGET)
    assert _watch(play, tmp_path, "--elevate") == 1
    assert "this window was not running as it approved" in _said(play) and play["waits"] == []


def test_plays_relay_failure_never_says_the_game_exited_while_the_prompt_was_up():
    failed = client.RelayFailed("the relay ended", protocol.EXIT_TARGET)
    code, text = cli._relay_failure(failed, play=True)
    assert code == 1 and "while the UAC prompt was up" not in text and "Run the same `lagdoctor watch` again" in text
    code, text = cli._relay_failure(failed)
    assert code == cli.EXIT_TARGET_CHANGED and "exited while the UAC prompt was up" in text
    assert cli._relay_failure(client.RelayFailed("x", protocol.EXIT_NOT_READY), play=True)[0] == cli.EXIT_NOT_READY


def _early(pid, name):
    return {"pid": pid, "create_time": NOW + 10 * SECOND, "name": name, "exe": GAME_DIR + "\\" + name}


def _window_of(pid):
    return {"hwnd": pid, "pid": pid, "title": "Lantern Drift", "area": 2_073_600, "minimized": False,
            "monitor_device": None, "cls": "GameWindow"}


def test_a_game_that_started_with_a_window_while_the_prompt_was_up_is_said_at_once(play, tmp_path):
    play["running"] = [[], [_early(4299, "lantern.exe"), _early(4300, "lantern_.exe")]]   # after the pre-flight
    play["windows"] = [_window_of(4300)]
    assert _watch(play, tmp_path, "--elevate") == cli.EXIT_BAD_ARGS
    assert play["waits"] == [] and play["link"].closed >= 1
    assert _steps(play) == ["prompt", "already_running"]          # told, and no store link opened
    assert ("Not recorded: lantern_.exe started from the game's folder while the UAC prompt was up, and a recording "
            "started this way takes only a game that starts after it. Record it as it runs: lagdoctor watch --pid "
            "4300.") in play["said"]


def test_a_stub_that_started_without_a_window_while_the_prompt_was_up_is_said_and_the_wait_goes_on(play, tmp_path):
    play["running"] = [[], [_early(4299, "lantern.exe")]]          # its game may still start after the relay
    assert _watch(play, tmp_path, "--elevate") == 0 and len(play["waits"]) == 1
    assert _steps(play)[:3] == ["prompt", "launch", "waiting"]
    assert ("(lantern.exe, pid 4299, started from the game's folder while the UAC prompt was up, so this recording "
            "cannot take it. If it is the game itself, record it as it runs once it shows its window: lagdoctor "
            "watch --pid 4299.)") in play["said"]


def test_a_program_from_the_folder_newer_than_the_relay_is_left_to_the_wait(play, tmp_path):
    older = {"pid": 4300, "create_time": NOW - tgt.SINCE_MARGIN, "name": "helper.exe", "exe": GAME_DIR + "\\h.exe"}
    newer = {"pid": 4301, "create_time": RELAY_CT + 1, "name": "lantern.exe", "exe": GAME_DIR + "\\lantern.exe"}
    play["running"] = [[], [older, newer]]
    play["windows"] = [_window_of(4301)]          # it would end it, were it older than the relay
    assert _watch(play, tmp_path, "--elevate") == 0 and len(play["waits"]) == 1
    # A windowless program from before the pre-flight (a helper left running) is neither the game nor said.
    assert not [line for line in play["said"] if "while the UAC prompt was up" in line]
    assert _steps(play)[:3] == ["prompt", "launch", "waiting"]


@pytest.mark.parametrize("relayed", [True, False])
def test_a_game_from_before_the_pre_flight_that_has_a_window_now_is_already_running(play, monkeypatch, tmp_path,
                                                                                      relayed):
    # Started by hand, still loading at the pre-flight (no window yet), it showed its window while the prompt was up:
    # a store starts nothing for it, and the wait, which looks only at what starts after it, could never take it.
    if not relayed:
        monkeypatch.setattr(elevation, "can_trace", lambda: True)      # no prompt: the wait looks from the pre-flight
    loading = {"pid": 4300, "create_time": NOW - 60 * SECOND, "name": "lantern_.exe", "exe": FOUND["exe"]}
    play["running"] = [[dict(loading)], [dict(loading)]]
    play["windows_seq"] = [[]]                          # none at the pre-flight
    play["windows"] = [_window_of(4300)]                # and its window afterwards
    assert _watch(play, tmp_path, *(["--elevate"] if relayed else [])) == cli.EXIT_BAD_ARGS
    assert play["waits"] == [] and _steps(play) == (["prompt", "already_running"] if relayed else ["already_running"])
    assert ("Not recorded: lantern_.exe already runs from the game's folder with a window, and a store starts "
            "nothing for a game that is running. Record it as it runs: lagdoctor watch --pid 4300.") in play["said"]


# ---------------------------------------------------------------- as lag-doctor's window hears it ---

def _serve(play, window, tmp_path, *extra):
    """watch --control stdio --wait-folder, as the app runs it, over test_control's stand-in window."""
    code = control.serve(_args(tmp_path, "--control", "stdio", *extra), window.recorder_in, window.recorder_out)
    window.finish()
    assert window.errors == []
    return code


@pytest.fixture
def prompted(play, monkeypatch):
    """client.launch has the window raise the prompt first, as the real one does (Channel.relay_launcher), and the
    window answers it with a harmless process of the test's own in the relay's place; then the play fixture's link."""
    stand_in = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"])
    play_launch = client.launch

    def through_the_window(target, **kw):
        relay = kw["launcher"]([r"C:\Python313\pythonw.exe", "-B", "-m", "lagdoctor.relay"], cwd="C:\\")
        relay.close()
        return play_launch(target, **kw)
    monkeypatch.setattr(client, "launch", through_the_window)

    def answer(window, msg):
        if msg["t"] == "elevate":
            window.send("elevated", handle=tc._dup_here(stand_in._handle), pid=stand_in.pid)
    try:
        yield answer
    finally:
        stand_in.kill()
        stand_in.wait(10)


def test_a_relay_that_fails_for_plays_folder_reaches_the_window_as_the_relay_failing(play, prompted, tmp_path):
    # The relay is asked for before the game exists (no "target" yet): its failure is still the relay's, not a
    # failure lag-doctor cannot explain.
    play["raise"] = client.RelayFailed("the relay ended before it answered (exit code 3)", protocol.EXIT_TARGET)
    window = tc.Window(prompted)
    assert _serve(play, window, tmp_path, "--elevate") == 1
    assert window.kinds() == ["hello", "elevate", "done"] and window.messages[-1]["reason"] == "relay_failed"


def test_the_window_hears_plays_order_elevate_then_launch_and_waiting_then_target_and_recording(play, prompted,
                                                                                                 tmp_path):
    window = tc.Window(prompted)
    seen_at_wait = []
    deadline = time.monotonic() + tc.WITHIN_S

    def in_wait():                                      # the wait cannot go on until the window has heard both
        while "waiting" not in window.kinds() and time.monotonic() < deadline:
            time.sleep(0.01)
        seen_at_wait.extend(window.kinds())
    play["in_wait"] = in_wait
    assert _serve(play, window, tmp_path, "--elevate") == 0
    assert seen_at_wait == ["hello", "elevate", "launch", "waiting"]
    order = [k for k in window.kinds() if k in ("hello", "elevate", "already_running", "launch", "waiting", "target",
                                                "recording", "done")]
    assert order == ["hello", "elevate", "launch", "waiting", "target", "recording", "done"]
    assert {"t": "launch"} in window.messages and window.messages[-1]["reason"] == "completed"


def test_a_game_already_running_reaches_the_window_as_such_with_no_launch(play, tmp_path):
    play["running"] = [[{"pid": 4242, "create_time": NOW - 60 * SECOND, "name": "lantern_.exe", "exe": FOUND["exe"]}]]
    play["windows"] = [_window_of(4242)]
    window = tc.Window()
    assert _serve(play, window, tmp_path, "--elevate") == cli.EXIT_BAD_ARGS
    assert window.kinds() == ["hello", "already_running", "done"]
    heard = [m for m in window.messages if m["t"] != "say"]
    assert heard[-2:] == [{"t": "already_running", "name": "lantern_.exe", "pid": 4242},
                          {"t": "done", "reason": "game_running", "code": cli.EXIT_BAD_ARGS, "session": None}]
    assert "Not started: lantern_.exe already runs from the game's folder with a window" in window.said()


def test_a_wait_that_finds_no_game_reaches_the_window_after_its_launch_as_no_game(play, tmp_path):
    play["wait_raises"] = tgt.TargetNotFound("no program from the game's folder started within 5 minutes")
    window = tc.Window()
    assert _serve(play, window, tmp_path, "--no-elevate") == cli.EXIT_BAD_ARGS
    assert window.kinds() == ["hello", "launch", "waiting", "done"] and window.messages[-1]["reason"] == "no_game"


# ---------------------------------------------------------------- before the prompt ---

@pytest.mark.parametrize("windowed", [True, False])
def test_a_game_already_running_from_the_folder_with_a_window_is_refused_before_any_prompt(play, tmp_path, windowed):
    play["running"] = [[{"pid": 4242, "create_time": NOW - 60 * SECOND, "name": "lantern_.exe", "exe": FOUND["exe"]}]]
    if windowed:
        play["windows"] = [{"hwnd": 1, "pid": 4242, "title": "Lantern Drift", "area": 2_073_600, "minimized": False,
                            "monitor_device": None, "cls": "GameWindow"}]
    code = _watch(play, tmp_path, "--elevate")
    if windowed:
        assert code == cli.EXIT_BAD_ARGS and play["launches"] == [] and _steps(play) == ["already_running"]
        assert ("Not started: lantern_.exe already runs from the game's folder with a window, and a store starts "
                "nothing for a game that is running. Close it and run this again, or record it as it runs: lagdoctor "
                "watch --pid 4242.") in play["said"]
    else:                                               # a helper left running: the wait passes over it anyway
        assert code == 0 and len(play["launches"]) == 1


def test_a_folder_that_cannot_be_waited_on_is_refused_before_any_prompt(play, monkeypatch, tmp_path):
    def forms(folder):
        raise ValueError("C:\\Games\\Lantern Drift leads onto a network share")
    monkeypatch.setattr(tgt, "folder_forms", forms)
    assert _watch(play, tmp_path, "--elevate") == cli.EXIT_BAD_ARGS
    assert play["launches"] == [] and play["waits"] == [] and _steps(play) == []
    assert play["said"][-1] == ("Not started: the game's folder cannot be waited on (C:\\Games\\Lantern Drift leads "
                                "onto a network share).")


def test_a_cancel_before_the_prompt_raises_none(play, tmp_path):
    cancel = threading.Event()
    cancel.set()
    assert _watch(play, tmp_path, "--elevate", cancel=cancel) == cli.EXIT_CANCELLED
    assert play["launches"] == [] and play["waits"] == []


def test_a_cancel_during_the_prompt_waits_for_nothing_and_lets_the_relay_go(play, tmp_path):
    cancel = threading.Event()
    play["during_prompt"] = cancel.set
    assert _watch(play, tmp_path, "--elevate", cancel=cancel) == cli.EXIT_CANCELLED
    assert len(play["launches"]) == 1 and play["waits"] == [] and play["link"].closed >= 1
    assert _steps(play) == ["prompt"]


# ---------------------------------------------------------------- how the wait ends ---

@pytest.mark.parametrize("raised, code, words", [
    (tgt.TargetNotFound("no program from the game's folder started within 5 minutes"), cli.EXIT_BAD_ARGS,
     "No game was found: no program from the game's folder started within 5 minutes."),
    (tgt.WaitCancelled("the wait for the game was cancelled"), cli.EXIT_CANCELLED, "Cancelled: nothing was recorded."),
    (OSError("Windows' process list or windows could not be read 3 times in a row"), 1,
     "The wait for the game stopped: Windows' process list or windows could not be read 3 times in a row. Nothing "
     "was recorded."),
])
def test_a_wait_that_ends_without_a_game_says_why_records_nothing_and_lets_the_relay_go(play, tmp_path, raised, code,
                                                                                         words):
    play["wait_raises"] = raised
    assert _watch(play, tmp_path, "--elevate") == code
    assert words in play["said"] and play["link"].closed >= 1 and "recording" not in play["events"]


def test_a_cancel_wins_over_a_relay_that_ended_with_it(play, tmp_path):
    cancel = threading.Event()

    def both():
        cancel.set()
        play["link"].ended.set()
    play["in_wait"] = both
    play["wait_raises"] = tgt.WaitCancelled("the wait for the game was cancelled")
    assert _watch(play, tmp_path, "--elevate", cancel=cancel) == cli.EXIT_CANCELLED


# ---------------------------------------------------------------- without the relay ---

def test_without_the_relay_the_wait_looks_from_the_pre_flight_and_names_no_game(play, monkeypatch, fake_world,
                                                                                 tmp_path):
    monkeypatch.setattr(elevation, "can_trace", lambda: True)          # frame timing in this window: no prompt
    assert _watch(play, tmp_path) == 0
    assert play["launches"] == [] and _steps(play) == ["launch", "waiting", "wait", "target", "recording"]
    (kw,) = play["waits"]
    assert kw["since"] == NOW - tgt.SINCE_MARGIN and kw["resolve"] is True and "aim" not in kw and "own" not in kw
    assert 299.0 < kw["deadline_s"] <= 300.0
    assert fake_world["sessions"][0]["opts"].frames is True


@pytest.mark.parametrize("elevated", [lambda: True, lambda: 1 / 0])      # an administrator's, or one it cannot tell
def test_an_administrator_window_never_writes_a_short_name_out_long(play, monkeypatch, tmp_path, elevated):
    monkeypatch.setattr(elevation, "can_trace", lambda: True)
    monkeypatch.setattr(elevation, "is_elevated", elevated)
    _this_tokens_trace_lock(monkeypatch)          # it records here, holding the trace lock as this token may
    assert _watch(play, tmp_path) == 0
    # the pre-flight's too, and the look before the wait
    assert play["waits"][0]["resolve"] is False and play["resolves"] == [False, False]


def test_with_the_relay_in_an_administrator_window_nothing_is_written_out_long(play, monkeypatch, tmp_path):
    monkeypatch.setattr(elevation, "is_elevated", lambda: True)          # the prompt here: frame timing needs it
    assert _watch(play, tmp_path, "--elevate") == 0
    (kw,) = play["waits"]
    assert kw["resolve"] is False and kw["expand_short"] is False and play["resolves"] == [False, False]


def test_a_declined_prompt_still_waits_and_records_without_frame_timing(play, fake_world, tmp_path):
    play["raise"] = PermissionError("declined")
    assert _watch(play, tmp_path, "--elevate") == 0
    assert _steps(play) == ["prompt", "launch", "waiting", "wait", "target", "recording"]
    (kw,) = play["waits"]
    assert kw["resolve"] is True and "aim" not in kw
    assert fake_world["sessions"][0]["opts"].frames is False


# ---------------------------------------------------------------- what it says while it waits ---

def test_the_wait_says_each_step_once_for_each_program_and_every_hold_re_arm_and_refusal():
    said = []
    status = cli._PlayStatus(said.append)
    for state, info in [("waiting", {}), ("started", {"pid": 41, "name": "launcher.exe"}),
                        ("started", {"pid": 41, "name": "launcher.exe"}), ("window", {"pid": 41, "name": "launcher.exe"}),
                        ("holding", {"pid": 41, "name": "launcher.exe", "seconds": 20.0}),
                        ("rearm", {"pid": 41, "name": "launcher.exe",
                                   "why": "launcher.exe (process 41) exited 5 seconds after it was chosen"}),
                        ("waiting", {}), ("window", {"pid": 41, "name": "launcher.exe"}),
                        ("holding", {"pid": 41, "name": "launcher.exe", "seconds": 20.0}),
                        ("short-name", {"pid": 43, "name": "lantern_.exe"}),
                        ("short-name", {"pid": 43, "name": "lantern_.exe"}),
                        ("refused", {"pid": 42, "name": "lantern_.exe", "why": "it could not be checked",
                                     "retry": True}),
                        ("windows-only", {"why": "the GPU counters gave no reading"})]:
        status(state, info)
    assert said == [
        "launcher.exe started from the game's folder: waiting for its window.",
        "launcher.exe has a window: waiting for it to draw.",
        "launcher.exe (pid 41) draws: watching it for 20 s, to tell the game from a launcher.",
        "Not the game: launcher.exe (process 41) exited 5 seconds after it was chosen, so it was taken for a launcher. "
        "Waiting for the game.",
        "launcher.exe (pid 41) draws: watching it for 20 s, to tell the game from a launcher.",
        "(lantern_.exe, pid 43, started from a path Windows gave in 8.3 short names, which this recording compares as "
        "written, so it is not taken. If it is the game, record it as it runs: lagdoctor watch --pid 43.)",
        "The relay refused lantern_.exe (pid 42): it could not be checked. Waiting for the game.",
        "The GPU counters give no reading (the GPU counters gave no reading), so a window from the game's folder that "
        "stays open is taken as the game.",
    ]


# ---------------------------------------------------------------- through the real wait ---

def _on_world(monkeypatch, play) -> tuple:
    """test_folder_wait's made-up machine under the real wait and pre-flight, a relay (30) on it that started before
    the wait, and the PlayLink naming it and this made-up recorder as lag-doctor's own. Its time moves by 1 s once
    the prompt is approved, then with each GPU sample."""
    world = fw.World(monkeypatch)
    before = {}

    def counted(*a, **kw):
        before["reads"] = dict(world.reads)
        return REAL_WAIT_FOR_GAME(*a, **kw)
    monkeypatch.setattr(tgt, "wait_for_game", counted)
    monkeypatch.setattr(tgt, "running_from", REAL_RUNNING_FROM)
    monkeypatch.setattr(tgt, "filetime_now", lambda: fw.SINCE - 10 * SECOND)
    monkeypatch.setattr(tgt, "REARM_HOLD_S", 0.0)     # the hold has its own tests; here one look
    relay = 30
    world.procs[relay] = fw.proc(relay, fw.SINCE, "pythonw.exe")
    real_init = PlayLink.__init__

    def on_the_world(self, *a):
        real_init(self, *a)
        self.recorder, self.pid, self.create_time = (fw.ME, fw.SINCE - 100 * SECOND), relay, fw.SINCE
        self.since = fw.SINCE                  # a relay's games start after its own start
        world.sleep(1.0)                               # the prompt takes a while: the game starts after the relay
    monkeypatch.setattr(PlayLink, "__init__", on_the_world)
    return world, relay, before


def test_through_the_real_wait_watch_names_only_the_game_the_relays_check_takes(play, monkeypatch, fake_world,
                                                                               tmp_path):
    world, relay, before = _on_world(monkeypatch, play)
    world.start(0.5, 31, fw.GAME, ppid=relay, window=fw.FULL_HD, draw=90.0)   # the relay's child, from the folder
    game_ct = world.start(0.5, 42, fw.GAME, window=fw.FULL_HD, draw=60.0)
    real_aim = PlayLink.aim

    def judged(self, game):                            # the relay's own judgement, on the same machine
        why, retry = tgt.check_proposed(world.snapshot, world.image_path, *game, session=1, folders=self.folders,
                                        since=self.create_time, own=self.own())
        real_aim(self, game)
        if why is not None:
            raise client.GameRefused(why, retry, sent=True)
    monkeypatch.setattr(PlayLink, "aim", judged)
    assert _watch(play, tmp_path, "--elevate", "--wait-s", "60") == 0
    assert play["link"].aimed == [(42, game_ct)]                    # never the relay's own child, though it drew more
    assert fake_world["sessions"][0]["target"]["pid"] == 42
    assert world.reads[31] == before["reads"].get(31, 0)            # the wait never read its path


def test_a_relay_that_ends_while_watch_waits_ends_the_wait_as_the_relay_failing(play, monkeypatch, tmp_path):
    world, relay, before = _on_world(monkeypatch, play)              # nothing starts from the folder
    play["in_wait"] = None
    real_init = PlayLink.__init__

    def ends_soon(self, *a):
        real_init(self, *a)
        timer = threading.Timer(0.3, self.ended.set)
        timer.daemon = True
        timer.start()
    monkeypatch.setattr(PlayLink, "__init__", ends_soon)
    began = time.monotonic()
    assert _watch(play, tmp_path, "--elevate", "--wait-s", "5") == 1
    assert time.monotonic() - began < 4.0
    assert ("Frame timing could not be started: the relay ended: it stopped on an error it did not expect. Nothing "
            "was recorded.") in play["said"]


def test_the_wait_counts_from_the_links_since_which_for_the_capture_service_is_its_ask(play, fake_world, tmp_path,
                                                                                        monkeypatch):
    real = PlayLink.__init__

    def asked_later(self, *args, **kwargs):              # the capture service: it ran before the ask
        real(self, *args, **kwargs)
        self.since = RELAY_CT + 7

    monkeypatch.setattr(PlayLink, "__init__", asked_later)
    assert _watch(play, tmp_path, "--elevate") == 0
    (kw,) = play["waits"]
    assert kw["since"] == RELAY_CT + 7 and play["link"].create_time == RELAY_CT


def test_through_the_service_a_program_from_the_folder_older_than_the_ask_is_already_running(play, monkeypatch,
                                                                                             tmp_path):
    real = PlayLink.__init__

    def service_link(self, *args, **kwargs):             # the capture service ran before this recording asked it
        real(self, *args, **kwargs)
        self.since, self.service = RELAY_CT + 10 * SECOND, True

    monkeypatch.setattr(PlayLink, "__init__", service_link)
    started = {"pid": 4301, "create_time": RELAY_CT + 1, "name": "lantern.exe", "exe": GAME_DIR + "\\lantern.exe"}
    play["running"] = [[], [started]]
    play["windows"] = [_window_of(4301)]                 # after the service's start, before the ask: never the wait's
    assert _watch(play, tmp_path, "--elevate") == cli.EXIT_BAD_ARGS and play["waits"] == []
    assert any("started from the game's folder while lag-doctor's capture service started" in line
               for line in play["said"]), play["said"]


# ---------------------------------------------------------------- watch --setup-only ---

SECOND_SCREEN = "\\\\.\\DISPLAY2"
NVIDIA_LUID = "0x0000000000011111"
INTEL_LUID = "0x0000000000022222"
# What a made-up PC ran, as inventory.collect gives it: its game on its second screen, at 165 Hz, and an NVIDIA GPU
# beside the Intel one (Windows names its driver 32.0.15.9186; NVIDIA's own number, 591.86, is NVML's).
SETUP_INV = {"os": {"name": "Windows 11 Home", "build": 26200, "ubr": 4321, "version": "25H2"},
             "bios": {"version": "X123.45", "date": "2021-04-07"},
             "adapters": [{"luid": INTEL_LUID, "name": "Intel(R) UHD Graphics", "vendor": "intel",
                           "driver_version": "31.0.101.5555", "driver_date": "2023-06-15", "hags": False,
                           "pci": "00:02.0"},
                          {"luid": NVIDIA_LUID, "name": "NVIDIA GeForce RTX 3070 Laptop GPU", "vendor": "nvidia",
                           "driver_version": "32.0.15.9186", "driver_date": "2026-01-20", "hags": True,
                           "pci": "02:00.0"}],
             "displays": [{"device": "\\\\.\\DISPLAY1", "primary": True, "hz": 59.94},
                          {"device": SECOND_SCREEN, "primary": False, "hz": 165.0}],
             "settings": {"game_mode": True, "hags": False, "memory_integrity": False, "vrr": None},
             "power": {"scheme_name": "Balanced", "slider": "best_performance", "personality": "balanced"},
             "game": {"exe": FOUND["exe"], "launcher": "epic", "exe_bytes": 81_234_567,
                      "exe_modified": "2026-11-30T10:00:00+01:00", "drop_ins": {"files": [], "more": 0},
                      "unreal": {"found": False, "config": [], "mods": []}},
             "nvidia": None, "errors": {}}
# NVML's GPUs, as Nvml.devices lists them: a made-up second NVIDIA GPU first, so a pick by the game's PCI location
# shows (pick_device; NVML's bus id holds a domain, Windows' does not).
NV_DEVICES = [{"index": 0, "name": "NVIDIA RTX A500 Embedded", "pci_bus_id": "00000000:01:00.0", "mem_total_mb": 4096.0,
               "clock_max_mhz": 1800, "temp_target_c": 85, "power_default_w": 35.0},
              {"index": 1, "name": "NVIDIA GeForce RTX 3070 Laptop GPU", "pci_bus_id": "00000000:02:00.0",
               "mem_total_mb": 8192.0, "clock_max_mhz": 2100, "temp_target_c": 87, "power_default_w": 80.0}]


class FakeNvml:
    """NVML as a setup save reads it once (gpumon.device_once): its GPUs and its driver, each call noted, and `fails`
    naming the one call that raises."""

    def __init__(self, devices=NV_DEVICES, driver="591.86", fails=None):
        self.calls, self._devices, self._driver, self.fails = [], devices, driver, fails

    def devices(self):
        self.calls.append("devices")
        if self.fails == "devices":
            raise OSError("nvmlDeviceGetCount_v2 failed: Unknown Error (NVML error 999)")
        return [dict(d) for d in self._devices]

    def driver_version(self):
        self.calls.append("driver_version")
        return self._driver

    def close(self):
        self.calls.append("close")
        if self.fails == "close":
            raise OSError("nvmlShutdown failed")


def _opens(made: list, **kw):
    """gpumon._open_nvml's stand-in: a FakeNvml each time, kept in `made`."""
    def open_nvml():
        made.append(FakeNvml(**kw))
        return made[-1]
    return open_nvml


@pytest.fixture
def setup_only(play, fake_world, monkeypatch):
    """watch --setup-only's world: Play's (the play fixture), with the game found on its second screen, the setup read
    from SETUP_INV (each target it was read for kept, and whether the capture lock was held then), NVML a FakeNvml
    (each one opened kept in play["nvml"]), and every part a recording starts made to fail the test: PresentMon's
    check, the relay, the capture service, the UAC prompt, the trace lock and the session (whose keys and collectors a
    setup save never starts)."""
    from lagdoctor.capture import gpumon
    play["read_for"], play["lock_held"], play["nvml"] = [], [], []
    stand_in = tgt.wait_for_game
    monkeypatch.setattr(tgt, "wait_for_game",
                        lambda folder, **kw: dict(stand_in(folder, **kw), monitor_device=SECOND_SCREEN))

    def read(target):
        probe = sess.CaptureLock()
        play["lock_held"].append(not probe.acquire())
        probe.release()
        play["read_for"].append(dict(target))
        return json.loads(json.dumps(SETUP_INV))
    monkeypatch.setattr(sess, "_collect_inventory", read)
    monkeypatch.setattr(gpumon, "_open_nvml", _opens(play["nvml"]))

    def never(what):
        def refuse(*a, **k):
            raise AssertionError(f"a setup save reached {what}")
        return refuse
    monkeypatch.setattr(cli, "_presentmon_exe", never("PresentMon's check"))
    for name in ("_elevation", "_via_service", "_start_relay", "_record"):
        monkeypatch.setattr(cli, name, never(name))
    for name in ("busy", "hold", "here"):
        monkeypatch.setattr(cli._TraceGuard, name, never(f"the trace lock's {name}"))
    monkeypatch.setattr(sess, "Session", never("a session"))
    return play


def _setup_args(tmp_path, *extra, keys=("none", "none")):
    """watch --setup-only's command line as the app gives it (recording.setup_argv): its folder, and none of the
    options a save refuses (SETUP_REFUSED); `keys`, the lag key and the start key, which a save never registers."""
    return cli.build_parser().parse_args(["watch", "--wait-folder", GAME_DIR, "--setup-only", "--hotkey", keys[0],
                                          "--start-key", keys[1], "--out", str(tmp_path / "out"), *extra])


def _save(play, tmp_path, *extra, cancel=None, keys=("none", "none")):
    observers = sess.Observers(on_event=lambda kind, data: play["events"].append(kind))
    return cli.cmd_watch(_setup_args(tmp_path, *extra, keys=keys), say=play["said"].append, observers=observers,
                         cancel=cancel)


def _saved(tmp_path) -> list:
    out = tmp_path / "out"
    return sorted(out.iterdir()) if out.is_dir() else []


def test_a_setup_save_waits_for_the_game_as_play_does_and_keeps_only_its_setup(setup_only, tmp_path):
    from lagdoctor.report import summary
    play = setup_only
    assert _save(play, tmp_path) == 0
    # Play's order, with no prompt and nothing recorded: the store link, the wait, the game, then the save.
    assert [e for e in play["events"] if e in PLAY_STEPS + ("saving", "saved")] == [
        "launch", "waiting", "wait", "target", "saving", "saved"]
    (kw,) = play["waits"]
    assert kw["since"] == NOW - tgt.SINCE_MARGIN and "aim" not in kw and 299.0 < kw["deadline_s"] <= 300.0
    assert play["launches"] == [] and play["lock_held"] == [True]              # one save at a time
    assert [t["pid"] for t in play["read_for"]] == [FOUND["pid"]]               # the setup of the game that started
    (folder,) = _saved(tmp_path)
    assert [p.name for p in folder.iterdir()] == [summary.SUMMARY_NAME]         # no capture, report or diagnosis
    s = summary.read(folder)
    assert s["kind"] == summary.SETUP_KIND and s["game"] == "Lantern Drift" and s["exe"] == FOUND["exe"]
    assert s["exe_name"] == "lantern_.exe" and s["launcher"] == "epic"
    assert s["refresh_hz"] == 165.0                                             # its own screen's, not the primary's
    assert s["power_plan"] == "Balanced" and s["power_mode"] == "best_performance"
    assert s["pc"]["build"] == "26200.4321" and s["pc"]["bios"] == "X123.45"
    # NVIDIA's own driver number, read once from NVML (the game's GPU is not known yet: the first NVIDIA GPU), as a
    # recording's GPU source reads it; NVML only listed the GPUs, named its driver and was shut down.
    assert [(g["name"], g["nvidia"]) for g in s["pc"]["gpus"]] == [("Intel(R) UHD Graphics", None),
                                                                  ("NVIDIA GeForce RTX 3070 Laptop GPU", "591.86")]
    assert [n.calls for n in play["nvml"]] == [["devices", "driver_version", "close"]]
    assert s["game_exe"]["bytes"] == 81_234_567 and s["drop_ins"]["state"] == summary.CHECKED
    assert s["frames_measured"] is False and s["avg_fps"] is None and s["lag_type"] is None
    assert play["said"][-1] == f"Saved this PC's setup for Lantern Drift ({folder.name})."


def test_a_setup_save_reads_nvidias_number_on_the_games_nvidia_gpu_and_never_wakes_another(monkeypatch):
    from lagdoctor.capture import gpumon
    made = []
    monkeypatch.setattr(gpumon, "_open_nvml", _opens(made))
    inv = json.loads(json.dumps(SETUP_INV))
    on = {"Intel": dict(FOUND, adapter_luid=INTEL_LUID), "NVIDIA": dict(FOUND, adapter_luid=NVIDIA_LUID)}
    assert cli._nvidia_of(on["Intel"], inv) is None and made == []           # the game on the Intel GPU: NVML left alone
    got = cli._nvidia_of(on["NVIDIA"], inv)                                    # by the game's PCI location: the second
    assert got == {"name": "NVIDIA GeForce RTX 3070 Laptop GPU", "clock_max_mhz": 2100, "mem_total_mb": 8192.0,
                   "temp_target_c": 87, "power_default_w": 80.0, "driver": "591.86"}
    assert cli._nvidia_of(dict(FOUND), inv)["name"] == "NVIDIA RTX A500 Embedded"     # not known: the first
    alone = dict(inv, adapters=[inv["adapters"][0]])
    assert cli._nvidia_of(dict(FOUND), alone) is None and len(made) == 2      # a PC listing no NVIDIA GPU


@pytest.mark.parametrize("fails, kw", [("open", {}), ("none", {}), ("devices", {"fails": "devices"}),
                                       ("no such gpu", {"devices": []}), ("close", {"fails": "close"}),
                                       ("odd driver", {"driver": "release 591"})])
def test_nvidias_number_read_once_is_none_whatever_fails_and_nvml_is_always_shut(monkeypatch, fails, kw):
    from lagdoctor.capture import gpumon
    made = []
    if fails == "open":
        monkeypatch.setattr(gpumon, "_open_nvml", lambda: 1 / 0)
    elif fails == "none":
        monkeypatch.setattr(gpumon, "_open_nvml", lambda: None)
    else:
        monkeypatch.setattr(gpumon, "_open_nvml", _opens(made, **kw))
    got = gpumon.device_once(None)
    if fails == "close":                          # read, then shut down as far as it goes
        assert got["driver"] == "591.86"
    elif fails == "odd driver":                   # not NVIDIA's form of a number: not kept
        assert got["name"] == "NVIDIA RTX A500 Embedded" and got["driver"] is None
    else:
        assert got is None
    assert all(n.calls[-1] == "close" for n in made) and all(c in ("devices", "driver_version", "close")
                                                             for n in made for c in n.calls)


def test_the_guard_stops_a_setup_saves_nvml_read_in_a_test_and_fails_it():
    from lagdoctor.capture import gpumon
    from tests.conftest import nvml_once_guard
    mp = pytest.MonkeyPatch()
    try:
        guard = nvml_once_guard(mp)
        caught = next(guard)
        assert gpumon.device_once(None) is None               # answered as a PC whose NVML does not open
        assert caught == ["a test tried to open the real NVML for a setup save"]
        with pytest.raises(AssertionError, match="a test tried to open the real NVML"):
            next(guard)
    finally:
        mp.undo()


def test_a_console_setup_save_prepares_no_chimes(monkeypatch, _no_real_keys_or_sounds):
    got = []
    monkeypatch.setattr(cli, "cmd_watch", lambda args, **kw: got.append(kw["sound"]) or 0)
    assert cli.main(["watch", "--wait-folder", GAME_DIR, "--setup-only"]) == 0
    assert got == [None] and _no_real_keys_or_sounds.players == 0          # none written, none played


def test_setup_only_goes_with_wait_folder_and_is_refused_before_anything_starts(fake_world, tmp_path, capsys):
    assert cli.main(["watch", "--setup-only", "--pid", "4242", "--hotkey", "none", "--start-key", "none",
                     "--out", str(tmp_path / "out")]) == cli.EXIT_BAD_ARGS
    assert "--setup-only goes with --wait-folder" in capsys.readouterr().out
    assert fake_world["find"] == [] and fake_world["sessions"] == [] and not (tmp_path / "out").exists()


@pytest.mark.parametrize("given", [["--note", "faster since the driver"], ["--duration", "5"],
                                   ["--server", "192.0.2.10"], ["--no-network"], ["--elevate"], ["--no-elevate"]])
def test_setup_only_refuses_by_name_each_option_a_save_has_no_use_for(fake_world, monkeypatch, tmp_path, capsys,
                                                                       given):
    went_on = []                                  # a save that was not refused ends here at once, never in a real wait
    monkeypatch.setattr(cli, "_setup_only", lambda args, **kw: went_on.append(args) or 0)
    assert cli.main(["watch", "--wait-folder", GAME_DIR, "--setup-only", "--hotkey", "none", "--start-key", "none",
                     "--out", str(tmp_path / "out"), *given]) == cli.EXIT_BAD_ARGS
    said = [line for line in capsys.readouterr().out.splitlines() if "--setup-only" in line]
    assert said == [f"{given[0]} does not go with --setup-only: a setup save records nothing, so it has no use for it."]
    assert went_on == [] and fake_world["find"] == [] and fake_world["sessions"] == []
    assert not (tmp_path / "out").exists()


def test_a_setup_save_takes_no_key_so_the_two_keys_never_clash(setup_only, tmp_path):
    assert _save(setup_only, tmp_path, keys=("ctrl+alt+l", "ctrl+alt+l")) == 0
    assert len(_saved(tmp_path)) == 1 and not any("same key" in line for line in setup_only["said"])


def test_a_setup_save_waits_as_long_as_it_is_told(setup_only, tmp_path):
    assert _save(setup_only, tmp_path, "--wait-s", "60") == 0
    (kw,) = setup_only["waits"]
    assert 59.0 < kw["deadline_s"] <= 60.0


@pytest.mark.parametrize("fails", ["write", "read", "folder"])
def test_a_setup_that_cannot_be_saved_leaves_no_folder_and_says_why(setup_only, monkeypatch, tmp_path, fails):
    play = setup_only
    if fails == "write":
        def write(path, text):                   # the temporary file is written, then the move over it fails
            path.with_name(path.name + ".tmp").write_text(text[:10], encoding="utf-8")
            raise PermissionError(13, "Access is denied")
        monkeypatch.setattr(cli, "_write_text", write)
    elif fails == "read":
        monkeypatch.setattr(sess, "_collect_inventory", lambda target: 1 / 0)
    else:
        def made(*a, **k):                       # its folder cannot be made (session_dir's mkdir)
            raise PermissionError(13, "Access is denied")
        monkeypatch.setattr(sess, "session_dir", made)
    assert _save(play, tmp_path) == 1
    assert _saved(tmp_path) == [] and "saved" not in play["events"]
    words = {"write": "The setup could not be saved (", "read": "The setup could not be read",
             "folder": "The setup could not be saved: its folder could not be made"}[fails]
    assert any(line.startswith(words) for line in play["said"]), play["said"]


def test_a_setup_save_is_cancelled_in_its_wait_and_refused_for_a_game_already_running(setup_only, tmp_path):
    play = setup_only
    cancel = threading.Event()
    play["in_wait"] = cancel.set
    play["wait_raises"] = tgt.WaitCancelled("the wait for the game was cancelled")
    assert _save(play, tmp_path, cancel=cancel) == cli.EXIT_CANCELLED
    assert _saved(tmp_path) == [] and play["read_for"] == []
    assert play["waits"][0]["cancel"] is cancel                          # the wait looks at the window's Cancel
    play["in_wait"] = play["wait_raises"] = None
    play["running"] = [[{"pid": 4242, "create_time": NOW - 60 * SECOND, "name": "lantern_.exe", "exe": FOUND["exe"]}]]
    play["windows"] = [_window_of(4242)]
    play["events"].clear()
    play["said"].clear()
    assert _save(play, tmp_path) == cli.EXIT_BAD_ARGS
    assert [e for e in play["events"] if e in PLAY_STEPS] == ["already_running"] and play["read_for"] == []
    # Said as a save: nothing was saved, and no recording (watch --pid) is offered.
    assert ("Not saved: lantern_.exe already runs from the game's folder with a window, and a store starts nothing "
            "for a game that is running. Close it and run this again.") in play["said"]
    assert not any("--pid" in line or "record" in line.casefold() for line in play["said"]), play["said"]


def test_a_cancel_that_lands_as_the_game_is_found_saves_nothing(setup_only, tmp_path):
    play = setup_only
    cancel = threading.Event()
    play["in_wait"] = cancel.set                  # the wait returns the game, but the window's Cancel came meanwhile
    assert _save(play, tmp_path, cancel=cancel) == cli.EXIT_CANCELLED
    assert _saved(tmp_path) == [] and play["read_for"] == [] and "saving" not in play["events"]


def test_a_game_that_drew_before_the_wait_or_cannot_be_looked_at_is_said_as_not_saved(setup_only, monkeypatch, tmp_path):
    play = setup_only
    early = {"pid": 4300, "create_time": NOW - 60 * SECOND, "name": "lantern_.exe", "exe": FOUND["exe"]}
    play["running"] = [[early], [early]]         # no window at the pre-flight, one by the time the wait begins
    play["windows_seq"] = [[], [_window_of(4300)]]
    assert _save(play, tmp_path) == cli.EXIT_BAD_ARGS and play["waits"] == []
    assert play["said"][-1] == ("Not saved: lantern_.exe already runs from the game's folder with a window, and a "
                                "store starts nothing for a game that is running. Close it and run this again.")
    calls = []

    def unreadable(forms, resolve=True):
        calls.append(forms)
        if len(calls) > 1:
            raise PermissionError(5, "Access is denied")
        return {"running": [], "unreadable": []}
    monkeypatch.setattr(tgt, "running_from", unreadable)
    play["said"].clear()
    assert _save(play, tmp_path) == 1 and _saved(tmp_path) == []
    assert play["said"][-1].startswith("Not saved: what runs from the game's folder could not be read (")


def test_the_window_hears_a_setup_save_end_as_completed_with_its_session(setup_only, tmp_path):
    window = tc.Window()
    code = control.serve(_setup_args(tmp_path, "--control", "stdio"), window.recorder_in, window.recorder_out)
    window.finish()
    assert window.errors == [] and code == 0
    assert [k for k in window.kinds() if k != "say"] == ["hello", "launch", "waiting", "target", "saving", "saved",
                                                         "done"]
    (folder,) = _saved(tmp_path)
    assert {"t": "saving", "frames": 0} in window.messages
    assert window.messages[-1] == {"t": "done", "reason": "completed", "code": 0, "session": folder.name}


@pytest.mark.parametrize("code, seen, stopped_by, reason", [
    (0, {"launch", "waiting", "target", "saving", "saved"}, "", "completed"),       # a setup save, saved
    (1, {"launch", "waiting", "target", "saving"}, "", "failed"),                    # its write failed
    (1, {"launch", "waiting", "target", "saving", "saved"}, "", "failed"),           # saved, then watch failed
    (0, {"target", "recording", "stopping", "saving", "saved"}, "stopped from the window", "stopped"),   # a recording
    (0, {"target", "recording", "saving", "saved"}, "", "stopped"),
    (1, {"target", "recording", "saving", "saved"}, "", "analysis_failed"),
    (1, {"launch", "waiting", "target"}, "", "relay_failed"),
])
def test_how_a_setup_save_ended_is_told_apart_from_a_recording(code, seen, stopped_by, reason):
    assert control.done_reason(code, frozenset(seen), stopped_by) == reason
