"""A live, read-only read of NVIDIA's driver settings on this PC through winapi/nvapi.py.

It looks up a program no profile names (a made-up path) and reads the global profile; nothing is set or saved, and
the library is unloaded and freed after the read. A PC without an NVIDIA GPU and driver declares it
(LAGDOCTOR_ABSENT=nvidia, tests/capabilities.py) and this skips; without the declaration a missing driver fails, so a
broken reader cannot pass as an absent GPU.
"""
from __future__ import annotations

import ctypes

import pytest

from lagdoctor.capture import inventory
from lagdoctor.winapi import nvapi

pytestmark = pytest.mark.needs("nvidia")

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
_k32.GetModuleHandleW.restype = ctypes.c_void_p


def test_the_real_driver_reads_the_global_profile_and_finds_no_profile_for_a_made_up_program(tmp_path):
    loaded_before = bool(_k32.GetModuleHandleW(nvapi.DLL_NAME))
    exe = str(tmp_path / "lagdoctor-made-up-program.exe")
    ids = [sid for sid, _ in nvapi.SETTINGS.values()]
    got = nvapi.read(exe, ids)
    assert got["game"] == {"found": False, "name": None, "settings": None}
    assert got["global"]["name"] and set(got["global"]["settings"]) == set(ids)
    for setting in got["global"]["settings"].values():                   # not set (None), or a number and its place
        assert setting is None or (isinstance(setting["value"], int) and setting["location"] in nvapi.LOCATIONS)
    assert 0 < got["load_s"] < inventory.NVIDIA_PROFILE_TIMEOUT_S
    if not loaded_before:                                                # nothing else here had it loaded
        assert not _k32.GetModuleHandleW(nvapi.DLL_NAME), "the library stayed loaded after the read"


def test_the_inventory_reads_the_real_settings_without_an_error(tmp_path):
    p = inventory._read_nvidia_profile(str(tmp_path / "lagdoctor-made-up-program.exe"))
    assert (p["state"], p["scope"], p["own_profile"]) == ("read", "game", False)
    assert set(p["settings"]) == set(nvapi.SETTINGS)
    for key, s in p["settings"].items():           # a program without a profile runs on the global profile's values
        assert s["game"] == s["global"] and s["from"] in ("global", "default"), key
