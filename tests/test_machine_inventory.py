"""The inventory: every DESIGN key, its decoding rules, its failure handling, and one live run.

The fake-machine tests replace the winapi readers with fixed answers (this laptop's, from the research) and
point every registry read at the reg_sandbox key, so the values under test are planted, not whatever this PC
has. Win32_DeviceGuard runs as a real child process; the fakes swap PowerShell for a small Python child.
"""
from __future__ import annotations

import collections
import ctypes
import json
import os
import struct
import subprocess
import sys
import threading
import time
import winreg
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

import psutil
import pytest

from lagdoctor.capture import gamefiles, inventory
from lagdoctor.fixes.base import ABSENT
from lagdoctor.fixes.registry import dword, sz
from lagdoctor.winapi import display, dxgi, nvapi, power, storage

REAL_NVIDIA_READ = nvapi.read

POWERSHELL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" \
    / "powershell.exe"
EXE = r"D:\SteamLibrary\steamapps\common\Some Game\Game.exe"
INTEL = {"luid": "0x00000000_0x00010c49", "name": "Intel(R) UHD Graphics", "vendor": "intel", "vendor_id": 0x8086,
         "vram_mb": 128, "integrated": True, "software": False, "hags": False, "hybrid": "integrated",
         "pci": "00:02.0"}
NVIDIA = {"luid": "0x00000000_0x00010f83", "name": "NVIDIA GeForce RTX 3070 Laptop GPU", "vendor": "nvidia",
          "vendor_id": 0x10DE, "vram_mb": 8018, "integrated": False, "software": False, "hags": True,
          "hybrid": "discrete", "pci": "01:00.0"}
BASIC = {"luid": "0x00000000_0x00010ef4", "name": "Microsoft Basic Render Driver", "vendor": "microsoft",
         "vendor_id": 0x1414, "vram_mb": 0, "integrated": False, "software": True, "hags": False, "hybrid": None,
         "pci": None}
PANEL = {"device": "\\\\.\\DISPLAY1", "name": "Generic PnP Monitor", "adapter_luid": INTEL["luid"],
         "internal": True, "primary": True, "width": 1920, "height": 1080, "hz": 144.003, "max_hz": 144,
         "modes_hz": [60, 144]}
SCHEMES = [("381b4222-f694-41f0-9685-ff5bb260df2e", "Balanced"), ("64a64f24-65b9-4b56-befd-5ec1eaced9b3", "Silent")]
# This laptop's "Silent" plan, read on 2026-11-05: the CPU set exactly as in Balanced.
PLAN = {"max_cpu_ac": 100, "max_cpu_dc": 100, "max_cpu1_ac": 100, "max_cpu1_dc": 100, "boost_ac": 2, "boost_dc": 2,
        "cooling_ac": 1, "cooling_dc": 0}
# What the game's folder held (capture/gamefiles.py, tested on real folders in tests/test_gamefiles.py).
EXE_FILE = (123_456_789, "2026-11-01T10:00:00+00:00")
DROP_INS = {"folder": r"D:\SteamLibrary\steamapps\common\Some Game", "more": 0,
            "files": [{"path": r"D:\SteamLibrary\steamapps\common\Some Game\dxgi.dll", "name": "dxgi.dll",
                       "bytes": 2048, "modified": "2026-11-01T10:00:00+00:00", "sha256": "a" * 64, "why": None}]}
NOT_UNREAL = {"found": False, "project": None, "looked_in": [], "config": [], "config_more": 0, "mods": [],
              "mods_more": 0}
# A made-up NVIDIA driver (winapi/nvapi.read's answer, tested on a stand-in library in tests/test_nvapi.py): the global
# profile caps the frame rate at 60, and the game has a profile of its own that forces vertical sync on.
FPS, VSYNC = nvapi.SETTINGS["max_fps"][0], nvapi.SETTINGS["vsync"][0]
FORCE_ON, PASSIVE = 0x47814940, 0x60925292          # NvApiDriverSettings.h: VSYNCMODE_FORCEON, VSYNCMODE_PASSIVE


def nv_answer(exe, ids, game=None, glob=None, found=True):
    glob = {FPS: {"value": 60, "location": 0}} if glob is None else glob
    game = {VSYNC: {"value": FORCE_ON, "location": 0}} if game is None else game
    return {"load_s": 0.27, "global": {"name": "Base Profile", "settings": {i: glob.get(i) for i in ids}},
            "game": None if exe is None else {"found": found, "name": "Some Game" if found else None,
                                              "settings": {i: game.get(i) for i in ids} if found else None}}


def nv_defaults(**changed) -> dict:
    """nvidia_profile's settings with each at the driver's default, but those given."""
    out = {key: {"game": d, "from": "default", "global": d} for key, (_, d) in nvapi.SETTINGS.items()}
    out.update(changed)
    return out


NV_PROFILE = {"state": "read", "why": None, "scope": "game", "own_profile": True, "profile": "Some Game",
              "global_profile": "Base Profile",
              "settings": nv_defaults(max_fps={"game": 60, "from": "global", "global": 60},
                                      vsync={"game": FORCE_ON, "from": "game", "global": PASSIVE})}


def guard_child(script: str) -> list[str]:
    """A stand-in for the PowerShell query: a Python child running `script`.

    The base interpreter, not the venv's python.exe: that one is a launcher, and killing it would leave the
    real interpreter running with our pipe (docs/learnings.md).
    """
    return [sys._base_executable, "-I", "-c", script]


