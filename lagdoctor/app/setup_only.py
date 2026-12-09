"""Each game's "When it starts" choice: the games whose Play, Record when it starts and desktop icon save the game's setup
once it runs, and record nothing (`watch --setup-only`, DECISIONS 2026-12-08), kept in setup-only.json in lag-doctor's
folder. A game not listed is recorded, as before.

Games are named by the page's id for them (library.game_id: a hash, so the file holds no path). The file is
lag-doctor's own, but any program the player runs can write it, so it is read as app/play_in.py reads its settings: at
most MAX_BYTES of it, at most MAX_GAMES entries, each a game id, the rest left out and named. A file that could not be
read whole, or held an entry left out, is moved aside (UNREAD_NAME, with the time) before a new one replaces it, and a
new one is written beside it first and then moved over the old one.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from lagdoctor import stores
from lagdoctor.app import bridge
from lagdoctor.capture import target

NAME = "setup-only.json"
UNREAD_NAME = "setup-only.unread-{stamp}.json"
VERSION = 1
MAX_GAMES = 500
MAX_BYTES = 64 << 10


def load(home: Path) -> tuple[set[str] | None, list[str]]:
    """The game ids whose setup is saved instead of recorded, and what could not be read (plain words; none when the
    file is not there yet). None in place of the ids when the file is there but could not be read whole (too large,
    locked, a link off the local disks, not JSON, not lag-doctor's version): then no game's choice is known, which the
    game's page says, and each game is recorded; an entry left out alone (not a game, past MAX_GAMES) keeps the rest."""
    path = Path(home) / NAME
    problems = stores.Problems("the games' When it starts choices")
    try:
        data = stores.read_bytes(path, MAX_BYTES)
    except ValueError as exc:
        try:
            there = stores.exists(path)            # never through a link onto a share: local_problem first
        except OSError:
            there = True
        return (None, [str(exc)]) if there else (set(), [])
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, [f"{path} is not a list of games lag-doctor wrote"]
    if not isinstance(doc, dict) or doc.get("version") != VERSION or not isinstance(doc.get("games"), list):
        return None, [f"{path} is not a list of games lag-doctor wrote"]
    out: set[str] = set()
    for game in doc["games"]:
        if len(out) >= MAX_GAMES:
            problems.add(f"{path} holds more than {MAX_GAMES} games; the rest were left out")
            break
        if not isinstance(game, str) or not bridge.GAME_ID.fullmatch(game):
            problems.add(f"an entry that is not a game: {stores.shown(game)}")
            continue
        out.add(game)
    return out, problems.lines()


def _stamp() -> str:
    """The time an unread file is moved aside at, in its name (the tests replace this)."""
    return time.strftime("%Y%m%d-%H%M%S")


def save(home: Path, games: set[str], *, unread: bool) -> None:
    """Write the choices in place of the old ones: written beside them first, so a write that fails leaves the old
    file as it was. `unread`: the old file held something load left out, so its bytes are moved aside, never
    overwritten. OSError, in plain words, for a home off the local disks or a write that failed."""
    home = Path(home)
    path = home / NAME
    why = target.local_problem(str(path))
    if why is not None:
        raise OSError(0, why)
    kept = sorted(g for g in games if isinstance(g, str) and bridge.GAME_ID.fullmatch(g))
    doc = {"version": VERSION, "games": kept[:MAX_GAMES]}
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
