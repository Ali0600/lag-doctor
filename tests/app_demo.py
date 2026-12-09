"""A demo library for the app's tests: made-up games recorded from synthetic LagLab captures (tests/synth.py).

The repo is public and a library shows what its owner plays (docs/LAUNCHER-PLAN.md, "Demo data only in the repo"), so
the app is tested only on these. Each session is written the way `lagdoctor watch` writes one (capture, diagnosis,
report and summary in a session folder), with fixed start times, so the library's order is known.

    uv run python -m tests.app_demo <home> [--pictures]     # build one, e.g. to look at the app on it

--pictures builds PICTURES instead, the set the README's screenshots show (no markup in its names); take them with
tests/app_harness.py and a shots folder.

INSTALLED are the made-up store games Play lists (M6), which the harness gives App in place of the stores' own files
(App's `installed`): Demo Racer's recordings ran from its install folder, so they show under it; the other two were
never recorded. Their folders need not exist, since the app reads nothing in them, and their app ids are made up.

SETUPS are setup saves (watch --setup-only, DECISIONS 2026-12-08), written by report/summary.setup on a made-up PC
(SETUP_PC): Demo Racer's, saved before either of its recordings, so it is the last of the game's rows.
"""
from __future__ import annotations

import json
import ntpath
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from lagdoctor.analysis import crop
from lagdoctor.analysis.diagnose import diagnose
from lagdoctor.capture.session import session_dir
from lagdoctor.model import Capture, F
from lagdoctor.report import html, summary
from lagdoctor.stores import Game
from lagdoctor.stores import launch as store_launch
from lagdoctor.winapi import nvapi
from tests import synth

# A name that would be markup if the page ever parsed it (and an inline handler the page's CSP would block anyway):
# the page must show it as text and make no element of it.
MARKUP_TITLE = '<img src=x onerror="window.__pwned=1"><b>Bold</b> Quest'
MARKUP_EXE = "<b>quest</b>.exe"
# A note (watch --note) that would be markup too, on the Demo Racer recording made after its fan fix: the page shows
# it as text on the game's recordings, on Results and in Compare.
MARKUP_NOTE = 'installed FrameFix <img src=x onerror="window.__pwned=1"> & <b>shadows</b> to low'
PLAIN_NOTE = "installed FrameFix, shadows to low"
# The name the window test gives a game it adds by hand (screen 6), markup too.
MARKUP_ADDED = 'Moss <b>Garden</b> <img src=x onerror="window.__pwned=1">'
# The name it is renamed to, markup as well.
MARKUP_RENAMED = 'Moss <i>Garden</i> II <img src=x onerror="window.__pwned=1">'


@dataclass(frozen=True)
class Demo:
    title: str           # the game's window title: the name a player knows
    exe: str             # its exe's file name
    mode: str            # the LagLab mode its recording copies
    when: datetime       # when the recording started
    summary: bool = True  # False: an older session, from before summaries existed
    last: bool = False    # the session `lagdoctor fix` acts on
    files: str = ""       # what its game's folder held (GAME_FILES); "": a capture from before lag-doctor looked
    note: str = ""        # the player's note (watch --note); "": none
    key_at: float | None = None   # when its start key was pressed (M5): the part analysed is KEY_WINDOW_S from it
    folder: str = ""      # its install folder under C:\Games ("": its exe sits in C:\Games itself)
    nvidia: bool = False  # its PC's made-up NVIDIA driver capped the frame rate (NVIDIA_PROFILE); False: not read


# A made-up Unreal game's folder before and after a fan fix: a drop-in DLL and an ASI plugin added, and the settings
# changed in its own menu; its Engine.ini and its exe stay the same.
_EXE = {"exe_bytes": 81_234_567, "exe_modified": "2026-10-30T09:12:44-07:00"}
_ENGINE_INI = {"path": "C:\\Users\\Demo Player\\AppData\\Local\\DemoRacer\\Saved\\Config\\Windows\\Engine.ini",
               "name": "Engine.ini", "bytes": 412, "modified": "2026-10-30T09:20:01-07:00", "sha256": "1" * 64,
               "why": None}
_SETTINGS = {"path": "C:\\Users\\Demo Player\\AppData\\Local\\DemoRacer\\Saved\\Config\\Windows\\"
                     "GameUserSettings.ini", "name": "GameUserSettings.ini", "bytes": 3_210,
             "modified": "2026-11-01T20:10:00-07:00", "sha256": "2" * 64, "why": None}
