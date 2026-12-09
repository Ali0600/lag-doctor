"""Each game's "When it starts" choice, kept in setup-only.json (lagdoctor/app/setup_only.py): read as outside text,
written beside the old file and moved over it, and an unread one moved aside, never overwritten."""
from __future__ import annotations

import json

import pytest

from lagdoctor.app import setup_only

GAME = "g-0123456789abcdef"
OTHER = "g-fedcba9876543210"


def write(home, doc) -> None:
    (home / setup_only.NAME).write_text(json.dumps(doc), encoding="utf-8")


def test_choices_saved_are_read_back_and_none_are_there_at_first(tmp_path):
    assert setup_only.load(tmp_path) == (set(), [])
    setup_only.save(tmp_path, {GAME, OTHER}, unread=False)
    assert setup_only.load(tmp_path) == ({GAME, OTHER}, [])
    assert not (tmp_path / (setup_only.NAME + ".new")).exists()
    doc = json.loads((tmp_path / setup_only.NAME).read_text(encoding="utf-8"))
    assert doc == {"version": 1, "games": [GAME, OTHER]}           # sorted: the same choices write the same file


@pytest.mark.parametrize("doc", [[1, 2], {"version": 2, "games": []}, {"version": 1, "games": {}}, {"games": []},
                                 {"version": 1, "games": GAME}])
def test_a_file_lag_doctor_did_not_write_is_said_and_read_as_none(tmp_path, doc):
    write(tmp_path, doc)
    chosen, problems = setup_only.load(tmp_path)          # not read whole: no game's choice is known
    assert chosen is None and problems == [f"{tmp_path / setup_only.NAME} is not a list of games lag-doctor wrote"]


@pytest.mark.parametrize("raw", [b"{not json", bytes([0xFF, 0xFE]) + b"{}", b"[" * 100_000])
def test_a_file_that_is_not_json_is_said_and_read_as_none(tmp_path, raw):
    (tmp_path / setup_only.NAME).write_bytes(raw[:setup_only.MAX_BYTES])
    chosen, problems = setup_only.load(tmp_path)
    assert chosen is None and problems == [f"{tmp_path / setup_only.NAME} is not a list of games lag-doctor wrote"]


def test_entries_that_are_not_a_game_are_left_out_and_named(tmp_path):
    write(tmp_path, {"version": 1, "games": [GAME, "g-123", "..\\x", 5, ["g-0000000000000000"], GAME.upper()]})
    chosen, problems = setup_only.load(tmp_path)
    assert chosen == {GAME} and len(problems) == 5
    assert all("not a game" in p for p in problems)


def test_at_most_its_bound_is_read(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_only, "MAX_GAMES", 2)
    write(tmp_path, {"version": 1, "games": [f"g-{i:016x}" for i in range(3)]})
    chosen, problems = setup_only.load(tmp_path)
    assert len(chosen) == 2 and any("more than 2 games" in p for p in problems)
    whole = json.dumps({"version": 1, "games": [GAME]}).encode("utf-8")      # past the cap, even when what fits is
    (tmp_path / setup_only.NAME).write_bytes(whole + b" " * setup_only.MAX_BYTES)   # a whole list: never read
    chosen, problems = setup_only.load(tmp_path)
    assert chosen is None and len(problems) == 1


def test_only_games_are_written_and_at_most_its_bound(tmp_path, monkeypatch):
    setup_only.save(tmp_path, {GAME, "g-1", "C:\\Games\\x.exe"}, unread=False)
    assert json.loads((tmp_path / setup_only.NAME).read_text(encoding="utf-8")) == {"version": 1, "games": [GAME]}
    monkeypatch.setattr(setup_only, "MAX_GAMES", 1)
    setup_only.save(tmp_path, {GAME, OTHER}, unread=False)
    assert len(json.loads((tmp_path / setup_only.NAME).read_text(encoding="utf-8"))["games"]) == 1


def test_a_file_that_held_something_left_out_is_moved_aside_before_the_new_one_replaces_it(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_only, "_stamp", lambda: "20261208-120000")
    raw = b'{"version": 1, "games": ["g-0123456789abcdef", "not a game"]}'
    (tmp_path / setup_only.NAME).write_bytes(raw)
    (tmp_path / setup_only.UNREAD_NAME.format(stamp="20261208-120000")).write_bytes(b"older")
    setup_only.save(tmp_path, {OTHER}, unread=True)
    assert (tmp_path / setup_only.UNREAD_NAME.format(stamp="20261208-120000-2")).read_bytes() == raw
    assert (tmp_path / setup_only.UNREAD_NAME.format(stamp="20261208-120000")).read_bytes() == b"older"
    assert setup_only.load(tmp_path) == ({OTHER}, [])


def test_a_home_off_the_local_disks_is_refused_and_nothing_is_written(tmp_path, monkeypatch):
    from lagdoctor.capture import target
    monkeypatch.setattr(target, "local_problem", lambda path: "it is on a network share")
    with pytest.raises(OSError, match="network share"):
        setup_only.save(tmp_path, {GAME}, unread=False)
    assert list(tmp_path.iterdir()) == []
