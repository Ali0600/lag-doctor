"""G-Helper's mode as Play in changes it (lagdoctor/fixes/ghelper.py): its settings file read, its keys checked, the
switch journaled, read back and undone. G-Helper here is tests/fake_ghelper.py: a settings file of the test's own and
stand-in keys that change it as G-Helper does; nothing reaches this PC's keys or its own G-Helper."""
from __future__ import annotations

import json
import os
import types

import pytest

from lagdoctor.fixes import catalog, flow, ghelper
from lagdoctor.fixes.base import ABSENT
from lagdoctor.fixes.journal import Journal
from lagdoctor.winapi import modekeys, ntquery
from tests.fake_ghelper import FakeGHelper

REAL_PROGRAM_FOLDER = ghelper._program_folder             # as it was before the autouse guard replaced it

SILENT, BALANCED, TURBO = 2, 0, 1
PLUGGED = {"mode": TURBO, "source": 1}


@pytest.fixture(autouse=True)
def quick_readback(monkeypatch):
    monkeypatch.setattr(ghelper, "READBACK_S", 0.5)
    monkeypatch.setattr(ghelper, "READBACK_EVERY_S", 0.01)


def fake(tmp_path, **kw) -> FakeGHelper:
    return FakeGHelper(tmp_path, **kw)


# ------------------------------------------------------------------------------------- its settings file --

def test_a_settings_file_that_is_not_there_is_none_and_one_of_another_shape_is_said(tmp_path):
    path = tmp_path / "config.json"
    assert ghelper.read_settings(path) is None
    for raw, why in [(b"{not json", "could not be read"), (b"[1, 2]", "could not be read"),
                     (b"\xff\xfe{", "could not be read"), (b" " * (ghelper.MAX_BYTES + 1), "too big")]:
        path.write_bytes(raw)
        with pytest.raises(ValueError, match=why):
            ghelper.read_settings(path)
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"performance_mode": 1}).encode())
    assert ghelper.read_settings(path) == {"performance_mode": 1}            # with or without a BOM


