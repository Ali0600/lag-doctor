"""Shared test fixtures.

Builders: put fixtures only your own tests use in your own test module, not here.
"""
from __future__ import annotations

import os
import sys
import uuid
import winreg
from pathlib import Path

import pytest

from lagdoctor.fixes.registry import RegistryBackend
from laglab import out_of_sight
from tests import capabilities, downloads

# No test, and no process a test starts (a `watch` in a child inherits this), ever records through the capture service:
# once lag-doctor's MSI is installed on this PC, its real service would answer (relay/client.via_service).
os.environ["LAGDOCTOR_NO_SERVICE"] = "1"
# Every window a test opens (LagLab, the app's, test_sysmon_windows' own) goes off every monitor and never takes the
# focus, so a run never covers the owner's screen (laglab/out_of_sight.py). To watch one, run it outside pytest.
os.environ[out_of_sight.ENV] = out_of_sight.OFFSCREEN

SANDBOX_PARENT = r"Software\LagDoctorTest"


@pytest.fixture(scope="session")
def presentmon_exe() -> Path:
    """The PresentMon 2.6.0 exe, checked against the tests' pin (tests/downloads.py). Skips with the reason when it
    was never downloaded, unless LAGDOCTOR_REQUIRE names it; fails when its bytes are not the pinned release's."""
    return downloads.for_fixture("presentmon")


@pytest.fixture(scope="session")
def gold_etl_dir() -> Path:
    """PresentMon's own gold ETW captures (Tests/Gold of v2.6.0), for --etl_file replays without admin. Skips like
    presentmon_exe; fetch them with `uv run python -m tests.downloads fetch-gold`."""
    return downloads.for_fixture("presentmon_gold")


@pytest.fixture(scope="session")
def webview2_idl() -> Path:
    """WebView2.idl of Microsoft's WebView2 SDK 1.0.4314.35, checked against the tests' pin, for the vtable slots and
    IIDs that lagdoctor/winapi/webview2.py calls. Skips like presentmon_exe; fetch it with `uv run python -m
    tests.downloads fetch-webview2-idl`."""
    return downloads.for_fixture("webview2_idl")


@pytest.fixture
def reg_sandbox():
    """A RegistryBackend whose every path lands under HKCU\\Software\\LagDoctorTest\\<uuid>.

    The whole sandbox (and the parent key, once empty) is deleted afterwards, and
    the deletion is checked with an independent winreg open.
    """
    backend = RegistryBackend(prefix=f"{SANDBOX_PARENT}\\{uuid.uuid4().hex}")
    yield backend
    backend.delete_tree()
    with pytest.raises(FileNotFoundError):
        winreg.OpenKey(winreg.HKEY_CURRENT_USER, backend.prefix)
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, SANDBOX_PARENT)   # only succeeds when empty
    except OSError:
        pass


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """No test may touch the real %LOCALAPPDATA%\\lag-doctor (journal, captures)."""
    monkeypatch.setenv("LAGDOCTOR_HOME", str(tmp_path / "lagdoctor-home"))


# The only keys a test may register for real (tests/test_hotkey.py): combinations nobody presses by chance.
TEST_KEYS = ("ctrl+alt+shift+f23", "ctrl+alt+shift+f24")


class QuietWorld:
    """What _no_real_keys_or_sounds caught (`caught`, each a failure), how many console players were made (`players`:
    each call of cli.console_sound's stand-in) and the chimes they were asked for (`played`, by name), and the real
    cli.console_sound (`real_console_sound`) for its own test."""

    def __init__(self) -> None:
        self.caught: list[str] = []
        self.played: list[str] = []
        self.players = 0
        self.sound_ok = True
        self.real_console_sound = None


@pytest.fixture(autouse=True)
def _no_real_asus_device(request, monkeypatch):
    """No test opens the real ASUS device (winapi/atkacpi.py) but those marked needs("asus_acpi"): a recording's
    fans collector is in every real session, so a test that reaches it would read this laptop's fans and pass or
    fail on what the PC has. A reach is caught, answered as a PC without the device, and fails the test at its end.
    A test's own patch of atkacpi._open overrides this; a test that asks for this fixture gets the list of reaches."""
    if any("asus_acpi" in m.args for m in request.node.iter_markers("needs")):
        yield
        return
    yield from asus_device_guard(monkeypatch)


