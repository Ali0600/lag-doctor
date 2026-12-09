"""A game's desktop icon: a shell link that starts the game's Play, or its Record when it starts, in lag-doctor's
window.


"Make a desktop icon" on a game's page (App.do_make_shortcut) writes `<game> (lag-doctor).lnk` on the player's Desktop
(DECISIONS 2026-12-07). Its target is the program running lag-doctor's window (pythonw.exe beside it), its arguments
`-m lagdoctor app --play <game id>`, so a double-click opens the window, or hands the game to the one already open,
and starts the game as Play does: lag-doctor still starts no game itself. The stores' own icons are never touched.

Only a game a store lists or the player added gets one: their ids last (library.game_id of the store's id, or of the
added program's path), where a game known only from its recordings gets a new id once a store lists it or it is added.
The picture is the game's program when one passes added.check_program (a local disk: Explorer reads an icon's file each
time it draws the desktop, and one on a share would be fetched from the network), else lag-doctor's own. Each icon has
an AppUserModel ID of its own, so a pinned one stands for its game only. A file of the same name is replaced only when
it is lag-doctor's icon for the same game (its arguments are this game's); anything else there is left as it is.
"""
from __future__ import annotations

import os
import re
import sys
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from lagdoctor.app import ICON, added, bridge
from lagdoctor.winapi import shelllink

SUFFIX = " (lag-doctor).lnk"
MAX_NAME_CHARS = 80                       # of the game's name, before the suffix: the desktop shows a short line
APP_ID_PREFIX = "LagDoctor.Play."         # plus the game id's 16 hex digits; lagdoctor.app.APP_ID is the window's
NOT_IN_NAMES = set('<>:"/\\|?*')         # what a Windows file name cannot hold
# Written into each icon once, and the icon follows the game's "When it starts" (a recording, or its setup saved only)
# as it is when the icon is double-clicked: words that hold for both.
DESCRIPTION = {
    "play": "Starts {name} from {store} through lag-doctor.",
    "wait": "Has lag-doctor wait for {name} to start.",
}


class Taken(Exception):
    """A file of the icon's name is on the desktop and is not lag-doctor's icon for this game: left as it is."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


@dataclass(frozen=True)
class Spec:
    """Everything an icon holds, worked out before anything is written (Shortcuts.spec)."""
    file_name: str
    target: str
    arguments: str
    working_dir: str
    icon: str
    description: str
    app_id: str


@dataclass(frozen=True)
class Made:
    path: Path
    file_name: str
    replaced: bool           # lag-doctor's own icon for this game was there already, and was written again


def file_name(name: str) -> str:
    """The icon's file name for a game named `name`: what a Windows file name cannot hold becomes a space, the name
    is cut to MAX_NAME_CHARS, ends neither in a dot nor a space (Windows drops them), and its part before a first dot
    is never one of Windows' devices (each dot that would leave one before it becomes a space); "game" when nothing
    is left."""
    text = "".join(" " if c in NOT_IN_NAMES or unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c
                   for c in str(name))
    text = re.sub(r"\s+", " ", text).strip()[:MAX_NAME_CHARS].rstrip(" .")
    while "." in text and text.split(".", 1)[0].rstrip(" ").casefold() in added.DEVICES:   # "Aux. Rally": AUX
        text = re.sub(r"\s+", " ", text.replace(".", " ", 1)).strip()
    return (text or "game") + SUFFIX


def arguments(game: str) -> str:
    """The icon's command line after its program: `-m lagdoctor app --play <game id>`."""
    if not isinstance(game, str) or bridge.GAME_ID.fullmatch(game) is None:
        raise ValueError("not a game id")
    return f"-m lagdoctor app --play {game}"


def window_program() -> str:
    """The program the icon starts: pythonw.exe beside the one running lag-doctor's window (the MSI's Start-menu
    shortcut starts the same), so no console opens; the running program itself when there is none."""
    exe = Path(sys.executable)
    windowed = exe.with_name("pythonw.exe")
    return str(windowed if windowed.is_file() else exe)


def _desktop() -> str:
    """The player's Desktop, wherever Windows keeps it (OneDrive can move it): tests/conftest.py's _no_real_desktop
    refuses this in every test."""
    from lagdoctor.winapi import folders
    return folders.desktop()


class Shortcuts:
    """Makes a game's desktop icon. `desktop()` names the folder (the player's Desktop by default, which only App's run
    passes), `target` the program the icon starts (window_program by default)."""

    def __init__(self, *, desktop: Callable[[], str] | None = None, target: str | None = None,
                 default_icon: Path = ICON) -> None:
        self.desktop = desktop
        self.target = target
        self.default_icon = default_icon
        self.lock = threading.Lock()            # the window's workers make one icon at a time

    def spec(self, game: str, name: str, how: str, store: str, picture: str | None) -> Spec:
        target = self.target or window_program()
        return Spec(file_name=file_name(name), target=target, arguments=arguments(game),
                    working_dir=str(Path(target).parent),
                    icon=picture if picture and len(picture) <= shelllink.MAX_PATH_CHARS else str(self.default_icon),
                    description=DESCRIPTION[how].format(name=name, store=store or "its store")[
                        :shelllink.MAX_DESCRIPTION],
                    app_id=APP_ID_PREFIX + game[2:])

    def make(self, spec: Spec) -> Made:
        """Write the icon on the desktop and read it back; Taken when a file of its name is there that is not
        lag-doctor's icon for the same game, OSError when Windows refused (a written icon that reads back otherwise
        is removed)."""
        with self.lock:                         # the check, the write and the read-back, as one
            return self._make(spec)

    def _make(self, spec: Spec) -> Made:
        folder = Path((self.desktop or _desktop)())
        path = folder / spec.file_name
        if path.parent != folder or path.name != spec.file_name:
            raise Taken(spec.file_name)                         # file_name holds no separator; never leave the folder
        replaced = os.path.lexists(path)                        # a link leading nowhere counts: never written through
        if replaced:
            try:
                there = shelllink.read(path)                    # a folder, or a file that is no link, cannot be read
            except (OSError, ValueError):
                raise Taken(spec.file_name) from None
            if there.get("arguments") != spec.arguments:
                raise Taken(spec.file_name)
        shelllink.write(path, target=spec.target, arguments=spec.arguments, working_dir=spec.working_dir,
                        icon=spec.icon, icon_index=0, description=spec.description, app_id=spec.app_id)
        back = shelllink.read(path)
        wanted = {"target": spec.target, "arguments": spec.arguments, "working_dir": spec.working_dir,
                  "icon": spec.icon, "icon_index": 0, "app_id": spec.app_id}
        if {k: back.get(k) for k in wanted} != wanted:
            path.unlink(missing_ok=True)
            raise OSError(0, "the icon Windows wrote reads back otherwise, so it was removed")
        return Made(path=path, file_name=spec.file_name, replaced=replaced)