def guard_answer(running: list[int]) -> list[str]:
    return guard_child(f"print({json.dumps(json.dumps({'vbs': 2, 'running': running}))})")


@pytest.fixture(autouse=True)
def _fresh_device_guard_cache(monkeypatch):
    monkeypatch.setattr(inventory, "_device_guard_cache", None)


@pytest.fixture
def machine(monkeypatch, reg_sandbox):
    """A fake machine with this laptop's answers; tests change single facts on it."""
    state = {"adapters": [INTEL, NVIDIA, BASIC], "displays": [PANEL], "slider_calls": [], "personality_calls": [],
             "personality": "balanced"}
    monkeypatch.setattr(dxgi, "list_adapters", lambda: [dict(a) for a in state["adapters"]])
    monkeypatch.setattr(display, "list_displays", lambda: [dict(d) for d in state["displays"]])
    monkeypatch.setattr(power, "power_status", lambda: {"on_battery": False, "battery_pct": 100, "saver": False})
    monkeypatch.setattr(power, "battery_present", lambda: True)
    monkeypatch.setattr(power, "active_scheme", lambda: SCHEMES[1])
    monkeypatch.setattr(power, "list_schemes", lambda: list(SCHEMES))
    monkeypatch.setattr(power, "plan_settings", lambda guid: state.setdefault("plan_for", []).append(guid) or dict(PLAN))
    monkeypatch.setattr(power, "slider_mode", lambda on_ac: state["slider_calls"].append(on_ac) or "balanced")
    monkeypatch.setattr(power, "scheme_personality", lambda scheme, on_ac: state["personality_calls"].append(
        (scheme, on_ac)) or state["personality"])
    monkeypatch.setattr(power, "effective_mode", lambda timeout_s=1.0: "balanced")
    monkeypatch.setattr(storage, "media_type", lambda path: "SSD")
    monkeypatch.setattr(storage, "free_gb", lambda path: 68.8149)
    monkeypatch.setattr(inventory, "_cpu_sets", lambda: [(0, c, 1) for c in range(0, 12, 2) for _ in (0, 1)]
                        + [(0, c, 0) for c in range(12, 16)])
    monkeypatch.setattr(inventory, "_ram_gb", lambda: 31.6)
    monkeypatch.setattr(inventory, "_device_guard_argv", lambda: guard_answer([2]))
    monkeypatch.setattr(inventory, "_exe_file", lambda exe: state.setdefault("exe_file_for", []).append(exe)
                        or EXE_FILE)
    monkeypatch.setattr(gamefiles, "drop_ins", lambda exe, prints=None: state.setdefault("drop_ins_for", []).append(
        (exe, prints)) or json.loads(json.dumps(DROP_INS)))
    monkeypatch.setattr(gamefiles, "unreal", lambda exe, prints=None, user_folders=None: state.setdefault(
        "unreal_for", []).append((exe, prints)) or dict(NOT_UNREAL))
    # The build lag-doctor says it is (lagdoctor/build.py, tested on made-up trees): never this checkout's .git.
    monkeypatch.setattr(inventory.own_build, "identity", lambda root=None: dict(MADE_UP_BUILD))
    # A made-up NVIDIA driver: never this PC's own settings (tests/conftest.py fails a test that reaches them).
    monkeypatch.setattr(nvapi, "read", lambda exe, ids: state.setdefault("nvidia_for", []).append(
        (exe, list(ids))) or nv_answer(exe, ids))
    reg = reg_sandbox
    reg.set("HKLM", inventory.NT_CURRENT_VERSION, "ProductName", sz("Windows 10 Home"))
    reg.set("HKLM", inventory.NT_CURRENT_VERSION, "UBR", dword(4321))
    reg.set("HKLM", inventory.NT_CURRENT_VERSION, "DisplayVersion", sz("25H2"))
    reg.set("HKLM", inventory.BIOS_KEY, "BIOSVersion", sz("X123.45 "))
    reg.set("HKLM", inventory.BIOS_KEY, "BIOSReleaseDate", sz("04/07/2021"))
    reg.set("HKLM", inventory.CPU_KEY, "ProcessorNameString", sz("12th Gen Intel(R) Core(TM) i7-12650H  "))
    reg.set("HKCU", inventory.GAME_CONFIG_STORE, "GameDVR_Enabled", dword(1))
    state["registry"] = reg
    return state


MADE_UP_BUILD = {"kind": "installer", "commit": "0123456789abcdef0123456789abcdef01234567"}


def collect(machine, target=None, process_names=None):
    return inventory.collect(target, process_names, registry=machine["registry"])


# ======================================================================== shape

DESIGN_KEYS = {
    "os": {"name", "build", "ubr", "version"},
    "bios": {"version", "date"},
    "lagdoctor": {"version", "kind", "commit"},
    "cpu": {"name", "cores", "threads", "hybrid", "p_threads", "e_threads"},
    "power": {"scheme_guid", "scheme_name", "schemes", "slider", "personality", "effective_mode", "on_battery",
              "battery_pct", "saver", "plan"},
    "settings": {"game_mode", "game_dvr", "background_recording", "hags", "windowed_optimizations", "vrr",
                 "memory_integrity"},
    "game": {"exe", "drive", "media", "free_gb", "gpu_preference", "monitor_device", "launcher", "exe_bytes",
             "exe_modified", "drop_ins", "unreal"},
    "oem": {"tools"},
    "nvidia_profile": {"state", "why", "scope", "own_profile", "profile", "global_profile", "settings"},
}


