"""A game's desktop icon in lag-doctor's window (lagdoctor/app/main.py): Make a desktop icon on a game's page, the game
an icon starts the app for (`lagdoctor app --play`), and a second start handing the open window its game
(main.hand_over, window.take_hand_over). The window here is a stand-in, the icons go in the test's own folder, and the
demo library (tests/app_demo.py) holds the games; tests/test_app_page.py drives the same through the real window.
"""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path

import pytest

from lagdoctor import cli
from lagdoctor.app import ICON, added, bridge, shortcuts, views
from lagdoctor.app import main as app_main
from lagdoctor.app import window as app_window
from lagdoctor.stores import Game
from lagdoctor.winapi import shelllink
from lagdoctor.winapi import webview2 as wv
from tests import app_demo, pe_build

LANTERN = next(g for g in app_demo.INSTALLED if g.title == "Lantern Drift")


class Window:
    """What the App uses of its window here: what it posts, and the work it submits (run by the test)."""

    def __init__(self, take: bool = True) -> None:
        self.posted, self.jobs, self.take = [], [], take
        self.on_hand_over = None

    def post(self, obj):
        self.posted.append(obj)
        return True

    def submit(self, work, done):
        if not self.take:
            return False
        self.jobs.append((work, done))
        return True

    def run_jobs(self):
        while self.jobs:
            work, done = self.jobs.pop(0)
            try:
                result, error = work(), None
            except BaseException as exc:  # noqa: BLE001 - handed to done, as the window's worker does
                result, error = None, exc
            done(result, error)


@pytest.fixture(scope="module")
def demo_home(tmp_path_factory) -> Path:
    home = tmp_path_factory.mktemp("shortcut-home")
    app_demo.build(home)
    return home


def make_app(home: Path, tmp_path: Path, *, installed=None, start_game=None, with_shortcuts=True):
    desk = tmp_path / "desktop"
    desk.mkdir(exist_ok=True)
    app = app_main.App(home=home, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None, log=lambda s: None,
                       play=lambda n: None, flash=lambda on: None,
                       launcher=lambda *a, **k: pytest.fail("no prompt in this test"),
                       installed=lambda: list(app_demo.INSTALLED if installed is None else installed),
                       forms_of=lambda folder: (folder,),
                       shortcuts=shortcuts.Shortcuts(desktop=lambda: str(desk), target=sys.executable)
                       if with_shortcuts else None, start_game=start_game)
    app.real_window, app.window = app.window, Window()
    return app, desk


def ids(app) -> dict[str, str]:
    return {g["name"]: g["id"] for g in app.do_library()["games"]}


def gid(game: Game) -> str:
    from lagdoctor.app import library
    return library.game_id(f"store:{game.store}:{game.id}")


# -------------------------------------------------------------------------------------- Make a desktop icon --

def test_a_store_games_page_offers_an_icon_that_is_made_on_the_desktop(demo_home, tmp_path):
    app, desk = make_app(demo_home, tmp_path)
    page = app.do_game(gid(LANTERN))
    assert page["shortcut"] == {"text": views.SHORTCUT_TEXT["play"].format(name="Lantern Drift")}
    result = app.do_make_shortcut(gid(LANTERN))
    assert isinstance(result, app_main.MakeShortcut)
    spec = result.spec
    assert spec.arguments == f"-m lagdoctor app --play {gid(LANTERN)}" and spec.target == sys.executable
    assert spec.icon == str(ICON)                       # its launcher's program is made up: not on this PC
    assert spec.description == "Starts Lantern Drift from Epic Games and records it with lag-doctor."
    app.answer(bridge.Request(kind="make_shortcut", id=7, args={"game": gid(LANTERN)}), result, None)
    assert app.window.posted == [bridge.reply(7, {"text": 'Made "Lantern Drift (lag-doctor)" on your desktop.'})]
    assert shelllink.read(desk / "Lantern Drift (lag-doctor).lnk")["arguments"] == spec.arguments
    app.answer(bridge.Request(kind="make_shortcut", id=8, args={"game": gid(LANTERN)}),
               app.do_make_shortcut(gid(LANTERN)), None)
    assert app.window.posted[-1] == bridge.reply(8, {"text": 'Made "Lantern Drift (lag-doctor)" on your desktop again.'})