def asus_device_guard(monkeypatch):
    """_no_real_asus_device's body: refuses the real open while it is suspended, yields the list of reaches, and
    raises AssertionError at its end if anything reached (tests/test_fans.py drives it to prove that)."""
    import ctypes

    from lagdoctor.winapi import atkacpi
    caught = []

    def refuse(*args):
        caught.append("a test tried to open the real ASUS device")
        ctypes.set_last_error(2)
        return atkacpi.INVALID_HANDLE_VALUE
    monkeypatch.setattr(atkacpi, "_open", refuse)
    yield caught
    assert not caught, "; ".join(caught)


@pytest.fixture(autouse=True)
def _no_real_nvidia_driver(request, monkeypatch):
    """No test reads this PC's NVIDIA driver settings (winapi/nvapi.py) but those marked needs("nvidia"): the inventory
    reads them for every recording, so a test that reaches the real reader would read this laptop's settings and pass or
    fail on what the PC has. A reach is caught at nvapi.dll_path, answered as a PC without the driver (a library that
    is not there), and fails the test at its end. A test's own patch of nvapi.dll_path overrides this; a test that asks
    for this fixture gets the list of reaches."""
    if any("nvidia" in m.args for m in request.node.iter_markers("needs")):
        yield
        return
    yield from nvidia_driver_guard(monkeypatch)


def nvidia_driver_guard(monkeypatch):
    """_no_real_nvidia_driver's body: refuses the real library while it is suspended, yields the list of reaches, and
    raises AssertionError at its end if anything reached (tests/test_nvapi.py drives it to prove that)."""
    import tempfile

    from lagdoctor.winapi import nvapi
    caught = []
    gone = os.path.join(tempfile.gettempdir(), f"lagdoctor-test-no-driver-{uuid.uuid4().hex}", nvapi.DLL_NAME)

    def refuse():
        caught.append("a test tried to load NVIDIA's real driver library")
        return gone
    monkeypatch.setattr(nvapi, "dll_path", refuse)
    yield caught
    assert not caught, " and ".join(caught)


@pytest.fixture(autouse=True)
def _no_real_nvml_once(monkeypatch):
    """No test reads this PC's NVIDIA GPU through a setup save's one NVML read (capture/gpumon.device_once, which `watch
    --setup-only` makes in place of a recording's GPU source): it would pass or fail on what the PC has. A reach is
    caught, answered as a PC whose NVML does not open (None), and fails the test at its end. A test that drives a setup
    save patches gpumon._open_nvml with a stand-in of its own, which overrides this; a test that asks for this fixture
    gets the list of reaches."""
    yield from nvml_once_guard(monkeypatch)


def nvml_once_guard(monkeypatch):
    """_no_real_nvml_once's body: refuses the real NVML while it is suspended, yields the list of reaches, and raises
    AssertionError at its end if anything reached (tests/test_watch_folder.py drives it to prove that)."""
    from lagdoctor.capture import gpumon
    caught = []

    def refuse():
        caught.append("a test tried to open the real NVML for a setup save")
        return None
    monkeypatch.setattr(gpumon, "_open_nvml", refuse)
    yield caught
    assert not caught, ", then ".join(caught)


@pytest.fixture(autouse=True)
def _no_real_keys_or_sounds(monkeypatch):
    """No test registers a key the owner may use (Ctrl+Alt+L, Ctrl+Alt+S: their own watch or sweep may hold it), and
    none makes a sound. Since `watch` measures from a start key by default, a test that reaches the real listener
    would. A real registration or sound is caught and fails the test at its end: the code under test swallows what a
    refusal raises (a key that cannot register is only a note, and sounds.Player.play never raises). A console
    `watch` (cli._watch_here) gets a stand-in player that only counts. A test's own patch overrides these."""
    import winsound

    from lagdoctor import cli
    from lagdoctor.winapi import hotkey
    world = QuietWorld()
    real_start = hotkey.HotkeyListener.start

    def start(self, *args, **kwargs):
        if self.hotkey not in TEST_KEYS:
            world.caught.append(f"a test tried to register the real key {self.hotkey!r}")
            self.error = "a test may not register a real key"
            return False
        return real_start(self, *args, **kwargs)

    def play(name: str) -> bool:
        world.played.append(name)
        return world.sound_ok

    def player():
        world.players += 1
        return play

    world.real_console_sound = cli.console_sound
    monkeypatch.setattr(hotkey.HotkeyListener, "start", start)
    monkeypatch.setattr(winsound, "PlaySound",
                        lambda *args, **kwargs: world.caught.append(f"a sound played: {args[:1]}"))
    monkeypatch.setattr(cli, "console_sound", player)
    yield world
    assert not world.caught, "; ".join(world.caught)