def test_collect_returns_every_design_key(machine):
    inv = collect(machine, {"exe": EXE, "monitor_device": PANEL["device"], "adapter_luid": NVIDIA["luid"]},
                  ["explorer.exe"])
    assert set(inv) == {"os", "cpu", "ram_gb", "laptop", "bios", "lagdoctor", "adapters", "displays", "power",
                        "settings", "game", "oem", "nvidia_profile", "network", "nvidia", "fans", "errors"}
    # NVIDIA's driver settings for the game's exe: every recorded setting, each asked for once by its id
    assert inv["nvidia_profile"] == NV_PROFILE
    assert machine["nvidia_for"] == [(EXE, [sid for sid, _ in nvapi.SETTINGS.values()])]
    from lagdoctor import __version__
    assert inv["lagdoctor"] == {"version": __version__, **MADE_UP_BUILD}       # which build made the recording
    assert inv["fans"] is None                       # the session fills it from the fans collector
    for key, fields in DESIGN_KEYS.items():
        assert set(inv[key]) == fields, key
    assert inv["errors"] == {}
    assert inv["network"] is None and inv["nvidia"] is None          # the session fills these
    assert inv["os"] == {"name": "Windows 11 Home", "build": sys.getwindowsversion().build, "ubr": 4321,
                         "version": "25H2"}
    assert inv["bios"] == {"version": "X123.45", "date": "2021-04-07"}
    assert inv["cpu"] == {"name": "12th Gen Intel(R) Core(TM) i7-12650H", "cores": 10, "threads": 16,
                          "hybrid": True, "p_threads": 12, "e_threads": 4}
    assert (inv["ram_gb"], inv["laptop"]) == (31.6, True)
    assert inv["power"] == {"scheme_guid": SCHEMES[1][0], "scheme_name": "Silent",
                            "schemes": [list(s) for s in SCHEMES], "slider": "balanced", "personality": "balanced",
                            "effective_mode": "balanced", "on_battery": False, "battery_pct": 100, "saver": False,
                            "plan": PLAN}
    assert machine["slider_calls"] == [True]                         # the slider for the source in use: AC
    assert machine["personality_calls"] == [(SCHEMES[1][0], True)]   # the active plan's type, for that source
    assert machine["plan_for"] == [SCHEMES[1][0]]                    # the active plan's own settings
    assert inv["game"] == {"exe": EXE, "drive": "D:", "media": "SSD", "free_gb": 68.81, "gpu_preference": None,
                           "monitor_device": PANEL["device"], "launcher": "steam", "exe_bytes": EXE_FILE[0],
                           "exe_modified": EXE_FILE[1], "drop_ins": DROP_INS, "unreal": NOT_UNREAL}
    # Both folder reads look at the game's exe and share one budget and deadline.
    assert machine["exe_file_for"] == [EXE]
    assert [x[0] for x in machine["drop_ins_for"] + machine["unreal_for"]] == [EXE, EXE]
    assert machine["drop_ins_for"][0][1] is machine["unreal_for"][0][1] is not None
    assert inv["displays"] == [PANEL]
    json.dumps(inv)                                                  # it must survive the capture file


def test_software_adapters_are_dropped(machine):
    inv = collect(machine)
    assert [a["luid"] for a in inv["adapters"]] == [INTEL["luid"], NVIDIA["luid"]]


def test_without_a_target_the_game_is_unknown_and_oem_not_checked(machine):
    inv = collect(machine)
    assert inv["game"] == dict.fromkeys(DESIGN_KEYS["game"])
    assert inv["oem"] == {"tools": None}                             # not checked, which is not "none found"
    assert inv["settings"]["hags"] is True                           # no game adapter: the discrete one's
    # No program to look up: the global profile alone was read, and the record says so (scope "global")
    assert machine["nvidia_for"][0][0] is None
    assert inv["nvidia_profile"] == {"state": "read", "why": None, "scope": "global", "own_profile": None,
                                     "profile": None, "global_profile": "Base Profile",
                                     "settings": {key: {"game": None, "from": None, "global": s["global"]}
                                                  for key, s in NV_PROFILE["settings"].items()}}
    assert inv["errors"] == {}


@pytest.mark.parametrize("target", [{"exe": "Game.exe"}, {"exe": None}, {"exe": 5}, {"exe": "C:\\Game\0.exe"}, {}])
def test_without_a_whole_exe_path_only_the_global_profile_is_read(machine, target):
    assert collect(machine, target)["nvidia_profile"]["scope"] == "global" and machine["nvidia_for"][0][0] is None


# ======================================================================== NVIDIA's driver settings

GAME_SET, GLOBAL_SET = {"value": 30, "location": 0}, {"value": 60, "location": 0}


