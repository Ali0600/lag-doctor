"""Each game's Play in setting, kept in play-in.json (lagdoctor/app/play_in.py): read as outside text, written beside the
old file and moved over it, and an unread one moved aside, never overwritten."""
from __future__ import annotations

import json

import pytest

from lagdoctor.app import play_in

GAME = "g-0123456789abcdef"
OTHER = "g-fedcba9876543210"


def write(home, doc) -> None:
    (home / play_in.NAME).write_text(json.dumps(doc), encoding="utf-8")


def test_settings_saved_are_read_back_and_none_are_there_at_first(tmp_path):
    assert play_in.load(tmp_path) == ({}, [])
    play_in.save(tmp_path, {GAME: "turbo", OTHER: "custom1"}, unread=False)
    assert play_in.load(tmp_path) == ({GAME: "turbo", OTHER: "custom1"}, [])
    assert not (tmp_path / (play_in.NAME + ".new")).exists()


@pytest.mark.parametrize("doc", [[1, 2], {"version": 2, "games": {}}, {"version": 1, "games": []}, {"games": {}}])
def test_a_file_lag_doctor_did_not_write_is_said_and_read_as_none(tmp_path, doc):
    write(tmp_path, doc)
    chosen, problems = play_in.load(tmp_path)
    assert chosen == {} and problems == [f"{tmp_path / play_in.NAME} is not a list of Play in settings lag-doctor wrote"]


def test_entries_that_are_not_a_game_and_a_mode_are_left_out_and_named(tmp_path):
    write(tmp_path, {"version": 1, "games": {GAME: "turbo", "g-123": "turbo", OTHER: "fast", "..\\x": "silent",
                                             "g-0000000000000000": ["turbo"]}})
    chosen, problems = play_in.load(tmp_path)
    assert chosen == {GAME: "turbo"} and len(problems) == 4
    assert all("not a game and a G-Helper mode" in p for p in problems)


def test_at_most_its_bound_is_read(tmp_path, monkeypatch):
    monkeypatch.setattr(play_in, "MAX_GAMES", 2)
    games = {f"g-{i:016x}": "silent" for i in range(3)}
    write(tmp_path, {"version": 1, "games": games})
    chosen, problems = play_in.load(tmp_path)
    assert len(chosen) == 2 and any("more than 2 games" in p for p in problems)
    (tmp_path / play_in.NAME).write_bytes(b" " * (play_in.MAX_BYTES + 1))
    chosen, problems = play_in.load(tmp_path)
    assert chosen == {} and len(problems) == 1


def test_only_games_and_modes_are_written(tmp_path):
    play_in.save(tmp_path, {GAME: "turbo", "g-1": "turbo", OTHER: "warp"}, unread=False)
    doc = json.loads((tmp_path / play_in.NAME).read_text(encoding="utf-8"))
    assert doc == {"version": 1, "games": {GAME: "turbo"}}


def test_a_file_that_held_something_left_out_is_moved_aside_before_the_new_one_replaces_it(tmp_path, monkeypatch):
    monkeypatch.setattr(play_in, "_stamp", lambda: "20261202-120000")
    raw = b'{"version": 1, "games": {"g-0123456789abcdef": "fast"}}'
    (tmp_path / play_in.NAME).write_bytes(raw)
    (tmp_path / play_in.UNREAD_NAME.format(stamp="20261202-120000")).write_bytes(b"older")
    play_in.save(tmp_path, {GAME: "silent"}, unread=True)
    assert (tmp_path / play_in.UNREAD_NAME.format(stamp="20261202-120000-2")).read_bytes() == raw
    assert (tmp_path / play_in.UNREAD_NAME.format(stamp="20261202-120000")).read_bytes() == b"older"
    assert play_in.load(tmp_path) == ({GAME: "silent"}, [])
