"""What each screen shows (docs/LAUNCHER-PLAN.md, screens 1 to 7), built from sessions on disk.

Each view is a plain dict of text and numbers, ready for JSON: the page only lays it out. Text from a capture or the
PC (a game's window title, a process name, evidence) stays text here, and the page puts it on screen with
textContent, never as markup (tests/test_app_page.py). Numbers a damaged file holds read as missing (charts.number).
Pure functions apart from library_view's and game_view's reads of small files; the window calls them from worker
threads.
"""
from __future__ import annotations

import array
import math
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from lagdoctor.analysis import crop
from lagdoctor.analysis.window import window as cut_window
from lagdoctor.app import bridge
from lagdoctor.app.library import (ADDED_BY_YOU, STORE_NAMES, AddedGame, Entry, Installed, RecordedGame, joined,
                                   read_diagnosis, shared_roots, wait_folders)
from lagdoctor.app.library import _broad, _sort_key
from lagdoctor.stores.exe import file_name as exe_file_name
from lagdoctor.capture import session as sess
from lagdoctor.fixes import flow
from lagdoctor.fixes.base import is_gone
from lagdoctor.model import C, Capture, Diagnosis, G, N, S, clean_note
from lagdoctor.report import html, labels
from lagdoctor.report.charts import fmt_elapsed, number
from lagdoctor.report.summary import CHECKED, NOT_UNREAL, NV_SETTINGS_KEY, PC_KEY, headroom_fields
from lagdoctor.winapi import nvapi

MAX_EVENTS = 1000                     # lag moments listed on Results (worst first are never cut: see results_view)
MAX_FRAMES = 4_000_000                # frames handed to the page's chart (64 MB of doubles)
MOMENT_PAD_S = 5.0                    # seconds shown either side of a lag moment
MOMENT_MAX_S = 120.0                  # longest span a moment shows
TOP_PROGRAMS = 5
RECENT = 6

LAST_ONLY_FIX = ("A fix here without Apply is applied from your last recording only: it names something as this PC was "
                 "then (a program that was running, or a screen by the name Windows gave it), which may be another one "
                 "by now.")

# Charts on Results besides frame times: (id, title, unit, [columns], source the columns come from).
CHARTS = (
    ("cpu_gpu", "CPU and GPU load", "%", (S.GAME_GPU_PCT, S.GAME_TOP_THREAD_PCT, S.CPU_TOTAL_PCT, S.GPU_OTHER_PCT),
     "system"),
    ("nv_clock", "NVIDIA GPU clock", "MHz", (G.CLOCK_MHZ, G.CLOCK_MAX_MHZ), "gpu"),
    ("nv_temp", "NVIDIA GPU temperature", "°C", (G.TEMP_C,), "gpu"),
    ("nv_slow", "NVIDIA GPU held back", "%", (G.THROTTLE_PCT, G.POWER_CAP_PCT), "gpu"),
    ("fans", "Fan speeds", "RPM", (C.CPU_FAN_RPM, C.GPU_FAN_RPM, C.MID_FAN_RPM), "fans"),
    ("ping", "Ping", "ms", (N.GW_RTT_MS, N.INET_RTT_MS, N.SERVER_RTT_MS), "network"),
)
# Around a lag moment: what moved, by source.
MOMENT_CHARTS = (
    ("cpu", "CPU", "%", (S.CPU_TOTAL_PCT, S.CPU_MAX_CORE_PCT, S.GAME_TOP_THREAD_PCT), "system"),
    ("gpu", "GPU", "%", (S.GAME_GPU_PCT, S.GPU_OTHER_PCT), "system"),
    ("disk", "Disk", "%", (S.DISK_BUSY_PCT,), "system"),
    ("ping", "Network", "ms", (N.GW_RTT_MS, N.INET_RTT_MS, N.SERVER_RTT_MS), "network"),
)


# ------------------------------------------------------------------------------------------------- helpers --

def when_text(dt: datetime | None) -> str:
    """'8 Nov 2026, 14:32': a session's start, in its own time zone."""
    if dt is None:
        return "-"
    return f"{dt.day} {dt:%b %Y, %H:%M}"


def fmt(v: Any, pattern: str = "{:.0f}", suffix: str = "") -> str:
    n = number(v)
    return "-" if n is None else pattern.format(n) + suffix


def _dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


def lag_text(key: Any) -> str:
    return labels.LAG_TYPES.get(key, "Not analysed") if isinstance(key, str) else "Not analysed"


def tile(name: str, game_id: str | None = None, art: frozenset | set = frozenset(),
         icons: frozenset | set = frozenset()) -> dict[str, Any]:
    """A cover tile: the game's initials on a colour from its name, and with "art" where its picture is (the art
    host's URL for the game, when the app holds a cover from its store's cache or the icon of an added game's program:
    `art`, the ids it holds), which the page shows over the initials once it has loaded: a cover fills the tile, an
    icon (`icons`, the ids whose picture is one) sits in its middle on the colour. No art is downloaded."""
    words = [w for w in "".join(ch if ch.isalnum() else " " for ch in name).split() if w]
    initials = "".join(w[0] for w in words[:2]).upper() or "?"
    hue = sum(ord(ch) * (i + 1) for i, ch in enumerate(name)) % 360
    shown = game_id is not None and game_id in art
    return {"initials": initials, "hue": hue, "art": bridge.art_url(game_id) if shown else None,
            "icon": shown and game_id in icons}


def numbers(entry: Entry) -> dict[str, Any]:
    """A session's headline numbers: from its summary, else (an older session) from its diagnosis.json. The bound and
    headroom keys (summary.headroom_fields) are None in a summary from before them."""
    s = entry.summary
    if s is not None:
        out = {k: s.get(k) for k in ("lag_type", "headline", "avg_fps", "low1_fps", "stutters_per_min",
                                     "worst_frame_ms", "top_cause", "duration_s", "frames_source", "refresh_hz",
                                     "power_plan", "power_mode", "frames_measured")}
        out.update(headroom_fields(s))
        return out
    d = read_diagnosis(entry) or {}
    stats = _dict(d.get("stats"))
    findings = _list(d.get("findings"))
    top = findings[0].get("cause") if findings and isinstance(findings[0], dict) else None
    return {"lag_type": d.get("lag_type") if isinstance(d.get("lag_type"), str) else None,
            "headline": d.get("headline") if isinstance(d.get("headline"), str) else None,
            "avg_fps": number(stats.get("avg_fps")), "low1_fps": number(stats.get("low1_fps")),
            "stutters_per_min": number(stats.get("stutters_per_min")),
            "worst_frame_ms": number(stats.get("worst_frame_ms")), "top_cause": top if isinstance(top, str) else None,
            "duration_s": number(stats.get("duration_s")),
            "frames_source": stats.get("frames_source") if isinstance(stats.get("frames_source"), str) else None,
            "refresh_hz": number(stats.get("refresh_hz")), "power_plan": None, "power_mode": None,
            "frames_measured": None, **headroom_fields(stats)}


def _session_row(entry: Entry, last_id: str | None) -> dict[str, Any]:
    n = numbers(entry)
    return {"id": entry.id, "when": when_text(entry.started), "length": fmt_elapsed(n["duration_s"]),
            "lag_type": lag_text(n["lag_type"]), "lag_key": n["lag_type"] or "unknown",
            "avg_fps": fmt(n["avg_fps"]), "low1_fps": fmt(n["low1_fps"]),
            "stutters_per_min": fmt(n["stutters_per_min"], "{:.1f}"),
            "top_cause": labels.cause_text(n["top_cause"]) if n["top_cause"] else "nothing stood out",
            "note": (entry.summary or {}).get("note") or "", "is_last": entry.id == last_id, "setup": False}


SETUP_SAVED = "Setup saved"           # a setup save (watch --setup-only) where a recording shows its verdict


def _save_row(entry: Entry) -> dict[str, Any]:
    """A setup save among a game's recordings: when it was saved, and no figure, since nothing was recorded."""
    s = entry.summary or {}
    return {"id": entry.id, "when": when_text(entry.started), "length": "-", "lag_type": SETUP_SAVED,
            "lag_key": "setup", "avg_fps": "-", "low1_fps": "-", "stutters_per_min": "-", "top_cause": "-",
            "note": s.get("note") or "", "is_last": False, "setup": True}


# ------------------------------------------------------------------------------------------------ library --

@dataclass
class _Game:
    """One tile of the Library: an installed store game (`installed`), a game added by hand (`added`), or a recorded
    game neither lists, each with its recordings, newest first, and its setup saves. `folder`: the folder Record when it
    starts waits on (an added game's, or a recorded game's from library.wait_folders); None when there is none."""
    id: str
    name: str
    installed: Installed | None = None
    added: AddedGame | None = None
    recs: list[Entry] = field(default_factory=list)
    saves: list[Entry] = field(default_factory=list)       # its setup saves (watch --setup-only), newest first
    folder: str | None = None
    broad: bool = False         # an added game whose folder holds another listed game's, or is a shared root

    @property
    def kept(self) -> list[Entry]:
        """Its recordings and setup saves together, newest first, as the library lists sessions."""
        return sorted(self.recs + self.saves, key=_sort_key, reverse=True)

    @property
    def key(self) -> str:
        holder = self.installed or self.added
        return holder.key if holder is not None else self.id

    @property
    def store(self) -> str:
        if self.installed is not None:
            return self.installed.store_name
        return ADDED_BY_YOU if self.added is not None else ""


def _store_of(entry: Entry | None) -> str:
    """The store an entry's summary names (its launcher, as the store's name), or "" when it names none."""
    return STORE_NAMES.get(((entry.summary if entry is not None else None) or {}).get("launcher") or "", "")


def _newest_exe(recs: list[Entry]) -> str | None:
    """The program of the newest recording that names one (summary.json's exe)."""
    for e in recs:
        exe = (e.summary or {}).get("exe")
        if isinstance(exe, str):
            return exe
    return None


def _games(entries: list[Entry], games: list[Installed] | tuple = (), added: list[AddedGame] | tuple = (),
           roots: list[str] | None = None) -> list[_Game]:
    """Every game the Library shows: those with recordings first, by their newest recording, then the installed and
    added ones not recorded yet, by name. A recording that ran from an installed or added game's folder shows under
    that game (library.joined); the others under their recorded game (their exe's stem), which waits on its own
    folder when it has one (library.wait_folders). `added`: the added games the Library lists (library.listed_added).
    A setup save shows under the game its recording would, and leaves the tiles' order and counts to the recordings: a
    game known only from its saves is listed with the games not recorded yet."""
    joins = joined(entries, list(games), roots, added=list(added))
    broad = _broad(list(games) + list(added), shared_roots() if roots is None else roots)
    out: dict[str, _Game] = {}
    for e in entries:                                         # entries come newest first, and so do each game's
        if not e.is_recording:
            continue
        g = joins.get(e.id)
        if isinstance(g, AddedGame):
            tile = out.setdefault(g.game_id, _Game(id=g.game_id, name=g.name, added=g, folder=g.folder))
        elif g is not None:
            tile = out.setdefault(g.game_id, _Game(id=g.game_id, name=g.game.title, installed=g))
        else:
            tile = out.setdefault(e.game_id, _Game(id=e.game_id, name=e.game))
        tile.recs.append(e)
    recorded = {}
    for tile in out.values():
        exe = _newest_exe(tile.recs) if tile.installed is None and tile.added is None else None
        if exe is not None:
            recorded[tile.id] = exe
    for gid, folder in wait_folders(recorded, list(games) + list(added), roots).items():
        out[gid].folder = folder
    rest = [_Game(id=g.game_id, name=g.game.title, installed=g) for g in games if g.game_id not in out]
    rest += [_Game(id=a.game_id, name=a.name, added=a, folder=a.folder) for a in added if a.game_id not in out]
    tiles = {tile.id: tile for tile in list(out.values()) + rest}
    for e in entries:                                         # newest first, as each game's recordings
        if not e.is_setup:
            continue
        g = joins.get(e.id)
        gid = g.game_id if g is not None else e.game_id
        if gid not in tiles:                                  # a game no store lists, nobody added and none recorded
            tiles[gid] = _Game(id=gid, name=e.game)
            rest.append(tiles[gid])
        tiles[gid].saves.append(e)
    rest.sort(key=lambda g: (g.name.casefold(), g.key))
    for tile in list(out.values()) + rest:
        if tile.added is not None and tile.added.key in broad:    # the wait could not tell its game from another
            tile.folder, tile.broad = None, True
    return list(out.values()) + rest