def test_an_icons_picture_is_the_games_program_when_it_is_on_a_local_disk(demo_home, tmp_path):
    folder = tmp_path / "games" / "Ember Quest"
    folder.mkdir(parents=True)
    exe = folder / "ember.exe"
    exe.write_bytes(pe_build.program({"ProductName": "Ember Quest"}, [pe_build.png(32, 32)]))
    ember = Game("epic", "demo:ember:EmberQuest", "Ember Quest", str(folder), LANTERN.link, exe=str(exe))
    share = Game("epic", "demo:share:ShareGame", "Share Game", str(folder), LANTERN.link,
                 exe="\\\\server\\games\\share.exe")
    gone = Game("epic", "demo:gone:GoneGame", "Gone Game", str(folder), LANTERN.link, exe=str(folder / "gone.exe"))
    (folder / "ember.dll").write_bytes(exe.read_bytes())
    odd = Game("epic", "demo:odd:OddGame", "Odd Game", str(folder), LANTERN.link, exe=str(folder / "ember.dll"))
    app, _desk = make_app(demo_home, tmp_path, installed=[ember, share, gone, odd])
    assert app.do_make_shortcut(gid(ember)).spec.icon == added.check_program(str(exe))[0]
    assert app.do_make_shortcut(gid(share)).spec.icon == str(ICON)       # a share: never read for its picture
    assert app.do_make_shortcut(gid(gone)).spec.icon == str(ICON)        # no file there
    assert app.do_make_shortcut(gid(odd)).spec.icon == str(ICON)         # no program: added.check_program refuses it


def test_a_game_known_only_from_its_recordings_gets_no_icon(demo_home, tmp_path):
    app, desk = make_app(demo_home, tmp_path)
    star = ids(app)["starplanner"]
    assert app.do_game(star)["shortcut"] is None
    with pytest.raises(app_main.Gone, match="only for a game Steam or the Epic Games launcher lists"):
        app.do_make_shortcut(star)
    with pytest.raises(app_main.Gone):
        app.do_make_shortcut("g-" + "0" * 16)
    assert list(desk.iterdir()) == []


def test_a_window_without_shortcuts_offers_no_icon(demo_home, tmp_path):
    app, _desk = make_app(demo_home, tmp_path, with_shortcuts=False)
    assert app.do_game(gid(LANTERN))["shortcut"] is None
    with pytest.raises(app_main.Gone, match="not available"):
        app.do_make_shortcut(gid(LANTERN))


