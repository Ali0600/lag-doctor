"""The guard that keeps every test from this Windows session's capture lock (tests/conftest.py, _no_real_capture_lock).

The owner's own watch and the app's recordings hold capture/session.CaptureLock under session.CAPTURE_LOCK_NAME while
they record, in Windows' Local\\ namespace, which every account and elevation in this sign-in session shares. A test that
ran watch in-process took the same name, read busy while the owner recorded a game (EXIT_BUSY, 2026-12-07), and passed
again once the recording ended. The guard gives every test a name of its own and fails one that reaches the real name.
Nothing here takes the real lock: the mutex call below the guard is a stand-in.
"""
from __future__ import annotations

import ast
import ctypes
import re
import uuid
from pathlib import Path

import pytest

from lagdoctor.capture import session as sess
from lagdoctor.winapi import elevation
from tests import conftest

TEST_NAME = r"Local\\lagdoctor-test-[0-9a-f]{32}"


def _shipped_name() -> str:
    """CAPTURE_LOCK_NAME as capture/session.py assigns it (the fixture has moved the attribute)."""
    tree = ast.parse(Path(sess.__file__).read_text(encoding="utf-8"))
    (value,) = [n.value.value for n in tree.body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "CAPTURE_LOCK_NAME" for t in n.targets)]
    return value


def test_every_test_takes_a_capture_lock_of_its_own_and_never_the_shipped_name():
    assert _shipped_name() == conftest.REAL_CAPTURE_LOCK == "Local\\lag-doctor-capture"
    assert re.fullmatch(TEST_NAME, sess.CAPTURE_LOCK_NAME), sess.CAPTURE_LOCK_NAME
    assert sess.CaptureLock().name == sess.CAPTURE_LOCK_NAME        # the lock watch takes (cli.cmd_watch)


def test_the_guard_keeps_tests_from_this_sessions_capture_lock(monkeypatch):
    """conftest's body (capture_lock_guard), driven: the name moves, the real one is refused in any namespace and case,
    and the guard fails its test at its end. Windows' CreateMutexW is a stand-in one layer below the guard, so a
    sabotaged guard reaches it, never the real lock."""
    reached: list[str] = []

    def made(attributes, initial_owner, name):
        reached.append(name)
        ctypes.set_last_error(elevation.ERROR_ACCESS_DENIED)     # read as held elsewhere: hold_named_mutex gives None
        return None

    monkeypatch.setattr(elevation, "_CreateMutexW", made)
    monkeypatch.setattr(sess, "CAPTURE_LOCK_NAME", "Local\\lagdoctor-test-before")
    guard = conftest.capture_lock_guard(monkeypatch)
    caught = next(guard)
    assert caught == [] and re.fullmatch(TEST_NAME, sess.CAPTURE_LOCK_NAME), (caught, sess.CAPTURE_LOCK_NAME)
    with pytest.raises(OSError):
        sess.CaptureLock(conftest.REAL_CAPTURE_LOCK).acquire()
    with pytest.raises(OSError):
        elevation.hold_named_mutex("LAG-DOCTOR-CAPTURE")          # a bare name is Local\'s, and in another case
    assert len(caught) == 2 and reached == []
    other = f"Local\\lagdoctor-test-{uuid.uuid4().hex}"
    assert elevation.hold_named_mutex(other) is None               # another name goes through
    assert reached == [other]
    with pytest.raises(AssertionError):
        next(guard)