@pytest.fixture(autouse=True)
def _no_real_dialog(monkeypatch):
    """No test opens Windows' Open dialog (Add a game's, winapi/dialogs.py): it waits for a person, so a test that
    reached it would hang until its timeout. One that does reads as closed without a choice, and fails at its end. A
    test's own patch overrides this."""
    yield from dialog_guard(monkeypatch)


def dialog_guard(monkeypatch):
    """_no_real_dialog's body: refuses the real dialog while it is suspended, yields the list of reaches, and raises
    AssertionError at its end if anything reached (tests/test_dialogs.py drives it to prove that)."""
    from lagdoctor.winapi import dialogs
    caught = []

    def refuse(ofn):
        caught.append("a test opened Windows' real Open dialog")
        return 0
    monkeypatch.setattr(dialogs, "_get_open_file_name", refuse)
    monkeypatch.setattr(dialogs, "_extended_error", lambda: 0)
    yield caught
    assert caught == [], " and ".join(caught)


@pytest.fixture(autouse=True)
def _no_real_recycle_bin(monkeypatch):
    """No test moves anything into this PC's Recycle Bin (Delete's, winapi/recycle.py): what it moved would stay there,
    in the owner's own Recycle Bin. One that reaches it reads as a move Windows refused, and fails at its end. A test's
    own patch overrides this (tests/test_recycle_live.py's child process, on GitHub's runner only, is out of reach)."""
    yield from recycle_guard(monkeypatch)


def recycle_guard(monkeypatch):
    """_no_real_recycle_bin's body: refuses the real call while it is suspended, yields the list of reaches, and raises
    AssertionError at its end if anything reached (tests/test_recycle.py drives it to prove that)."""
    from lagdoctor.winapi import recycle
    caught = []

    def refuse(op):
        caught.append("a test reached this PC's real Recycle Bin")
        return 0x78                                  # the page's DE_ACCESSDENIEDSRC: nothing was moved
    monkeypatch.setattr(recycle, "_file_operation", refuse)
    yield caught
    assert caught == [], " and ".join(caught)


@pytest.fixture(autouse=True)
def _no_real_desktop(monkeypatch):
    """No test makes an icon on this PC's own Desktop (a game's desktop icon, app/shortcuts.py): it would stay on the
    owner's screen. A Shortcuts a test builds names a folder of the test's own (`desktop=`); one that reaches the
    player's Desktop reads as refused, and fails at its end. A test's own patch overrides this."""
    yield from desktop_guard(monkeypatch)


def desktop_guard(monkeypatch):
    """_no_real_desktop's body: refuses the player's Desktop while it is suspended, yields the list of reaches, and
    raises AssertionError at its end if anything reached (tests/test_shortcuts.py drives it to prove that)."""
    from lagdoctor.app import shortcuts
    caught = []

    def refuse():
        caught.append("a test reached this PC's own Desktop")
        raise PermissionError(0, "a test may not reach this PC's own Desktop")
    monkeypatch.setattr(shortcuts, "_desktop", refuse)
    yield caught
    assert caught == [], " and ".join(caught)


@pytest.fixture(autouse=True)
def _no_real_capture_service(monkeypatch):
    """No test starts or asks about this PC's own capture service (winapi/service.start, query and startable on
    protocol.SERVICE_NAME): once the MSI is installed it would answer, and a test would record through it. One that
    reaches it reads as a service that is not installed, and fails at its end. Other names pass (they ask about a
    service that does not exist, read-only). A test's own patch overrides this."""
    yield from capture_service_guard(monkeypatch)