def icon_programs(entries: list[Entry], games: list[Installed] | tuple = (),
                  added: list[AddedGame] | tuple = ()) -> dict[str, list[str]]:
    """{game id: the programs its tile's icon may come from, the first that has one}: an added game's own program, an
    installed game's as its store names it (Epic's), then the program of its newest recording that names one. The app
    reads them only for a game whose tile holds no cover (App.read_icons)."""
    from lagdoctor.capture import target
    out: dict[str, list[str]] = {}
    for g in _games(entries, games, added):
        own = g.added.exe if g.added is not None else getattr(g.installed.game, "exe", None) if g.installed else None
        found = []
        for exe in (own, _newest_exe(g.recs)):
            if isinstance(exe, str) and all(target.fold_path(exe) != target.fold_path(f) for f in found):
                found.append(exe)
        if found:
            out[g.id] = found
    return out


def recorded_games(entries: list[Entry], games: list[Installed] | tuple = (),
                   added: list[AddedGame] | tuple = ()) -> list[RecordedGame]:
    """The recorded games no store lists and nobody added, each with the folder of its newest recording's program
    (when it names one that added.check_program takes), for Add a game's clash."""
    from lagdoctor.app import added as added_mod
    out = []
    for g in _games(entries, games, added):
        exe = _newest_exe(g.recs) if g.installed is None and g.added is None else None
        if exe is None:
            continue
        try:
            _exe, folder = added_mod.check_program(exe)
        except ValueError:
            continue
        out.append(RecordedGame(game_id=g.id, name=g.name, folder=folder))
    return out


def library_view(entries: list[Entry], readiness: dict[str, Any], games: list[Installed] | tuple = (),
                 art: frozenset | set = frozenset(), added: list[AddedGame] | tuple = (),
                 icons: frozenset | set = frozenset()) -> dict[str, Any]:
    """Screen 1: a tile per game (each installed store game, each game added by hand, and each recorded game no store
    lists), those with recordings first, newest recording first, and the readiness strip; `art`: the game ids whose
    cover or icon the app holds, `icons` those of them that are a program's icon."""
    out = []
    for g in _games(entries, games, added):
        latest = g.recs[0] if g.recs else None
        n = numbers(latest) if latest is not None else {"lag_type": None, "avg_fps": None}
        out.append({"id": g.id, "name": g.name, "exe_name": latest.exe_name if latest is not None else
                    (exe_file_name(g.added.exe) if g.added is not None else g.saves[0].exe_name if g.saves else None),
                    "store": g.store or (_store_of(g.saves[0]) if g.saves else ""),
                    "installed": g.installed is not None or g.added is not None,
                    "added": g.added is not None, "recordings": len(g.recs),
                    "last": when_text(latest.started) if latest is not None else "",
                    "lag_type": lag_text(n["lag_type"]) if latest is not None else "Not recorded yet",
                    "lag_key": n["lag_type"] or "unknown", "avg_fps": fmt(n["avg_fps"]),
                    "tile": tile(g.name, g.id, art, icons)})
    return {"games": out, "recent": [g["id"] for g in out if g["recordings"]][:RECENT],
            "recordings": sum(g["recordings"] for g in out), "installed": sum(g["installed"] for g in out),
            "readiness": readiness}


def _found(entries: list[Entry], game_id: str, games: list[Installed] | tuple = (),
           added: list[AddedGame] | tuple = ()) -> _Game | None:
    return next((g for g in _games(entries, games, added) if g.id == game_id), None)


def game_entries(entries: list[Entry], game_id: str, games: list[Installed] | tuple = (),
                 added: list[AddedGame] | tuple = ()) -> list[Entry]:
    """The recordings and setup saves of the game the page names by `game_id`, newest first (what Delete may take)."""
    found = _found(entries, game_id, games, added)
    return found.kept if found is not None else []


def installed_of(entries: list[Entry], game_id: str, games: list[Installed] | tuple = (),
                 added: list[AddedGame] | tuple = ()) -> Installed | None:
    """The installed store game the page names by `game_id`, or None (an added game, a recorded game no store lists,
    or no game)."""
    found = _found(entries, game_id, games, added)
    return found.installed if found is not None else None


def wait_of(entries: list[Entry], game_id: str, games: list[Installed] | tuple = (),
            added: list[AddedGame] | tuple = ()) -> tuple[str, str] | None:
    """(the name, the folder) Record when it starts waits on for the game the page names by `game_id`: an added game,
    or a recorded game no store lists with a folder of its own; None for a store game (it has Play) or one with no
    folder."""
    found = _found(entries, game_id, games, added)
    if found is None or found.folder is None:                # a store game's tile has none: it has Play
        return None
    return found.name, found.folder


def _shortcut(found: _Game) -> str | None:
    """What a game's desktop icon starts (app/shortcuts.py): "play" for an installed store game, "wait" for an added
    game Record when it starts can wait for; None for a game known only from its recordings, whose id changes once a
    store lists it or it is added."""
    if found.installed is not None:
        return "play"
    if found.added is not None and found.folder is not None:
        return "wait"
    return None


def shortcut_of(entries: list[Entry], game_id: str, games: list[Installed] | tuple = (),
                added: list[AddedGame] | tuple = ()) -> tuple[str, str, str] | None:
    """(the name, "play" or "wait", the store's name) of the game the page names by `game_id` when it can have a
    desktop icon (_shortcut), else None."""
    found = _found(entries, game_id, games, added)
    how = _shortcut(found) if found is not None else None
    if how is None:
        return None
    return found.name, how, found.installed.store_name if found.installed is not None else ""


SHORTCUT_TEXT = {
    "play": "Double-click it to start {name} as Play does here, without opening lag-doctor first.",
    "wait": ("Double-click it to have lag-doctor wait for {name}, without opening lag-doctor first; then start the "
             "game the way you usually do."),
}
SHORTCUT_MADE = "Made {file} on your desktop."
SHORTCUT_REMADE = "Made {file} on your desktop again."


def shortcut_made_view(file_name: str, replaced: bool) -> dict[str, Any]:
    """What the game's page says once its desktop icon is made."""
    name = file_name[:-4] if file_name.casefold().endswith(".lnk") else file_name
    return {"text": (SHORTCUT_REMADE if replaced else SHORTCUT_MADE).format(file=f'"{name}"')}


PLAY_NOTE = ("lag-doctor could not match this game to one Steam or the Epic Games launcher lists as installed, or to a "
             "folder of its own, so it cannot record it from its start. To record it again, start the game, then "
             "press Record the game that's running in the Library; or add its program there with Add a game, and "
             "lag-doctor waits for it to start.")
# The same, for a game never recorded, known only from its setup saves.
PLAY_NOTE_SAVES = ("lag-doctor could not match this game to one Steam or the Epic Games launcher lists as installed, or "
                   "to a folder of its own, so it cannot start it or wait for it. To record it, start the game, then "
                   "press Record the game that's running in the Library; or add its program there with Add a game, and "
                   "lag-doctor waits for it to start.")
ADDED_BROAD_NOTE = ("lag-doctor cannot wait for this game by its folder, {folder}: that folder holds another game's "
                    "folder too, or many programs, so the wait could not tell them apart. Remove it from the Library "
                    "and add the game's own program, in a folder of its own.")
WAIT_TEXT = ("Press it, then start the game yourself once lag-doctor says to, the way you usually do: lag-doctor "
             "waits for a program from its folder to start and draw, for up to {wait}, and records it from its start "
             "without touching it.")


# A game's "When it starts" choice (app/setup_only.py, DECISIONS 2026-12-08): record it, as before, or save its setup only.
SETUP_ONLY_CHOICES = [["record", "Record it"], ["setup", "Save the setup only"]]
SETUP_ONLY_PLAY = ("Once the game runs, lag-doctor saves this PC's setup and records nothing: its drivers, Windows, the "
                   "power plan and mode, the screen's refresh rate and the game's own files. The save shows with the "
                   "game's recordings, and its page says what changed since the one before. lag-doctor has {store} "
                   "start the game, and waits for it without touching it.")
SETUP_ONLY_WAIT = ("Press it, then start the game yourself once lag-doctor says to, the way you usually do: once a program "
                   "from its folder has started and drawn, within {wait}, lag-doctor saves this PC's setup (its "
                   "drivers, Windows, the power plan and mode, the screen's refresh rate and the game's own files) and "
                   "records nothing. The save shows with the game's recordings.")
SETUP_ONLY_WAIT_LABEL = "Save the setup when it starts"
SETUP_ONLY_UNREAD = ("lag-doctor could not read the When it starts choices, so {button} records the game; choose again to "
                     "save it.")


def setup_only_view(on: bool | None, store: str | None) -> dict[str, Any]:
    """A game's "When it starts" picker, under Play (`store`, its store's name) or Record when it starts (`store`
    None): the two choices, the one the game has (`on`: save the setup only; None when the choices could not be read,
    setup_only.load, which `note` says: the game is recorded then), and the words its card shows when the setup is
    saved (`text`), with the wait's button's label then (`label`; None under Play, whose label stays)."""
    wait = store is None
    return {"on": bool(on), "choices": SETUP_ONLY_CHOICES,
            "note": SETUP_ONLY_UNREAD.format(button="Record when it starts" if wait else "Play") if on is None else "",
            "text": SETUP_ONLY_WAIT.format(wait=_length_words(PLAY_WAIT_S)) if wait else
            SETUP_ONLY_PLAY.format(store=store or "the game's store"),
            "label": SETUP_ONLY_WAIT_LABEL if wait else None}


# The same on the running screen, where a desktop icon's start goes without the game's page.
SETUP_ONLY_UNREAD_RUNNING = ("lag-doctor could not read the When it starts choices, so it is recording this game. If it "
                             "was set to save the setup only, choose that again on the game's page.")
NO_RECORDINGS = "No recordings of this game yet."
NO_RECORDINGS_SAVES = "No recordings of this game yet; its setup saves are below."
# Its way to start one, by the button offered and the game's "When it starts" choice: the first two as they always read.
NO_RECORDINGS_PRESS = {
    ("play", "record"): " Press Play with lag-doctor: once the recording is analysed, it appears here.",
    ("wait", "record"): " Press Record when it starts: once the recording is analysed, it appears here.",
    ("play", "setup"): " Press Play with lag-doctor: once the game runs, its setup is saved and listed here.",
    ("wait", "setup"): " Press Save the setup when it starts: once the game runs, its setup is saved and listed here.",
}


def no_recordings(saves: bool, how: str | None) -> dict[str, str]:
    """The game page's line for a game with no recording, by its "When it starts" choice ({"record": ..., "setup":
    ...}, which the page shows as the choice is): its setup saves listed below (`saves`), else the button that makes
    one (`how`, "play" or "wait"), or nothing to press when neither is offered."""
    if saves or how is None:
        text = NO_RECORDINGS_SAVES if saves else NO_RECORDINGS
        return {"record": text, "setup": text}
    return {choice: NO_RECORDINGS + NO_RECORDINGS_PRESS[(how, choice)] for choice in ("record", "setup")}


def play_words(start_key: str | None, window_s: float, lag_key: str) -> str:
    """What Play measures, under its button: from the start key's press for its window, and the lag key."""
    lag = f" Press {lag_key.title()} the moment it lags."
    if start_key is None:
        return f"lag-doctor records {_length_words(window_s)} from the moment the game draws." + lag
    return (f"Once you are in the game, press {start_key.title()}: lag-doctor measures the {_length_words(window_s)} "
            f"after it, so the startup, menus and loading are not counted." + lag)


def game_view(entries: list[Entry], game_id: str, last_id: str | None, games: list[Installed] | tuple = (),
              play: str = "", art: frozenset | set = frozenset(), added: list[AddedGame] | tuple = (),
              icons: frozenset | set = frozenset()) -> dict[str, Any] | None:
    """Screen 2: the game, its last recording's summary on top, every recording of it, and for an installed store game
    its Play button with what it measures (`play`, play_words'); for an added game, or a recorded one no store lists
    with a folder of its own, Record when it starts (the folder wait) instead, and for an added game the way to remove
    it. Its setup saves are listed with its recordings, newest first; the summary on top is the last recording's. None
    for an id the listing does not have."""
    found = _found(entries, game_id, games, added)
    if found is None:
        return None
    latest = found.recs[0] if found.recs else None
    newest = latest or (found.saves[0] if found.saves else None)      # a game known only from its setup saves
    last = None
    if latest is not None:
        n = numbers(latest)
        last = {"session": latest.id, "when": when_text(latest.started), "lag_type": lag_text(n["lag_type"]),
                "lag_key": n["lag_type"] or "unknown", "headline": n["headline"] or "",
                "tiles": [["Average FPS", fmt(n["avg_fps"])], ["1% low FPS", fmt(n["low1_fps"])],
                          ["Stutters / min", fmt(n["stutters_per_min"], "{:.1f}")],
                          ["Top cause", labels.cause_text(n["top_cause"]) if n["top_cause"] else "-"]]}
    store = found.store or _store_of(newest)
    wait = None
    if found.folder is not None:                             # a store game's tile has none: it has Play
        wait = {"folder": found.folder, "text": WAIT_TEXT.format(wait=_length_words(PLAY_WAIT_S)) + " " + play}
    exe_name = latest.exe_name if latest is not None else (exe_file_name(found.added.exe) if found.added else
                                                           newest.exe_name if newest is not None else None)
    how = _shortcut(found)
    return {"id": game_id, "name": found.name, "exe_name": exe_name,
            "shortcut": {"text": SHORTCUT_TEXT[how].format(name=found.name)} if how is not None else None,
            "store": store, "tile": tile(found.name, game_id, art, icons), "last": last,
            "sessions": [_session_row(e, last_id) if e.is_recording else _save_row(e) for e in found.kept],
            "play": {"store": found.installed.store_name, "text": play} if found.installed is not None else None,
            "wait": wait, "added": found.added is not None,
            "play_note": "" if found.installed is not None or wait is not None else
            ADDED_BROAD_NOTE.format(folder=found.added.folder) if found.broad else
            PLAY_NOTE if found.recs or not found.saves else PLAY_NOTE_SAVES,
            "no_recordings": None if latest is not None else no_recordings(
                bool(found.saves), "play" if found.installed is not None else "wait" if wait is not None else None)}


