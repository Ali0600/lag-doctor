"""A game's setup saved when it starts, without a recording, in lag-doctor's window (DECISIONS 2026-12-08): its "When
it starts" choice (App.do_setup_only, app/setup_only.py), the recorder Play and Record when it starts then start
(recording.setup_argv, App(setup_recorder=)), a desktop icon following the choice, the running screen's words, and a
save's own page (App.do_setup). The window is a stand-in and the recorder a Python that does nothing (or
tests/fake_recorder.py); no prompt is raised, and the demo library (tests/app_demo.py) holds the games.
"""
from __future__ import annotations

import json
import types

import pytest

from lagdoctor import cli, control
from lagdoctor.app import added, library, recording, setup_only, views
from lagdoctor.app import main as app_main
from tests import app_demo, fake_recorder, pe_build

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
    nothing, and whose prompt fails the test."""
    asked = []
    app = app_main.App(home=home, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None, log=lambda s: None,
                       play=lambda n: None, flash=lambda on: None,
                       launcher=lambda *a, **k: pytest.fail("a setup save raised a prompt"),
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


@pytest.mark.parametrize("reason, title", [("no_game", "The game did not start"), ("game_running", "Not recorded"),
                                           ("failed", "Not recorded"), ("cancelled", "Cancelled")])
def test_a_setup_save_that_failed_is_said_in_plays_words(reason, title):
    state = recording.RecordingState(play=dict(SETUP_PLAY))
    for i, m in enumerate(SETUP_RUN[:3] + [{"t": "done", "reason": reason, "code": 2, "session": None}]):
        state.apply(m, 100.0 + i)
    v = views.recording_view(state, 200.0, "ctrl+alt+l")
    assert v["title"] == title and v["session"] is None and v["ok"] is False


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
    assert app.do_setup(session)["since"] == {"text": views.SINCE_FIRST, "changes": []}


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