@pytest.mark.parametrize("game, glob, found, want", [
    # set in the game's own profile: the game's, over the global profile's
    ({FPS: GAME_SET}, {FPS: GLOBAL_SET}, True, {"game": 30, "from": "game", "global": 60}),
    # not set in the game's own profile: the global profile's applies
    ({}, {FPS: GLOBAL_SET}, True, {"game": 60, "from": "global", "global": 60}),
    # a program without a profile of its own runs on the global profile
    ({FPS: GAME_SET}, {FPS: GLOBAL_SET}, False, {"game": 60, "from": "global", "global": 60}),
    # set nowhere: the driver's default, NVIDIA's header's (FRL_FPS_DEFAULT, off)
    ({}, {}, True, {"game": 0, "from": "default", "global": 0}),
    ({}, {}, False, {"game": 0, "from": "default", "global": 0}),
    # a value the game's profile gives from elsewhere is placed by its location
    ({FPS: {"value": 60, "location": 1}}, {FPS: GLOBAL_SET}, True, {"game": 60, "from": "global", "global": 60}),
    ({FPS: {"value": 60, "location": 2}}, {}, True, {"game": 60, "from": "global", "global": 0}),
    ({FPS: {"value": 0, "location": 3}}, {FPS: {"value": 0, "location": 3}}, True,
     {"game": 0, "from": "default", "global": 0}),
    # a setting that is no number is not read, never a value
    ({FPS: {"value": None, "location": 0}}, {FPS: GLOBAL_SET}, True, {"game": None, "from": None, "global": 60}),
    ({}, {FPS: {"value": None, "location": 0}}, False, {"game": None, "from": None, "global": None}),
])
def test_each_nvidia_setting_names_where_its_value_came_from(game, glob, found, want):
    p = inventory.nvidia_profile(nv_answer(EXE, [sid for sid, _ in nvapi.SETTINGS.values()], game, glob, found))
    assert p["settings"]["max_fps"] == want
    assert (p["state"], p["scope"], p["own_profile"]) == ("read", "game", found)
    assert p["profile"] == ("Some Game" if found else None) and p["global_profile"] == "Base Profile"


def test_a_pc_without_an_nvidia_driver_reads_unavailable_and_reports_no_error(machine, monkeypatch, tmp_path):
    # The real reader, with the library where this PC has none: CI's runner has no NVIDIA driver, and its live
    # collect must stay without errors.
    monkeypatch.setattr(nvapi, "read", REAL_NVIDIA_READ)
    monkeypatch.setattr(nvapi, "dll_path", lambda: str(tmp_path / "nvapi64.dll"))
    inv = collect(machine, {"exe": EXE})
    assert inv["nvidia_profile"] == inventory.nvidia_unavailable(
        "no NVIDIA driver: nvapi64.dll is not in the Windows system folder")
    assert inv["errors"] == {}


def test_a_driver_that_finds_no_nvidia_gpu_reads_unavailable_too(machine, monkeypatch):
    def none_found(exe, ids):
        raise nvapi.Unavailable("the NVIDIA driver found no NVIDIA GPU")
    monkeypatch.setattr(nvapi, "read", none_found)
    inv = collect(machine, {"exe": EXE})
    assert (inv["nvidia_profile"]["state"], inv["nvidia_profile"]["why"]) == (
        "unavailable", "the NVIDIA driver found no NVIDIA GPU")
    assert inv["nvidia_profile"]["settings"] is None and inv["errors"] == {}


def test_a_failed_nvidia_read_is_reported_and_the_rest_still_arrive(machine, monkeypatch):
    def broken(exe, ids):
        raise nvapi.NvapiError(-1, "NvAPI_DRS_LoadSettings", "made-up error")
    monkeypatch.setattr(nvapi, "read", broken)
    inv = collect(machine, {"exe": EXE})
    assert inv["nvidia_profile"] is None
    assert inv["errors"] == {"nvidia_profile": "NvapiError: NvAPI_DRS_LoadSettings failed: made-up error (NVAPI "
                                               "status -1)"}
    assert inv["game"]["exe"] == EXE and inv["power"]["scheme_name"] == "Silent"


def test_a_hung_nvidia_read_is_given_up_at_its_deadline(machine, monkeypatch):
    # A call into the driver cannot be stopped: the inventory stops waiting for it, and the thread ends once it returns
    release, ended = threading.Event(), threading.Event()

    def hung(exe, ids):
        try:
            release.wait(5.0)                     # bounded: with the deadline gone, collect would wait this long
            return nv_answer(exe, ids)
        finally:
            ended.set()
    monkeypatch.setattr(inventory, "NVIDIA_PROFILE_TIMEOUT_S", 0.3)
    monkeypatch.setattr(nvapi, "read", hung)
    start = time.monotonic()
    try:
        inv = collect(machine, {"exe": EXE})
        elapsed = time.monotonic() - start
    finally:
        release.set()
    assert elapsed < 2.0, f"collect took {elapsed:.1f} s; the 0.3 s deadline was not kept"
    assert inv["nvidia_profile"] is None
    assert inv["errors"] == {"nvidia_profile": "TimeoutError: NVIDIA's driver settings took over 0.3 s to read"}
    assert ended.wait(5.0), "the read's thread never ended"


@pytest.mark.parametrize("key, name, value, field", [
    ("os", "UBR", sz("4321"), "ubr"), ("os", "UBR", dword(0xFFFFFFFF), "ubr"),
    ("os", "DisplayVersion", dword(25), "version"), ("os", "DisplayVersion", sz("25H2; rm -rf"), "version"),
    ("bios", "BIOSVersion", dword(123), "version"), ("bios", "BIOSVersion", sz("x" * 65), "version"),
    ("bios", "BIOSVersion", sz(" \t "), "version"), ("bios", "BIOSReleaseDate", sz("13/03/2023"), "date"),
    ("bios", "BIOSReleaseDate", sz("2021-04-07"), "date"), ("bios", "BIOSReleaseDate", dword(20210407), "date")])