# ------------------------------------------------------------------------------------------------ add a game --

ADD_TEXT = ("lag-doctor never starts a program itself. On this game's page, Record when it starts waits for a program "
            "from this folder to start and draw, and records it from its start; its recordings show there.")
NAMED_BY_FILE = "This program names no game, so it shows by its file's name. Change it if you like."
CLASH_WORDS = {
    "same": "{name} is in the Library already.",
    "store": "This program is {name}'s, which {store} lists: it is in the Library already, with Play.",
    "added": ("This program's folder is {name}'s, which is in the Library already: lag-doctor tells games apart by "
              "their folders."),
    "holds": ("This program's folder holds {name}'s folder too, so lag-doctor could not tell the two games apart while "
              "it waits. Choose the game's own program, in a folder of its own."),
}


def draft_view(token: str, name: str, exe: str, folder: str, game_id: str, named_by_file: bool,
               art: frozenset | set = frozenset(), icons: frozenset | set = frozenset()) -> dict[str, Any]:
    """Screen 6: the program the player chose, before it is added: the name it will show by (which the player may
    change), its file, its folder, and its icon where it has one. `token` names this choice for add_game."""
    return {"draft": token, "name": name, "exe": exe, "exe_name": exe_file_name(exe), "folder": folder,
            "tile": tile(name, game_id, art, icons), "text": ADD_TEXT,
            "note": NAMED_BY_FILE if named_by_file else ""}


def clash_view(how: str, game: Any) -> dict[str, Any]:
    """What the page says when the program the player chose is a game the Library has (`existing`: its id, whose page
    it offers) or one it could not tell apart from another (existing None)."""
    name = game.game.title if isinstance(game, Installed) else game.name
    store = game.store_name if isinstance(game, Installed) else ""
    return {"existing": game.game_id if how != "holds" else None,
            "why": CLASH_WORDS[how].format(name=name, store=store or "its store")}


# ------------------------------------------------------------------------------------------- deleting them --

DELETED = ("{n} recordings were deleted. Unless Windows asked to delete them for good, they are in the Recycle Bin, "
           "where Windows can put them back.")
DELETED_ONE = ("The recording was deleted. Unless Windows asked to delete it for good, it is in the Recycle Bin, where "
               "Windows can put it back.")
NOT_DELETED = "The recording of {when} was not deleted: {why}."
# The same where setup saves (watch --setup-only) are among them: counted by kind.
DELETED_SAVE_ONE = ("The setup save was deleted. Unless Windows asked to delete it for good, it is in the Recycle Bin, "
                    "where Windows can put it back.")
DELETED_KINDS = ("{what} were deleted. Unless Windows asked to delete them for good, they are in the Recycle Bin, where "
                 "Windows can put them back.")
NOT_DELETED_SAVE = "The setup save of {when} was not deleted: {why}."


def _counted(n: int, one: str) -> str:
    return f"{n} {one}" + ("" if n == 1 else "s")


def deleted_view(done: int, failed: list[tuple[Entry, str]], listed: bool, saves: int = 0) -> dict[str, Any]:
    """What the page says once recordings were deleted (`done` of them handed to the Recycle Bin, `saves` of those
    setup saves, `failed` with why not, each by its start, else its folder's name), and whether their game is still in
    the Library (`listed`: a recorded game no store lists and nobody added leaves it with its last recording). A
    folder Windows asked to delete for good, and the player let it, is gone too, and lag-doctor cannot tell it from one
    recycled. Recordings alone are said as they always were; setup saves among them are counted apart."""
    if not done:
        said = []
    elif not saves:
        said = [DELETED_ONE if done == 1 else DELETED.format(n=done)]
    elif done == 1:
        said = [DELETED_SAVE_ONE]
    else:
        what = [_counted(done - saves, "recording")] if done > saves else []
        said = [DELETED_KINDS.format(what=" and ".join(what + [_counted(saves, "setup save")]))]
    said += [(NOT_DELETED_SAVE if e.is_setup else NOT_DELETED).format(when=when_text(e.started) if e.started else e.id,
                                                                       why=why) for e, why in failed]
    return {"text": " ".join(said), "deleted": done, "listed": listed}


# ------------------------------------------------------------------------------------- Apply and Undo (fixes) --

NOT_LAST = ("A newer recording was made since this one, and this fix is applied from the last recording only: what it "
            "names may be another one by now. Open that recording to apply its fixes.")
SWEEP_CHANGE = ("A settings sweep's change, in a game's own settings file: in a terminal, `lagdoctor sweep --resume` "
                "puts it back (and goes on with the sweep), and so does `lagdoctor undo game_setting`.")
NEWER_CHANGE = "A newer lag-doctor made this change: undo it with that version."
CONFLICT_NOTE = ("It is now neither how it was nor lag-doctor's setting, so Undo leaves it alone. Put it back anyway "
                 "restores how it was before lag-doctor's change.")
FIX_LOG = "The details are in lag-doctor's log."
RESTART = {"game": "It takes effect the next time the game starts."}
# What Apply says for each outcome of fixes/flow.apply but a confirmed change: the fix's own message names internal
# values (a registry type, a mode's fields), so it goes to the log only.
APPLIED = {
    "noop": "This is set that way already, so nothing was changed.",
    "gone": "What this fix would change is not there any more, so nothing was changed.",
    "stale": ("It changed since lag-doctor looked at it, so nothing was changed. Click Apply this fix again to see it "
              "as it is now."),
    "failed": "Windows did not take the change, so nothing was changed. " + FIX_LOG,
    "reverted": "The change did not take, so lag-doctor put back how it was. " + FIX_LOG,
    "conflict": ("The change did not take, and putting back how it was did not work either. Settings lists it under "
                 "the changes lag-doctor made, where you can put back how it was. " + FIX_LOG),
    "busy": ("lag-doctor could not open its fix journal (another lag-doctor window may be using it), so nothing was "
             "changed. Try again in a moment."),
    "unsure": ("lag-doctor could not finish writing this change down. If it was made, Settings lists it under the "
               "changes lag-doctor made, where Undo puts it back. " + FIX_LOG),
}
UNDO_ALL_STOPPED = ("Undo all stopped at {title}: lag-doctor could no longer read its fix journal, so that change "
                    "may be back without being written down, and fixes and undo are paused until the journal can be "
                    "read again. " + FIX_LOG)
UNDO_ALL_UNSURE = "Undo all stopped there, and left the changes after it as they are."
UNCONFIRMED = ("The change is in place, but lag-doctor could not confirm it took. Settings lists it under the changes "
               "lag-doctor made, where Undo puts it back. " + FIX_LOG)
# What Undo says for each case fixes/base.undo met (FixResult.why) but a change put back.
UNDONE = {
    "already": "It was back to how it was already, so there was nothing to undo.",
    "ended": "That program has exited, so its change ended with it.",
    "not_connected": "What it changed is not connected now, so it was left alone. Undo it again once it is connected.",
    "changed": ("It was changed after lag-doctor set it, so it was left alone. Put it back anyway restores how it was "
                "before lag-doctor's change."),
    "unreadable": "lag-doctor could not read it now, so it was left alone. " + FIX_LOG,
    "write_failed": "Windows did not take the undo, so it was not put back. " + FIX_LOG,
    "no_readback": "The undo did not take: it was not put back. " + FIX_LOG,
    "unknown": NEWER_CHANGE,
    "unsure": ("lag-doctor could not finish writing the undo down, so it still lists the change: Undo it again to see "
               "where it stands. " + FIX_LOG),
}


def refused_text(exc: BaseException) -> str:
    """Why a fix will not make its change (its plan refused: fixes/flow.PLAN_ERRORS), in a sentence: the fix's own
    words for a refusal it made (a protected process, a display that is not connected), Windows' for a read it could not
    make."""
    if isinstance(exc, OSError):
        return f"lag-doctor could not read the setting this fix would change ({exc.strerror or exc})."
    text = str(exc).strip().rstrip(".")
    return f"lag-doctor will not make this change: {text}." if text else "lag-doctor will not make this change."


def plan_view(token: str | None, plan: Any) -> dict[str, Any]:
    """What Apply shows before it changes anything, as `lagdoctor fix` prints its plan: where, the change, its notes and
    when it takes effect. `plan` is the token the page's second click applies by: the App gives none when there is
    nothing to change (set that way already, or what it would change is gone), and `text` then says which."""
    text = ""
    if plan.noop:
        text = "This is set that way already, so there is nothing to change."
    elif is_gone(plan.before):
        text = (f"{plan.summary}." if plan.session_only else
                "What this fix would change is not connected now, so there is nothing to change.")
    return {"plan": token, "where": str(plan.target), "change": str(plan.summary),
            "notes": [str(n) for n in plan.notes], "restart": RESTART.get(plan.needs_restart or "", ""), "text": text}


def applied_view(res: Any, plan: Any) -> dict[str, Any]:
    """What the page says once Apply ran (fixes/flow.apply's outcome), in lag-doctor's own words. `entry` is the change's
    journal id when it is in place, for its Undo."""
    if res.state == "applied" and res.ok:
        text = f"Done: {plan.summary}." + (f" {RESTART[plan.needs_restart]}" if plan.needs_restart in RESTART else "")
    elif res.state == "applied":                 # in place, not confirmed (a refresh rate stored for after a restart)
        text = UNCONFIRMED
    else:
        text = APPLIED.get(res.state, "lag-doctor could not apply it. " + FIX_LOG)
    kept = res.state in ("applied", "conflict") and isinstance(res.entry_id, str) and bridge.entry_ok(res.entry_id)
    # A conflict is neither the original nor lag-doctor's value: only putting it back anyway can undo it, as in Settings.
    return {"text": text, "entry": res.entry_id if kept else None, "done": bool(res.ok),
            "force": kept and res.state == "conflict"}


def undone_view(res: Any, change: str) -> dict[str, Any]:
    """What the page says once Undo ran (fixes/flow.undo's outcome), in lag-doctor's own words: `change` is the change
    put back, in its fix's own words. `force` when it was left alone because it was changed since, so that the page
    may offer to put it back anyway."""
    if res.ok and res.why in ("already", "ended"):
        text = UNDONE[res.why]
    elif res.ok:
        text = f"Undone: {change}. It is back to how it was." if change else "Undone: it is back to how it was."
    else:
        text = UNDONE.get(res.why, "lag-doctor could not undo it. " + FIX_LOG)
    return {"text": text, "done": bool(res.ok), "force": res.why == "changed"}


def undone_all_view(done: list[tuple[str, Any, str]], stopped: str = "") -> dict[str, Any]:
    """What the page says once Undo all ran: a line for each change it tried, newest first ((title, fixes/flow.undo's
    outcome, the change in its fix's own words) in `done`), then why it stopped early (`stopped`: a journal that turned
    unreadable). `force` names the changes left alone because they were changed since, whose rows may then offer to
    put them back anyway."""
    lines = []
    for title, res, change in done:
        text = undone_view(res, change)["text"]
        lines.append(text if res.ok and res.why not in ("already", "ended") and change else f"{title}: {text}")
    if stopped:
        lines.append(stopped)
    if not lines:
        lines.append("Those changes are not on the list any more: they were undone already.")
    force = [res.entry_id for _, res, _ in done
             if res.why == "changed" and isinstance(res.entry_id, str) and bridge.entry_ok(res.entry_id)]
    return {"lines": lines, "done": sum(1 for _, res, _ in done if res.ok), "force": force}


def _journal_time(value: Any) -> str:
    """When a journal entry was made, in this PC's time, as a session's start is shown; '-' when it is not a time
    Windows can show (one before 1970, or past the year 9999 in this time zone, raises there)."""
    try:
        made = datetime.fromisoformat(str(value))
        return when_text(made.astimezone() if made.tzinfo is not None else made)
    except (ValueError, OSError, OverflowError):
        return "-"