_FIX = [{"path": "C:\\Games\\Demo Racer\\DemoRacer\\Binaries\\Win64\\dxgi.dll", "name": "dxgi.dll",
         "bytes": 1_843_200, "modified": "2026-11-02T18:00:00-07:00", "sha256": "3" * 64, "why": None},
        {"path": "C:\\Games\\Demo Racer\\DemoRacer\\Binaries\\Win64\\scripts\\FrameFix.asi",
         "name": "scripts\\FrameFix.asi", "bytes": 96_256, "modified": "2026-11-02T18:00:00-07:00",
         "sha256": "4" * 64, "why": None}]


def _unreal(settings: dict) -> dict:
    return {"found": True, "project": "DemoRacer", "looked_in": ["C:\\Users\\Demo Player\\AppData\\Local\\DemoRacer"],
            "config": [_ENGINE_INI, settings], "config_more": 0, "mods": [], "mods_more": 0}


GAME_FILES = {
    "before": {**_EXE, "drop_ins": {"folder": "C:\\Games\\Demo Racer\\DemoRacer\\Binaries\\Win64", "files": [],
                                    "more": 0}, "unreal": _unreal(_SETTINGS)},
    "after": {**_EXE, "drop_ins": {"folder": "C:\\Games\\Demo Racer\\DemoRacer\\Binaries\\Win64", "files": _FIX,
                                   "more": 0},
              "unreal": _unreal(dict(_SETTINGS, bytes=3_208, modified="2026-11-03T20:55:00-07:00",
                                     sha256="5" * 64))},
}


# A made-up NVIDIA driver's settings (the inventory's nvidia_profile, capture/inventory.py): the game has no profile of
# its own, and the global profile caps every game at 60 FPS; the rest are at the driver's defaults. Both Demo Racer
# recordings ran under it, so Compare shows it on both sides and Results names no change.
NVIDIA_PROFILE = {"state": "read", "why": None, "scope": "game", "own_profile": False, "profile": None,
                  "global_profile": "Base Profile",
                  "settings": {key: ({"game": 60, "from": "global", "global": 60} if key == "max_fps" else
                                     {"game": default, "from": "default", "global": default})
                               for key, (_, default) in nvapi.SETTINGS.items()}}


DEMOS = (
    Demo("Demo Racer", "demoracer.exe", "hitch", datetime(2026, 11, 1, 20, 15, 0), files="before",
         folder="Demo Racer", nvidia=True),
    Demo("Demo Racer", "demoracer.exe", "smooth", datetime(2026, 11, 3, 21, 0, 0), files="after", note=MARKUP_NOTE,
         folder="Demo Racer", nvidia=True),
    Demo("Star Planner", "starplanner.exe", "hog", datetime(2026, 11, 2, 18, 30, 0), summary=False),
    Demo(MARKUP_TITLE, MARKUP_EXE, "hitch", datetime(2026, 11, 4, 19, 45, 0), last=True, key_at=4.0),
)


# For the README's pictures: the same steps work on it (the harness opens the game whose name holds "Quest").
PICTURES = (
    Demo("Demo Racer", "demoracer.exe", "hitch", datetime(2026, 11, 1, 20, 15, 0), files="before",
         folder="Demo Racer", nvidia=True),
    Demo("Demo Racer", "demoracer.exe", "smooth", datetime(2026, 11, 3, 21, 0, 0), files="after", note=PLAIN_NOTE,
         folder="Demo Racer", nvidia=True),
    Demo("Star Planner", "starplanner.exe", "hog", datetime(2026, 11, 2, 18, 30, 0)),
    Demo("Night Harbour", "nightharbour.exe", "pace", datetime(2026, 10, 28, 22, 10, 0)),
    Demo("Ember Quest", "emberquest.exe", "hitch-io", datetime(2026, 11, 4, 19, 45, 0), last=True, key_at=4.0),
)


# Made-up store games Play lists (App's `installed`), by store, made-up id, name and install folder.
INSTALLED = (
    Game("steam", "3999901", "Demo Racer", "C:\\Games\\Demo Racer", store_launch.steam_link("3999901")),
    Game("epic", "demo:0a1b2c3d4e:LanternDrift", "Lantern Drift", "C:\\Games\\Lantern Drift",
         store_launch.epic_link("demo", "0a1b2c3d4e", "LanternDrift")),
    Game("steam", "3999902", "Copper Coast", "C:\\Games\\Copper Coast", store_launch.steam_link("3999902")),
)
NOT_RECORDED = ("Copper Coast", "Lantern Drift")       # by name, as the Library lists them after the recorded ones


