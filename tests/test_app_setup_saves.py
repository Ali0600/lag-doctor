"""A game's setup saved when it starts, without a recording, in lag-doctor's window (DECISIONS 2026-12-08): its "When
it starts" choice (App.do_setup_only, app/setup_only.py), the recorder Play and Record when it starts then start
(recording.setup_argv, App(setup_recorder=)), a desktop icon following the choice, the running screen's words, and a
save's own page (App.do_setup). The window is a stand-in and the recorder a Python that does nothing (or
tests/fake_recorder.py); no prompt is raised, and the demo library (tests/app_demo.py) holds the games.
"""
from __future__ import annotations

import json
import types
from datetime import datetime

import pytest

from lagdoctor import cli, control
from lagdoctor.app import added, library, recording, setup_only, views
from lagdoctor.app import main as app_main
from tests import app_demo, fake_recorder, pe_build
from tests import test_app_added as added_tests

LANTERN = next(g for g in app_demo.INSTALLED if g.title == "Lantern Drift")
LANTERN_ID = library.game_id(f"store:{LANTERN.store}:{LANTERN.id}")
RACER = next(g for g in app_demo.INSTALLED if g.title == "Demo Racer")
RACER_ID = library.game_id(f"store:{RACER.store}:{RACER.id}")
NOTHING = [str(fake_recorder.BASE_PY), "-I", "-c", "pass"]


class Window:
    """What App uses of its window here, recorded: work it gives the window's thread is kept, not run."""

    def __init__(self) -> None:
        self.posted, self.queued = [], []
        self.view_hidden = False

    def post(self, obj):
        self.posted.append(obj)
        return True

    def call_soon(self, fn):
        self.queued.append(fn)

    def __getattr__(self, name):
        return lambda *args, **kwargs: None                 # set_recording, minimize, attention: not looked at here


@pytest.fixture(scope="module")
def demo_home(tmp_path_factory):
    home = tmp_path_factory.mktemp("setup-home")
    app_demo.build(home)
    return home


def app_for(home, *, installed=None):
    """An App on `home` whose recorders, Play's and a setup save's, each note the folder they were started for and do
    nothing, and whose prompt and store link fail the test (the stand-in window runs none of the recorder's messages,
    so neither is reached)."""
    asked = []
    app = app_main.App(home=home, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None, log=lambda s: None,
                       play=lambda n: None, flash=lambda on: None,
                       launcher=lambda *a, **k: pytest.fail("a setup save raised a prompt"),
                       open_link=lambda link, should_go: pytest.fail("a store link was opened"),
                       installed=lambda: list(app_demo.INSTALLED if installed is None else installed),
                       forms_of=lambda folder: (folder,),
                       play_recorder=lambda folder: asked.append(("play", folder)) or list(NOTHING),
                       setup_recorder=lambda folder: asked.append(("setup", folder)) or list(NOTHING))
    app.window = Window()
    return app, asked


def finished(app):
    """Let the recorder the App started end, then forget it, as its end would."""
    app.rec.proc.wait(30)
    app.rec_state.phase = "done"


# ------------------------------------------------------------------------------------------------ the recorder --

def test_a_setup_save_waits_for_the_game_as_play_does_and_asks_for_no_prompt_or_key(tmp_path):
    argv = recording.setup_argv("C:\\Games\\Lantern Drift")
    assert argv[0] == str(recording.python()) and argv[1:5] == ["-B", "-E", "-s", "-m"]
    args = cli.build_parser().parse_args(argv[6:])
    assert args.cmd == "watch" and args.control == "stdio" and args.setup_only
    assert args.wait_folder == "C:\\Games\\Lantern Drift" and args.wait_s == recording.WAIT_S
    assert not args.elevate and "--elevate" not in argv
    assert not any(a in argv for a in ("--start-key", "--hotkey", "--window", "--duration"))
    app = app_main.App(home=tmp_path, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None,
                       log=lambda s: None, play=lambda n: None, flash=lambda on: None)
    assert app.setup_recorder("C:\\Games\\Lantern Drift") == argv            # the default, as play_recorder's