def capture_service_guard(monkeypatch):
    """_no_real_capture_service's body: refuses the real calls while it is suspended, yields the list of reaches, and
    raises AssertionError at its end if anything reached (tests/test_service_client.py drives it to prove that)."""
    from lagdoctor.relay import protocol
    from lagdoctor.winapi import service
    caught = []
    real = {"start": service.start, "query": service.query, "startable": service.startable}

    def guarded(what):
        def call(name, *args, **kwargs):
            if name == protocol.SERVICE_NAME:
                caught.append(f"a test reached this PC's capture service ({what})")
                raise OSError(None, "not installed", None, service.ERROR_SERVICE_DOES_NOT_EXIST)
            return real[what](name, *args, **kwargs)
        return call
    monkeypatch.setattr(service, "start", guarded("start"))
    monkeypatch.setattr(service, "query", guarded("query"))
    monkeypatch.setattr(service, "startable", guarded("startable"))
    yield caught
    assert caught == [], " and ".join(caught)


# capture/tracelock.py's NAME as the product ships it: tests/test_tracelock.py holds the two equal.
REAL_TRACE_LOCK = "Global\\lag-doctor-trace"


@pytest.fixture(autouse=True)
def _no_real_trace_lock(request, monkeypatch):
    """No test makes, opens or waits on this PC's machine-wide trace lock (capture/tracelock.py, in Windows' Global\\
    namespace): the owner's own recording in any Windows session, or the capture service, may hold it, so a test that
    met it would read busy, and one that held it would keep a real recording from starting. Every test gets a name of
    its own (tracelock.NAME, Global\\lagdoctor-test-<uuid>); one that reaches the real name anyway reads it as no lock
    there, and fails at its end. A test that starts watch in a child process moves the name there too, as it does the
    capture lock's. The one exception is real_trace_lock_left's: on GitHub's throwaway runner only, a test marked
    real_trace_lock keeps the real name and no guard, to read the lock the real relay takes under it."""
    yield from trace_lock_fixture(request.node, monkeypatch)


def stage2_guard():
    """scripts/stage2/guard.py, imported as the tests that need the runner import it (`from stage2 import guard`, with
    scripts/ on sys.path), so it is the one module object a test stubs."""
    scripts = str(Path(__file__).resolve().parents[1] / "scripts")
    if scripts not in sys.path:
        sys.path.append(scripts)                    # last: it shadows nothing the tests import from elsewhere
    from stage2 import guard
    return guard


def real_trace_lock_left(node) -> bool:
    """Whether the test `node` keeps this PC's real trace lock name, unguarded: only a test marked real_trace_lock, and
    only on GitHub's throwaway runner (stage2/guard.on_throwaway_runner), where no owner's recording can meet it."""
    return node.get_closest_marker("real_trace_lock") is not None and stage2_guard().on_throwaway_runner()


def trace_lock_fixture(node, monkeypatch):
    """_no_real_trace_lock's body for the test `node`: moves tracelock.NAME to a name of the test's own and guards the
    real one (trace_lock_guard), yielding the guard's list of reaches; for a test real_trace_lock_left leaves the real
    name, changes nothing and yields None (tests/test_tracelock.py drives both)."""
    if real_trace_lock_left(node):
        yield None
        return
    from lagdoctor.capture import tracelock
    monkeypatch.setattr(tracelock, "NAME", f"Global\\lagdoctor-test-{uuid.uuid4().hex}")
    yield from trace_lock_guard(monkeypatch)


def trace_lock_guard(monkeypatch):
    """_no_real_trace_lock's body: refuses the real name to the mutex calls while it is suspended (elevation.create_mutex
    and open_mutex, which every use of the lock goes through), yields the list of reaches, and raises AssertionError at
    its end if anything reached (tests/test_tracelock.py drives it to prove that)."""
    from lagdoctor.winapi import elevation
    caught = []
    real = {"create": elevation.create_mutex, "open": elevation.open_mutex}
    tail = REAL_TRACE_LOCK.rsplit("\\", 1)[-1].casefold()

    def is_real(name) -> bool:                      # in any namespace, in any case
        return isinstance(name, str) and name.rsplit("\\", 1)[-1].casefold() == tail

    def create(name, *args, **kwargs):
        if is_real(name):
            caught.append(f"a test tried to make or open this PC's trace lock ({name})")
            raise OSError(None, "not in a test", None, elevation.ERROR_INVALID_HANDLE)
        return real["create"](name, *args, **kwargs)

    def open_mutex(name, *args, **kwargs):
        if is_real(name):
            caught.append(f"a test tried to open this PC's trace lock ({name})")
            return None
        return real["open"](name, *args, **kwargs)
    monkeypatch.setattr(elevation, "create_mutex", create)
    monkeypatch.setattr(elevation, "open_mutex", open_mutex)
    yield caught
    assert caught == [], " and ".join(caught)