# What a made-up PC ran, as inventory.collect reads it (tests/test_app_views.py's PC_INV is of the same kind), on the
# synthetic recordings' screen: the setup saves' (watch --setup-only).
SETUP_PC = {
    "os": {"name": "Windows 11 Home", "build": 26200, "ubr": 4321, "version": "25H2"},
    "bios": {"version": "X123.45", "date": "2021-04-07"},
    "adapters": [{"luid": synth.NVIDIA_LUID, "name": "NVIDIA GeForce RTX 3070 Laptop GPU", "vendor": "nvidia",
                  "driver_version": "32.0.15.9186", "driver_date": "2026-01-20", "hags": True, "software": False},
                 {"luid": synth.INTEL_LUID, "name": "Intel(R) UHD Graphics", "vendor": "intel",
                  "driver_version": "31.0.101.5555", "driver_date": "2023-06-15", "hags": False, "software": False}],
    "displays": [{"device": r"\\.\DISPLAY1", "name": "Internal panel", "adapter_luid": synth.INTEL_LUID,
                  "internal": True, "primary": True, "width": 1920, "height": 1080, "hz": synth.REFRESH_HZ}],
    "settings": {"game_mode": True, "game_dvr": False, "hags": False, "vrr": None, "memory_integrity": True},
    "power": {"scheme_name": "Balanced", "slider": "best_performance", "personality": "balanced"},
    "lagdoctor": {"version": "0.1.0", "kind": "checkout", "commit": "0123456789abcdef0123456789abcdef01234567"},
    "errors": {},
}


@dataclass(frozen=True)
class DemoSetup:
    title: str           # the game's window title, as the folder wait found it
    exe: str             # its program's full path
    when: datetime       # when its setup was saved
    files: str = "before"     # what its game's folder held (GAME_FILES)
    nvidia: bool = True       # its made-up NVIDIA driver's settings (NVIDIA_PROFILE)


SETUPS = (DemoSetup("Demo Racer", "C:\\Games\\Demo Racer\\demoracer.exe", datetime(2026, 10, 31, 20, 0, 0)),)


def setup_summary(setup: DemoSetup) -> dict:
    """summary.json of a setup save, made as watch --setup-only makes it (report/summary.setup), on SETUP_PC."""
    game = {"exe": setup.exe, "drive": "C:", "media": "SSD", "free_gb": 210.0, "gpu_preference": None,
            "monitor_device": r"\\.\DISPLAY1", "launcher": "steam", **GAME_FILES[setup.files]}
    inventory = dict(SETUP_PC, game=game, nvidia=None,
                     nvidia_profile=json.loads(json.dumps(NVIDIA_PROFILE)) if setup.nvidia else None)
    target = {"pid": 4242, "create_time": 134_000_000_000_000_000, "name": ntpath.basename(setup.exe),
              "exe": setup.exe, "window_title": setup.title, "monitor_device": r"\\.\DISPLAY1",
              "adapter_luid": synth.INTEL_LUID, "how": "folder"}
    cap = Capture(started_at=setup.when.astimezone().isoformat(timespec="seconds"), clock_origin=0.0, duration_s=0.0,
                  target=target, sources={}, inventory=inventory, tool_version="0.1.0")
    return summary.setup(cap)


def write_setup(sessions: Path, setup: DemoSetup) -> Path:
    """A setup save's folder under `sessions`, holding only its summary.json, as watch --setup-only leaves it."""
    folder = session_dir(sessions, {"name": ntpath.basename(setup.exe)}, when=setup.when)
    (folder / summary.SUMMARY_NAME).write_text(json.dumps(setup_summary(setup), indent=1), encoding="utf-8")
    return folder