def test_an_odd_update_or_firmware_value_reads_as_unknown_and_keeps_the_rest(machine, key, name, value, field):
    path = inventory.NT_CURRENT_VERSION if key == "os" else inventory.BIOS_KEY
    machine["registry"].set("HKLM", path, name, value)
    inv = collect(machine)
    # The odd value reads as unknown; its section's other values, and the other section, as planted.
    want = {"os": {"name": "Windows 11 Home", "build": sys.getwindowsversion().build, "ubr": 4321, "version": "25H2"},
            "bios": {"version": "X123.45", "date": "2021-04-07"}}
    want[key][field] = None
    assert (inv["os"], inv["bios"]) == (want["os"], want["bios"])
    assert inv["errors"] == {}


def test_a_pc_without_the_update_or_firmware_values_reads_them_as_unknown(machine):
    for path, name in [(inventory.NT_CURRENT_VERSION, "UBR"), (inventory.NT_CURRENT_VERSION, "DisplayVersion"),
                       (inventory.BIOS_KEY, "BIOSVersion"), (inventory.BIOS_KEY, "BIOSReleaseDate")]:
        machine["registry"].set("HKLM", path, name, dict(ABSENT))           # writing ABSENT deletes the value
    inv = collect(machine)
    assert (inv["os"]["ubr"], inv["os"]["version"], inv["bios"]) == (None, None, {"version": None, "date": None})
    assert inv["errors"] == {}


@pytest.mark.parametrize("text, day", [("04/07/2021", "2021-04-07"), ("4/7/2021", "2021-04-07"),
                                       (" 12/31/1999 ", "1999-12-31"), ("02/30/2023", None), ("04/07/21", None),
                                       ("2021/04/07", None), ("", None), (None, None), (20230503, None)])
def test_a_bios_date_is_read_month_first(text, day):
    assert inventory.bios_date(text) == day


def test_a_relative_exe_path_is_reported_not_used(machine):
    inv = collect(machine, {"exe": "Game.exe"})
    assert inv["game"]["exe"] is None and "absolute" in inv["errors"]["game"]
    assert "drop_ins_for" not in machine and inv["game"]["drop_ins"] is None       # no folder is looked at


def test_a_game_folder_that_cannot_be_read_is_reported_and_the_rest_still_arrive(machine, monkeypatch):
    def denied(exe, prints=None):
        raise OSError(r"D:\SteamLibrary\steamapps\common\Some Game could not be read: Access is denied")

    def gone(exe):
        raise OSError(f"{exe} could not be read: The system cannot find the file specified")
    monkeypatch.setattr(gamefiles, "drop_ins", denied)
    monkeypatch.setattr(inventory, "_exe_file", gone)
    inv = collect(machine, {"exe": EXE})
    assert inv["game"]["drop_ins"] is None and inv["game"]["exe_bytes"] is None
    assert inv["errors"]["game.drop_ins"] == ("OSError: " + r"D:\SteamLibrary\steamapps\common\Some Game could not "
                                              "be read: Access is denied")
    assert inv["errors"]["game.exe_file"].endswith("could not be read: The system cannot find the file specified")
    assert inv["game"]["unreal"] == NOT_UNREAL and inv["game"]["launcher"] == "steam"


def test_the_exe_file_is_read_by_size_and_date(tmp_path):
    exe = tmp_path / "Game.exe"
    exe.write_bytes(b"MZ" + bytes(98))
    os.utime(exe, (1_790_000_000, 1_790_000_000))
    size, when = inventory._exe_file(str(exe))
    assert size == 100 and datetime.fromisoformat(when).timestamp() == 1_790_000_000
    with pytest.raises(OSError, match="could not be read"):
        inventory._exe_file(str(tmp_path / "missing.exe"))


def test_a_failing_source_is_reported_and_the_rest_still_arrive(machine, monkeypatch):
    def broken():
        raise OSError("QueryDisplayConfig failed (31)")
    monkeypatch.setattr(display, "list_displays", broken)
    inv = collect(machine)
    assert inv["displays"] is None
    assert "QueryDisplayConfig failed (31)" in inv["errors"]["displays"]
    assert inv["adapters"] and inv["power"]["scheme_name"] == "Silent"


def test_no_effective_mode_answer_is_reported(machine, monkeypatch):
    monkeypatch.setattr(power, "effective_mode", lambda timeout_s=1.0: None)
    inv = collect(machine)
    assert inv["power"]["effective_mode"] is None and "power.effective_mode" in inv["errors"]


def test_on_battery_reads_the_battery_slider_and_unknown_power_reads_none(machine, monkeypatch):
    monkeypatch.setattr(power, "power_status", lambda: {"on_battery": True, "battery_pct": 40, "saver": True})
    collect(machine)
    monkeypatch.setattr(power, "power_status", lambda: {"on_battery": None, "battery_pct": None, "saver": None})
    inv = collect(machine)
    assert machine["slider_calls"] == [False] and inv["power"]["slider"] is None
    assert machine["personality_calls"] == [(SCHEMES[1][0], False)] and inv["power"]["personality"] is None
    assert "power.personality" not in inv["errors"]                  # not asked for, which is not a failure


