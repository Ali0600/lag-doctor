"""A stand-in G-Helper for Play in's tests (fixes/ghelper.py, app/mode_switch.py): the real GHelper reader over a
settings file of the test's own, with stand-in keys that change that file the way G-Helper does when its key is
pressed, and a power source the test sets. Nothing here reaches this PC's keys or its own G-Helper."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from lagdoctor.fixes import ghelper
from lagdoctor.winapi import modekeys

MODE_OF_KEY = {vk: mode for mode, vk in ghelper.KEYS.items()}


class Keys:
    """winapi/modekeys' stand-in: `held` the keys a program holds (all of G-Helper's by default), `pressed` each key
    pressed, and on a press the settings file changed as G-Helper changes it (`takes`: False for a G-Helper that
    ignores the key). `refuse`, an exception, is what held raises; `locked`, the sign-in screen in front."""

    def __init__(self, fake: "FakeGHelper") -> None:
        self.fake = fake
        self.held_keys = set(ghelper.KEYS.values())
        self.pressed: list[int] = []
        self.takes = True
        self.refuse: BaseException | None = None
        self.locked = False                  # the sign-in screen, or a prompt, has the input

    def on_users_desktop(self) -> bool:
        return not self.locked

    def held(self, vk: int) -> bool:
        if self.refuse is not None:
            raise self.refuse
        return vk in self.held_keys

    def press(self, vk: int) -> None:
        if vk not in self.held_keys:
            raise modekeys.NotSent(0, "no program holds that key, so it was not sent")
        self.pressed.append(vk)
        if self.takes:
            self.fake.switched(MODE_OF_KEY[vk])


class FakeGHelper(ghelper.GHelper):
    """G-Helper with its settings file at <folder>\\GHelper\\config.json, in `mode` for the power source the test
    sets (`plugged`), with `extra` settings, running from <folder>\\program (`running`: False for none)."""

    def __init__(self, folder: Path, mode: int = 2, plugged: bool = True, extra: dict | None = None) -> None:
        self.plugged = plugged
        self.running = True
        self.program_dir = Path(folder) / "program"
        self.program_dir.mkdir(parents=True, exist_ok=True)
        path = Path(folder) / ghelper.FOLDER / ghelper.FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        super().__init__(path=path, keys=None, plugged_in=lambda: self.plugged,
                         program=lambda: str(self.program_dir) if self.running else None)
        self.keys = Keys(self)
        source = 1 if plugged else 0
        self.write({"performance_mode": mode, f"performance_{source}": mode, **(extra or {})})

    def read(self) -> dict:
        deadline = time.monotonic() + 5.0
        while True:
            try:
                return json.loads(self.path().read_text(encoding="utf-8"))
            except PermissionError:                 # moved over just now (Windows)
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)

    def write(self, settings: dict) -> None:
        """As G-Helper writes it: beside it first, then moved over it, so a reader never meets half a file."""
        temp = self.path().with_suffix(".new")
        temp.write_text(json.dumps(settings), encoding="utf-8")
        deadline = time.monotonic() + 5.0
        while True:
            try:
                os.replace(temp, self.path())
                return
            except PermissionError:                 # a reader has it open just now (Windows)
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)

    def switched(self, mode: int) -> None:
        """What G-Helper does on a mode key: a mode it does not have is Balanced; the mode is kept for the power source
        now, and as the mode in use."""
        settings = self.read()
        if not ghelper.exists(settings, mode):
            mode = 0
        settings[f"performance_{1 if self.plugged else 0}"] = mode
        settings["performance_mode"] = mode
        self.write(settings)

    def mode(self) -> int:
        return self.read()["performance_mode"]
