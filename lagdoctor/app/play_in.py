"""Each game's Play in setting: the G-Helper mode a game is played in when Play, or Record when it starts, starts it
(app/mode_switch.py), kept in play-in.json in lag-doctor's folder. A game with no entry is played in whatever mode
G-Helper is in.

Games are named by the page's id for them (library.game_id: a hash, so the file holds no path), and modes by the page's
names (fixes/ghelper.MODES). The file is lag-doctor's own, but any program the player runs can write it, so it is read
as app/added.py reads its list: at most MAX_BYTES of it, at most MAX_GAMES entries, each a game id and a mode name, the
rest left out and named. A file that could not be read whole, or held an entry left out, is moved aside (UNREAD_NAME,
with the time) before a new one replaces it, and a new one is written beside it first and then moved over the old one.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from lagdoctor import stores
from lagdoctor.app import bridge
from lagdoctor.capture import target
from lagdoctor.fixes import ghelper

NAME = "play-in.json"
UNREAD_NAME = "play-in.unread-{stamp}.json"
VERSION = 1
MAX_GAMES = 500
MAX_BYTES = 64 << 10


def load(home: Path) -> tuple[dict[str, str], list[str]]:
    """{game id: mode name} and what could not be read (plain words; none when the file is not there yet)."""
    path = Path(home) / NAME
    problems = stores.Problems("the games' Play in settings")
    try:
        data = stores.read_bytes(path, MAX_BYTES)
    except ValueError as exc:
        try:
            there = stores.exists(path)            # never through a link onto a share: local_problem first
        except OSError:
            there = True
        return {}, [str(exc)] if there else []
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}, [f"{path} is not a list of Play in settings lag-doctor wrote"]
    if not isinstance(doc, dict) or doc.get("version") != VERSION or not isinstance(doc.get("games"), dict):
        return {}, [f"{path} is not a list of Play in settings lag-doctor wrote"]
    out: dict[str, str] = {}
    for game, mode in doc["games"].items():
        if len(out) >= MAX_GAMES:
            problems.add(f"{path} holds more than {MAX_GAMES} games; the rest were left out")
            break
        if not bridge.GAME_ID.fullmatch(game) or not isinstance(mode, str) or mode not in ghelper.MODES:
            problems.add(f"an entry that is not a game and a G-Helper mode: {stores.shown(game)}")
            continue
        out[game] = mode
    return out, problems.lines()


def _stamp() -> str:
    """The time an unread file is moved aside at, in its name (the tests replace this)."""
    return time.strftime("%Y%m%d-%H%M%S")


def save(home: Path, games: dict[str, str], *, unread: bool) -> None:
    """Write the settings in place of the old ones: written beside them first, so a write that fails leaves the old
    file as it was. `unread`: the old file held something load left out, so its bytes are moved aside, never
    overwritten. OSError, in plain words, for a home off the local disks or a write that failed."""
    home = Path(home)
    path = home / NAME
    why = target.local_problem(str(path))
    if why is not None:
        raise OSError(0, why)
    kept = {g: m for g, m in games.items() if bridge.GAME_ID.fullmatch(g) and m in ghelper.MODES}
    doc = {"version": VERSION, "games": dict(list(kept.items())[:MAX_GAMES])}
    temp = home / (NAME + ".new")
    temp.write_bytes(json.dumps(doc, indent=1).encode("utf-8"))
    if unread and os.path.lexists(path):
        stamp = _stamp()
        aside, n = home / UNREAD_NAME.format(stamp=stamp), 2
        while os.path.lexists(aside):
            aside = home / UNREAD_NAME.format(stamp=f"{stamp}-{n}")
            n += 1
        os.replace(path, aside)
    os.replace(temp, path)