def test_a_settings_file_being_moved_over_is_read_again_and_one_never_readable_is_an_error(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text('{"performance_mode": 1}', encoding="utf-8")
    real, tries = ghelper._open, []

    def busy(p):
        tries.append(1)
        if len(tries) < ghelper.READ_TRIES:
            raise PermissionError(13, "Permission denied")
        return real(p)
    monkeypatch.setattr(ghelper, "READ_AGAIN_S", 0.0)
    monkeypatch.setattr(ghelper, "_open", busy)
    assert ghelper.read_settings(path) == {"performance_mode": 1} and len(tries) == ghelper.READ_TRIES
    tries.clear()
    monkeypatch.setattr(ghelper, "_open", lambda p: tries.append(1) or (_ for _ in ()).throw(
        PermissionError(13, "Permission denied")))
    with pytest.raises(PermissionError):
        ghelper.read_settings(path)
    assert len(tries) == ghelper.READ_TRIES


def replace_file(path, new, backup) -> int:
    """ReplaceFileW, as G-Helper saves its settings (AppConfig.WriteAtomic: File.Replace with a backup): 0 when it
    worked, else Windows' error."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.ReplaceFileW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                               ctypes.c_void_p]
    k.ReplaceFileW.restype = wintypes.BOOL
    return 0 if k.ReplaceFileW(str(path), str(new), str(backup), 0, None, None) else ctypes.get_last_error()


def test_reading_the_settings_never_keeps_g_helper_from_saving_them(tmp_path):
    # G-Helper saves once, by replacing this file: a read that held it in the way would lose that save for good
    path, new, backup = tmp_path / "config.json", tmp_path / "config.json.tmp", tmp_path / "config.json.bak"
    path.write_text('{"performance_mode": 2}', encoding="utf-8")
    new.write_text('{"performance_mode": 1}', encoding="utf-8")
    with ghelper._open(path) as f:
        assert replace_file(path, new, backup) == 0
        assert json.loads(f.read()) == {"performance_mode": 2}             # the reader keeps what it opened
    assert ghelper.read_settings(path) == {"performance_mode": 1}
    new.write_text("{}", encoding="utf-8")
    with open(path, "rb"):                                    # the control: Python's own open() is in its way
        assert replace_file(path, new, backup) == 32          # ERROR_SHARING_VIOLATION


def test_the_power_source_windows_cannot_name_is_an_error_never_plugged_in(monkeypatch):
    from lagdoctor.winapi import power
    for on_battery, plugged in [(False, True), (True, False)]:
        monkeypatch.setattr(power, "power_status", lambda: {"on_battery": on_battery})
        assert ghelper._plugged_in() is plugged
    monkeypatch.setattr(power, "power_status", lambda: {"on_battery": None})
    with pytest.raises(OSError, match="would not say"):
        ghelper._plugged_in()


def test_the_keys_are_g_helpers_own_only_at_its_defaults():
    assert ghelper.keys_changed({}) is None
    assert ghelper.keys_changed({"skip_hotkeys": 0, "keybind_overlay": 79, "usbc_profile": 0}) is None
    assert "turned off" in ghelper.keys_changed({"skip_hotkeys": 1})
    # the other modifiers too: set to Ctrl+Shift+Alt, F20 would also toggle G-Helper's microphone (keyModifier's)
    assert "were changed" in ghelper.keys_changed({"modifier_keybind": "shift-control-alt"})
    for key in ghelper.KEY_SETTINGS:
        assert "were changed" in ghelper.keys_changed({key: 0x81}), key
    for key in ghelper.OTHER_KEYS:
        for vk in ghelper.KEYS.values():
            assert "moved onto its mode keys" in ghelper.keys_changed({key: vk}), (key, vk)
    assert "by charger" in ghelper.keys_changed({"usbc_profile": 1})


def test_the_modes_offered_are_its_three_and_each_custom_mode_with_a_key_it_has():
    assert ghelper.offered({}) == [("silent", "Silent"), ("balanced", "Balanced"), ("turbo", "Turbo")]
    settings = {"mode_base_3": 1, "mode_name_3": "Night\x07 run", "mode_base_4": -1, "mode_base_5": 1}
    assert ghelper.offered(settings)[-1] == ("custom1", "Night run")       # cleaned as a game's name is
    assert ghelper.offered({"mode_base_4": 0})[-1] == ("custom2", "Custom 2")
    assert not ghelper.exists({"mode_base_3": "1"}, 3) and not ghelper.exists({"mode_base_5": 1}, 5)
    assert len(ghelper.mode_name({"mode_name_3": "x" * 500}, 3)) <= ghelper.MAX_NAME_CHARS
    assert ghelper.mode_name(None, 7) == "Custom 5" and "does not know" in ghelper.mode_name(None, ABSENT)


def test_the_page_names_are_the_bridges():
    from lagdoctor.app import bridge
    assert bridge.PLAY_MODES == ("",) + tuple(ghelper.MODES)


# ------------------------------------------------------------------------------------- its keys --

def test_a_key_is_pressed_only_while_g_helper_takes_its_default_keys_and_runs(tmp_path):
    gh = fake(tmp_path, extra={"keybind_profile_1": 0x81})
    with pytest.raises(modekeys.NotSent, match="were changed"):
        gh.press(TURBO)
    gh = fake(tmp_path / "b")
    gh.keys.held_keys = set()                                 # another program's, or none, holds them
    with pytest.raises(modekeys.NotSent, match="G-Helper does not hold its mode keys"):
        gh.press(TURBO)
    gh.keys.held_keys = set(ghelper.KEYS.values())
    gh.running = False                                        # some program holds them, but no G-Helper runs
    with pytest.raises(modekeys.NotSent, match="G-Helper is not running"):
        gh.press(TURBO)
    gh.running = True
    gh.keys.locked = True                                     # the sign-in screen has the keyboard
    with pytest.raises(modekeys.NotSent, match="sign-in screen or a prompt"):
        gh.press(TURBO)
    gh.keys.locked = False
    (gh.program_dir / "config.json").write_text("{}", encoding="utf-8")       # a G-Helper kept beside its program
    with pytest.raises(modekeys.NotSent, match="keeps its settings beside its program"):
        gh.press(TURBO)
    (gh.program_dir / "config.json").unlink()
    gh.program_dir = gh.path().parent                         # kept in the folder of the very file read
    assert gh.why_not(TURBO, gh.settings()) is None
    gh.keys.refuse = OSError(0, "Windows would not say")      # nothing could be asked: nothing was sent
    with pytest.raises(modekeys.NotSent, match="would not say"):
        gh.press(TURBO)
    gh.path().unlink()
    with pytest.raises(modekeys.NotSent, match="could not find G-Helper's settings"):
        gh.press(TURBO)
    assert gh.keys.pressed == []
    gh = fake(tmp_path / "c")
    gh.press(TURBO)
    assert gh.keys.pressed == [0x81] and gh.mode() == TURBO


# ------------------------------------------------------------------------------------- the fix --

def test_its_mode_is_read_for_the_power_source_as_g_helper_falls_back(tmp_path):
    gh = fake(tmp_path)
    fix = ghelper.GHelperModeFix(gh)
    gh.write({"performance_mode": TURBO, "performance_1": SILENT, "performance_0": BALANCED})
    assert fix.read({"mode": TURBO, "source": 1}) == SILENT and fix.read({"mode": TURBO, "source": 0}) == BALANCED
    gh.write({"performance_mode": TURBO})
    assert fix.read(PLUGGED) == TURBO                         # none kept for the source yet: the one in use
    gh.write({"performance_1": "1", "performance_mode": True})
    assert fix.read(PLUGGED) == ABSENT
    gh.path().unlink()
    with pytest.raises(OSError, match="not there"):
        fix.read(PLUGGED)


@pytest.mark.parametrize("params", [{"mode": 5, "source": 1}, {"mode": "turbo", "source": 1}, {"mode": True,
                                    "source": 1}, {"mode": TURBO, "source": 255}, {"mode": TURBO}, {}])
def test_params_of_another_shape_are_refused(tmp_path, params):
    fix = ghelper.GHelperModeFix(fake(tmp_path))
    for call in (lambda: fix.plan(params), lambda: fix.read(params), lambda: fix.wanted(params, SILENT)):
        with pytest.raises(ValueError, match="not one of G-Helper's modes"):
            call()


def test_a_switch_is_planned_only_to_a_mode_g_helper_has_and_from_one_lag_doctor_can_put_back(tmp_path):
    gh = fake(tmp_path)
    fix = ghelper.GHelperModeFix(gh)
    with pytest.raises(ValueError, match="no Custom 1 mode"):
        fix.plan({"mode": 3, "source": 1})
    gh.write({"performance_mode": 7, "performance_1": 7, "mode_base_7": 1, "mode_name_7": "Fans off"})
    with pytest.raises(ValueError, match="in Fans off, which lag-doctor has no key to put back"):
        fix.plan(PLUGGED)
    gh.write({})
    with pytest.raises(ValueError, match="no key to put back"):
        fix.plan(PLUGGED)                                     # none kept at all
    gh.write({"performance_mode": SILENT, "mode_base_3": 1, "mode_name_3": "Night run"})
    plan = fix.plan({"mode": 3, "source": 1})
    assert (plan.before, plan.after, plan.summary) == (SILENT, 3, "G-Helper's mode: Silent to Night run")
    assert plan.target == "G-Helper's mode while plugged in"


def test_a_write_is_made_only_on_its_own_power_source_and_only_of_a_mode_with_a_key(tmp_path):
    gh = fake(tmp_path)
    fix = ghelper.GHelperModeFix(gh)
    with pytest.raises(ValueError, match="no key"):
        fix.write(PLUGGED, 7)
    gh.plugged = False
    with pytest.raises(OSError, match="not plugged in now"):
        fix.write(PLUGGED, TURBO)
    assert gh.keys.pressed == []


def test_the_readback_waits_for_g_helper_to_write_its_file(tmp_path, monkeypatch):
    gh = fake(tmp_path)
    fix = ghelper.GHelperModeFix(gh)
    gh.keys.takes = False                                     # G-Helper writes its file a moment later
    reads = []
    real = gh.settings

    def later():
        reads.append(1)
        if len(reads) == 3:
            gh.switched(TURBO)
        return real()
    monkeypatch.setattr(gh, "settings", later)
    fix.write(PLUGGED, TURBO)
    assert fix.readback(PLUGGED) == TURBO and len(reads) >= 3
    monkeypatch.setattr(ghelper, "READBACK_S", 0.05)
    gh.keys.takes = False
    fix.write(PLUGGED, SILENT)
    assert fix.readback(PLUGGED) == TURBO                     # never written: what it shows, once its time is up


def test_the_readback_looks_again_at_a_file_it_could_not_read_just_then(tmp_path, monkeypatch):
    gh = fake(tmp_path)
    fix = ghelper.GHelperModeFix(gh)
    fix.write(PLUGGED, TURBO)
    real, reads = gh.settings, []

    def half_written():
        reads.append(1)
        if len(reads) < 3:
            raise ValueError("its settings file could not be read")
        return real()
    monkeypatch.setattr(gh, "settings", half_written)
    assert fix.readback(PLUGGED) == TURBO and len(reads) == 3
    reads.clear()
    monkeypatch.setattr(ghelper, "READBACK_S", 0.05)
    monkeypatch.setattr(gh, "settings", lambda: (_ for _ in ()).throw(ValueError("its settings file could not be read")))
    with pytest.raises(ValueError):
        fix.readback(PLUGGED)                                 # never readable: the error, once its time is up


def test_a_switch_is_journaled_read_back_and_undone(tmp_path):
    gh = fake(tmp_path)
    fix = ghelper.GHelperModeFix(gh)
    journal = Journal(tmp_path / "journal.json")
    res = flow.apply(fix, fix.plan(PLUGGED), journal)
    assert res.ok and res.state == "applied" and gh.mode() == TURBO and gh.keys.pressed == [0x81]
    [entry] = journal.outstanding()
    assert (entry.fix_id, entry.params, entry.before, entry.after) == ("ghelper_mode", PLUGGED, SILENT, TURBO)
    undone = flow.undo(entry, lambda _id: ghelper.GHelperModeFix(gh), journal)
    assert undone.ok and undone.why == "restored" and gh.mode() == SILENT and gh.keys.pressed == [0x81, 0x7F]
    assert journal.outstanding() == []


def test_an_undo_leaves_alone_a_mode_set_since_and_one_back_already(tmp_path):
    gh = fake(tmp_path)
    journal = Journal(tmp_path / "journal.json")
    fix = ghelper.GHelperModeFix(gh)
    flow.apply(fix, fix.plan(PLUGGED), journal)
    gh.switched(BALANCED)                                     # the player chose Balanced meanwhile
    [entry] = journal.outstanding()
    res = flow.undo(entry, lambda _id: fix, journal)
    assert not res.ok and res.why == "changed" and gh.mode() == BALANCED and gh.keys.pressed == [0x81]
    gh.switched(SILENT)
    res = flow.undo(entry, lambda _id: fix, journal)
    assert res.ok and res.why == "already" and gh.keys.pressed == [0x81] and journal.outstanding() == []


def test_an_undo_on_the_other_power_source_keeps_the_change_on_the_list(tmp_path):
    gh = fake(tmp_path)
    journal = Journal(tmp_path / "journal.json")
    fix = ghelper.GHelperModeFix(gh)
    flow.apply(fix, fix.plan(PLUGGED), journal)
    gh.plugged = False                                        # on battery: a key would change the battery's mode
    [entry] = journal.outstanding()
    res = flow.undo(entry, lambda _id: fix, journal)
    assert not res.ok and res.why == "write_failed" and gh.keys.pressed == [0x81]
    assert [e.id for e in journal.outstanding()] == [entry.id]


def test_a_key_that_went_out_but_never_showed_has_the_original_pressed_back(tmp_path):
    # G-Helper may have switched though its file does not show it (written late, its save lost): the file alone
    # cannot say, so the original's key goes out too, and the file then decides
    gh = fake(tmp_path)
    gh.keys.takes = False
    journal = Journal(tmp_path / "journal.json")
    fix = ghelper.GHelperModeFix(gh)
    res = flow.apply(fix, fix.plan(PLUGGED), journal)
    assert not res.ok and res.state == "reverted" and gh.keys.pressed == [0x81, 0x7F]
    assert journal.outstanding() == [] and gh.mode() == SILENT


def test_a_key_that_went_out_and_could_not_be_pressed_back_stays_on_the_list(tmp_path, monkeypatch):
    gh = fake(tmp_path)
    gh.keys.takes = False
    journal = Journal(tmp_path / "journal.json")
    fix = ghelper.GHelperModeFix(gh)
    real = gh.keys.press

    def first_only(vk):
        real(vk)
        gh.keys.held_keys = set()                             # G-Helper closed after the first key
    monkeypatch.setattr(gh.keys, "press", first_only)
    res = flow.apply(fix, fix.plan(PLUGGED), journal)
    assert not res.ok and res.state == "conflict" and gh.keys.pressed == [0x81]
    assert [e.state for e in journal.outstanding()] == ["conflict"]


def test_a_key_never_sent_is_settled_as_nothing_changed(tmp_path):
    gh = fake(tmp_path)
    journal = Journal(tmp_path / "journal.json")
    fix = ghelper.GHelperModeFix(gh)
    plan = fix.plan(PLUGGED)
    gh.keys.held_keys = set()                                 # G-Helper let go of its keys after the plan
    res = flow.apply(fix, plan, journal)
    assert not res.ok and res.state == "failed" and gh.keys.pressed == [] and journal.outstanding() == []


def test_no_report_offers_it_and_settings_undoes_it_like_any_other_change():
    assert catalog.find("ghelper_mode") is ghelper.GHelperModeFix
    assert "ghelper_mode" in flow.NEVER_OFFERED and "ghelper_mode" not in flow.SWEEP_OWN
    assert "ghelper_mode" not in flow.known() and not flow.offerable("ghelper_mode", PLUGGED, flow.known())
    diag = {"findings": [{"fixes": [{"fix_id": "ghelper_mode", "params": PLUGGED}]}]}
    assert flow.offers(diag) == []


def test_g_helpers_settings_are_in_the_roaming_app_data_folder_windows_names():
    from lagdoctor.winapi import folders
    assert os.path.normcase(folders.roaming_app_data()) == os.path.normcase(os.environ["APPDATA"])


def test_g_helpers_program_is_found_by_its_name_in_a_handle_free_snapshot(monkeypatch):
    procs = {8: types.SimpleNamespace(name="GHelper (1).exe"), 9: types.SimpleNamespace(name="notepad.exe")}
    paths = {8: "C:\\Tools\\GHelper\\GHelper (1).exe", 9: "C:\\Windows\\notepad.exe"}
    monkeypatch.setattr(ntquery.Snapshotter, "snapshot", lambda self, *a: dict(procs))
    monkeypatch.setattr(ntquery, "image_path", lambda pid: paths.get(pid))
    assert REAL_PROGRAM_FOLDER() == "C:\\Tools\\GHelper"
    paths[8] = None                                           # it ended as it was looked at
    assert REAL_PROGRAM_FOLDER() is None
    del procs[8]
    assert REAL_PROGRAM_FOLDER() is None


def test_a_key_g_helper_saved_only_late_and_could_not_be_pressed_back_is_kept_for_undo(tmp_path, monkeypatch):
    gh = fake(tmp_path)
    gh.keys.takes = False
    journal = Journal(tmp_path / "journal.json")
    fix = ghelper.GHelperModeFix(gh)
    real = gh.keys.press

    def late(vk):
        if vk == 0x81:
            return real(vk)
        gh.switched(TURBO)                                    # the first key's save lands only now
        raise modekeys.NotSent(0, "no program holds that key, so it was not sent")     # and G-Helper let go
    monkeypatch.setattr(gh.keys, "press", late)
    res = flow.apply(fix, fix.plan(PLUGGED), journal)
    assert not res.ok and res.state == "applied" and gh.mode() == TURBO
    assert [e.state for e in journal.outstanding()] == ["applied"]          # Undo can put it back


def test_a_key_windows_took_only_part_of_has_the_original_pressed_back(tmp_path, monkeypatch):
    gh = fake(tmp_path)
    gh.keys.takes = False
    journal = Journal(tmp_path / "journal.json")
    fix = ghelper.GHelperModeFix(gh)
    real, calls = gh.keys.press, []

    def partly(vk):
        calls.append(vk)
        real(vk)
        if len(calls) == 1:
            raise OSError(0, "Windows took 5 of the key's 8 events")         # the key went down, not all up
    monkeypatch.setattr(gh.keys, "press", partly)
    res = flow.apply(fix, fix.plan(PLUGGED), journal)
    assert not res.ok and res.state == "reverted" and gh.keys.pressed == [0x81, 0x7F]
