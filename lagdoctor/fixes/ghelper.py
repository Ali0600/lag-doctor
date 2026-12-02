"""G-Helper's mode, as the "Play in" setting of a game changes it (lag-doctor's window, app/mode_switch.py), and puts
it back once the game has closed. G-Helper is the open-source tool many ASUS laptops are run with instead of Armoury
Crate; its modes (Silent, Balanced, Turbo and the player's own) set the laptop's fans and power limits, and Windows'
power mode with them.

What G-Helper offers another program (its source at f4b1435, read 2026-12-01; docs/DECISIONS.md 2026-12-01):
- no command-line argument or message sets a mode, and it reads its settings file only as it starts;
- its direct-mode hotkeys, Ctrl+Shift+Alt with F16 (Silent), F17 (Balanced), F18 (Turbo), F19 and F20 (its custom modes
  3 and 4), which its maintainer points other programs to; lag-doctor presses them through winapi/modekeys.py, and only
  while a program holds them;
- its settings file, %APPDATA%\\GHelper\\config.json, which it writes about 2 seconds after each change: the mode in
  use (performance_mode), and the one kept for each power source (performance_0 on battery, performance_1 plugged in,
  which it applies again by itself at every charger change, wake and start). A mode sent while plugged in is kept as the
  plugged-in mode: that is why the switch is a journaled change that is put back (fixes/base.py).

The change is G-Helper's own mode for one power source, never the laptop's device (winapi/atkacpi.py only reads it):
- read: that source's mode from the settings file (performance_mode where G-Helper keeps none for the source yet, as
  G-Helper itself falls back);
- write: the mode's key, only on that power source, and only while the keys are G-Helper's defaults;
- readback: the settings file again, until it shows the mode (READBACK_S).
No report offers it (fixes/flow.NEVER_OFFERED): only a game's Play in setting asks for it.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from lagdoctor.fixes import catalog
from lagdoctor.fixes.base import ABSENT, Fix, FixPlan, is_absent

FOLDER, FILE = "GHelper", "config.json"
MAX_BYTES = 1 << 20                  # G-Helper's settings file is a few kilobytes; a bigger one is not read
READBACK_S = 10.0                    # G-Helper writes its file about 2 s after a change
READBACK_EVERY_S = 0.25
READ_TRIES, READ_AGAIN_S = 5, 0.02  # an open refused while G-Helper moves its new file over the old one
# The page's names for the modes, their G-Helper numbers (app/Mode/Modes.cs) and keys (winapi/modekeys.py).
MODES = {"silent": 2, "balanced": 0, "turbo": 1, "custom1": 3, "custom2": 4}
KEYS = {2: 0x7F, 0: 0x80, 1: 0x81, 3: 0x82, 4: 0x83}
NAMES = {2: "Silent", 0: "Balanced", 1: "Turbo"}
CUSTOM = (3, 4)                      # the custom modes that have a key; G-Helper numbers custom modes 3 to 19
MAX_NAME_CHARS = 60
SOURCES = {0: "on battery", 1: "plugged in"}
# Settings that change which keys G-Helper takes, or which of its kept modes a key changes.
KEY_SETTINGS = ("keybind_profile_0", "keybind_profile_1", "keybind_profile_2", "keybind_profile_3",
                "keybind_profile_4", "modifier_keybind_alt")
OTHER_KEYS = ("keybind_profile", "keybind_xgm", "keybind_overlay")     # G-Helper's other keys under the same modifiers


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def read_settings(path: Path) -> dict | None:
    """G-Helper's settings file as an object; None when it is not there. ValueError, in plain words, for a file that is
    too big or is not G-Helper's settings; OSError for one Windows would not read. G-Helper writes the file beside it
    and moves it over (AppConfig.WriteAtomic), and Windows refuses an open in that moment: tried again, briefly."""
    for attempt in range(READ_TRIES):
        try:
            with open(path, "rb") as f:
                data = f.read(MAX_BYTES + 1)
            break
        except FileNotFoundError:
            return None
        except PermissionError:
            if attempt == READ_TRIES - 1:
                raise
            time.sleep(READ_AGAIN_S)
    if len(data) > MAX_BYTES:
        raise ValueError("its settings file is too big to be G-Helper's")
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("its settings file could not be read") from None
    if not isinstance(doc, dict):
        raise ValueError("its settings file could not be read")
    return doc


def keys_changed(settings: dict) -> str | None:
    """Why G-Helper's mode keys may not be the ones lag-doctor presses, in plain words, or None at its defaults: keys
    turned off, moved to other keys or modifiers, another of its keys moved onto them, or its modes kept by charger
    rather than by plugged in or not (usbc_profile, which changes which kept mode a key sets)."""
    if settings.get("skip_hotkeys") == 1:
        return "G-Helper's mode keys are turned off in its settings"
    if any(k in settings for k in KEY_SETTINGS):
        return "G-Helper's mode keys were changed in its settings"
    if any(settings.get(k) in KEYS.values() for k in OTHER_KEYS):
        return "another of G-Helper's keys was moved onto its mode keys"
    if settings.get("usbc_profile") == 1:
        return "G-Helper keeps its modes by charger, which lag-doctor cannot tell apart"
    return None


def exists(settings: dict, mode: int) -> bool:
    """Whether G-Helper has this mode: Silent, Balanced and Turbo always, a custom one once it was made (mode_base_N);
    for one it does not have, its key selects Balanced (ModeControl.SetPerformanceMode)."""
    if mode in NAMES:
        return True
    base = settings.get(f"mode_base_{mode}")
    return mode in CUSTOM and _int(base) and base >= 0


def mode_name(settings: dict | None, mode: Any) -> str:
    """A mode's name: G-Helper's for its own three, the player's for a custom one (cleaned, as a game's name is)."""
    if not _int(mode):
        return "a mode lag-doctor does not know"
    if mode in NAMES:
        return NAMES[mode]
    if mode > 2:
        from lagdoctor import model
        given = model.clean_note((settings or {}).get(f"mode_name_{mode}"), MAX_NAME_CHARS)
        return given or f"Custom {mode - 2}"
    return "a mode lag-doctor does not know"


def offered(settings: dict) -> list[tuple[str, str]]:
    """(the page's name, the mode's name) for each mode a game may be played in: Silent, Balanced, Turbo, and each
    custom mode with a key that G-Helper has."""
    return [(key, mode_name(settings, n)) for key, n in MODES.items() if exists(settings, n)]


def _default_path() -> Path:
    """Where G-Helper keeps its settings for this user: the roaming AppData folder Windows names (the tests replace
    this: the real one is the owner's)."""
    from lagdoctor.winapi import folders
    return Path(folders.roaming_app_data()) / FOLDER / FILE


def _plugged_in() -> bool:
    from lagdoctor.winapi import power
    on_battery = power.power_status()["on_battery"]
    if on_battery is None:
        raise OSError(0, "Windows would not say whether the PC is plugged in")
    return not on_battery


class GHelper:
    """G-Helper as lag-doctor reaches it: its settings file (`path`, the user's own by default), its keys (`keys`,
    winapi/modekeys by default) and the power source (`plugged_in()`, Windows' by default)."""

    def __init__(self, path: Path | None = None, keys: Any = None, plugged_in: Callable[[], bool] | None = None
                 ) -> None:
        self._path = path
        if keys is None:
            from lagdoctor.winapi import modekeys as keys
        self.keys = keys
        self.plugged_in = plugged_in or _plugged_in

    def path(self) -> Path:
        return self._path if self._path is not None else _default_path()

    def settings(self) -> dict | None:
        return read_settings(self.path())

    def source(self) -> int:
        """G-Helper's name for the power source now: 1 plugged in, 0 on battery."""
        return 1 if self.plugged_in() else 0

    def press(self, mode: int) -> None:
        """Press the mode's key. OSError, in plain words, when its keys may not be G-Helper's or no program holds the
        key (G-Helper is not running: the key would reach the window in front)."""
        settings = self.settings()
        if settings is None:
            raise OSError(0, "G-Helper's settings file is not there")
        why = keys_changed(settings)
        if why is not None:
            raise OSError(0, why)
        if not self.keys.held(KEYS[mode]):
            raise OSError(0, "G-Helper is not running")
        self.keys.press(KEYS[mode])


def _params(params: dict[str, Any]) -> tuple[int, int]:
    mode, source = params.get("mode"), params.get("source")
    if not (_int(mode) and mode in KEYS) or not (_int(source) and source in SOURCES):
        raise ValueError("that is not one of G-Helper's modes lag-doctor can switch to")
    return mode, source


@catalog.register
class GHelperModeFix(Fix):
    """G-Helper's mode for one power source: params {"mode": its number, one with a key; "source": 1 plugged in, 0 on
    battery}."""
    id = "ghelper_mode"
    title = "G-Helper's mode"

    def __init__(self, ghelper: GHelper | None = None) -> None:
        self.ghelper = ghelper if ghelper is not None else GHelper()
        self._sent: Any = None

    def target(self, params: dict[str, Any]) -> str:
        return f"G-Helper's mode while {SOURCES.get(params.get('source'), 'plugged in')}"

    def read(self, params: dict[str, Any]) -> Any:
        _mode, source = _params(params)
        settings = self.ghelper.settings()
        if settings is None:
            raise OSError(0, "G-Helper's settings file is not there")
        for key in (f"performance_{source}", "performance_mode"):
            if _int(settings.get(key)):
                return settings[key]
        return ABSENT

    def write(self, params: dict[str, Any], value: Any) -> None:
        _mode, source = _params(params)
        if not (_int(value) and value in KEYS):
            raise ValueError("lag-doctor has no key for that G-Helper mode")
        if self.ghelper.source() != source:
            raise OSError(0, f"the PC is not {SOURCES[source]} now")
        self._sent = value
        self.ghelper.press(value)

    def wanted(self, params: dict[str, Any], current: Any) -> Any:
        return _params(params)[0]

    def readback(self, params: dict[str, Any]) -> Any:
        """The settings file again, until it shows the mode last sent or READBACK_S has passed: G-Helper writes it a
        moment after it changed mode. A file that cannot be read just then is looked at again, until the same bound."""
        deadline = time.monotonic() + READBACK_S
        while True:
            try:
                got = self.read(params)
            except (OSError, ValueError):
                if time.monotonic() >= deadline:
                    raise
            else:
                if got == self._sent or time.monotonic() >= deadline:
                    return got
            time.sleep(READBACK_EVERY_S)

    def describe(self, before: Any, after: Any) -> str:
        try:
            settings = self.ghelper.settings()
        except (OSError, ValueError):
            settings = None

        def shown(v: Any) -> str:
            return "not set" if is_absent(v) else mode_name(settings, v)
        return f"{self.title}: {shown(before)} to {shown(after)}"

    @classmethod
    def stands_alone(cls, params: dict[str, Any]) -> bool:
        return True                          # a mode's number means the same mode however long ago it was asked for

    def plan(self, params: dict[str, Any]) -> FixPlan:
        """The plan, refused (ValueError, in plain words) for a mode G-Helper does not have, or when it is in a mode
        lag-doctor could not put back afterwards (one with no key, or none kept)."""
        mode, _source = _params(params)
        settings = self.ghelper.settings()
        if settings is None:
            raise OSError(0, "G-Helper's settings file is not there")
        if not exists(settings, mode):
            raise ValueError(f"G-Helper has no {mode_name(settings, mode)} mode now")
        plan = super().plan(params)
        if not (_int(plan.before) and plan.before in KEYS):
            raise ValueError(f"G-Helper is in {mode_name(settings, plan.before)}, which lag-doctor has no key to put "
                             "back afterwards")
        return plan