def test_a_setup_saves_recorder_refuses_a_prompt_without_raising_one(tmp_path):
    sent, posted = [], []
    rec = recording.Recorder(home=tmp_path, post=posted.append, log=lambda s: None, hwnd=lambda: None, argv=["x"],
                             launcher=lambda *a, **k: pytest.fail("a prompt for a setup save"), setup=True,
                             folder="C:\\Games\\Lantern Drift")
    rec.proc = types.SimpleNamespace(pid=7, poll=lambda: None)
    rec.hello = True
    rec.send = lambda t, **f: sent.append((t, f)) or True
    rec._take({"t": "elevate", "argv": ["x"], "cwd": "c"})
    assert sent == [("elevate_refused", {"why": "a setup save needs no administrator rights"})]
    assert posted == [{"t": "elevate", "argv": ["x"], "cwd": "c"}, {"t": "prompt", "how": "refused"}]
    assert rec.asked is False


# ---------------------------------------------------------------------------------------- the choice on its page --

def test_a_games_page_offers_the_choice_and_keeps_what_the_player_picks(tmp_path):
    home = tmp_path / "home"
    app_demo.build(home)
    app, _ = app_for(home)
    assert app.do_game(LANTERN_ID)["setup_only"] == views.setup_only_view(False, "Epic Games")
    assert app.do_setup_only(LANTERN_ID, True) == {"game": LANTERN_ID, "on": True}
    assert setup_only.load(home) == ({LANTERN_ID}, [])
    page = app.do_game(LANTERN_ID)["setup_only"]
    assert page["on"] is True and page["text"].endswith("lag-doctor has Epic Games start the game, and waits for it "
                                                         "without touching it.") and page["label"] is None
    assert app.do_setup_only(LANTERN_ID, False) == {"game": LANTERN_ID, "on": False}
    assert setup_only.load(home) == (set(), []) and app.do_game(LANTERN_ID)["setup_only"]["on"] is False


def test_the_choice_is_offered_only_for_a_game_lag_doctor_can_start(demo_home):
    app, _ = app_for(demo_home)
    planner = library.game_id("starplanner")                  # known only from its recordings: nothing starts it
    assert app.do_game(planner)["setup_only"] is None
    for game in (planner, "g-" + "0" * 16):
        with pytest.raises(app_main.Gone, match="cannot start that game"):
            app.do_setup_only(game, True)
    assert setup_only.load(demo_home) == (set(), [])


def test_a_choice_that_cannot_be_saved_is_said(demo_home, monkeypatch):
    app, _ = app_for(demo_home)

    def refused(home, games, *, unread):
        raise PermissionError(5, "Access is denied")
    monkeypatch.setattr(setup_only, "save", refused)
    with pytest.raises(app_main.Gone, match=r"could not save the choice \(Access is denied\)"):
        app.do_setup_only(LANTERN_ID, True)


