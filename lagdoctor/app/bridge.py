"""The bridge: the only way the page reaches Python, and its policy as pure functions.

The window trusts a web message only from lag-doctor's own page (origin_ok), lets the view navigate only once, to that
page (navigation_allowed), and turns each message into a Request with every field checked (parse) before anything
acts on it. The page names sessions and games only by the ids the app gave it; library.py resolves an id against its
own listing, never by joining it to a path. tests/test_app_bridge.py holds each of these, with negative cases.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

APP_HOST = "app.lagdoctor.example"          # RFC 6761 name, one host for the bundled files (research note, section 3)
APP_ORIGIN = "https://" + APP_HOST
ENTRY = APP_ORIGIN + "/index.html"
# The second host, for the games' cover art (M6): no folder is mapped to it. The window answers each of its image
# requests itself (WebResourceRequested), by game id only, with bytes the app read from a store's cache.
ART_HOST = "art.lagdoctor.example"
ART_ORIGIN = "https://" + ART_HOST
ART_FILTER = ART_ORIGIN + "/*"
MAX_MESSAGE_CHARS = 16 * 1024              # a request is a few dozen characters; anything longer is refused unread
MAX_ID = 2 ** 31 - 1

# What the page may ask for, and the fields each request carries besides its id: {kind: {field: checker}}.
# A session folder's name (capture.session.session_dir), never ending in a dot: Windows drops a last dot from a path,
# so one would name the folder of the same name without it.
SESSION_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[\w.-]{0,63}[\w-]")
GAME_ID = re.compile(r"g-[0-9a-f]{16}")
DRAFT_ID = re.compile(r"d-[0-9a-f]{16}")          # a program the player chose, before it is added (screen 6)
MAX_NAME_CHARS = 400                               # a name the player typed; the app keeps 200 of it (stores.name)
MAX_DELETE = 100                                   # recordings one Delete names: a hundred ids are about 9,000 characters
PLAN_ID = re.compile(r"p-[0-9a-f]{16}")            # a change Apply showed, before it is applied
ENTRY_ID = re.compile(r"[0-9a-f]{12}")             # a change in the fix journal (fixes/journal.py's ids)
MAX_UNDO_ALL = 200                                 # changes one Undo all names: 200 ids are about 3,200 characters


def _session(v: Any) -> bool:
    return isinstance(v, str) and SESSION_ID.fullmatch(v) is not None     # one part: no ".." can be one


def _game(v: Any) -> bool:
    return isinstance(v, str) and GAME_ID.fullmatch(v) is not None


def game_ok(v: Any) -> bool:
    """A game's id, as the page, a desktop icon's command line or a second start may name one."""
    return _game(v)


def _draft(v: Any) -> bool:
    return isinstance(v, str) and DRAFT_ID.fullmatch(v) is not None


def _name(v: Any) -> bool:
    return isinstance(v, str) and len(v) <= MAX_NAME_CHARS      # an empty one is the app's to refuse, in words


def _sessions(v: Any) -> bool:
    """One to MAX_DELETE session ids, none twice."""
    return isinstance(v, list) and 1 <= len(v) <= MAX_DELETE and all(_session(s) for s in v) and len(set(v)) == len(v)


def _count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_ID


def _plan(v: Any) -> bool:
    return isinstance(v, str) and PLAN_ID.fullmatch(v) is not None


def entry_ok(v: Any) -> bool:
    """A fix journal entry's id, as the page may name one: the app offers Undo only for an id of this shape."""
    return isinstance(v, str) and ENTRY_ID.fullmatch(v) is not None


def _entries(v: Any) -> bool:
    """One to MAX_UNDO_ALL journal entry ids, none twice."""
    return (isinstance(v, list) and 1 <= len(v) <= MAX_UNDO_ALL and all(entry_ok(e) for e in v)
            and len(set(v)) == len(v))


def _flag(v: Any) -> bool:
    return isinstance(v, bool)


# A game's Play in setting: none ("" leaves G-Helper's mode as it is) or one of fixes/ghelper.MODES' names, which a
# test holds equal to these.
PLAY_MODES = ("", "silent", "balanced", "turbo", "custom1", "custom2")


def _play_mode(v: Any) -> bool:
    return isinstance(v, str) and v in PLAY_MODES


REQUESTS = {
    "library": {},
    "game": {"game": _game},
    "results": {"session": _session},
    "moment": {"session": _session, "event": _count},
    "compare": {"a": _session, "b": _session},
    "settings": {},
    "open_report": {"session": _session},
    "open_folder": {},
    "test_sound": {},
    "record": {},                  # start recording the game that is running (M4)
    "play": {"game": _game},       # start an installed store game and record it from its start (M6)
    "wait": {"game": _game},       # Record when it starts: the folder wait, for a game the player starts (screen 6)
    "make_shortcut": {"game": _game},     # a desktop icon that starts the game's Play or Record when it starts
    "pick_game": {},               # Windows' Open dialog, for the program of a game to add (screen 6)
    "add_game": {"draft": _draft, "name": _name},     # add the program chosen, by the name the player gave it
    "remove_game": {"game": _game},                   # take a game added by hand out of the Library
    "rename_game": {"game": _game, "name": _name},    # change the name a game added by hand shows by
    "play_in": {"game": _game, "mode": _play_mode},   # the G-Helper mode a game is played in ("" leaves it as it is)
    "setup_only": {"game": _game, "on": _flag},       # When it starts: save the game's setup only (on), or record it
    "setup": {"session": _session},                   # a setup save's page: its setup and what changed since
    "delete_recordings": {"game": _game, "sessions": _sessions},    # recordings of that game, to the Recycle Bin
    "plan_fix": {"session": _session, "finding": _count, "fix": _count},   # what Apply would change, by its place
    "apply_fix": {"plan": _plan},                     # make the change Apply showed
    "changes": {},                                    # the changes lag-doctor made that are still in place
    "undo_change": {"entry": entry_ok, "force": _flag},    # put one back (force: even if it was changed since)
    "undo_all": {"entries": _entries},                # put back each of those the list showed, newest first
    "stop_recording": {},
    "cancel_recording": {},
    "recording": {},               # where that recording has got to
}
# Messages that are not requests: the page is ready, or it let go of a shared buffer the app sent it.
NOTICES = {"ready": {}, "frames_done": {"token": _count}}