def changes_view(entries: list, about: Callable[[Any], tuple[str | None, str]] | None,
                 paused: str = "") -> dict[str, Any]:
    """The list of the changes lag-doctor made that are still in place, newest first, as `lagdoctor undo` lists them,
    in Settings: each by its fix's title, the change and where it happened, with what Undo may do for it. `about(entry)`
    gives the fix's title (None: a fix this lag-doctor does not know) and the change in the fix's own words. Every field
    the journal holds is outside text: any program of the player's can write that file. `paused` says why there is no
    list (an unreadable journal, or none here)."""
    rows = []
    for e in entries if about is not None else []:
        title, change = about(e)
        fid = e.fix_id if isinstance(e.fix_id, str) else ""
        note, undo, force = "", True, False
        if title is None:
            note, undo = NEWER_CHANGE, False
        elif fid in flow.SWEEP_OWN:
            note, undo = SWEEP_CHANGE, False
        elif e.state == "conflict":
            note, undo, force = CONFLICT_NOTE, False, True
        elif e.session_only:
            note = "It lasts until that program exits."
        named = isinstance(e.id, str) and bridge.entry_ok(e.id)
        rows.append({"id": e.id if named else None, "title": title or fid or "A change", "change": change,
                     "where": str(e.target), "when": _journal_time(e.created_at), "note": note,
                     "undo": undo and named, "force": force and named})
    text = paused or ("" if rows else "lag-doctor has no changes of yours in place: none were made, or each was undone.")
    # Undo all: every change with an Undo, newest first, when there is more than one to put back (App.do_undo_all).
    every = list(dict.fromkeys(r["id"] for r in rows if r["undo"]))[:bridge.MAX_UNDO_ALL]     # an id once
    return {"rows": rows, "text": text, "paused": bool(paused), "all": every if len(every) > 1 else []}


# ------------------------------------------------------------------------------------------------ results --

def _series(table: Any, columns: tuple[str, ...]) -> tuple[list[float], list[dict[str, Any]]]:
    """(times, [{"col", "label", "values"}]) of the columns that hold at least one number; rows whose time is not a
    sane number are left out."""
    table = _dict(table)
    raw_t = _list(table.get("t"))
    keep = [i for i, t in enumerate(raw_t) if number(t) is not None]
    t = [number(raw_t[i]) for i in keep]
    out = []
    for col in columns:
        vals = _list(table.get(col))
        values = [number(vals[i]) if i < len(vals) else None for i in keep]
        if any(v is not None for v in values):
            out.append({"col": col, "label": labels.column_text(col), "values": values})
    return t, out


def _missing(cap: Capture, source: str) -> str:
    st = _dict(cap.sources).get(source)
    detail, state = getattr(st, "detail", None), getattr(st, "state", None)
    if isinstance(detail, str) and detail.strip():
        return "Not measured: " + labels.reason_text(detail)
    return "Not measured" + (f": {state}" if isinstance(state, str) and state != "ok" else ".")


def _chart(cap: Capture, spec: tuple, table: Any = None) -> dict[str, Any]:
    cid, title, unit, cols, source = spec
    t, series = _series(getattr(cap, source) if table is None else table, cols)
    if not t or not series:
        return {"id": cid, "title": title, "unit": unit, "missing": _missing(cap, source)}
    return {"id": cid, "title": title, "unit": unit, "t": t, "series": series}


def results_charts(cap: Capture) -> list[dict[str, Any]]:
    """Results' charts besides frame times (CHARTS), with no card for hardware this PC does not have (an NVIDIA GPU,
    ASUS fans, labels.sources_without_hardware): the Not measured list says why, once."""
    absent = labels.sources_without_hardware(cap.sources)
    return [_chart(cap, spec) for spec in CHARTS if spec[4] not in absent]


def frame_bytes(main: dict[str, list]) -> tuple[bytes, int]:
    """The main swap chain's times and frame times as little-endian doubles, all times first, then all frame times;
    a missing frame time is NaN. (bytes, frame count)."""
    ts, ms = [], []
    for t, v in zip(_list(main.get("t")), _list(main.get("frame_ms"))):
        t, v = number(t), number(v)
        if t is None:
            continue
        ts.append(t)
        ms.append(v if v is not None and v > 0 else math.nan)
        if len(ts) >= MAX_FRAMES:
            break
    data = array.array("d", ts + ms)
    if sys.byteorder != "little":                     # never on Windows; the page reads little-endian
        data.byteswap()
    return data.tobytes(), len(ts)


def _fixes(f, apply_ids: frozenset[str], is_last: bool) -> list[dict[str, Any]]:
    """A finding's fixes as Results lists them: `apply` when the window can apply it from this recording (an offer
    whose fix is among `apply_ids`, from any recording when its params stand alone and from the last one made when
    they name the PC as it was then, fixes/flow.applies), `last_only` when only not being the last keeps it from that,
    `can_apply` when it is an automatic fix at all."""
    out = []
    for fx in f.fixes:
        restart = {"game": "Restart the game afterwards.", "reboot": "Restart the PC afterwards."}.get(
            fx.needs_restart or "", "")
        dated = flow.why_not_offered(fx.fix_id, fx.params, apply_ids) == "dated"
        out.append({"title": fx.title, "detail": fx.detail or "", "restart": restart, "admin": bool(fx.needs_admin),
                    "apply": flow.applies(fx.fix_id, fx.params, apply_ids, is_last),
                    "last_only": dated and not is_last, "can_apply": bool(fx.fix_id)})
    return out


def results_view(entry: Entry, d: Diagnosis, cap: Capture, main: dict[str, list], has_report: bool,
                 apply_ids: frozenset[str] = frozenset(), is_last: bool = False,
                 previous: Entry | None = None) -> dict[str, Any]:
    """Screen 4, without the frame times themselves (frame_bytes hands those over in a shared buffer). `apply_ids`: the
    fixes the window applies (App.fixes' known(); none where it applies none); `is_last`: whether this is the last
    recording made, the only one whose offers that name the PC as it was then have Apply; `previous`: the game's
    recording before this one (previous_recording), for what changed since."""
    stats = _dict(d.stats)
    target = _dict(cap.target)
    started = None
    try:
        started = datetime.fromisoformat(cap.started_at)
    except (TypeError, ValueError):
        started = entry.started
    frames_ok = str(_dict(d.measured).get("frames", "")).startswith(("ok", "partial"))
    bound = stats.get("bound")
    timed = [ev for ev in d.events if ev.kind != "mark" and number(ev.t_start) is not None]
    # The worst MAX_EVENTS by severity stay, listed in time order.
    kept = sorted(timed, key=lambda ev: -(number(ev.severity) or 0.0))[:MAX_EVENTS]
    events = [{"id": ev.id, "kind": ev.kind, "what": labels.EVENT_KINDS.get(ev.kind, str(ev.kind)),
               "t": number(ev.t_start), "when": fmt_elapsed(ev.t_start),
               "length": fmt(((number(ev.t_end) or 0.0) - (number(ev.t_start) or 0.0)) * 1000, "{:.0f}", " ms"),
               "how_bad": labels.severity_text(ev.kind, ev.severity, ev.detail),
               "causes": ", ".join(labels.moment_causes(ev)) or "no clear cause"}
              for ev in sorted(kept, key=lambda ev: number(ev.t_start))]
    marks = labels.marks(stats, d.events)
    part = labels.measured_part(stats)          # a watch measured from its start key, or a part set (M5)
    # Without the diagnosis' own marks, every press the capture kept; for a part, never those its analysis left out.
    mark_times = [t for t, _, _ in marks] or ([] if part else
                                              [m for m in (number(x) for x in _list(cap.marks)) if m is not None])
    refresh = number(stats.get("refresh_hz"))
    stutters = [[number(_dict(ev.detail).get("worst_t", ev.t_start)), number(ev.severity)]
                for ev in d.events if ev.kind == "stutter"]
    findings = [{"title": f.title, "confidence": f.confidence,
                 "confidence_text": labels.CONFIDENCE.get(f.confidence, str(f.confidence)),
                 "summary": f.summary, "evidence": [x.text for x in f.evidence if isinstance(x.text, str)],
                 "fixes": _fixes(f, apply_ids, is_last)} for f in d.findings]
    last_only = any(fx["last_only"] for f in findings for fx in f["fixes"])
    charts = results_charts(cap)
    # The charts' right edge: the recording's length, or the last sample when that is later (report/html._x1).
    end = max([v for v in (number(cap.duration_s), *(number(x) for x in _list(main.get("t"))[-1:]),
                           *(number(c["t"][-1]) for c in charts if c.get("t"))) if v is not None] or [0.0])
    rest = [[a, b] for a, b in labels.rest_spans(part, end)]
    unmeasured = None
    if part is None:                            # a start key that measured nothing: the whole recording was analysed
        unmeasured = labels.unmeasured_note(crop.key_part(cap)[1], pickable=False)
    # The frame chart's top, by the HTML report's own rule (html.frame_scale): from the frames the analysis counted, so
    # neither a loading screen before the part, nor the wait the part starts in, nor time behind another window sets
    # it; None when the report would draw no frames.
    t, ms = html._main_frames(d, cap)
    top = html.frame_scale(d, cap, t, ms)[0] if t and any(v is not None for v in ms) else None
    return {
        "session": entry.id,
        "game": labels.game_name(target),
        "exe_name": labels.game_name({"name": target.get("name")}),
        "when": when_text(started),
        "length": fmt_elapsed(cap.duration_s),
        "note": clean_note(cap.note) or "",
        # Which part the numbers below cover, shaded on the charts as the HTML report shades it; or why a recording
        # with a start key was analysed whole (no press in time, a key Windows did not give: DECISIONS 2026-11-17).
        "part": (labels.part_note(part, len(labels.outside_marks(cap.marks, part))) +
                 (" It is shaded on the charts." if rest else "")) if part else (unmeasured or ""),
        "since": since_view(previous, entry) if previous is not None else None,
        "analysed": f"{labels.part_length(part)} analysed" if part else "",     # as the HTML report's header says
        "frames_text": f"{fmt(stats.get('frames'))} frames" if frames_ok else labels.no_frames_text(d.measured),
        "verdict": {"key": d.lag_type if isinstance(d.lag_type, str) else "unknown", "title": lag_text(d.lag_type),
                    "headline": d.headline},
        "tiles": [["Average FPS", fmt(stats.get("avg_fps"))], ["1% low FPS", fmt(stats.get("low1_fps"))],
                  ["Stutters / min", fmt(stats.get("stutters_per_min"), "{:.1f}")],
                  ["Worst frame", fmt(stats.get("worst_frame_ms"), suffix=" ms")],
                  ["Limited by", labels.BOUND_SHORT.get(bound, str(bound)) if isinstance(bound, str) and bound else "-"],
                  ["Ping (internet)", fmt(stats.get("ping_inet_ms"), suffix=" ms")],
                  ["Jitter", fmt(stats.get("jitter_ms"), "{:.1f}", " ms")],
                  ["Packet loss", fmt(stats.get("loss_pct"), "{:.1f}", "%")]],
        "findings": findings,
        "fix_note": LAST_ONLY_FIX if last_only else "",
        "frames": {"duration": number(cap.duration_s), "refresh_ms": 1000.0 / refresh if refresh else None,
                   "drops": [[number(ev.t_start), number(ev.t_end)] for ev in d.events if ev.kind == "fps_drop"],
                   "stutters": [s for s in stutters if s[0] is not None and s[1] is not None],
                   "marks": mark_times, "missing": "" if frames_ok else _missing(cap, "frames"),
                   "label": labels.column_text("frame_ms"),
                   # What the part leaves out, shaded on every chart, and the presses there, drawn apart.
                   "rest": rest, "outside": labels.outside_marks(cap.marks, part), "top": top},
        "charts": charts,
        "events": events,
        "events_note": "" if timed else ("No lag events were found." if frames_ok else
                                         "Frame timing was not measured, so stutters could not be looked for."),
        "marks_summary": labels.marks_summary(marks, frames_ok) if marks else "",
        "cleared": [[topics, why] for topics, why in labels.group_cleared(_dict(d.cleared))],
        "not_measured": [list(x) for x in labels.not_measured(cap.sources, d.measured)],
        "unchecked": [[why, topics] for why, topics in labels.group_unchecked(_dict(d.unchecked))],
        "has_report": has_report,
    }


def _programs(rows: list) -> list[dict[str, Any]]:
    """The other programs busiest in a span (Capture.others rows), by mean CPU over the span's samples, a sample a
    program was not listed in counting as 0, as the analysis counts them: the table also lists programs for their disk
    use or the memory they hold, which a mean over only the samples a program appears in would hide among busy ones.
    A program that did nothing there (listed for its memory alone) is left out."""
    acc: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    samples = 0
    for row in rows:
        if not (isinstance(row, list) and len(row) == 2 and isinstance(row[1], list)):
            continue
        samples += 1
        for p in row[1]:
            if not isinstance(p, list) or len(p) < 5 or not isinstance(p[1], str):
                continue
            a = acc[p[1]]
            a[0] += number(p[2]) or 0.0
            a[1] += number(p[4]) or 0.0
            a[2] += number(p[3]) or 0.0
    busy = [(name, a) for name, a in acc.items() if any(x > 0 for x in a)]
    top = sorted(busy, key=lambda kv: -kv[1][0])[:TOP_PROGRAMS]
    return [{"name": name, "cpu": fmt(a[0] / samples, suffix="%"), "gpu": fmt(a[1] / samples, suffix="%"),
             "disk": fmt(a[2] / samples / 1e6, "{:.1f}", " MB/s")} for name, a in top]