def test_a_plan_without_the_slider_is_recorded_as_its_type(machine, monkeypatch):
    # A High performance type plan: slider_mode says None, and the type says why, so it is no failure.
    machine["personality"] = "high_performance"
    monkeypatch.setattr(power, "slider_mode", lambda on_ac: None)
    inv = collect(machine)
    assert (inv["power"]["slider"], inv["power"]["personality"]) == (None, "high_performance")
    assert inv["errors"] == {}


def test_without_the_active_plan_its_type_is_not_asked_for(machine, monkeypatch):
    def broken():
        raise OSError("PowerGetActiveScheme failed (5)")
    monkeypatch.setattr(power, "active_scheme", broken)
    inv = collect(machine)
    assert inv["power"]["personality"] is None and machine["personality_calls"] == []
    assert "power.scheme" in inv["errors"] and "power.personality" not in inv["errors"]


def test_an_unread_plan_type_is_reported(machine):
    machine["personality"] = None
    inv = collect(machine)
    assert inv["power"]["personality"] is None and "plan" in inv["errors"]["power.personality"]


# ======================================================================== settings and the game

@pytest.mark.parametrize("game_luid, hags", [
    (INTEL["luid"], False),                         # the game's own adapter wins
    ("LUID_0X00000000_0X00010C49", False),          # PDH spelling of the same LUID
    (NVIDIA["luid"], True),
    (None, True),                                   # unknown: the discrete adapter
    ("0x00000000_0x00099999", True),                # an adapter we do not know: the discrete one
])
def test_hags_is_the_game_adapters_else_a_discrete_one(machine, game_luid, hags):
    assert collect(machine, {"adapter_luid": game_luid})["settings"]["hags"] is hags


def test_hags_unknown_when_the_games_adapter_does_not_say(machine):
    machine["adapters"] = [dict(INTEL, hags=None), NVIDIA]
    assert collect(machine, {"adapter_luid": INTEL["luid"]})["settings"]["hags"] is None


def test_gaming_settings_from_the_registry(machine):
    reg = machine["registry"]
    inv = collect(machine)
    assert inv["settings"] | {"hags": None} == {"game_mode": True, "game_dvr": True, "background_recording": None,
                                                "hags": None, "windowed_optimizations": None, "vrr": None,
                                                "memory_integrity": True}
    reg.set("HKCU", inventory.GAMEBAR, "AutoGameModeEnabled", dword(0))
    reg.set("HKCU", inventory.GAMEDVR, "HistoricalCaptureEnabled", dword(1))
    reg.set("HKCU", inventory.USER_GPU_PREFERENCES, inventory.DX_GLOBAL_SETTINGS,
            sz("SwapEffectUpgradeEnable=1;VRROptimizeEnable=0;"))
    s = collect(machine)["settings"]
    assert (s["game_mode"], s["background_recording"], s["windowed_optimizations"], s["vrr"]) == \
        (False, True, True, False)
    reg.set("HKLM", inventory.GAMEDVR_POLICY, "AllowGameDVR", dword(0))   # policy forbids it: off whatever HKCU says
    assert collect(machine)["settings"]["game_dvr"] is False


def test_a_registry_value_of_the_wrong_type_is_reported(machine):
    machine["registry"].set("HKCU", inventory.GAME_CONFIG_STORE, "GameDVR_Enabled", sz("1"))
    inv = collect(machine)
    assert inv["settings"]["game_dvr"] is None and "settings.game_dvr" in inv["errors"]


@pytest.mark.parametrize("data, preference", [
    ("GpuPreference=2;", 2), ("GpuPreference=1; ", 1),               # a trailing space, as seen here (WT 8)
    ("AppStatus=4; GpuPreference=2;", 2), ("GpuPreference= 0 ;", 0),
    ("AppStatus=4;", None), ("GpuPreference=7;", None), ("GpuPreference=;", None),
])
def test_gpu_preference_of_the_game_from_user_gpu_preferences(machine, data, preference):
    machine["registry"].set("HKCU", inventory.USER_GPU_PREFERENCES, EXE, sz(data))
    assert collect(machine, {"exe": EXE})["game"]["gpu_preference"] == preference


def test_gpu_preference_absent_is_none(machine):
    assert collect(machine, {"exe": EXE})["game"]["gpu_preference"] is None


def test_launchers_from_the_exe_path(tmp_path):
    moved = tmp_path / "Games" / "Fortnite"
    (moved / ".egstore").mkdir(parents=True)
    exe = moved / "FortniteGame" / "Binaries" / "Win64" / "Fortnite.exe"
    assert inventory.launcher_from_path(r"D:\SteamLibrary\steamapps\common\Game\Game.exe") == "steam"
    assert inventory.launcher_from_path(r"C:\Program Files\Epic Games\Game\Game.exe") == "epic"
    assert inventory.launcher_from_path(str(exe)) == "epic"                     # moved Epic install
    assert inventory.launcher_from_path(str(tmp_path / "Other" / "Game.exe")) == "other"


def test_oem_tools_among_process_names(machine):
    names = ["explorer.exe", "armourycrate.service.exe", "ArmouryCrate.Service.exe", "LGHUB_agent.exe",
             "lghub.exe", "lghubber.dll", "iCUE.exe", None, 42]
    assert collect(machine, process_names=names)["oem"]["tools"] == \
        ["armourycrate.service.exe", "iCUE.exe", "lghub.exe", "LGHUB_agent.exe"]
    assert collect(machine, process_names=[])["oem"]["tools"] == []