def png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """A small PNG of one colour, made here: the demo's made-up cover art (stores/art.py reads a real store's)."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    signature = bytes([137, 80, 78, 71, 13, 10, 26, 10])
    rows = (bytes([0]) + bytes(rgb) * width) * height        # filter 0, then the row's pixels
    return (signature + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


# Demo Racer's made-up cover, as a store's cache would give it (App's `covers`); the other installed games have none.
COVER = ("image/png", png(60, 90, (38, 110, 190)))


def covers(games: list) -> dict:
    """App's `covers` for the demo: Demo Racer's made-up cover, and none for the rest."""
    return {(g.store, g.id): COVER for g in games if g.title == "Demo Racer"}

KEY_WINDOW_S = 20.0      # a demo's measured window: its startup before the press and its end after are left out
LOADING_MS = 500.0       # and the loading screen before the press, which draws twice a second
LOADING_UNTIL_S = 3.5
OUTSIDE_MARK_S = 1.4     # a lag-key press during it, between whole seconds (the charts' grid)


def _loading_screen(cap) -> None:
    """Replace the frames before LOADING_UNTIL_S with a loading screen's: one LOADING_MS frame each half second, as
    many of them as a part's scale must leave out (more than one in a thousand of the recording's frames)."""
    t = cap.frames[F.T]
    keep = [i for i, x in enumerate(t) if x >= LOADING_UNTIL_S]
    first = keep[0]
    times = [0.5 * k for k in range(1, int(LOADING_UNTIL_S / 0.5))]
    # A whole-recording scale reaches the loading frames only while they are over one in a thousand of the frames: a
    # longer demo would make the page test of a part's scale pass with or without its rule.
    assert len(times) * 1000 > len(keep) + len(times), "the loading screen is too small for the scale test"
    for name, column in cap.frames.items():
        rows = [column[first]] * len(times)
        if name == F.T:
            rows = times
        elif name in (F.FRAME_MS, F.DISPLAY_MS):
            rows = [LOADING_MS] * len(times)
        cap.frames[name] = rows + [column[i] for i in keep]


def build(home: Path, demos: tuple[Demo, ...] = DEMOS, seconds: float = 30.0,
          setups: tuple[DemoSetup, ...] | None = None) -> dict[str, dict]:
    """Write each demo session under home/sessions; {session id: facts the tests check}, recordings only. A check-up
    folder (no capture) is added too: the library must leave it out. And the setup saves (`setups`; SETUPS for DEMOS,
    none for the pictures' set by default), which only the game pages list."""
    if setups is None:
        setups = SETUPS if demos is DEMOS else ()
    sessions = Path(home) / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    out = {}
    for demo in demos:
        marks = (12.0,) if demo.mode == "hitch" else ()
        if demo.key_at is not None:      # and a press in its startup, which the part leaves out: drawn dashed
            marks = (OUTSIDE_MARK_S,) + marks
        s = synth.laglab(demo.mode, duration_s=seconds, marks=marks)
        cap = s.cap
        exe = f"C:\\Games\\{demo.folder}\\{demo.exe}" if demo.folder else f"C:\\Games\\{demo.exe}"
        cap.target = dict(cap.target, name=demo.exe, exe=exe, window_title=demo.title)
        cap.started_at = demo.when.astimezone().isoformat(timespec="seconds")
        cap.tool_version = "0.1.0"
        if demo.files:
            cap.inventory = dict(cap.inventory, game=dict(cap.inventory["game"], **GAME_FILES[demo.files]))
        if demo.nvidia:
            cap.inventory = dict(cap.inventory, nvidia_profile=json.loads(json.dumps(NVIDIA_PROFILE)))
        cap.note = demo.note or None
        if demo.key_at is not None:      # as watch keeps the press, and analyses the part it measured
            cap.start_key = {"key": "ctrl+alt+s", "registered": True, "window_s": KEY_WINDOW_S, "at": demo.key_at}
            _loading_screen(cap)
        folder = session_dir(sessions, cap.target, when=demo.when)
        cap_path = folder / "capture.ldcap.json.gz"
        cap.save(cap_path)
        span, _ = crop.key_part(cap)
        d = diagnose(cap if span is None else crop.crop(cap, *span, how="key"))
        (folder / "diagnosis.json").write_text(json.dumps(d.to_json(), indent=1), encoding="utf-8")
        html.write(d, cap, folder / "report.html", capture_path=cap_path)
        if demo.summary:
            (folder / summary.SUMMARY_NAME).write_text(json.dumps(summary.build(d, cap, "watch"), indent=1),
                                                       encoding="utf-8")
        if demo.last:
            (Path(home) / "last-session.txt").write_text(str(folder.resolve()), encoding="utf-8")
        from lagdoctor.analysis.frames import main_chain
        out[folder.name] = {"demo": demo, "frames": len(main_chain(cap)["t"]), "events": len(d.events),
                            "lag_type": d.lag_type}
    checkup = session_dir(sessions, {"name": "check-up"}, when=datetime(2026, 11, 5, 9, 0, 0))
    (checkup / "diagnosis.json").write_text(json.dumps({"lag_type": "unknown", "headline": "check-up"}),
                                            encoding="utf-8")
    for setup in setups:
        write_setup(sessions, setup)
    return out


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2) or (len(argv) == 2 and argv[1] != "--pictures"):
        print("usage: python -m tests.app_demo <home folder> [--pictures]", file=sys.stderr)
        return 2
    for sid, facts in build(Path(argv[0]), PICTURES if len(argv) == 2 else DEMOS).items():
        print(sid, facts["lag_type"], facts["frames"], "frames")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