@dataclass(frozen=True)
class Request:
    kind: str
    id: int = 0
    args: dict[str, Any] = field(default_factory=dict)


def origin_ok(source: Any) -> bool:
    """True only for a document of lag-doctor's own host: https, that exact host, no port, no user info."""
    if not isinstance(source, str) or not source:
        return False
    try:
        parts = urllib.parse.urlsplit(source)
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.hostname == APP_HOST and port is None
            and parts.username is None and parts.password is None)


def navigation_allowed(uri: Any, first: bool) -> bool:
    """Only the first navigation of a view, and only to the entry page; everything later is refused."""
    if not first or not origin_ok(uri):
        return False
    parts = urllib.parse.urlsplit(uri)
    return parts.path == "/index.html" and not parts.query and not parts.fragment


def art_url(game_id: str) -> str:
    """Where the page asks for a game's cover: the art host, the game's id as the whole path."""
    if not _game(game_id):
        raise ValueError(f"not a game id: {game_id!r}")
    return f"{ART_ORIGIN}/{game_id}"


def art_id(uri: Any) -> str | None:
    """The game id an art request names, or None for anything but art_url's form exactly: https, the art host as
    written there (so no port, no user info, no other case), no query, no fragment, and the path one game id."""
    if not isinstance(uri, str):
        return None
    try:
        parts = urllib.parse.urlsplit(uri)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc != ART_HOST or parts.query or parts.fragment:
        return None
    gid = parts.path[1:] if parts.path.startswith("/") else None
    return gid if gid is not None and _game(gid) else None


def parse(text: Any) -> Request | None:
    """The Request (or notice) a web message's JSON holds, or None for anything else: too long, not JSON, an
    unknown type or kind, a field missing, an extra field, or a field of the wrong shape."""
    if not isinstance(text, str) or len(text) > MAX_MESSAGE_CHARS:
        return None
    try:
        msg = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(msg, dict):
        return None
    kind = msg.get("type")
    if kind == "request":
        name = msg.get("kind")
        spec = REQUESTS.get(name) if isinstance(name, str) else None
        if spec is None or not _count(msg.get("id")) or msg.get("id") == 0:
            return None
        extra = set(msg) - {"type", "kind", "id"} - set(spec)
    elif isinstance(kind, str) and kind in NOTICES:
        name, spec = kind, NOTICES[kind]
        extra = set(msg) - {"type"} - set(spec)
    else:
        return None
    if extra or any(not check(msg.get(key)) for key, check in spec.items()):
        return None
    return Request(kind=name, id=msg.get("id", 0) if kind == "request" else 0,
                   args={key: msg[key] for key in spec})


# A second start of the app (`lagdoctor app --play <game id>`, a game's desktop icon) hands the open window its game
# through WM_COPYDATA (main.hand_over, window.take_hand_over): this number, then the game's id in ASCII, exactly
# GAME_ID_BYTES long. Any program of the player's can send it, so the window takes it as it takes a page request: the
# id checked here, then resolved against the Library only (App.play_from_shortcut).
HAND_OVER = 0x4C44504C                     # "LDPL"
GAME_ID_BYTES = 18                         # "g-" and 16 hex digits


def hand_over_bytes(game: str) -> bytes:
    """What a second start sends for `game`; ValueError for anything but a game id."""
    if not _game(game):
        raise ValueError("not a game id")
    return game.encode("ascii")


def hand_over_game(number: int, data: bytes) -> str | None:
    """The game id a WM_COPYDATA from a second start carries, or None for anything else."""
    if number != HAND_OVER or not isinstance(data, bytes):
        return None
    try:
        game = data.decode("ascii")
    except UnicodeDecodeError:
        return None
    return game if _game(game) else None


def reply(request_id: int, data: Any = None, error: str | None = None) -> dict[str, Any]:
    """The answer to a request: its data, or a plain sentence saying why there is none."""
    if error is not None:
        return {"type": "reply", "id": request_id, "ok": False, "error": error}
    return {"type": "reply", "id": request_id, "ok": True, "data": data}


def push(kind: str, data: Any) -> dict[str, Any]:
    """What the app sends unasked: the newest state of something the page shows (the running recording, whose
    "seq" lets the page keep the newest when two arrive out of turn)."""
    return {"type": "push", "kind": kind, "data": data}