def moment_view(cap: Capture, d: Diagnosis, main: dict[str, list], event_id: int) -> dict[str, Any] | None:
    """A lag moment: the event, why the analysis named its causes, and the CPU, GPU, disk and network around it
    (analysis.window). None for an event the diagnosis does not have."""
    ev = next((e for e in d.events if e.id == event_id and e.kind != "mark"), None)
    if ev is None or number(ev.t_start) is None:
        return None
    t0, t1 = number(ev.t_start), number(ev.t_end)
    t1 = t0 if t1 is None or t1 < t0 else min(t1, t0 + MOMENT_MAX_S)
    lo, hi = max(0.0, t0 - MOMENT_PAD_S), t1 + MOMENT_PAD_S
    w = cut_window(cap, lo, hi, frames=main)
    why = _dict(ev.detail).get("why")
    frames_t, frames_series = _series(w["frames"], ("frame_ms",))
    part = labels.measured_part(d.stats)        # a moment at a part's edge shows time the analysis left out, shaded
    outside = labels.outside_marks(w["marks"], part)
    return {"id": ev.id, "what": labels.event_text(ev), "when": fmt_elapsed(t0), "t0": t0, "t1": t1,
            "span": [lo, hi], "rest": [[a, b] for a, b in labels.rest_spans(part, max(hi, number(cap.duration_s)
                                                                                        or 0.0))],
            "outside": outside,
            "causes": labels.moment_causes(ev),
            "why": [x for x in why if isinstance(x, str)] if isinstance(why, list) else [],
            "frames": {"t": frames_t, "series": frames_series} if frames_series else None,
            "charts": [_chart(cap, spec, w[spec[4]]) for spec in MOMENT_CHARTS],
            "programs": _programs(w["others"]),
            "marks": [m for m in w["marks"] if m not in outside]}


# ------------------------------------------------------------------------------------------------ compare --

DIFFERENT_COPY = " (different copy)"
FILES_ROWS = (("Drop-in files", "drop_ins", "none found"), ("Unreal settings files", "unreal_config", "none found"))
NOT_UNREAL_TEXT = "not an Unreal Engine game"
OLDER_FILES_NOTE = "A recording made before lag-doctor looked at the game's folder shows its files as -."


def _not_read(v: dict) -> str:
    return "not read: " + labels.reason_text(v["why"]) if v.get("why") else "not read"


def _same_file(f: list, g: list) -> bool:
    """Two summary file rows ([name, sha, bytes, modified]) are one file: the same name, and the same SHA-256 when
    both were hashed, else the same size and date."""
    if f[0].casefold() != g[0].casefold():
        return False
    return f[1] == g[1] if f[1] and g[1] else (f[2], f[3]) == (g[2], g[3])


def _unmatched(xs: list, ys: list) -> list:
    rest = list(ys)
    out = []
    for x in xs:
        hit = next((i for i, y in enumerate(rest) if _same_file(x, y)), None)
        if hit is None:
            out.append(x)
        else:
            rest.pop(hit)
    return out


def files_row(name: str, va: Any, vb: Any, none_text: str) -> dict[str, Any]:
    """A Compare row of files: each side's names, a name both have in another copy marked so; "-" for a summary
    older than the folder check. differs when both sides were read and do not hold the same files."""
    def text(v, other, odd):
        if v is None:
            return None
        if v["state"] == NOT_UNREAL:
            return NOT_UNREAL_TEXT
        if v["state"] != CHECKED:
            return _not_read(v)
        if not v["files"]:
            return none_text
        theirs = {f[0].casefold() for f in other["files"]} if other and other["state"] == CHECKED else set()
        names = [f[0] + (DIFFERENT_COPY if any(f is o for o in odd) and f[0].casefold() in theirs else "")
                 for f in v["files"]]
        return ", ".join(names) + (f", and {v['more']} more" if v["more"] else "")

    ok = va is not None and vb is not None and va["state"] in (CHECKED, NOT_UNREAL) \
        and vb["state"] in (CHECKED, NOT_UNREAL)
    odd_a = _unmatched(va["files"], vb["files"]) if ok else []
    odd_b = _unmatched(vb["files"], va["files"]) if ok else []
    differs = ok and (va["state"] != vb["state"] or bool(odd_a or odd_b) or va["more"] != vb["more"])
    return {"name": name, "a": text(va, vb, odd_a) or "-", "b": text(vb, va, odd_b) or "-", "better": None,
            "differs": differs}


def exe_row(va: Any, vb: Any) -> dict[str, Any]:
    """The game's exe by size and date: a game update between two recordings shows here."""
    def text(v):
        if v is None:
            return None
        if v["state"] != CHECKED:
            return _not_read(v)
        date = labels.date_text(v["modified"])
        return ", ".join(x for x in (labels.size_text(v["bytes"]), f"dated {date}" if date else None) if x) or None

    ok = va is not None and vb is not None and va["state"] == vb["state"] == CHECKED
    return {"name": "Game's exe file", "a": text(va) or "-", "b": text(vb) or "-", "better": None,
            "differs": ok and (va["bytes"], va["modified"]) != (vb["bytes"], vb["modified"])}


PC_FLAG_ROWS = (("GPU scheduling", "hags"), ("Memory integrity", "memory_integrity"), ("Game Mode", "game_mode"),
                ("Variable refresh rate (Windows setting)", "vrr"))
OLDER_PC_NOTE = "A recording made before lag-doctor kept the PC's drivers, Windows build and BIOS shows them as -."
NOT_IN_PC = "not listed by Windows"        # a GPU switched off (a laptop's Eco mode) is not listed


def _on_off(v: Any) -> str | None:
    return None if v is None else ("on" if v else "off")


def _moved(a: tuple, b: tuple) -> bool:
    """Two reads of one thing, each (what it is, its date): a change when both sides read what it is and that differs,
    or both read the date and it does. A part one side did not read is no change."""
    (ma, da), (mb, db) = a, b
    if ma is None or mb is None:
        return False
    return ma != mb or (da is not None and db is not None and da != db)


NV_ROW = "NVIDIA driver settings"


def _nvidia_text(v: dict | None) -> str | None:
    """The NVIDIA driver settings not at the driver's defaults ("Max Frame Rate 40, Vertical sync forced on"); None
    when none is, or none was read."""
    said = labels.nvidia_changed(v["values"]) if v is not None else []
    if not said:
        return None
    return ", ".join(said) + (" (the global profile's)" if v["scope"] == "global" else "")


def nvidia_row(va: dict | None, vb: dict | None) -> dict[str, Any]:
    """Compare's NVIDIA driver settings row: each side's settings not at the driver's defaults, "-" when none is or none
    was read. It differs when both sides read the same scope and a setting both read differs; `changes` names each
    such setting, "NVIDIA Max Frame Rate: off → 40", for Results' what-changed."""
    same = va is not None and vb is not None and va["scope"] == vb["scope"]
    moved = [key for key in nvapi.SETTINGS if same and labels.nvidia_number(va["values"].get(key)) is not None
             and labels.nvidia_number(vb["values"].get(key)) is not None and va["values"][key] != vb["values"][key]]
    return {"name": NV_ROW, "a": _nvidia_text(va) or "-", "b": _nvidia_text(vb) or "-", "better": None,
            "differs": bool(moved),
            "changes": [f"NVIDIA {labels.NVIDIA_NAMES[key]}: {labels.nvidia_value_text(key, va['values'][key])} → "
                        f"{labels.nvidia_value_text(key, vb['values'][key])}" for key in moved]}


def pc_rows(pa: dict | None, pb: dict | None) -> list[dict[str, Any]]:
    """Compare's rows of what the PC ran (summary's pc): Windows with its update, the BIOS, each GPU's driver, then
    four Windows settings, NVIDIA's driver settings for the game, and the build of lag-doctor that made each. A row
    differs only when both sides read it; a GPU one side lists and the other's list lacks differs too. Two GPUs of one
    name share a row."""
    a, b = pa or {}, pb or {}

    def row(name, ta, tb, ka, kb):
        return {"name": name, "a": ta or "-", "b": tb or "-", "better": None,
                "differs": ka is not None and kb is not None and ka != kb}

    rows = [row("Windows", labels.windows_text(a.get("windows"), a.get("windows_version"), a.get("build")),
                labels.windows_text(b.get("windows"), b.get("windows_version"), b.get("build")),
                a.get("build"), b.get("build")),
            {"name": "BIOS", "a": labels.bios_text(a.get("bios"), a.get("bios_date")) or "-",
             "b": labels.bios_text(b.get("bios"), b.get("bios_date")) or "-", "better": None,
             "differs": _moved((a.get("bios"), a.get("bios_date")), (b.get("bios"), b.get("bios_date")))}]
    ga, gb = a.get("gpus"), b.get("gpus")
    by_a = {g["name"].casefold(): g for g in ga or []}
    by_b = {g["name"].casefold(): g for g in gb or []}
    order: dict[str, str] = {}                  # each GPU once, by name, in the order the two sides list them
    for g in (ga or []) + (gb or []):
        order.setdefault(g["name"].casefold(), g["name"])

    def text(g, listed):
        if g is None:                           # this side's list, when it has one, lacks the GPU
            return NOT_IN_PC if listed is not None else None
        return labels.driver_text(g["driver"], g["date"], g["nvidia"]) or "not read"

    for key, name in order.items():
        x, y = by_a.get(key), by_b.get(key)
        if x is not None and y is not None and x["driver"] and y["driver"]:
            differs = _moved((x["driver"], x["date"]), (y["driver"], y["date"]))
        elif x is not None and y is not None:     # Windows' form not read on a side: NVIDIA's own number, when both have it
            differs = _moved((x["nvidia"], None), (y["nvidia"], None))
        else:                                   # a GPU only one side lists: a change, when both sides listed theirs
            differs = ga is not None and gb is not None
        rows.append({"name": f"{name} driver", "a": text(x, ga) or "-", "b": text(y, gb) or "-", "better": None,
                     "differs": differs})
    rows += [row(name, _on_off(a.get(key)), _on_off(b.get(key)), a.get(key), b.get(key)) for name, key in PC_FLAG_ROWS]
    rows.append(nvidia_row(a.get(NV_SETTINGS_KEY), b.get(NV_SETTINGS_KEY)))
    # Which build of lag-doctor made each: another build can measure, or say, something another way.
    rows.append({"name": "lag-doctor", "a": labels.tool_text(a.get("tool_version"), a.get("tool_kind"),
                                                            a.get("tool_commit")) or "-",
                 "b": labels.tool_text(b.get("tool_version"), b.get("tool_kind"), b.get("tool_commit")) or "-",
                 "better": None, "differs": _moved((a.get("tool_version"), a.get("tool_commit")),
                                                   (b.get("tool_version"), b.get("tool_commit")))})
    return rows


COMPARE_WHAT = {0: "Two recordings side by side.", 1: "A recording and a setup save side by side.",
                2: "Two setup saves side by side."}
# The conditions' line, by the same count of setup saves: two recordings' as it always read.
COMPARE_CONDITIONS = {
    0: "What each recording ran under: a difference here can explain a difference above.",
    1: "What the recording ran under and what the setup save held: a difference here may be what changed between them.",
    2: "What each setup save held: a difference here is what changed between them.",
}