# capture/session.py's CAPTURE_LOCK_NAME as the product ships it: tests/test_capture_lock_guard.py holds the two equal.
REAL_CAPTURE_LOCK = "Local\\lag-doctor-capture"


@pytest.fixture(autouse=True)
def _no_real_capture_lock(monkeypatch):
    """No test takes this Windows session's capture lock (capture/session.CaptureLock, one recording at a time, in
    Windows' Local\\ namespace): the owner's own watch and the app's recordings hold it while they record, so a test that
    ran watch in-process meanwhile read busy and failed (EXIT_BUSY, 2026-12-07), and one that held it would keep a real
    recording from starting. Every test gets a name of its own (session.CAPTURE_LOCK_NAME, Local\\lagdoctor-test-<uuid>);
    one that reaches the real name anyway reads as Windows unable to say, and fails at its end. A test that starts watch
    in a child process moves the name there too. A test's own patch overrides this."""
    yield from capture_lock_guard(monkeypatch)


def capture_lock_guard(monkeypatch):
    """_no_real_capture_lock's body: moves session.CAPTURE_LOCK_NAME to a name of the test's own, refuses the real name
    to elevation.hold_named_mutex (which every capture lock goes through, CaptureLock.acquire) while it is suspended,
    yields the list of reaches, and raises AssertionError at its end if anything reached (tests/test_capture_lock_guard.py
    drives it to prove that)."""
    from lagdoctor.capture import session
    from lagdoctor.winapi import elevation
    monkeypatch.setattr(session, "CAPTURE_LOCK_NAME", f"Local\\lagdoctor-test-{uuid.uuid4().hex}")
    caught = []
    real = elevation.hold_named_mutex
    tail = REAL_CAPTURE_LOCK.rsplit("\\", 1)[-1].casefold()

    def is_real(name) -> bool:                      # in any namespace (a bare name is Local\'s), in any case
        return isinstance(name, str) and name.casefold().rsplit("\\", 1)[-1] == tail

    def hold(name, *args, **kwargs):
        if is_real(name):
            caught.append(f"a test tried to take this Windows session's capture lock ({name})")
            raise OSError(0, "a test may not take this Windows session's capture lock")
        return real(name, *args, **kwargs)
    monkeypatch.setattr(elevation, "hold_named_mutex", hold)
    yield caught
    assert caught == [], " and ".join(caught)


@pytest.fixture(autouse=True)
def _no_real_fixes(monkeypatch):
    """No test applies or undoes a real fix through lag-doctor's window (App(fixes=), fixes/flow.Fixes, which only the
    app's run() passes): those change this PC's own settings. One that reaches a real fix gets none (a fix this
    lag-doctor does not know: nothing is planned, applied or undone), and fails at its end. A test's own patch overrides
    this; the terminal's `fix` and `undo` build their fixes through catalog.get, and their tests register stand-ins."""
    yield from fixes_guard(monkeypatch)


def fixes_guard(monkeypatch):
    """_no_real_fixes' body: refuses the window's real fixes while it is suspended, yields the list of reaches, and
    raises AssertionError at its end if anything reached (tests/test_fix_flow.py drives it to prove that)."""
    from lagdoctor.fixes import flow
    caught = []

    def refuse(self, fix_id):
        caught.append(f"a test reached the real fix {fix_id!r} through lag-doctor's window")
        raise KeyError(fix_id)
    monkeypatch.setattr(flow.Fixes, "fix", refuse)
    yield caught
    assert caught == [], " and ".join(caught)


@pytest.fixture(autouse=True)
def _no_real_ghelper(monkeypatch):
    """No test presses G-Helper's mode keys on this PC (winapi/modekeys.py, Play in's switch): G-Helper would change
    this laptop's mode, its fans and Windows' power mode, and keep it. Nor does a test ask Windows whether a program
    holds them, or look for the owner's own G-Helper settings or program (fixes/ghelper._default_path and
    _program_folder): a test's G-Helper is a file of its own. A reach reads as no program holding the key (so nothing is sent), as Windows taking no key, or as
    settings that cannot be read, and fails the test at its end. A test's own patch overrides this."""
    yield from ghelper_guard(monkeypatch)