@pytest.mark.parametrize("name", ["GHelper.exe", "ghelper.exe", "GHelper (1).exe"])
def test_g_helper_is_listed_by_its_own_name_and_as_a_renamed_download(machine, name):
    # G-Helper's process is GHelper.exe (AssemblyName in its app/GHelper.csproj); it ships as a bare exe, so a second
    # download keeps the name with a number added
    names = ["explorer.exe", name, "ghelper.dll", "notghelper.exe", "MyGHelper.exe"]
    assert collect(machine, process_names=names)["oem"]["tools"] == [name]


# ======================================================================== Win32_DeviceGuard

@pytest.mark.parametrize("running, enabled", [([2], True), ([1, 2], True), ([0], False), ([], False)])
def test_memory_integrity_is_service_2_running(machine, monkeypatch, running, enabled):
    monkeypatch.setattr(inventory, "_device_guard_argv", lambda: guard_answer(running))
    assert collect(machine)["settings"]["memory_integrity"] is enabled


def test_a_failed_device_guard_query_is_reported_and_never_cached(machine, monkeypatch):
    monkeypatch.setattr(inventory, "_device_guard_argv", lambda: guard_child("import sys; sys.exit(3)"))
    first = collect(machine)
    assert first["settings"]["memory_integrity"] is None
    assert "exited 3" in first["errors"]["settings.memory_integrity"]
    monkeypatch.setattr(inventory, "_device_guard_argv", lambda: guard_answer([2]))
    assert collect(machine)["settings"]["memory_integrity"] is True


def test_a_device_guard_answer_is_cached_after_success(machine, monkeypatch):
    assert collect(machine)["settings"]["memory_integrity"] is True
    monkeypatch.setattr(inventory, "_device_guard_argv", lambda: guard_child("import sys; sys.exit(3)"))
    again = collect(machine)
    assert again["settings"]["memory_integrity"] is True and again["errors"] == {}