def compare_view(a: Entry, b: Entry) -> dict[str, Any]:
    """Screen 5: two recordings side by side, with the conditions each ran under next to the numbers. A setup save
    (watch --setup-only) on either side reads "Setup saved" for its verdict and "-" for every number, so no side is
    better there: it holds the conditions alone."""
    na, nb = numbers(a), numbers(b)

    def row(name, key, pattern="{:.0f}", suffix="", better=None):
        va, vb = number(na.get(key)), number(nb.get(key))
        winner = None
        if better and va is not None and vb is not None and va != vb:
            winner = "a" if (va > vb) == (better == "high") else "b"
        return {"name": name, "a": fmt(va, pattern, suffix), "b": fmt(vb, pattern, suffix), "better": winner}

    def text_row(name, va, vb):
        return {"name": name, "a": va or "-", "b": vb or "-", "better": None,
                "differs": bool(va and vb and va != vb)}

    def said(name, va, vb):          # a measured row in words: no side is "better"
        return {"name": name, "a": va or "-", "b": vb or "-", "better": None}

    def limited(n):
        return labels.BOUND_SHORT.get(n.get("bound")) if n.get("bound") not in (None, "unknown") else None

    def of(n, part, whole, pattern, unit):
        x, y = number(n.get(part)), number(n.get(whole))
        if x is None:
            return None
        return pattern.format(x) + (f" of {pattern.format(y)}" if y is not None else "") + unit

    def heat(n):                     # the share of the time heat or the HW power brake held the NVIDIA GPU down
        x = number(n.get("gpu_heat_pct"))
        return None if x is None else f"{x:.0f}% of the time, by {n.get('gpu_held_by') or 'heat or its power brake'}"

    def fans(n):                     # the median CPU and GPU fan speeds, the fans source's own words
        cpu, gpu = number(n.get("fan_cpu_rpm")), number(n.get("fan_gpu_rpm"))
        said_ = [f"{w} {x:,.0f} RPM" for w, x in (("CPU", cpu), ("GPU", gpu)) if x is not None]
        return ", ".join(said_) or None

    def drawn(n):                    # the processor package's and the NVIDIA GPU's median power, each part read
        cpu, gpu = number(n.get("cpu_power_w")), number(n.get("gpu_power_w"))
        parts = [f"{w} {x:,.0f} W" for w, x in (("processor", cpu), ("NVIDIA GPU", gpu)) if x is not None]
        return ", ".join(parts) or None

    def at_heat_limit(n):            # attribute.heat_watts: what the GPU, and the processor, gave off with fans full
        gpu, cpu, temp = number(n.get("heat_gpu_w")), number(n.get("heat_cpu_w")), number(n.get("heat_temp_c"))
        if gpu is None:
            return None
        return (f"GPU {gpu:,.0f} W" + (f" at {temp:.0f} °C" if temp is not None else "")
                + (f" + processor {cpu:,.0f} W" if cpu is not None else ""))

    def power(n):
        mode = n.get("power_mode")
        plan = n.get("power_plan")
        if not plan and not mode:
            return None
        return ", ".join(x for x in (plan, f"power mode {mode.replace('_', ' ')}" if mode else None) if x)

    def source(e, n):                # a setup save timed no frames: nothing to set beside a recording's
        if e.is_setup:
            return None
        kind = n.get("frames_source")
        if kind == "display":
            return "when frames reached the screen"
        if kind == "present":
            return "when the game handed frames over"
        return "not recorded" if n.get("frames_measured") is False else None

    older = [x.id for x in (a, b) if x.summary is None]
    before_files = [x.id for x in (a, b) if x.summary is not None and x.summary.get("drop_ins") is None]
    before_pc = [x.id for x in (a, b) if x.summary is not None and x.summary.get(PC_KEY) is None]
    sa, sb = a.summary or {}, b.summary or {}
    files = [exe_row(sa.get("game_exe"), sb.get("game_exe"))] + [
        files_row(name, sa.get(key), sb.get(key), none_text) for name, key, none_text in FILES_ROWS]
    # What the PC ran comes last: the player's change and the game's own files say more, nearer the top.
    files += pc_rows(sa.get(PC_KEY), sb.get(PC_KEY))
    def verdict(e, n):
        return SETUP_SAVED if e.is_setup else lag_text(n["lag_type"])

    return {
        "a": {"id": a.id, "when": when_text(a.started), "lag_type": verdict(a, na)},
        "b": {"id": b.id, "when": when_text(b.started), "lag_type": verdict(b, nb)},
        "game": a.game, "what": COMPARE_WHAT[a.is_setup + b.is_setup],
        "conditions_text": COMPARE_CONDITIONS[a.is_setup + b.is_setup],
        "numbers": [row("Average FPS", "avg_fps", better="high"), row("1% low FPS", "low1_fps", better="high"),
                    row("Stutters / min", "stutters_per_min", "{:.1f}", better="low"),
                    row("Worst frame", "worst_frame_ms", suffix=" ms", better="low"),
                    # What held the frame rate, and how close the other parts were (DESIGN, Headroom).
                    row("FPS outside lag moments", "steady_fps", better="high"),
                    said("Limited by", limited(na), limited(nb)),
                    said("GPU busy per frame", of(na, "bound_gpu_ms", "bound_frame_ms", "{:.1f}", " ms"),
                         of(nb, "bound_gpu_ms", "bound_frame_ms", "{:.1f}", " ms")),
                    row("Busiest game thread", "busiest_thread_pct", suffix="% of a CPU"),
                    said("NVIDIA GPU clock", of(na, "gpu_clock_mhz", "gpu_clock_max_mhz", "{:,.0f}", " MHz"),
                         of(nb, "gpu_clock_mhz", "gpu_clock_max_mhz", "{:,.0f}", " MHz")),
                    said("NVIDIA GPU held down", heat(na), heat(nb)),
                    said("Fans (median)", fans(na), fans(nb)),
                    said("Power drawn (median)", drawn(na), drawn(nb)),
                    said("Watts at the heat limit (fans full)", at_heat_limit(na), at_heat_limit(nb)),
                    said("Headroom", na.get("headroom"), nb.get("headroom"))],
        # The player's own words come first: what they say they changed, beside what lag-doctor saw change.
        "conditions": [text_row("Your note", sa.get("note"), sb.get("note")),
                       text_row("Power plan and mode", power(na), power(nb)),
                       text_row("Refresh rate", fmt(na.get("refresh_hz"), suffix=" Hz") if na.get("refresh_hz")
                                else None, fmt(nb.get("refresh_hz"), suffix=" Hz") if nb.get("refresh_hz") else None),
                       text_row("Frames timed", source(a, na), source(b, nb)),
                       text_row("Measured length", fmt_elapsed(na.get("duration_s")) if na.get("duration_s")
                                is not None else None,
                                fmt_elapsed(nb.get("duration_s")) if nb.get("duration_s") is not None else None)]
        + files,
        "note": " ".join(x for x in ("An older recording has no summary, so its conditions show as -." if older else "",
                                     OLDER_FILES_NOTE if before_files else "",
                                     OLDER_PC_NOTE if before_pc else "",
                                     labels.HEADROOM_NOTE if na.get("headroom") or nb.get("headroom") else "")
                         if x),
    }


# Rows of Compare's conditions that are no change made to the PC or the game: what the player wrote, and how long and
# how the recording itself measured, the build of lag-doctor among it (a checkout's moves with every merge).
NOT_CHANGES = ("Your note", "Frames timed", "Measured length", "lag-doctor")
SINCE_NOTHING = "Nothing changed in what both recordings read."
SINCE_OLDER = "That recording holds no record of the PC's drivers, Windows build and BIOS."
SINCE_UNREAD = "This recording's own record of the PC could not be read."
# The same, where a setup save (watch --setup-only) is one of the two or both.
SINCE_HEAD = {False: "Since the game's previous recording", True: "Since the game's previous setup save"}
SINCE_NOTHING_SAVED = "Nothing changed in what both read."
SINCE_OLDER_SAVE = "That setup save holds no record of the PC's drivers, Windows build and BIOS."
SINCE_UNREAD_SAVE = "This setup save's own record of the PC could not be read."
# What a save's page says with nothing before it: by its program (previous_kept's key, as Compare pairs by), since
# a game's page can list another program's older recordings too.
SINCE_FIRST = "No recording or setup save of {program} came before this one, so there is nothing to set it beside."


def previous_recording(entries: list[Entry], entry: Entry) -> Entry | None:
    """The recording of the same game made before `entry`: the next one in the library's list (newest first) with
    its game key, the pair Compare accepts."""
    at = next((i for i, e in enumerate(entries) if e.id == entry.id), None)
    if at is None:
        return None
    return next((e for e in entries[at + 1:] if e.game_key == entry.game_key and e.is_recording), None)


def previous_kept(entries: list[Entry], entry: Entry) -> Entry | None:
    """The recording or setup save of the same game made before `entry`: the next one in the library's list (newest
    first) with its game key (previous_recording's), what a setup save's page sets it beside."""
    at = next((i for i, e in enumerate(entries) if e.id == entry.id), None)
    if at is None:
        return None
    return next((e for e in entries[at + 1:] if e.game_key == entry.game_key and e.is_kept), None)


def _clock_moved(na: dict[str, Any], nb: dict[str, Any]) -> list[str]:
    """Results' GPU line, when both recordings read the NVIDIA GPU's clock: "NVIDIA GPU clock 990 → 780 MHz", and
    when both also read how much of the time heat held it down, "(held down by heat 95% → 97% of the time)". A GPU at
    its heat limit in both runs only as fast as the cooling lets it, so the clock is what moves."""
    a, b = number(na.get("gpu_clock_mhz")), number(nb.get("gpu_clock_mhz"))
    if a is None or b is None:
        return []
    heat_a, heat_b = number(na.get("gpu_heat_pct")), number(nb.get("gpu_heat_pct"))
    by = "heat" if na.get("gpu_held_by") == nb.get("gpu_held_by") == "heat" else "heat or its power brake"
    heat = (f" (held down by {by} {fmt(heat_a)}% → {fmt(heat_b)}% of the time)"
            if heat_a is not None and heat_b is not None else "")
    return [f"NVIDIA GPU clock {fmt(a, '{:,.0f}')} → {fmt(b, '{:,.0f}')} MHz{heat}"]


def since_view(previous: Entry, entry: Entry) -> dict[str, Any]:
    """Results' "since the game's previous recording": what Compare would mark as changed between the two, beside how
    the numbers moved. It names the changes and blames none of them, and says nothing changed only when both
    recordings hold their record of the PC. A row that names its own changes (NVIDIA's driver settings, one a setting)
    is said by them."""
    view = compare_view(previous, entry)
    changes = [said for c in view["conditions"] if c.get("differs") and c["name"] not in NOT_CHANGES
               for said in (c.get("changes") or [f"{c['name']}: {c['a']} → {c['b']}"])]
    na, nb = numbers(previous), numbers(entry)
    moved = [f"{name} {fmt(na.get(key))} → {fmt(nb.get(key))}" for name, key in (("1% low FPS", "low1_fps"),
                                                                                  ("average FPS", "avg_fps"))
             if number(na.get(key)) is not None and number(nb.get(key)) is not None]
    moved += _clock_moved(na, nb)
    def kept(e: Entry) -> bool:
        return e.summary is not None and e.summary.get(PC_KEY) is not None

    # Worded by what each side is: a setup save (watch --setup-only) or a recording, whose words stay as they were.
    head = f"{SINCE_HEAD[previous.is_setup]} ({when_text(previous.started)})"
    text = [head + (": " + ", ".join(moved) + "." if moved else ".")]
    if not kept(previous):
        text.append(SINCE_OLDER_SAVE if previous.is_setup else SINCE_OLDER)
    elif not kept(entry):
        text.append(SINCE_UNREAD_SAVE if entry.is_setup else SINCE_UNREAD)
    elif not changes:
        text.append(SINCE_NOTHING_SAVED if previous.is_setup or entry.is_setup else SINCE_NOTHING)
    if changes:
        text.append("What changed:")
    return {"text": " ".join(text), "changes": changes}


# Compare's conditions a setup save's own page leaves out: it holds no note, and no frame timing or length of its own.
NOT_SETUP_ROWS = ("Your note", "Frames timed", "Measured length")


def setup_view(entry: Entry, previous: Entry | None) -> dict[str, Any]:
    """A setup save's page (watch --setup-only): when it was saved, the setup it holds as the rows Compare shows of it
    (one side: the power plan and mode, the refresh rate, the game's files, the PC's rows with NVIDIA's settings), and
    what changed since the game's recording or setup save before it (`previous`, previous_kept; none: its first)."""
    rows = [{"name": c["name"], "value": c["a"]} for c in compare_view(entry, entry)["conditions"]
            if c["name"] not in NOT_SETUP_ROWS]
    return {"id": entry.id, "when": when_text(entry.started), "game": entry.game, "exe_name": entry.exe_name,
            "rows": rows,
            "since": since_view(previous, entry) if previous is not None else
            {"text": SINCE_FIRST.format(program=entry.exe_name or entry.game), "changes": []}}


# ----------------------------------------------------------------------------------------------- settings --

def settings_view(readiness: dict[str, Any], sessions_dir: str, runtime_version: str | None, app_version: str,
                  lag_key: str, start_key: str | None = None) -> dict[str, Any]:
    """Screen 7: readiness, the keys, a sound test (one of the recording's own sounds) and where sessions are kept. A
    choice of keys and length comes later."""
    start = [["Start measuring: press once in the game, at the spot to measure", start_key.title()]] if start_key \
        else []
    return {"readiness": readiness,
            "keys": start + [["Mark a lag while recording", lag_key.title()]],
            "sessions_folder": sessions_dir,
            "library_sources": "Games you have recorded, the games Steam and the Epic Games launcher have "
                               "installed, and any game you add by its program.",
            "about": [["lag-doctor", app_version], ["WebView2 Runtime", runtime_version or "-"]]}