def ghelper_guard(monkeypatch):
    """_no_real_ghelper's body: refuses the real calls while it is suspended, yields the list of reaches, and raises
    AssertionError at its end if anything reached (tests/test_modekeys.py drives it to prove that)."""
    from lagdoctor.fixes import ghelper
    from lagdoctor.winapi import modekeys
    caught = []

    def no_register(vk):
        caught.append(f"a test asked Windows about this PC's key 0x{vk:X}")
        return 0                                     # nobody holds it: nothing would be sent

    def no_send(events):
        caught.append("a test pressed a key on this PC")
        return 0

    def no_settings():
        caught.append("a test looked for this PC's own G-Helper settings")
        raise OSError(0, "not in a test")

    def no_program():
        caught.append("a test looked for this PC's own G-Helper program")
        return None                                  # none runs: nothing would be sent

    def no_desktop():
        caught.append("a test looked at this PC's input desktop")
        return None                                  # not the user's: nothing would be sent
    monkeypatch.setattr(modekeys, "_desktop_name", no_desktop)
    monkeypatch.setattr(modekeys, "_register", no_register)
    monkeypatch.setattr(modekeys, "_send", no_send)
    monkeypatch.setattr(ghelper, "_program_folder", no_program)
    monkeypatch.setattr(ghelper, "_default_path", no_settings)
    yield caught
    assert caught == [], " and ".join(caught)


@pytest.fixture(autouse=True)
def _no_real_power_at_stop(monkeypatch):
    """No session a test runs reads this PC's power settings as it stops (capture/session._read_power_end, the
    inventory's power_end): its start would be a made-up inventory, and the analysis would compare that with this PC's
    real plan and power mode, which differ between this laptop and GitHub's runner. Read-only, so a reach is not a
    failure: the stand-in answers None (no power_end). A test passes Session(power_reader=) or patches it itself; a
    session with a made-up inventory in a child process, out of this fixture's reach, sets the same stand-in there
    (tests/test_cli.py's CONSOLE_CHILD)."""
    from lagdoctor.capture import session
    monkeypatch.setattr(session, "_read_power_end", lambda: None)


@pytest.fixture(autouse=True)
def _no_real_service_list(request, monkeypatch):
    """No test reads this PC's real list of running services (winapi/service.running_by_pid, which the system sampler's
    ServiceNames asks when a process used a video encoder) unless it is marked real_service_list: the sampler tests
    that build a process table by hand use made-up PIDs, to which a real list would lend the services of the real
    process that has the same number, and a live sampler test passes a stand-in so it reads the same whatever else
    this PC runs. One that reaches it reads a refusal, and fails at its end. A test's own patch overrides this."""
    yield from service_list_guard(monkeypatch, request.node.get_closest_marker("real_service_list") is not None)


def service_list_guard(monkeypatch, allowed: bool):
    """_no_real_service_list's body: yields the list of reaches, and raises AssertionError at its end if anything
    reached while not `allowed`."""
    from lagdoctor.winapi import service
    caught = []
    if not allowed:
        def refuse():
            caught.append("a test read this PC's real list of running services")
            raise OSError(None, "refused by the test guard")
        monkeypatch.setattr(service, "running_by_pid", refuse)
    yield caught
    assert caught == [], " and ".join(caught)


def pytest_configure(config):
    config.addinivalue_line("markers", "needs(*names): what the test needs from the machine; it skips when "
                            f"{capabilities.ABSENT_ENV} lists one of them (tests/capabilities.py)")
    config.addinivalue_line("markers", "real_service_list: the test reads this PC's real list of running services "
                            "(tests/conftest.py, _no_real_service_list)")
    config.addinivalue_line("markers", "real_trace_lock: on GitHub's throwaway runner only, the test keeps this PC's "
                            "real trace lock name, unguarded (tests/conftest.py, real_trace_lock_left)")
    downloads.required(os.environ)                  # a misspelt LAGDOCTOR_REQUIRE stops the run before it starts
    for line in downloads.TALLIES:                  # a line each in the summary (downloads.TALLIES)
        config.pluginmanager.register(downloads.Tally(os.environ, line), f"lagdoctor-download-tally-{line}")


def pytest_collection_modifyitems(config, items):
    capabilities.apply_absent(items, os.environ)