def test_a_hung_device_guard_query_is_stopped_at_its_deadline(machine, monkeypatch, tmp_path):
    pid_file = tmp_path / "child.pid"
    monkeypatch.setattr(inventory, "DEVICE_GUARD_TIMEOUT_S", 0.5)
    monkeypatch.setattr(inventory, "_device_guard_argv", lambda: guard_child(
        f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(5)"))
    start = time.monotonic()
    inv = collect(machine)
    elapsed = time.monotonic() - start
    assert elapsed < 3.0, f"collect took {elapsed:.1f} s; the 0.5 s deadline was not kept"
    assert inv["settings"]["memory_integrity"] is None
    assert "took over 0.5 s" in inv["errors"]["settings.memory_integrity"]
    deadline = time.monotonic() + 2.0
    while pid_file.exists() and int(pid_file.read_text() or 0) in psutil.pids() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pid_file.exists(), "the stand-in child never started"
    assert int(pid_file.read_text()) not in psutil.pids(), "the hung child was left running"


# ======================================================================== pure helpers

@pytest.mark.parametrize("product, build, name", [
    ("Windows 10 Home", 26200, "Windows 11 Home"), ("Windows 10 Pro", 22000, "Windows 11 Pro"),
    ("Windows 10 Pro", 21999, "Windows 10 Pro"), ("Windows Server 2022 Datacenter", 20348,
                                                  "Windows Server 2022 Datacenter"),
    (None, 26200, None), ("Windows 10 Home", None, "Windows 10 Home"),
])
def test_os_name(product, build, name):
    assert inventory.os_name(product, build) == name


def test_cpu_summary_hybrid_and_not():
    hybrid = [(0, c, 1) for c in range(0, 12, 2) for _ in (0, 1)] + [(0, c, 0) for c in range(12, 16)]
    assert inventory.cpu_summary(hybrid) == {"cores": 10, "threads": 16, "hybrid": True, "p_threads": 12,
                                             "e_threads": 4}
    flat = [(0, c, 0) for c in range(4) for _ in (0, 1)]
    assert inventory.cpu_summary(flat) == {"cores": 4, "threads": 8, "hybrid": False, "p_threads": 8,
                                           "e_threads": 0}
    three = [(0, 0, 2), (0, 1, 1), (0, 2, 0)]                        # P, E and low-power E: only the top is P
    assert inventory.cpu_summary(three)["p_threads"] == 1
    two_groups = [(0, 0, 0), (1, 0, 0)]                             # core 0 of group 0 and of group 1
    assert inventory.cpu_summary(two_groups)["cores"] == 2
    with pytest.raises(ValueError):
        inventory.cpu_summary([])


@pytest.mark.parametrize("text, fields", [
    ("SwapEffectUpgradeEnable=1;VRROptimizeEnable=0;", {"swapeffectupgradeenable": "1", "vrroptimizeenable": "0"}),
    ("GpuPreference=1; ", {"gpupreference": "1"}), (" A = 2 ;;B", {"a": "2"}), ("", {}),
])
def test_kv_fields(text, fields):
    assert inventory.kv_fields(text) == fields


@pytest.mark.parametrize("luid, norm", [
    ("0x00000000_0x00010f83", "0x00000000_0x00010f83"), ("luid_0x00000000_0x00010F83", "0x00000000_0x00010f83"),
    ("0x0_0x10f83", None), ("pid_1_luid_0x00000000_0x00010f83", None), (None, None), (65411, None),
])
def test_norm_luid(luid, norm):
    assert inventory.norm_luid(luid) == norm


@pytest.mark.parametrize("bad", ['{"vbs": true, "running": [2]}', '{"vbs": 2, "running": 2}',
                                 '{"vbs": 2, "running": [true]}', '{"vbs": 2}', '[2]', 'not json',
                                 '{"vbs": 2, "running": [2], "pad": "' + "x" * 70000 + '"}'])
def test_parse_device_guard_refuses_odd_answers(bad):
    with pytest.raises(ValueError):
        inventory.parse_device_guard(bad)


# ======================================================================== live, read-only

def _threads_by_efficiency_class() -> dict[int, int]:
    """Independent readout: GetLogicalProcessorInformationEx(RelationProcessorCore), LC 1.5."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetLogicalProcessorInformationEx.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    k32.GetLogicalProcessorInformationEx.restype = wintypes.BOOL
    size = wintypes.DWORD(0)
    k32.GetLogicalProcessorInformationEx(0, None, ctypes.byref(size))
    buf = ctypes.create_string_buffer(size.value)
    assert k32.GetLogicalProcessorInformationEx(0, buf, ctypes.byref(size)), ctypes.get_last_error()
    raw, off, counts = buf.raw[:size.value], 0, collections.Counter()
    while off < len(raw):
        _, entry = struct.unpack_from("<II", raw, off)
        efficiency = raw[off + 9]                                   # PROCESSOR_RELATIONSHIP.EfficiencyClass
        groups = struct.unpack_from("<H", raw, off + 30)[0]         # .GroupCount
        for g in range(groups):
            counts[efficiency] += bin(struct.unpack_from("<Q", raw, off + 32 + 16 * g)[0]).count("1")
        off += entry
    return dict(counts)


def test_live_ram_is_the_figure_psutil_gave():
    assert inventory._ram_gb() == round(psutil.virtual_memory().total / 2**30, 1)


@pytest.fixture
def no_nvidia_library(monkeypatch, tmp_path):
    """A live collect reads NVIDIA's driver settings as a PC without the library does (the real reader's own check),
    here and on CI alike: this PC's own settings are tests/test_nvapi_live.py's."""
    monkeypatch.setattr(nvapi, "dll_path", lambda: str(tmp_path / "nvapi64.dll"))


def test_live_power_read_again_is_the_same_read_as_the_inventorys(no_nvidia_library):
    # what the session reads as a recording stops (inventory power_end): the start's own section, read again, so the
    # analysis compares like with like. Read-only; the settings rarely move between the two reads, and each that did
    # would show in this test as a wrong value, so the comparison is of the slow-moving ones only.
    start = inventory.collect({"exe": sys._base_executable})["power"]
    again, errors = inventory.read_power()
    assert errors == {} and set(again) == set(start)
    for key in ("scheme_guid", "scheme_name", "personality", "on_battery", "saver", "plan"):
        assert again[key] == start[key], key


def test_live_collect_agrees_with_independent_readouts(no_nvidia_library):
    inv = inventory.collect({"exe": sys._base_executable})
    assert inv["errors"] == {}
    assert inv["nvidia_profile"]["state"] == "unavailable"          # no library: a fact of the PC, never an error
    cim = json.loads(subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-NoLogo", "-Command",
         "$b = Get-CimInstance Win32_BIOS; $v = Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion'; "
         "ConvertTo-Json -Compress -InputObject @{caption = (Get-CimInstance Win32_OperatingSystem).Caption; "
         "ram = (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory; ubr = $v.UBR; version = $v.DisplayVersion; "
         "bios = $b.SMBIOSBIOSVersion; bios_date = $b.ReleaseDate.ToUniversalTime().ToString('yyyy-MM-dd')}"],
        capture_output=True, timeout=60, check=True).stdout)
    assert inv["os"]["name"] == cim["caption"].removeprefix("Microsoft ").strip()
    assert (inv["os"]["ubr"], inv["os"]["version"]) == (cim["ubr"], cim["version"])
    # WMI reads the firmware's own table (SMBIOS type 0); the inventory, Windows' copy of it in the registry.
    assert inv["bios"] == {"version": cim["bios"].strip(), "date": cim["bios_date"]}
    assert abs(inv["ram_gb"] - cim["ram"] / 2**30) < 0.15
    cpu = inv["cpu"]
    assert (cpu["threads"], cpu["cores"]) == (os.cpu_count(), psutil.cpu_count(logical=False))
    by_class = _threads_by_efficiency_class()
    assert (cpu["p_threads"], cpu["e_threads"]) == (by_class[max(by_class)], cpu["threads"] - by_class[max(by_class)])
    assert cpu["hybrid"] == (len(by_class) > 1)
    assert inv["adapters"] and not any(a["software"] for a in inv["adapters"])
    assert inv["game"]["drive"] == Path(sys._base_executable).drive.upper()
    assert inv["game"]["media"] in ("SSD", "HDD", "Unknown") and inv["game"]["free_gb"] > 0
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\DeviceGuard\Scenarios"
                                                       r"\HypervisorEnforcedCodeIntegrity") as k:
            configured = winreg.QueryValueEx(k, "Enabled")[0] == 1
    except FileNotFoundError:
        configured = None
    if configured is not None:
        # The registry says configured, Win32_DeviceGuard says running; they match outside a pending reboot.
        assert inv["settings"]["memory_integrity"] is configured