SERVICE_READY = "Frame timing ready · recordings go through lag-doctor's capture service, with no prompt"
SERVICE_FALLBACK = "If the service cannot record for this window, a recording asks Windows once instead."
SERVICE_UNKNOWN = "lag-doctor could not tell whether its capture service can record here."


def readiness_view(presentmon_ok: bool, presentmon_why: str, rights: str,
                   service: bool | None = False) -> dict[str, Any]:
    """The one-line readiness strip: whether frame timing can be recorded, and whether Windows will ask. With the
    capture service ready (`service` True: relay.client.service_ready) a recording goes through it with no prompt,
    and asks only when the service cannot record. Without it, each recording from the app asks Windows for
    permission once: it records with --elevate, so an account that may already trace (trace_rights "now": in
    Performance Log Users, since the app never runs elevated) is asked for the game-server check alone. `service`
    None: Windows would not say, so the strip says what happens without it and why."""
    if not presentmon_ok:
        return {"ok": False, "text": "Frame timing is not set up: run `lagdoctor setup` in a terminal",
                "detail": presentmon_why}
    if service is True:
        return {"ok": True, "text": SERVICE_READY, "detail": SERVICE_FALLBACK}
    asks = ("each recording asks Windows once, for the game-server check" if rights == "now" else
            "each recording asks Windows once")
    return {"ok": True, "text": f"Frame timing ready · {asks}", "detail": SERVICE_UNKNOWN if service is None else ""}


# ---------------------------------------------------------------------------------------------- recording --

RECORDING_TITLES = {
    "starting": "Starting the recording",
    "waiting": "Looking for the game",
    "asking": "Windows asks for permission",
    "preparing": "Getting ready to record",
    "launching": "Starting the game",
    "recording": "Recording",
    "stopping": "Stopping the recording",
    "saving": "Saving the recording",
    "analysing": "Analysing the recording",
}
RECORDING_DETAILS = {
    "starting": "lag-doctor is starting its recorder.",
    "waiting": "lag-doctor is looking for the game that is running: the busiest program with a window.",
    "asking": ("Frame timing and the game-server check need administrator rights for this recording: answer "
               "Windows' prompt, and if it only blinks on the taskbar, click it there. Only the small part of "
               "lag-doctor that reads them runs with those rights."),
    "preparing": "Windows answered: lag-doctor is starting frame timing and its other measurements.",
    "launching": "lag-doctor asked Windows to open the game's store, which starts the game.",
    "recording": ("Play normally. This window stays still while you play, so it does not change what is measured. "
                  "The recording stops by itself{length}, or when the game closes."),
    "stopping": "The recording is stopping.",
    "saving": "The recording is being saved.",
    "analysing": "lag-doctor is looking for what made it lag.",
}
# "preparing" by how the prompt went, when it did not start the relay.
PREPARING_DETAILS = {
    "declined": ("Windows' prompt was declined: lag-doctor is starting the recording, with what needed that "
                 "permission off."),
    "refused": ("Windows' prompt could not be used: lag-doctor is starting the recording, with what needed that "
                "permission off."),
    "failed": ("Windows' prompt could not be shown: lag-doctor is starting the recording, with what needed that "
               "permission off."),
    "withdrawn": "The recording is being cancelled.",
}
# Play (M6) in its own words, by phase: {store} is the store's name.
PLAY_TITLES = {"waiting": "Waiting for the game"}
PLAY_DETAILS = {
    "launching": "lag-doctor asked Windows to open {store}, which starts the game. If {store} is closed, it starts "
                 "first.",
    "waiting": ("lag-doctor is waiting for the game to start from its folder and draw, for up to {wait}. If {store} "
                "has to start first, it does so now, and if it shows something in its own window (a failed cloud "
                "sync, a notice), answer it there."),
}
PLAY_ENDS = {
    "no_game": ("The game did not start", "No program from the game's folder started and drew within {wait}, so "
                                          "nothing was recorded. If {store} was downloading an update or asking "
                                          "something, let it finish, then press Play again."),
}
PLAY_WAIT_S = 300.0                   # recording.WAIT_S, which a test holds equal (views never imports recording)
# Record when it starts (screen 6): the folder wait for a game the player starts themselves. "launch" says the moment:
# Windows' prompt is answered (or the capture service took the recording) and the checks have passed, so a game
# started now is one the wait can take.
SELF_TITLES = {"launching": "Start the game now", "waiting": "Start the game now"}
SELF_WAITING = ("Start {title} yourself, the way you usually do. lag-doctor is waiting for a program from its "
                "folder to start and draw, for up to {wait}, and records it from its start without touching it.")
SELF_DETAILS = {
    "starting": "lag-doctor is starting its recorder. Do not start the game yet: lag-doctor says when.",
    "asking": RECORDING_DETAILS["asking"] + " Start the game only once you have answered it.",
    "preparing": "Windows answered: lag-doctor is getting ready. Do not start the game yet: lag-doctor says when.",
    "launching": SELF_WAITING,
    "waiting": SELF_WAITING,
}
SELF_ENDS = {
    "no_game": ("The game did not start", "No program from the game's folder started and drew within {wait}, so "
                                          "nothing was recorded. Press Record when it starts again, then start the "
                                          "game once lag-doctor says to."),
    "game_running": ("Not recorded", "A program from the game's folder was already running, so lag-doctor could not "
                                     "record the game from its start. Close the game, press Record when it starts "
                                     "again and start the game once lag-doctor says to; or record it as it runs, "
                                     "with Record the game that's running in the Library."),
}
LAUNCH_FAILED = ("Windows could not open {store} ({why}). Start the game yourself, from {store} or its own program: "
                 "lag-doctor is waiting for it.")
# A game whose "When it starts" is "Save the setup only" (DECISIONS 2026-12-08): Play, or Record when it starts, starts
# watch --setup-only, which waits for the game as Play does, then saves the setup and records nothing. Its own words,
# by phase ("saving" and then "analysing", which a save reaches once its folder is written, until its end), and its
# end once saved; any other end without its folder is titled Not saved (its detail a recording's), a cancel says
# Nothing was saved.
SETUP_TITLES = {"starting": "Getting ready", "saving": "Saving the setup", "analysing": "Saving the setup"}
SETUP_SAVING = ("The game is running: lag-doctor is saving this PC's setup (its drivers, Windows, the power plan and "
                "mode, the screen's refresh rate and the game's own files). It records nothing.")
SETUP_DETAILS = {"saving": SETUP_SAVING, "analysing": SETUP_SAVING}
# Record when it starts (the player starts the game), whose wait says what happens once the game runs.
SETUP_SELF_WAITING = ("Start {title} yourself, the way you usually do. lag-doctor is waiting for a program from its "
                      "folder to start and draw, for up to {wait}, then saves this PC's setup without touching it. It "
                      "records nothing.")
SETUP_SELF_DETAILS = {"launching": SETUP_SELF_WAITING, "waiting": SETUP_SELF_WAITING}
# Its ends: saved; saved, then the recorder failed (it is listed); and by hand or under Play, the game that did not
# start, or already ran, naming the button that starts it again ("Save the setup when it starts" by hand).
NOT_RECORDED_TITLE, NOT_SAVED_TITLE = "Not recorded", "Not saved"     # a save's own title for RECORDING_ENDS' other ends
SETUP_ENDS = {"completed": ("Setup saved", "Saved the setup of {title}."),
              "cancelled": ("Cancelled", "Nothing was saved."),
              "analysis_failed": ("Setup saved", "The setup of {title} was saved, but lag-doctor's recorder ended on "
                                                 "an error afterwards.")}
SETUP_SELF_ENDS = {
    "no_game": ("The game did not start", "No program from the game's folder started and drew within {wait}, so "
                                          "nothing was saved. Press Save the setup when it starts again, then start "
                                          "the game once lag-doctor says to."),
    "game_running": ("Not saved", "A program from the game's folder was already running, so lag-doctor could not save "
                                  "the setup as the game starts. Close the game, press Save the setup when it starts "
                                  "again and start the game once lag-doctor says to."),
}
SETUP_PLAY_ENDS = {
    "no_game": ("The game did not start", "No program from the game's folder started and drew within {wait}, so "
                                          "nothing was saved. If {store} was downloading an update or asking "
                                          "something, let it finish, then press Play again."),
    "game_running": ("Not saved", "The game was already running, so its store would start nothing and lag-doctor "
                                  "could not save the setup as it starts. Close the game, then press Play again."),
}
# Play in (a game's page, app/mode_switch.py): the G-Helper mode a game is played in, and how its switch went.
PLAY_IN_LEAVE = "Leave it as it is"
PLAY_IN_TEXT = ("lag-doctor switches G-Helper to this mode as the game starts, and puts back the mode it was in once "
                "the game has closed. Settings lists the change while it is in place.")
PLAY_IN_GONE = "G-Helper has no {mode} mode now, so this game is played in whatever mode G-Helper is in."
PLAY_IN_GONE_OPTION = "{mode} (not in G-Helper now)"
PLAY_IN_SWITCHED = "G-Helper is in {mode} for this game: lag-doctor puts {before} back once the game has closed."
PLAY_IN_JOINED = ("G-Helper is in {mode} for this game too: lag-doctor puts {before} back once every game it was "
                  "switched for has closed.")
PLAY_IN_ALREADY = "G-Helper was in {mode} already, so lag-doctor left it as it is."
PLAY_IN_LEFT = "G-Helper's mode was left as it is: {why}."
PLAY_IN_KEEPING = "lag-doctor is keeping it in {mode} until it can put {before} back"
PLAY_IN_UNSURE = ("G-Helper may have switched mode: {why}. If it did, Settings lists the change, and Undo there puts "
                  "{before} back.")
PLAY_IN_BACK = "The game has closed, so G-Helper is back in {before}."
PLAY_IN_BACK_NO_GAME = "No game was recorded, so G-Helper is back in {before}."
PLAY_IN_WAITING = "G-Helper goes back to {before} once {when}: until then it stays in {mode}."
PLAY_IN_REFUSED = "Windows takes the key again (a window running as administrator may be in front)"
PLAY_IN_CHANGED = "G-Helper's mode was changed after lag-doctor set it, so lag-doctor left it as it is."
PLAY_IN_NOT_BACK = "G-Helper was left in {mode}: {why}. In Settings, Undo on that change puts {before} back."
PLAY_IN_MAYBE_NOT_BACK = ("G-Helper may still be in {mode}: {why}. If it is, Settings lists the change, and Undo there "
                          "puts {before} back.")
# How a switch that did not happen, or may have, went (base.apply's states), and an undo that did not (FixResult.why).
PLAY_IN_APPLY_WHY = {"stale": "G-Helper changed mode just then", "failed": "G-Helper did not take the change",
                     "reverted": "G-Helper did not take the change",
                     "busy": "lag-doctor could not open its fix journal"}
PLAY_IN_UNSURE_WHY = {"unsure": "lag-doctor could not write the change down",
                      "conflict": "G-Helper did not show the mode it was switched to"}
PLAY_IN_UNDO_WHY = {"write_failed": "Windows did not take the key back",
                    "unreadable": "lag-doctor could not read G-Helper's settings"}
PLAY_IN_MAYBE_WHY = {"no_readback": "G-Helper did not show the mode afterwards",
                     "unsure": "lag-doctor could not write the change down"}


def play_in_view(offered: list[tuple[str, str]], chosen: str | None, why: str | None) -> dict[str, Any]:
    """A game's Play in picker: "Leave it as it is", then each G-Helper mode it may be played in (`offered`,
    fixes/ghelper.offered: (the page's name, the mode's name)), with the one the game has (`chosen`), and why switching
    cannot work now (`why`: G-Helper's keys changed, its settings unreadable), which turns the picker off."""
    modes = [["", PLAY_IN_LEAVE]] + [[key, name] for key, name in offered]
    note = why or ""
    if chosen and chosen not in {key for key, _ in modes}:
        # kept, but G-Helper has no such mode now: shown as itself, so that picking "Leave it as it is" clears it
        gone = {"custom1": "Custom 1", "custom2": "Custom 2"}.get(chosen, chosen)
        modes.append([chosen, PLAY_IN_GONE_OPTION.format(mode=gone)])
        note = note or PLAY_IN_GONE.format(mode=gone)
    return {"modes": modes, "chosen": chosen or "", "text": PLAY_IN_TEXT, "note": note, "off": bool(why)}