def test_an_added_games_choice_words_its_wait_and_its_button(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    folder = tmp_path / "games" / "Moss Garden"
    folder.mkdir(parents=True)
    (folder / "mg.exe").write_bytes(pe_build.program({"ProductName": "Moss Garden"}))
    added.save(home, [added.Kept(exe=added.check_program(str(folder / "mg.exe"))[0], name="Moss Garden")],
               unread=False)
    app, asked = app_for(home, installed=[])
    moss = next(g["id"] for g in app.do_library()["games"] if g["name"] == "Moss Garden")
    choice = app.do_game(moss)["setup_only"]
    assert choice == views.setup_only_view(False, None) and choice["label"] == views.SETUP_ONLY_WAIT_LABEL
    assert "within 5 minutes" in choice["text"] and "records nothing" in choice["text"]
    assert app.do_game(moss)["no_recordings"] == views.no_recordings(False, "wait")      # its button: the wait's
    app.do_setup_only(moss, True)
    view = app.do_wait(moss)                                 # Record when it starts follows the choice too
    assert asked == [("setup", added.check_program(str(folder / "mg.exe"))[1])] and app.rec.setup is True
    assert app.rec_state.play["setup"] is True and app.rec.folder == asked[0][1]
    assert view["play"] == {"game": moss, "wait": True, "setup": True}
    finished(app)


# ------------------------------------------------------------------------------- Play, and an icon, follow it --

def test_play_starts_a_setup_save_for_a_game_whose_choice_says_so_and_a_recording_otherwise(tmp_path):
    home = tmp_path / "home"
    app_demo.build(home)
    app, asked = app_for(home)
    view = app.do_play(LANTERN_ID)
    assert asked == [("play", LANTERN.folder)] and "setup" not in app.rec_state.play and app.rec.setup is False
    assert view["play"] == {"game": LANTERN_ID, "wait": False}
    finished(app)
    app.do_setup_only(LANTERN_ID, True)
    view = app.do_play(LANTERN_ID)
    assert asked[-1] == ("setup", LANTERN.folder) and app.rec_link == LANTERN.link       # the same store link
    assert app.rec_state.play == {"game": LANTERN_ID, "title": "Lantern Drift", "store": "Epic Games", "setup": True}
    assert app.rec.setup is True and app.rec.folder == LANTERN.folder
    assert view["play"] == {"game": LANTERN_ID, "wait": False, "setup": True}
    finished(app)
    app.play_from_shortcut(LANTERN_ID)                       # a desktop icon: the same choice, no other argument
    assert asked[-1] == ("setup", LANTERN.folder)
    finished(app)
    app.do_setup_only(LANTERN_ID, False)
    app.play_from_shortcut(LANTERN_ID)
    assert asked[-1] == ("play", LANTERN.folder)
    assert views.SETUP_ONLY_UNREAD_RUNNING not in app.recording_view()["notes"]
    finished(app)


def test_an_icons_start_with_unread_choices_records_and_its_running_screen_says_why(tmp_path):
    home = tmp_path / "home"
    app_demo.build(home)
    app, asked = app_for(home)
    app.do_setup_only(LANTERN_ID, True)
    (home / "setup-only.json").write_bytes(b"{not json")      # the choices cannot be read: as for a game never set
    app.play_from_shortcut(LANTERN_ID)
    assert asked[-1] == ("play", LANTERN.folder) and app.rec_state.play.get("unread") is True
    assert app.recording_view()["notes"][0] == ("lag-doctor could not read the When it starts choices, so it is "
                                                "recording this game. If it was set to save the setup only, choose "
                                                "that again on the game's page.")
    finished(app)


# ----------------------------------------------------------------------------------------- the running screen --

SETUP_PLAY = {"game": LANTERN_ID, "title": "Lantern Drift", "store": "Epic Games", "setup": True}
SETUP_RUN = [{"t": "hello", "v": control.VERSION, "pid": 7}, {"t": "launch"}, {"t": "waiting"},
             {"t": "target", "name": "lanterndrift.exe", "pid": 9, "how": "folder"}, {"t": "saving", "frames": 0},
             {"t": "saved", "session": "20261208-120000-lanterndrift"},
             {"t": "done", "reason": "completed", "code": 0, "session": "20261208-120000-lanterndrift"}]


def test_a_setup_save_is_worded_as_a_save_and_its_end_names_its_session():
    state = recording.RecordingState(play=dict(SETUP_PLAY))
    seen = []
    for i, m in enumerate(SETUP_RUN):
        state.apply(m, 100.0 + i)
        seen.append(views.recording_view(state, 100.0 + i, "ctrl+alt+l"))
    assert [v["title"] for v in seen] == ["Getting ready", "Starting the game", "Waiting for the game",
                                          "Waiting for the game", "Saving the setup", "Saving the setup",
                                          "Setup saved"]
    assert seen[4]["detail"] == views.SETUP_SAVING and seen[5]["detail"] == views.SETUP_SAVING
    done = seen[-1]
    assert done["detail"] == "Saved the setup of Lantern Drift." and done["ok"] is True
    assert done["session"] == "20261208-120000-lanterndrift" and done["notes"] == [] and done["elapsed_s"] is None
    assert done["play"] == {"game": LANTERN_ID, "wait": False, "setup": True}
    assert all(v["action"] == "cancel" for v in seen[:4]) and seen[4]["action"] is None


SELF_SETUP = dict(SETUP_PLAY, self=True, store="")          # Record when it starts, its setup saved only


def _said(text: str) -> str:
    """What a save says, less the two places "record" stands rightly: its recorder's name, and "records nothing"."""
    return text.replace("records nothing", "").replace("recorder", "").casefold()


@pytest.mark.parametrize("by_hand", [False, True])
@pytest.mark.parametrize("reason, title", [("no_game", "The game did not start"), ("game_running", "Not saved"),
                                           ("failed", "Not saved"), ("busy", "Not saved"), ("cancelled", "Cancelled")])
def test_a_setup_save_that_failed_is_said_as_a_save_naming_the_button_that_starts_it_again(by_hand, reason, title):
    state = recording.RecordingState(play=dict(SELF_SETUP if by_hand else SETUP_PLAY))
    for i, m in enumerate(SETUP_RUN[:3] + [{"t": "done", "reason": reason, "code": 2, "session": None}]):
        state.apply(m, 100.0 + i)
    v = views.recording_view(state, 200.0, "ctrl+alt+l")
    assert v["title"] == title and v["session"] is None and v["ok"] is False
    assert v["again"] == "Try again" and v["bar"] == "Setup not saved"
    if reason in ("no_game", "game_running"):
        said = v["detail"].casefold()
        assert "record" not in _said(v["detail"]) and ("nothing was saved" in said or "could not save" in said)
        assert ("press save the setup when it starts again" in said) is by_hand
        assert ("press play again" in said) is not by_hand
    if reason == "cancelled":
        assert v["detail"] == "Nothing was saved."


def test_a_setup_save_by_hand_is_worded_as_a_save_from_its_wait_to_its_end():
    state = recording.RecordingState(play=dict(SELF_SETUP))
    seen = []
    for i, m in enumerate(SETUP_RUN):
        state.apply(m, 100.0 + i)
        seen.append(views.recording_view(state, 100.0 + i, "ctrl+alt+l"))
    assert [v["title"] for v in seen] == ["Getting ready", "Start the game now", "Start the game now",
                                          "Start the game now", "Saving the setup", "Saving the setup", "Setup saved"]
    waiting = ("Start Lantern Drift yourself, the way you usually do. lag-doctor is waiting for a program from its "
               "folder to start and draw, for up to 5 minutes, then saves this PC's setup without touching it. It "
               "records nothing.")
    assert seen[1]["detail"] == seen[2]["detail"] == seen[3]["detail"] == waiting
    assert [v for v in seen if "record" in _said(v["detail"])] == []          # never "records it"
    done = seen[-1]
    assert done["detail"] == "Saved the setup of Lantern Drift." and done["ok"] is True
    assert done["play"] == {"game": LANTERN_ID, "wait": True, "setup": True}
    # The done screen's button does it again as the game's page names it; the bar names a save.
    assert done["again"] == "Save the setup again" and [v["again"] for v in seen[:-1]] == ["Try again"] * 6
    assert [v["bar"] for v in seen] == ["Saving the setup"] * 6 + ["Setup saved"]


def test_the_done_screens_button_and_the_bar_are_named_by_what_ran():
    def done(play, reason="completed"):
        state = recording.RecordingState(play=play)
        for i, m in enumerate([{"t": "hello", "v": control.VERSION, "pid": 7},
                               {"t": "done", "reason": reason, "code": 0, "session": "20261208-120000-x"}]):
            state.apply(m, 100.0 + i)
        return views.recording_view(state, 200.0, "ctrl+alt+l")
    assert done(dict(SETUP_PLAY))["again"] == "Play again"
    assert done({"game": LANTERN_ID, "title": "Lantern Drift", "store": "Epic Games"})["again"] == "Play again"
    assert done({"game": LANTERN_ID, "title": "Lantern Drift", "store": "", "self": True})["again"] == "Record it again"
    recorded = done(None)
    assert recorded["again"] == "Record again" and recorded["bar"] == "Recording ended"
    assert done(None, "failed")["again"] == "Try again" and done(None, "failed")["bar"] == "Recording ended"
    running = recording.RecordingState()
    assert views.recording_view(running, 1.0, "ctrl+alt+l")["bar"] == "Recording"


def test_a_setup_save_saved_before_its_recorder_failed_is_said_saved_and_a_stop_names_the_save():
    state = recording.RecordingState(play=dict(SETUP_PLAY))
    for i, m in enumerate(SETUP_RUN[:6] + [{"t": "done", "reason": "failed", "code": 1, "session": None}]):
        state.apply(m, 100.0 + i)
    v = views.recording_view(state, 200.0, "ctrl+alt+l")
    assert state.reason == "analysis_failed" and v["session"] == "20261208-120000-lanterndrift"
    assert v["title"] == "Setup saved" and v["detail"] == ("The setup of Lantern Drift was saved, but lag-doctor's "
                                                           "recorder ended on an error afterwards.")
    assert v["bar"] == "Setup saved"
    stopped = recording.RecordingState(play=dict(SETUP_PLAY))
    for i, m in enumerate(SETUP_RUN[:3] + [{"t": "fault", "why": "it did not answer"}]):
        stopped.apply(m, 100.0 + i)
    assert "lag-doctor stopped this save: it did not answer." in views.recording_view(stopped, 200.0,
                                                                                     "ctrl+alt+l")["notes"]
    stopped.apply({"t": "done", "reason": "cancelled", "code": 1, "session": None}, 110.0)
    assert views.recording_view(stopped, 200.0, "ctrl+alt+l")["title"] == "Not saved"     # stopped by lag-doctor


def test_the_app_follows_a_setup_save_to_its_end_through_the_real_channel(tmp_path):
    """tests/fake_recorder.py in watch --setup-only's place: the save it writes is the one the end names."""
    home = tmp_path / "home"
    home.mkdir()
    plan = tmp_path / "plan.json"
    made = app_demo.setup_summary(app_demo.SETUPS[0])
    plan.write_text(json.dumps({"folder": RACER.folder, "game": "demoracer.exe", "setup": made,
                                "report": str(tmp_path / "report.json")}), encoding="utf-8")
    app = app_main.App(home=home, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None, log=lambda s: None,
                       play=lambda n: None, flash=lambda on: None,
                       launcher=lambda *a, **k: pytest.fail("a setup save raised a prompt"),
                       installed=lambda: list(app_demo.INSTALLED), forms_of=lambda folder: (folder,),
                       setup_recorder=lambda folder: [str(fake_recorder.BASE_PY), "-B", "-E", "-s", "-m",
                                                      "tests.fake_recorder", str(plan)])
    app.window = Window()
    app.open_link = lambda link, should_go: None
    app.do_setup_only(RACER_ID, True)
    app.do_play(RACER_ID)
    import time
    deadline = time.monotonic() + 30.0
    while app.rec_state.active and time.monotonic() < deadline:
        while app.window.queued:
            app.window.queued.pop(0)()
        time.sleep(0.02)
    assert app.rec_state.reason == "completed" and app.rec_state.ok
    session = app.rec_state.session
    (save,) = (e for e in library.scan(home / "sessions") if e.is_setup)
    assert save.id == session and save.summary["game"] == "Demo Racer"
    assert app.do_setup(session)["since"] == {"text": views.SINCE_FIRST.format(program="demoracer.exe"),
                                              "changes": []}


# --------------------------------------------------------------------------------------------- its own page --

def test_a_saves_page_compare_and_delete_take_it_and_results_never_do(demo_home):
    app, _ = app_for(demo_home)
    entries = library.scan(demo_home / "sessions")
    (save,) = (e for e in entries if e.is_setup)
    newer = next(e for e in entries if e.is_recording and e.game_key == "demoracer")
    assert app.do_setup(save.id) == views.setup_view(save, None)
    with pytest.raises(app_main.Gone, match="setup save is no longer there"):
        app.do_setup(newer.id)                                # a recording has Results, not this page
    for ask in (app.do_results, app.do_open_report, lambda sid: app.do_moment(sid, 0)):
        with pytest.raises(app_main.Gone, match="no longer there"):
            ask(save.id)
    assert app.do_compare(save.id, newer.id)["a"]["lag_type"] == views.SETUP_SAVED
    trash = app.do_delete_recordings(RACER_ID, [save.id])
    assert [e.id for e in trash.entries] == [save.id]
    with pytest.raises(app_main.Gone):
        app.do_delete_recordings(LANTERN_ID, [save.id])      # only under its own game


# ------------------------------------------------------------------------------- while a save runs, and after --

def test_while_a_setup_save_runs_what_waits_for_it_says_a_setup_is_being_saved(tmp_path):
    home = tmp_path / "home"
    app_demo.build(home)
    app, _ = app_for(home)
    app.trash = lambda folder, hwnd: pytest.fail("a folder was deleted while a setup save ran")
    app.do_setup_only(LANTERN_ID, True)
    app.do_play(LANTERN_ID)                                   # running until its end is heard (never, here)
    with pytest.raises(app_main.Gone) as refused:
        app.do_play(RACER_ID)
    assert str(refused.value) == "lag-doctor is saving a game's setup: try again once it is done."
    assert app.change_refusal(None) == "lag-doctor is saving a game's setup: apply or undo fixes once it is done."
    app.window.posted.clear()
    app.delete(types.SimpleNamespace(id=7), app_main.Trash(game=RACER_ID, entries=()))
    assert [r["error"] for r in app.window.posted] == ["lag-doctor is saving a game's setup: delete once it is done."]
    finished(app)
    app.do_setup_only(LANTERN_ID, False)
    app.do_play(LANTERN_ID)                                   # a recording: its words as they always were
    with pytest.raises(app_main.Gone, match=r"^A recording is already running\.$"):
        app.do_play(RACER_ID)
    assert app.change_refusal(None) == "A recording is running: apply or undo fixes once it has ended."
    finished(app)


def test_compare_and_a_saves_page_word_what_is_gone_or_of_another_game_by_what_it_is(demo_home):
    app, _ = app_for(demo_home)
    entries = library.scan(demo_home / "sessions")
    (save,) = (e for e in entries if e.is_setup)
    racer = next(e for e in entries if e.is_recording and e.game_key == "demoracer")
    other = next(e for e in entries if e.is_recording and e.game_key != "demoracer")
    with pytest.raises(app_main.Gone, match=r"^Those two are of different games\.$"):
        app.do_compare(save.id, other.id)
    with pytest.raises(app_main.Gone, match=r"^Those two recordings are of different games\.$"):
        app.do_compare(racer.id, other.id)
    with pytest.raises(app_main.Gone, match=r"^That setup save is no longer there\.$"):
        app.do_setup("20261031-200000-gone")


def test_deleting_setup_saves_says_them_as_saves_and_recordings_as_always(tmp_path, monkeypatch):
    from lagdoctor.capture import target
    from tests.test_app_edits import Bin, recording_of, tile_of
    app = added_tests.make_app(tmp_path)
    app.trash = Bin(tmp_path)
    rec = recording_of(app.home, "20261110-100000-moss")
    first, second = (app_demo.write_setup(app.sessions, app_demo.DemoSetup(
        "Moss Garden", "C:\\Games\\Moss\\moss.exe", datetime(2026, 11, day, 10, 0, 0))) for day in (11, 12))
    moss = tile_of(app, "moss")["id"]
    got = added_tests.ask(app, "delete_recordings", game=moss, sessions=[first.name])
    assert got == {"text": views.DELETED_SAVE_ONE, "deleted": 1, "listed": True}
    assert added_tests.ask(app, "delete_recordings", game=moss, sessions=[first.name]) == (
        "Some of those recordings or setup saves are no longer listed under this game: open its page again.")
    monkeypatch.setattr(target, "local_problem", lambda path: "it is on a network share")
    got = added_tests.ask(app, "delete_recordings", game=moss, sessions=[second.name, rec.name])
    assert got["deleted"] == 0 and got["text"] == (
        "The setup save of 12 Nov 2026, 10:00 was not deleted: lag-doctor deletes only setup saves on this PC's own "
        "disks (it is on a network share). The recording of 10 Nov 2026, 10:00 was not deleted: lag-doctor deletes "
        "only recordings on this PC's own disks (it is on a network share).")
    monkeypatch.undo()
    got = added_tests.ask(app, "delete_recordings", game=moss, sessions=[second.name, rec.name])
    assert got == {"text": views.DELETED_KINDS.format(what="1 recording and 1 setup save"), "deleted": 2,
                   "listed": False}


# ------------------------------------------------------------------- a choices file lag-doctor cannot read --

def test_choices_lag_doctor_cannot_read_are_said_the_game_is_recorded_and_a_new_choice_keeps_them_aside(tmp_path):
    home = tmp_path / "home"
    app_demo.build(home)
    app, asked = app_for(home)
    raw = b'{"version": 1, "games": ' + bytes([0xFF]) + b"]}"
    (home / setup_only.NAME).write_bytes(raw)
    page = app.do_game(LANTERN_ID)["setup_only"]
    assert page["on"] is False and page["note"] == ("lag-doctor could not read the When it starts choices, so Play "
                                                    "records the game; choose again to save it.")
    app.do_play(LANTERN_ID)                                   # recorded, as for a game never set
    assert asked == [("play", LANTERN.folder)] and "setup" not in app.rec_state.play
    finished(app)
    assert app.do_setup_only(LANTERN_ID, True) == {"game": LANTERN_ID, "on": True}
    (aside,) = home.glob("setup-only.unread-*.json")
    assert aside.read_bytes() == raw                         # moved aside whole, never overwritten
    assert setup_only.load(home) == ({LANTERN_ID}, []) and app.do_game(LANTERN_ID)["setup_only"]["note"] == ""
    assert views.setup_only_view(None, None)["note"] == ("lag-doctor could not read the When it starts choices, so "
                                                         "Record when it starts records the game; choose again to "
                                                         "save it.")


def test_a_choices_file_holding_an_entry_left_out_is_kept_aside_when_a_choice_is_saved(tmp_path):
    home = tmp_path / "home"
    app_demo.build(home)
    app, _ = app_for(home)
    raw = json.dumps({"version": 1, "games": [RACER_ID, "C:\\Games\\x.exe"]}).encode("utf-8")
    (home / setup_only.NAME).write_bytes(raw)
    assert app.do_game(RACER_ID)["setup_only"] == dict(views.setup_only_view(True, "Steam"))      # the rest is read
    app.do_setup_only(LANTERN_ID, True)
    (aside,) = home.glob("setup-only.unread-*.json")
    assert aside.read_bytes() == raw and setup_only.load(home) == ({RACER_ID, LANTERN_ID}, [])