def test_an_added_games_icon_has_lag_doctor_wait_for_it(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    folder = tmp_path / "games" / "Moss Garden"
    folder.mkdir(parents=True)
    (folder / "mg.exe").write_bytes(pe_build.program({"ProductName": "Moss Garden"}))
    added.save(home, [added.Kept(exe=added.check_program(str(folder / "mg.exe"))[0], name="Moss Garden")],
               unread=False)
    app, _desk = make_app(home, tmp_path, installed=[])
    moss = ids(app)["Moss Garden"]
    assert app.do_game(moss)["shortcut"] == {"text": views.SHORTCUT_TEXT["wait"].format(name="Moss Garden")}
    spec = app.do_make_shortcut(moss).spec
    assert spec.description == "Has lag-doctor wait for Moss Garden to start, and record it."
    assert spec.icon == added.check_program(str(folder / "mg.exe"))[0]


def test_only_a_store_game_or_an_added_game_the_wait_can_take_gets_an_icon():
    # By what the tile is, not by its recordings: a game known only from them may have a folder of its own, yet its id
    # changes once a store lists it or it is added, and its icon would stop finding it.
    folder = "C:\\Games\\Ember Quest"
    assert views._shortcut(views._Game(id="g-1", name="E", installed=object())) == "play"
    assert views._shortcut(views._Game(id="g-1", name="E", added=object(), folder=folder)) == "wait"
    assert views._shortcut(views._Game(id="g-1", name="E", added=object(), folder=None)) is None   # broad: no wait
    assert views._shortcut(views._Game(id="g-1", name="E", folder=folder)) is None                 # recorded only


def test_an_added_games_icon_starts_record_when_it_starts(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    folder = tmp_path / "games" / "Moss Garden"
    folder.mkdir(parents=True)
    (folder / "mg.exe").write_bytes(pe_build.program({"ProductName": "Moss Garden"}))
    added.save(home, [added.Kept(exe=added.check_program(str(folder / "mg.exe"))[0], name="Moss Garden")],
               unread=False)
    app, _desk = make_app(home, tmp_path, installed=[])
    calls = []
    app.do_play = lambda game: calls.append(("play", game)) or {}
    app.do_wait = lambda game: calls.append(("wait", game)) or {}
    moss = ids(app)["Moss Garden"]
    app.play_from_shortcut(moss)
    assert calls == [("wait", moss)]


def test_a_file_on_the_desktop_of_the_icons_name_is_said_and_left(demo_home, tmp_path):
    app, desk = make_app(demo_home, tmp_path)
    (desk / "Lantern Drift (lag-doctor).lnk").write_bytes(b"the player's own")
    app.answer(bridge.Request(kind="make_shortcut", id=3, args={}), app.do_make_shortcut(gid(LANTERN)), None)
    [reply] = app.window.posted
    assert reply["ok"] is False and '"Lantern Drift (lag-doctor)"' in reply["error"] and "left as it is" in reply["error"]
    assert (desk / "Lantern Drift (lag-doctor).lnk").read_bytes() == b"the player's own"


def test_an_icon_windows_would_not_write_is_said_as_not_made(demo_home, tmp_path, monkeypatch):
    app, desk = make_app(demo_home, tmp_path)
    result = app.do_make_shortcut(gid(LANTERN))

    def refused(path, **fields):
        raise PermissionError(5, "Access is denied")
    monkeypatch.setattr(shelllink, "write", refused)
    app.answer(bridge.Request(kind="make_shortcut", id=4, args={}), result, None)
    assert app.window.posted == [bridge.reply(4, error="Windows could not make the icon (Access is denied).")]
    assert list(desk.iterdir()) == []


# --------------------------------------------------------------------------- the game an icon starts --

def test_an_icons_game_starts_once_when_the_page_is_ready_and_never_again_on_a_reload(demo_home, tmp_path):
    app, _desk = make_app(demo_home, tmp_path, start_game=gid(LANTERN))
    started = []
    app.start_from_shortcut = started.append
    ready = bridge.Request(kind="ready", id=0, args={})
    app.on_message(ready)
    app.on_message(ready)                               # the page loaded again (after its own crash)
    assert started == [gid(LANTERN)]


@pytest.mark.parametrize("bad", ["g-0123", "G-0123456789ABCDEF", "", None, 7])
def test_a_start_game_that_is_no_game_id_starts_nothing(demo_home, tmp_path, bad):
    app, _desk = make_app(demo_home, tmp_path, start_game=bad)
    started = []
    app.start_from_shortcut = started.append
    app.on_message(bridge.Request(kind="ready", id=0, args={}))
    assert started == [] and app.pending_game is None


def test_a_game_handed_over_waits_for_the_page_keeping_the_newest_then_starts_at_once(demo_home, tmp_path):
    app, _desk = make_app(demo_home, tmp_path)
    assert app.real_window.on_hand_over == app.take_game          # the real window hands its games here
    started = []
    app.start_from_shortcut = started.append
    assert app.take_game("g-" + "1" * 16) is True and app.take_game("g-" + "2" * 16) is True
    assert started == []                                # the page is not ready yet
    app.on_message(bridge.Request(kind="ready", id=0, args={}))
    assert started == ["g-" + "2" * 16]
    assert app.take_game("g-" + "3" * 16) is True
    assert started == ["g-" + "2" * 16, "g-" + "3" * 16]


def test_an_icon_starts_play_for_a_store_game_and_record_when_it_starts_for_an_added_one(demo_home, tmp_path):
    app, _desk = make_app(demo_home, tmp_path)
    calls = []
    app.do_play = lambda game: calls.append(("play", game)) or {"phase": "starting"}
    app.do_wait = lambda game: calls.append(("wait", game)) or {"phase": "starting"}
    assert app.play_from_shortcut(gid(LANTERN)) == {"phase": "starting"}
    with pytest.raises(app_main.Gone) as gone:
        app.play_from_shortcut(ids(app)["starplanner"])          # known only from its recordings
    assert str(gone.value) == app_main.SHORTCUT_GONE
    with pytest.raises(app_main.Gone):
        app.play_from_shortcut("g-" + "0" * 16)
    assert calls == [("play", gid(LANTERN))]


def test_what_an_icon_started_is_pushed_to_the_page_or_why_not(demo_home, tmp_path):
    app, _desk = make_app(demo_home, tmp_path)
    app.play_from_shortcut = lambda game: {"active": True, "seq": 1}
    app.start_from_shortcut(gid(LANTERN))
    app.window.run_jobs()
    assert app.window.posted == [bridge.push("shortcut", {"recording": {"active": True, "seq": 1}})]

    def gone(game):
        raise app_main.Gone(app_main.SHORTCUT_GONE)
    app.play_from_shortcut = gone
    app.start_from_shortcut(gid(LANTERN))
    app.window.run_jobs()
    assert app.window.posted[-1] == bridge.push("shortcut", {"error": app_main.SHORTCUT_GONE})

    def broke(game):
        raise RuntimeError("a bug")
    app.play_from_shortcut = broke
    app.start_from_shortcut(gid(LANTERN))
    app.window.run_jobs()
    assert app.window.posted[-1] == bridge.push("shortcut", {"error": app.generic_error})
    app.window.take = False                             # the window's queue is full
    app.start_from_shortcut(gid(LANTERN))
    assert app.window.posted[-1] == bridge.push("shortcut", {"error": app_main.SHORTCUT_BUSY})


# ------------------------------------------------------------------------- a second start's hand-off --

class Clock:
    """A clock that only moves when the hand-off pauses, and slower than asked: a deadline summed from pauses
    would outlast the wait."""

    def __init__(self) -> None:
        self.now, self.pauses = 1000.0, []

    def __call__(self) -> float:
        return self.now

    def pause(self, s: float) -> None:
        self.pauses.append(s)
        self.now += s * 3


def test_a_second_start_hands_its_game_to_the_window_and_brings_it_forward():
    clock, sent, forward, said = Clock(), [], [], []
    code = app_main.hand_over("LagDoctorApp-x", "g-" + "1" * 16, find=lambda name: 42 if name == "LagDoctorApp-x" else 0,
                              send=lambda hwnd, game: sent.append((hwnd, game)) or True,
                              forward=lambda name: forward.append(name) or True, say=said.append, clock=clock,
                              pause=clock.pause)
    assert (code, sent, forward, said, clock.pauses) == (0, [(42, "g-" + "1" * 16)], ["LagDoctorApp-x"], [], [])


def test_a_second_start_waits_for_a_window_still_starting_then_hands_it_over():
    clock, said = Clock(), []
    found = iter([0, 0, 0, 42])
    code = app_main.hand_over("c", "g-" + "1" * 16, find=lambda name: next(found), send=lambda hwnd, game: True,
                              forward=lambda name: True, say=said.append, clock=clock, pause=clock.pause)
    assert code == 0 and said == [] and clock.pauses == [app_main.HAND_OVER_POLL_S] * 3


def test_a_second_start_gives_up_by_its_deadline_and_says_so():
    clock, said, sent = Clock(), [], []
    code = app_main.hand_over("c", "g-" + "1" * 16, find=lambda name: 0, send=lambda hwnd, game: sent.append(1),
                              forward=lambda name: pytest.fail("nothing to bring forward"), say=said.append,
                              clock=clock, pause=clock.pause)
    assert code == 1 and said == [app_main.NOT_STARTED] and sent == []
    assert clock.now - 1000.0 < app_main.HAND_OVER_WAIT_S + 3 * app_main.HAND_OVER_POLL_S   # one deadline, not summed


def test_a_window_that_does_not_take_the_game_is_said_and_not_brought_forward():
    said = []
    code = app_main.hand_over("c", "g-" + "1" * 16, find=lambda name: 42, send=lambda hwnd, game: False,
                              forward=lambda name: pytest.fail("not taken: nothing to bring forward"), say=said.append)
    assert code == 1 and said == [app_main.NOT_TAKEN]


# --------------------------------------------------------------------------------- the window's side --

def _window(on_hand_over=None, log=None):
    w = app_window.AppWindow(runtime={"version": "1.0.0.0"}, create_fn=None, data_folder=Path("."), assets=Path("."),
                             icon=None, class_name="test", on_message=lambda r: None, on_failed=lambda w: None,
                             log=log if log is not None else (lambda s: None))
    w.on_hand_over = on_hand_over
    return w


def _message(number: int, data: bytes, size: int | None = None):
    buf = ctypes.create_string_buffer(data, max(1, len(data)))
    cds = wv.COPYDATASTRUCT(dwData=number, cbData=len(data) if size is None else size,
                            lpData=ctypes.cast(buf, ctypes.c_void_p) if data else None)
    return cds, buf


def test_the_window_takes_a_game_handed_over_by_its_number_and_exact_id():
    took = []
    w = _window(lambda game: took.append(game) or True)
    cds, _buf = _message(bridge.HAND_OVER, b"g-0123456789abcdef")
    assert w.on_window_message(1, wv.WM_COPYDATA, 0, ctypes.addressof(cds)) == 1
    assert took == ["g-0123456789abcdef"]


@pytest.mark.parametrize("number, data, size", [
    (bridge.HAND_OVER + 1, b"g-0123456789abcdef", None),        # another program's number
    (bridge.HAND_OVER, b"g-0123456789abcdef0", None),          # a byte too many
    (bridge.HAND_OVER, b"g-0123456789abcde", None),            # a byte short
    (bridge.HAND_OVER, b"g-0123456789ABCDEF", None),           # not an id's form
    (bridge.HAND_OVER, b"g-0123456789abcd\xff\xfe", None),     # not ASCII
    (bridge.HAND_OVER, b"", 18),                               # a length and no bytes
    (bridge.HAND_OVER, b"g-0123456789abcdef", 4096),           # a length past the bytes: never read
])
def test_the_window_refuses_anything_else_handed_over_and_reads_nothing_past_the_hand_overs_length(number, data, size):
    took = []
    w = _window(lambda game: took.append(game) or True)
    cds, _buf = _message(number, data, size)
    assert w.on_window_message(1, wv.WM_COPYDATA, 0, ctypes.addressof(cds)) == 0
    assert took == []


def test_the_window_refuses_a_hand_over_while_closing_without_a_taker_or_with_no_message():
    took = []
    w = _window(lambda game: took.append(game) or True)
    cds, _buf = _message(bridge.HAND_OVER, b"g-0123456789abcdef")
    w.closing = True
    assert w.on_window_message(1, wv.WM_COPYDATA, 0, ctypes.addressof(cds)) == 0
    w.closing = False
    assert w.on_window_message(1, wv.WM_COPYDATA, 0, 0) == 0
    assert _window(None).on_window_message(1, wv.WM_COPYDATA, 0, ctypes.addressof(cds)) == 0
    assert took == []


def test_a_taker_that_fails_refuses_the_hand_over_and_the_window_goes_on():
    logged = []

    def broke(game):
        raise RuntimeError("a bug")
    w = _window(broke, logged.append)
    cds, _buf = _message(bridge.HAND_OVER, b"g-0123456789abcdef")
    assert w.on_window_message(1, wv.WM_COPYDATA, 0, ctypes.addressof(cds)) == 0
    assert not w.fatal and w.stop_requested is False and logged and "a bug" in logged[-1]


@pytest.mark.parametrize("game", ["g-0123", "g-0123456789abcdef\n", None])
def test_a_second_start_sends_only_a_game_id(game):
    with pytest.raises(ValueError):
        bridge.hand_over_bytes(game)
    with pytest.raises(ValueError):
        app_main.send_game(0, game)


# --------------------------------------------------------------------------------------- the command --

def test_app_takes_the_game_an_icon_names_and_refuses_anything_else(monkeypatch):
    ran, said = [], []
    monkeypatch.setattr(app_main, "run", lambda play=None: ran.append(play) or 0)
    monkeypatch.setattr(app_main, "tell", said.append)
    parse = cli.build_parser().parse_args
    assert cli.cmd_app(parse(["app", "--play", "g-0123456789abcdef"])) == 0
    assert cli.cmd_app(parse(["app"])) == 0
    assert ran == ["g-0123456789abcdef", None] and said == []
    for bad in ("g-0123", "C:\\Games\\x.exe", "--x", ""):
        assert cli.cmd_app(parse(["app", f"--play={bad}"])) == 2
    assert ran == ["g-0123456789abcdef", None] and len(said) == 4 and "names no game" in said[0]