# How a recording ended (control.REASONS): a title and a sentence.
RECORDING_ENDS = {
    "completed": ("Recorded", "The recording ran its full length and is analysed."),
    "stopped": ("Recorded", "The recording was stopped and is analysed."),
    "game_exited": ("Recorded", "The game closed, so the recording stopped there. It is analysed."),
    "cancelled": ("Cancelled", "Nothing was recorded."),
    "busy": ("Not recorded", "Another recording is running. Try again once it has finished."),
    "not_ready": ("Not recorded", "Frame timing is not set up, so nothing was recorded: run `lagdoctor setup` in a "
                                  "terminal, then try again."),
    "no_game": ("No game found", "lag-doctor found no game running. Start the game, then press Record again."),
    "game_running": ("Not recorded", "The game was already running, so its store would start nothing and lag-doctor "
                                     "could not take it from its start. Close the game, then press Play again."),
    "refused": ("Not recorded", "lag-doctor could not record that game."),
    "game_changed": ("Not recorded", "The game closed or restarted while Windows asked for permission, so nothing "
                                     "was recorded. Start it again, then press Record."),
    "relay_failed": ("Not recorded", "The recording stopped on an error before it was saved."),
    "analysis_failed": ("Saved, not analysed", "The recording was saved, but analysing it failed. Its results may "
                                               "still open: lag-doctor analyses it again."),
    "private_copy": ("Not recorded", "lag-doctor cannot record from here."),
    "failed": ("Not recorded", "Something went wrong."),
}
# A recording measured from the app's start key (M5c), in "recording" by where it has got to: the key not said yet,
# the startup before the press, and the measured window; then the stop and the end by why it stopped
# (RecordingState.stop_reason, capture/session.py: both reach the app as done's "completed").
STILL = "This window stays still while you play, so it does not change what is measured."
KEY_SETUP = ("Play normally. " + STILL + " lag-doctor is getting {key} ready: wait for its chime before you press it.")
KEY_STARTUP = ("Play normally: the startup, menus and loading are recorded but not counted. When you reach the spot "
               "you want measured, press {key}: a rising chime plays, and lag-doctor measures {window}.{by} " + STILL)
KEY_NO_PRESS = " With no press within {start_by}, the recording stops by itself and all of it is analysed."
KEY_MEASURING = ("Play on: lag-doctor is measuring {window} from your press. When they are over, a falling chime "
                 "plays and the recording stops by itself, to be analysed while you play on. It also stops when the "
                 "game closes. " + STILL)
KEY_MEASURING_TO_END = ("Play on: lag-doctor is measuring from your press until the recording stops{length}, or when "
                        "the game closes. " + STILL)
KEY_STOPPING = {
    sess.WINDOW_ENDED: ("Measured", "lag-doctor measured {window} from your start key, so the recording stops. Play on: "
                                    "it is saved and analysed while you play."),
    sess.NO_START: ("Stopping the recording", "The start key was not pressed within {start_by}, so the recording "
                                              "stops, and all of it will be analysed, startup included."),
}
KEY_ENDS = {
    sess.WINDOW_ENDED: ("Measured", "lag-doctor measured {window} from your start key, and they are analysed."),
    sess.NO_START: ("Recorded", "The start key was not pressed within {start_by}, so the recording stopped there. All "
                                "of it is analysed, startup included."),
}
PROMPT_TEXTS = {"declined": "Windows' prompt was declined",
                "refused": "lag-doctor's window refused the prompt's command",
                "failed": "Windows' prompt could not be shown"}
SAID_SHOWN = 12                       # lines the recorder said, shown when a recording failed
# What the recorder says for a console only (its options, Ctrl+C, a command to type), which the window cannot take.
CONSOLE_ONLY = re.compile(r"--[a-z]|Ctrl\+C|`lagdoctor ")


def _length_words(s: float | None) -> str:
    """'10 minutes', '1m 30s': a length the running screen names."""
    if s is None:
        return ""
    return f"{int(s // 60)} minutes" if s >= 120 and s % 60 == 0 else fmt_elapsed(s)


def _stage(state: Any) -> str | None:
    """Where a recording measured from its start key has got to while it records: "setup" until the recorder says
    whether Windows gave the key, "startup" until the press, then "measuring"; None without a start key, or with
    one Windows did not give (the whole recording is analysed, as without one)."""
    if not getattr(state, "keyed", False) or state.phase != "recording" or state.key_on is False:
        return None
    if state.key_on is None:
        return "setup"
    return "measuring" if state.measuring_since is not None else "startup"


def _measured_s(state: Any) -> float | None:
    """How long the start key's window measures: from the press to the end the recorder said (its `until`), or the
    window it was given; None when it runs to the recording's end."""
    if state.measure_at is not None and state.measure_until is not None:
        # In the recorder's milliseconds: 600.0, never the 599.9999999999999 a press at 424.033 s would give.
        return max(0.0, round(state.measure_until - state.measure_at, 3))
    return state.window_s


def _key_words(text: str, state: Any, key: str) -> str:
    """`text` with its key, its measured window ('10 minutes') and the time a press had to come by."""
    measured = _measured_s(state)
    return text.format(key=key, window=_length_words(measured) if measured else "the part",
                       start_by=_length_words(state.start_by_s) or "the time it had")


# The page's bar (its button back to the running screen), while it runs, once it ended with its folder kept, and once
# it ended otherwise.
RECORDING_BAR = {"active": "Recording", "ok": "Recording ended", "ended": "Recording ended"}
SETUP_BAR = {"active": "Saving the setup", "ok": "Setup saved", "ended": "Setup not saved"}


def again_label(play: bool, by_hand: bool, setup: bool, ok: bool) -> str:
    """The done screen's button that does the same again: Play's, Record when it starts' (a setup save's by hand
    names it as its button does), or Record the game that's running's; "Try again" after one that did not end well."""
    if not ok:
        return "Try again"
    if not play:
        return "Record again"
    if by_hand:
        return "Save the setup again" if setup else "Record it again"
    return "Play again"


def recording_view(state: Any, now: float, lag_key: str, log: Any = None,
                   start_key: str | None = None) -> dict[str, Any]:
    """Screen 3, the running state of a recording the app started (recording.RecordingState): where it has got to,
    the one thing to press now (Cancel before it records, Stop while it does), what is off, and at the end how it
    ended, with what the recorder said (`log`: the recorder's log, named when something went wrong). {"active":
    False, "phase": None} when the app has started none. With a start key (`start_key`, the one the app asked for, or
    the one the recorder named), it says when to press it, and its clock counts the measured window from the press:
    "07:12 of 10:00"."""
    if state is None:
        return {"active": False, "phase": None}
    elapsed, length = None, state.length_s
    if state.started is not None:
        elapsed = max(0.0, (state.ended if state.ended is not None else now) - state.started)
    stage = _stage(state)
    key = (state.key or start_key or "").title() or "the start key"
    if stage == "measuring":
        elapsed, length = max(0.0, now - state.measuring_since), _measured_s(state)
    elif stage in ("setup", "startup"):
        length = None                               # no end to count to: the press starts the measured window
    play = getattr(state, "play", None)
    by_hand = bool((play or {}).get("self"))            # Record when it starts: the player starts the game
    setup = bool((play or {}).get("setup"))             # its setup saved, and nothing recorded (watch --setup-only)
    store = (play or {}).get("store") or "the game's store"
    play_words_of = {"store": store, "wait": _length_words(PLAY_WAIT_S), "title": (play or {}).get("title") or
                     "the game"}
    notes = []
    if (play or {}).get("unread"):                      # its "When it starts" could not be read, so it is recorded
        notes.append(SETUP_ONLY_UNREAD_RUNNING)
    if state.fault:
        notes.append(f"lag-doctor stopped this {'save' if setup else 'recording'}: {state.fault}.")
    if play is not None and getattr(state, "launch_failed", None) and state.phase in ("launching", "waiting"):
        notes.append(LAUNCH_FAILED.format(store=store, why=state.launch_failed))
    notes.extend(getattr(state, "mode_notes", ()))          # Play in: how G-Helper's switch, and its undo, went
    if state.frames is False:
        notes.append(f"Frame timing is off for this recording: {PROMPT_TEXTS.get(state.prompt or '', 'it could not start')}.")
    if state.prompt in PROMPT_TEXTS:
        notes.append("The game-server check is off for this recording: it needs the same permission.")
    if state.network is False:
        notes.append("The network checks are off for this recording.")
    if state.started is not None and not state.hotkey:
        notes.append(f"The lag key is off for this recording: Windows did not give lag-doctor {lag_key.title()}, so "
                     "another program may be using it.")
    if getattr(state, "keyed", False) and state.key_on is False:
        notes.append(f"The start key is off for this recording: Windows did not give lag-doctor {key}, so another "
                     "program may be using it. All of the recording is analysed, startup included.")
    if state.frames_lost:
        notes.append(f"Frame timing stopped during the recording: {state.frames_lost}")
    if state.marks:
        notes.append(f"Lag marked {state.marks} time{'' if state.marks == 1 else 's'}.")
    failed = state.phase == "done" and not state.ok and (state.reason != "cancelled" or state.fault is not None)
    said = [line for line in state.said if not CONSOLE_ONLY.search(line)][-SAID_SHOWN:] if failed else []
    keyed_end = getattr(state, "keyed", False) and state.stop_reason in KEY_ENDS
    if state.phase == "done":
        title, detail = RECORDING_ENDS.get(state.reason or "failed", RECORDING_ENDS["failed"])
        ends = SELF_ENDS if by_hand else PLAY_ENDS
        if setup:
            ends = SETUP_SELF_ENDS if by_hand else SETUP_PLAY_ENDS
        if play is not None and state.reason in ends:
            title, detail = ends[state.reason]
            detail = detail.format(**play_words_of)
        if setup and state.reason in SETUP_ENDS:
            title, detail = SETUP_ENDS[state.reason]
            detail = detail.format(**play_words_of)
        if keyed_end and state.reason == "completed":
            title, detail = KEY_ENDS[state.stop_reason]
            detail = _key_words(detail, state, key)
        if state.fault:
            title, detail = "Not recorded", "lag-doctor stopped it."
        if setup and title == NOT_RECORDED_TITLE:         # every other way a save ends without its folder
            title = NOT_SAVED_TITLE
        if said:
            detail += " What lag-doctor said is below."
        if failed and log is not None and state.unexplained:
            detail += f" The details are in {log}."
    else:
        title, detail = RECORDING_TITLES[state.phase], RECORDING_DETAILS[state.phase]
        if by_hand and state.phase in SELF_DETAILS:
            title = SELF_TITLES.get(state.phase, title)
            detail = SELF_DETAILS[state.phase].format(**play_words_of)
            if setup and state.phase in SETUP_SELF_DETAILS:      # its wait, in a save's words
                detail = SETUP_SELF_DETAILS[state.phase].format(**play_words_of)
        elif play is not None and state.phase in PLAY_DETAILS:
            title = PLAY_TITLES.get(state.phase, title)
            detail = PLAY_DETAILS[state.phase].format(**play_words_of)
        if setup and state.phase in SETUP_TITLES:
            title = SETUP_TITLES[state.phase]
            detail = SETUP_DETAILS.get(state.phase, detail)
        if state.phase == "preparing":
            detail = PREPARING_DETAILS.get(state.prompt or "", detail)
        if state.phase == "stopping" and keyed_end:
            title, detail = KEY_STOPPING[state.stop_reason]
            detail = _key_words(detail, state, key)
        if state.phase == "recording":
            after = f" after {_length_words(state.length_s)}" if state.length_s else ""
            if stage == "setup":
                detail = _key_words(KEY_SETUP, state, key)
            elif stage == "startup":
                title = "Recording the startup"
                measured = _measured_s(state)
                by = KEY_NO_PRESS.format(start_by=_length_words(state.start_by_s)) if state.start_by_s else \
                    (f" The recording stops by itself{after}, or when the game closes." if after else "")
                detail = KEY_STARTUP.format(key=key, by=by, window=f"the next {_length_words(measured)}" if measured
                                            else "from your press on")
            elif stage == "measuring":
                title = "Measuring"
                detail = _key_words(KEY_MEASURING, state, key) if _measured_s(state) else \
                    KEY_MEASURING_TO_END.format(length=after)
            else:
                detail = detail.format(length=after)
            if state.hotkey:
                detail += f" Press {lag_key.title()} the moment it lags."
    return {"active": state.active, "phase": state.phase, "stage": stage, "title": title, "detail": detail,
            "game": state.game or (play or {}).get("title"), "elapsed_s": elapsed, "length_s": length, "notes": notes,
            # Play's game, by the page's id of it, so "Try again" plays it again (no link reaches the page), and
            # whether it was Record when it starts, which "Try again" asks for again
            # and whether it saves the game's setup only, which its end's way to the save's page follows
            "play": {"game": play["game"], "wait": by_hand, **({"setup": True} if setup else {})}
            if play is not None else None,
            "again": again_label(play is not None, by_hand, setup, state.phase == "done" and state.ok),
            # the bar's button back to this screen: a setup save says it saves, not that it records, and once it ended,
            # whether it was saved (its session: also when the recorder failed after the save)
            "bar": (SETUP_BAR if setup else RECORDING_BAR)[
                "active" if state.active else "ok" if state.phase == "done" and state.session else "ended"],
            "action": ("cancel" if state.phase in ("starting", "waiting", "asking", "preparing", "launching") else
                       "stop" if state.phase == "recording" else None),
            "ok": state.phase == "done" and state.ok,
            "session": state.session if state.phase == "done" else None,
            "said": said}
