"""The app's data side in plain pytest: the session summary, the library's listing, the view-models, the samples
around a moment (analysis.window) and the chart labels."""
from __future__ import annotations

import array
import dataclasses
import json
import math
from datetime import datetime
from pathlib import Path

import pytest

from lagdoctor import paths
from lagdoctor.analysis.diagnose import diagnose
from lagdoctor.analysis.frames import main_chain
from lagdoctor.analysis.window import window
from lagdoctor.app import library, views
from lagdoctor.capture import inventory
from lagdoctor.model import COLUMN_CLASSES, F, G, N, S, Diagnosis, Evidence, Finding, FixSuggestion, LagEvent
from lagdoctor.report import labels, summary
from lagdoctor.winapi import nvapi
from tests import app_demo, synth


@pytest.fixture(scope="module")
def demo(tmp_path_factory) -> tuple[Path, dict]:
    home = tmp_path_factory.mktemp("app-home")
    return home, app_demo.build(home)


def entries_of(home: Path) -> list[library.Entry]:
    return library.scan(home / "sessions")


# ------------------------------------------------------------------------------------------------ summary --

def test_a_summary_holds_who_when_and_the_numbers_the_library_shows():
    s = synth.laglab("hitch", duration_s=30.0)
    d = diagnose(s.cap)
    out = summary.build(d, s.cap, "watch")
    assert out["schema"] == summary.SCHEMA and out["kind"] == "watch"
    assert out["game"] == "LagLab - hitch" and out["exe_name"] == "python.exe"
    assert out["exe"] == r"C:\Python313\python.exe" and out["started_at"] == s.cap.started_at
    assert out["tool_version"] and out["lag_type"] == d.lag_type and out["headline"] == d.headline
    assert out["avg_fps"] == pytest.approx(d.stats["avg_fps"]) and out["frames_measured"] is True
    assert out["top_cause"] == d.findings[0].cause and out["refresh_hz"] == pytest.approx(synth.REFRESH_HZ)
    assert out["note"] is None                                   # watch without --note
    s.cap.note = "installed FrameFix"
    assert summary.build(d, s.cap, "watch")["note"] == "installed FrameFix"
    with pytest.raises(ValueError):
        summary.build(d, s.cap, "check-up")


def test_a_summary_reads_back_with_each_field_checked(tmp_path):
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps({
        "schema": summary.SCHEMA, "kind": "watch", "game": "G\x07ame", "avg_fps": "fast", "duration_s": 1e300,
        "frames_measured": "yes", "exe_name": 5, "headline": "x" * 1000}), encoding="utf-8")
    s = summary.read(tmp_path)
    assert s["game"] == "G ame"                       # a control character is no part of a name
    assert s["avg_fps"] is None and s["duration_s"] is None and s["frames_measured"] is None and s["exe_name"] is None
    assert len(s["headline"]) == summary.MAX_TEXT
    assert s["note"] is None                                     # a summary from before notes: none


@pytest.mark.parametrize("note, read", [
    ("shadows to low", "shadows to low"), ("sha" + chr(7) + "dows  " + chr(27) + "to low", "sha dows to low"),
    ("x" * 250, "x" * 197 + "..."), ("   ", None), (5, None), (["x"], None), ({"text": "x"}, None)])
def test_a_summarys_note_reads_back_as_one_clean_line_and_one_of_another_type_as_none(tmp_path, note, read):
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps({"schema": summary.SCHEMA, "kind": "watch", "note": note}),
                                                 encoding="utf-8")
    assert summary.read(tmp_path)["note"] == read


HEADROOM = ("At these settings the CPU could feed about 66-78 FPS, so a GPU about 1.1-1.3x faster would make the CPU "
            "the limit.")
ROOM_STATS = {"bound": "gpu", "steady_fps": 58.5, "bound_gpu_ms": 16.1, "bound_frame_ms": 16.9,
              "busiest_thread_pct": 75.0, "gpu_ceiling_fps": 62.1, "cpu_ceiling_low_fps": 66.3,
              "cpu_ceiling_high_fps": 78.0, "next_limit": "cpu", "speedup_low": 1.07, "speedup_high": 1.33,
              "gpu_clock_mhz": 780.0, "gpu_clock_max_mhz": 2100.0, "gpu_power_w": 61.0, "gpu_power_limit_w": 102.8,
              "gpu_heat_pct": 97.0, "gpu_held_by": "heat", "headroom": HEADROOM, "cpu_power_w": 27.4,
              "heat_gpu_w": 61.6, "heat_cpu_w": 27.2, "heat_temp_c": 87.0}


def test_a_summary_keeps_what_limited_the_frame_rate_and_how_close_the_next_limit_was(tmp_path):
    s = synth.laglab("smooth", duration_s=30.0)
    d = diagnose(s.cap)
    d.stats.update(ROOM_STATS)
    out = summary.build(d, s.cap, "watch")
    assert {k: out[k] for k in ROOM_STATS} == ROOM_STATS
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps(out), encoding="utf-8")
    assert {k: summary.read(tmp_path)[k] for k in ROOM_STATS} == ROOM_STATS


def test_a_summarys_headroom_keys_read_back_checked_and_an_older_one_without_them_as_none(tmp_path):
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps({
        "schema": summary.SCHEMA, "kind": "watch", "bound": "the CPU, honest", "next_limit": "display",
        "steady_fps": "fast", "gpu_clock_mhz": 1e300, "busiest_thread_pct": True, "headroom": "a\x07b" + "x" * 400}),
        encoding="utf-8")
    s = summary.read(tmp_path)
    assert s["bound"] is None and s["next_limit"] == "display"          # only a verdict's own word is a verdict
    assert s["steady_fps"] is None and s["gpu_clock_mhz"] is None and s["busiest_thread_pct"] is None
    assert s["headroom"].startswith("a b") and len(s["headroom"]) == summary.MAX_TEXT
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps({"schema": summary.SCHEMA, "kind": "watch"}),
                                                 encoding="utf-8")
    old = summary.read(tmp_path)
    assert all(old[k] is None for k in ROOM_STATS)


@pytest.mark.parametrize("content", [b"", b"not json", b"[]", json.dumps({"schema": "other/1", "kind": "watch"}).encode(),
                                     json.dumps({"schema": summary.SCHEMA, "kind": "check-up"}).encode(),
                                     # Past the cap, even when what fits is a whole summary: the rest is never read.
                                     b'{"schema": "lagdoctor.summary/1", "kind": "watch"}' +
                                     b" " * summary.MAX_BYTES + b"tail", b"\xff\xfe"])
def test_anything_but_a_summary_reads_as_none(tmp_path, content):
    (tmp_path / summary.SUMMARY_NAME).write_bytes(content)
    assert summary.read(tmp_path) is None
    assert summary.read(tmp_path / "missing") is None


def test_a_watch_writes_its_summary_and_an_analyze_names_its_kind(tmp_path, monkeypatch):
    from lagdoctor import cli
    s = synth.laglab("smooth", duration_s=20.0)
    monkeypatch.setattr(cli, "say", lambda text: None)
    monkeypatch.setattr("builtins.print", lambda *a, **k: None)
    for kind, remember in (("watch", True), ("analyze", False)):
        folder = tmp_path / kind
        folder.mkdir()
        assert cli.analyze_and_report(s.cap, folder / cli.CAPTURE_NAME, folder, remember=remember) == 0
        assert summary.read(folder)["kind"] == kind


def test_a_summary_that_cannot_be_written_is_said_and_the_analysis_still_ends_well(tmp_path, monkeypatch):
    from lagdoctor import cli
    said = []
    monkeypatch.setattr(cli, "say", said.append)
    monkeypatch.setattr("builtins.print", lambda *a, **k: None)
    real = cli._write_json

    def write(path, data):
        if path.name == summary.SUMMARY_NAME:
            raise PermissionError("denied")
        real(path, data)
    monkeypatch.setattr(cli, "_write_json", write)
    s = synth.laglab("smooth", duration_s=20.0)
    assert cli.analyze_and_report(s.cap, tmp_path / cli.CAPTURE_NAME, tmp_path) == 0
    assert (tmp_path / cli.REPORT_NAME).is_file()
    assert any("summary of this session could not be saved" in line for line in said)


# ------------------------------------------------------------------------------------------------ library --

def test_the_library_lists_recordings_newest_first_and_leaves_check_ups_and_analyses_out(demo):
    home, built = demo
    entries = entries_of(home)
    recordings = [e for e in entries if e.is_recording]
    assert [e.id for e in recordings] == sorted(built, key=lambda sid: built[sid]["demo"].when, reverse=True)
    assert [e.kind for e in entries if not e.is_recording] == ["check-up", "setup"]     # the save is its own kind


def test_an_older_session_without_a_summary_is_named_by_its_folder(demo):
    home, built = demo
    old = next(e for e in entries_of(home) if e.id.endswith("-starplanner"))
    assert old.summary is None and old.game == "starplanner" and old.game_key == "starplanner"
    assert old.started == datetime(2026, 11, 2, 18, 30, 0)
    assert views.numbers(old)["avg_fps"] is not None          # its diagnosis.json still gives the numbers


def test_a_games_sessions_share_one_key_and_the_page_gets_an_opaque_id(demo):
    home, _ = demo
    racer = [e for e in entries_of(home) if e.game == "Demo Racer"]
    assert len(racer) == 3 and {e.game_key for e in racer} == {"demoracer"}      # its setup save's too
    assert racer[0].game_id == library.game_id("demoracer") and racer[0].game_id.startswith("g-")
    assert "demoracer" not in racer[0].game_id


@pytest.mark.parametrize("name, parsed", [
    ("20261104-194500-ff7rebirth_", (datetime(2026, 11, 4, 19, 45), "ff7rebirth_")),
    ("20261104-194500-game-2", (datetime(2026, 11, 4, 19, 45), "game")),          # session_dir's second folder
    ("20261104-194500-check-up", (datetime(2026, 11, 4, 19, 45), "check-up")),
    ("20261399-194500-x", (None, "x")),                                            # a date that is no date
    ("notes", None), ("2026-11-04-x", None), ("20261104-194500-", None)])
def test_a_session_folders_name_reads_back_as_session_dir_wrote_it(name, parsed):
    assert library.parse_folder_name(name) == parsed


def test_session_dir_and_the_library_agree_on_a_games_stem(tmp_path):
    from lagdoctor.capture.session import session_dir
    for name in ("FF7Rebirth_.exe", "<b>quest</b>.exe", "Space Game!.exe", 42, None, "....exe"):
        folder = session_dir(tmp_path, {"name": name}, when=datetime(2026, 1, 2, 3, 4, 5))
        assert library.parse_folder_name(folder.name)[1] == paths.folder_stem(name)


def test_the_last_session_counts_only_when_it_is_a_folder_of_this_library(tmp_path):
    base = tmp_path / "sessions"
    (base / "20261104-194500-x").mkdir(parents=True)
    (tmp_path / library.LAST_SESSION).write_text(str(base / "20261104-194500-x"), encoding="utf-8")
    assert library.last_session(tmp_path, base) == "20261104-194500-x"
    (tmp_path / library.LAST_SESSION).write_text(str(tmp_path / "elsewhere" / "20261104-194500-x"), encoding="utf-8")
    assert library.last_session(tmp_path, base) is None
    (tmp_path / library.LAST_SESSION).write_text("", encoding="utf-8")
    assert library.last_session(tmp_path, base) is None
    (tmp_path / library.LAST_SESSION).unlink()
    assert library.last_session(tmp_path, base) is None


# ------------------------------------------------------------------------------------------------ views --

READY = {"ok": True, "text": "Frame timing ready", "detail": ""}


def test_the_library_view_has_one_tile_per_game_with_its_newest_recording(demo):
    home, _ = demo
    v = views.library_view(entries_of(home), READY)
    assert [g["name"] for g in v["games"]] == [app_demo.MARKUP_TITLE, "Demo Racer", "starplanner"]
    racer = v["games"][1]
    assert racer["recordings"] == 2 and racer["last"] == "3 Nov 2026, 21:00" and racer["lag_type"] == "No lag found"
    assert v["recordings"] == 4 and v["recent"] == [g["id"] for g in v["games"]] and v["readiness"] is READY


def test_the_game_view_puts_the_last_recording_on_top_and_marks_the_one_fix_acts_on(demo):
    home, built = demo
    entries = entries_of(home)
    gid = library.game_id("demoracer")
    v = views.game_view(entries, gid, last_id="20261103-210000-demoracer")
    assert v["name"] == "Demo Racer" and v["last"]["session"] == "20261103-210000-demoracer"
    # its setup save among them, newest first: last here, since it was saved before both recordings
    assert [s["id"] for s in v["sessions"]] == ["20261103-210000-demoracer", "20261101-201500-demoracer",
                                                "20261031-200000-demoracer"]
    assert [s["is_last"] for s in v["sessions"]] == [True, False, False]
    assert [s["setup"] for s in v["sessions"]] == [False, False, True]
    assert [s["note"] for s in v["sessions"]] == [app_demo.MARKUP_NOTE, "", ""]
    assert views.game_view(entries, "g-0000000000000000", None) is None


def _installed(*games, forms_of=lambda folder: (folder,)):
    return library.installed(list(games or app_demo.INSTALLED), forms_of)


def _store_id(game) -> str:
    return library.game_id(f"store:{game.store}:{game.id}")


def test_the_library_lists_installed_games_and_shows_recordings_under_the_one_they_ran_from(demo):
    home, _ = demo
    v = views.library_view(entries_of(home), READY, _installed())
    assert [g["name"] for g in v["games"]] == [app_demo.MARKUP_TITLE, "Demo Racer", "starplanner",
                                               *app_demo.NOT_RECORDED]
    racer = v["games"][1]                    # its recordings ran from C:\Games\Demo Racer: one tile, the store's
    assert racer["id"] == _store_id(app_demo.INSTALLED[0]) and racer["installed"] and racer["store"] == "Steam"
    assert racer["recordings"] == 2 and racer["last"] == "3 Nov 2026, 21:00"
    lantern = v["games"][-1]
    assert lantern["installed"] and lantern["recordings"] == 0 and lantern["store"] == "Epic Games"
    assert lantern["lag_type"] == "Not recorded yet" and lantern["last"] == "" and lantern["avg_fps"] == "-"
    assert v["recent"] == [g["id"] for g in v["games"][:3]]          # recorded games only
    assert v["recordings"] == 4 and v["installed"] == 3
    assert [g["installed"] for g in v["games"][:3]] == [False, True, False]


def test_a_recording_joins_an_installed_game_only_from_under_its_folder(demo, tmp_path):
    home, _ = demo
    near = dataclasses.replace(app_demo.INSTALLED[0], id="3999903", folder="C:\\Games\\Demo Race")   # a name's prefix
    v = views.library_view(entries_of(home), READY, _installed(near))
    assert [(g["name"], g["recordings"]) for g in v["games"]] == [
        (app_demo.MARKUP_TITLE, 1), ("Demo Racer", 2), ("starplanner", 1), ("Demo Racer", 0)]
    assert v["games"][1]["installed"] is False and v["games"][3]["installed"] is True
    # Through the folder's other form (its real path, behind a junction), it joins.
    moved = dataclasses.replace(app_demo.INSTALLED[0], folder="E:\\Steam\\common\\Demo Racer")
    v = views.library_view(entries_of(home), READY, _installed(
        moved, forms_of=lambda folder: (folder, "C:\\Games\\Demo Racer")))
    assert [(g["name"], g["installed"], g["recordings"]) for g in v["games"]][1] == ("Demo Racer", True, 2)


def test_an_older_recording_with_no_summary_never_joins_an_installed_game(demo):
    # Star Planner's recording has no summary, so no exe to tell by: under C:\Games, where its capture says it ran
    # (and where the other demo games' recordings ran, which join), it is left a recorded game of its own.
    home, _ = demo
    planner = dataclasses.replace(app_demo.INSTALLED[2], title="Star Planner", folder="C:\\Games")
    v = views.library_view(entries_of(home), READY, _installed(planner))
    assert ("starplanner", False, 1) in [(g["name"], g["installed"], g["recordings"]) for g in v["games"]]


def test_the_game_view_of_an_installed_game_offers_play_and_of_any_other_says_why_not(demo):
    home, _ = demo
    entries, games = entries_of(home), _installed()
    play = views.play_words("ctrl+alt+s", 600.0, "ctrl+alt+l")
    assert play == ("Once you are in the game, press Ctrl+Alt+S: lag-doctor measures the 10 minutes after it, so the "
                    "startup, menus and loading are not counted. Press Ctrl+Alt+L the moment it lags.")
    lantern = views.game_view(entries, _store_id(app_demo.INSTALLED[1]), None, games, play=play)
    assert lantern["name"] == "Lantern Drift" and lantern["store"] == "Epic Games" and lantern["last"] is None
    assert lantern["sessions"] == [] and lantern["play"] == {"store": "Epic Games", "text": play}
    assert lantern["play_note"] == ""
    racer = views.game_view(entries, _store_id(app_demo.INSTALLED[0]), None, games, play=play)
    assert racer["play"]["store"] == "Steam" and [s["id"] for s in racer["sessions"]] == [
        "20261103-210000-demoracer", "20261101-201500-demoracer", "20261031-200000-demoracer"]
    quest_id = next(g["id"] for g in views.library_view(entries, READY, games)["games"]
                    if g["name"] == app_demo.MARKUP_TITLE)
    quest = views.game_view(entries, quest_id, None, games, play=play)
    assert quest["play"] is None and quest["play_note"] == views.PLAY_NOTE
    # A recorded game that joined an installed one answers only to the installed game's id.
    assert views.game_view(entries, library.game_id("demoracer"), None, games) is None
    assert views.installed_of(entries, _store_id(app_demo.INSTALLED[1]), games).game.title == "Lantern Drift"
    assert views.installed_of(entries, quest["id"], games) is None
    assert "measures the 10 minutes" not in views.play_words(None, 600.0, "ctrl+alt+l")


def test_the_installed_games_are_each_stores_once_and_one_store_failing_hides_none_of_the_other(monkeypatch):
    from lagdoctor import stores
    from lagdoctor.stores import epic, steam
    racer, lantern = app_demo.INSTALLED[:2]
    monkeypatch.setattr(steam, "read", lambda: stores.Library(games=[racer, racer], problems=["one bad manifest"]))
    monkeypatch.setattr(epic, "read", lambda: stores.Library(games=[lantern]))
    logged = []
    assert library.installed_games(logged.append) == [racer, lantern]
    assert logged == ["store library: one bad manifest"]

    def broken():
        raise RuntimeError("an unexpected file")
    monkeypatch.setattr(steam, "read", broken)
    assert library.installed_games(logged.append) == [lantern]
    assert logged[-1] == "reading a store's library failed: RuntimeError: an unexpected file"


def _rec(tmp_path, sid: str, exe: str | None, when: datetime) -> library.Entry:
    """A recording as the listing reads it: its folder holding a capture, and a summary naming its exe (None: an older
    recording, with no summary)."""
    folder = tmp_path / "sessions" / sid
    folder.mkdir(parents=True, exist_ok=True)
    (folder / library.CAPTURE_NAME).write_bytes(b"")
    stem = sid.split("-", 2)[2]
    return library.Entry(id=sid, folder=folder, kind="watch", game=stem, game_key=stem, exe_name=f"{stem}.exe",
                         started=when, summary=None if exe is None else {"exe": exe, "kind": "watch"})


def _store(gid: str, title: str, folder: str):
    return dataclasses.replace(app_demo.INSTALLED[0], id=gid, title=title, folder=folder)


def _tiles(entries, games, roots=()):
    """{session id: the title of the installed game it joins, or None}, with `roots` as the shared folders."""
    joins = library.joined(entries, library.installed(list(games), lambda f: (f,)), roots=list(roots))
    return {e.id: joins[e.id].game.title if e.id in joins else None for e in entries}


def test_each_recording_joins_the_installed_game_whose_folder_holds_its_exe_not_one_of_its_name(tmp_path):
    # Two games whose programs share a name: each keeps its own recording.
    a = _rec(tmp_path, "20261110-100000-game", "C:\\Games\\Alpha\\game.exe", datetime(2026, 11, 10, 10))
    b = _rec(tmp_path, "20261109-100000-game", "C:\\Games\\Beta\\game.exe", datetime(2026, 11, 9, 10))
    games = [_store("3999911", "Alpha", "C:\\Games\\Alpha"), _store("3999912", "Beta", "C:\\Games\\Beta")]
    assert _tiles([a, b], games) == {a.id: "Alpha", b.id: "Beta"}
    v = views.library_view([a, b], READY, library.installed(games, lambda f: (f,)))
    assert [(g["name"], g["recordings"]) for g in v["games"]] == [("Alpha", 1), ("Beta", 1)]


def test_the_most_specific_folder_wins_and_a_broad_one_takes_no_recording(tmp_path):
    inner = _rec(tmp_path, "20261110-100000-racer", "C:\\Games\\Racer\\bin\\racer.exe", datetime(2026, 11, 10, 10))
    other = _rec(tmp_path, "20261109-100000-gogger", "C:\\Games\\Gogger\\gogger.exe", datetime(2026, 11, 9, 10))
    outer = _store("3999913", "Everything", "C:\\Games")             # a store file naming a folder of many games
    racer = _store("3999914", "Racer", "C:\\Games\\Racer")
    assert _tiles([inner, other], [outer, racer]) == {inner.id: "Racer", other.id: None}
    # A Program Files folder takes none either, nor a game folder holding none of the others: its forms decide.
    pf = _store("3999915", "Files", "C:\\Program Files (x86)")
    there = _rec(tmp_path, "20261108-100000-tool", "C:\\Program Files (x86)\\Tool\\tool.exe", datetime(2026, 11, 8))
    assert _tiles([there], [pf], roots=["c:/program files (x86)"]) == {there.id: None}
    assert _tiles([there], [pf]) == {there.id: "Files"}                # no root named: a folder like any other
    deeper = dataclasses.replace(racer, id="3999916", title="Racer DLC")      # one folder, two entries: ties by key
    assert _tiles([inner], [deeper, racer]) == {inner.id: "Racer"}


def test_an_older_recording_follows_the_newest_join_of_its_game_and_two_programs_of_one_folder_are_one_game(tmp_path):
    new = _rec(tmp_path, "20261110-100000-racer", "C:\\Games\\Racer\\racer.exe", datetime(2026, 11, 10, 10))
    old = _rec(tmp_path, "20261101-100000-racer", None, datetime(2026, 11, 1, 10))          # no summary
    moved = _rec(tmp_path, "20261105-100000-racer", "D:\\Copy\\racer.exe", datetime(2026, 11, 5, 10))
    launcher = _rec(tmp_path, "20261108-100000-launcher", "C:\\Games\\Racer\\launcher.exe", datetime(2026, 11, 8))
    games = [_store("3999914", "Racer", "C:\\Games\\Racer")]
    entries = [new, launcher, moved, old]                                   # newest first, as the listing gives them
    assert _tiles(entries, games) == {new.id: "Racer", launcher.id: "Racer", moved.id: None, old.id: "Racer"}
    gid = library.game_id("store:steam:3999914")
    v = views.game_view(entries, gid, None, library.installed(games, lambda f: (f,)))
    assert [s["id"] for s in v["sessions"]] == [new.id, launcher.id, old.id]           # newest first, one game
    assert [(g["name"], g["recordings"]) for g in views.library_view(entries, READY,
                                                                      library.installed(games, lambda f: (f,)))["games"]] \
        == [("Racer", 3), ("racer", 1)]


def test_a_store_listing_that_fails_still_lists_the_recorded_games(demo, monkeypatch):
    home, _ = demo
    from lagdoctor.app import main as app_main

    def broken():
        raise OSError("a store's files could not be read")
    app = app_main.App(home=home, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None, log=lambda s: None,
                       play=lambda n: None, flash=lambda on: None, installed=broken)
    monkeypatch.setattr(app, "get_readiness", lambda: READY)
    assert [g["name"] for g in app.do_library()["games"]] == [app_demo.MARKUP_TITLE, "Demo Racer", "starplanner"]


def test_a_tile_names_its_cover_only_when_the_app_holds_one(demo):
    home, _ = demo
    entries, games = entries_of(home), _installed()
    racer, lantern = _store_id(app_demo.INSTALLED[0]), _store_id(app_demo.INSTALLED[1])
    v = views.library_view(entries, READY, games, art=frozenset({racer}))
    arts = {g["name"]: g["tile"]["art"] for g in v["games"]}
    assert arts.pop("Demo Racer") == f"https://art.lagdoctor.example/{racer}"
    assert set(arts.values()) == {None}
    assert views.game_view(entries, racer, None, games, art=frozenset({racer}))["tile"]["art"].endswith(racer)
    assert views.game_view(entries, lantern, None, games, art=frozenset({racer}))["tile"]["art"] is None
    assert views.tile("Demo Racer")["art"] is None


def _art_app(tmp_path, covers):
    from lagdoctor.app import main as app_main
    return app_main.App(home=tmp_path, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None,
                        log=lambda s: None, play=lambda n: None, flash=lambda on: None,
                        installed=lambda: list(app_demo.INSTALLED), forms_of=lambda folder: (folder,), covers=covers)


def test_the_app_reads_each_games_cover_once_and_its_art_host_only_looks_it_up(tmp_path):
    asked = []

    def covers(games):
        asked.append([g.title for g in games])
        return app_demo.covers(games)
    app = _art_app(tmp_path, covers)
    racer, lantern = _store_id(app_demo.INSTALLED[0]), _store_id(app_demo.INSTALLED[1])
    app.scan_games()
    app.scan_games()                                     # a second listing reads nothing again
    assert app.art_for(racer) == app_demo.COVER and app.art_for(lantern) is None and app.art_ids() == {racer}
    assert app.art_for("g-0000000000000000") is None
    app.get_readiness = lambda: READY
    assert app.do_library()["games"][1]["tile"]["art"].endswith(racer)
    assert asked == [["Demo Racer", "Lantern Drift", "Copper Coast"]]           # and the Library's own, none again


def test_an_app_given_no_covers_reads_no_store_cache(tmp_path, monkeypatch):
    from lagdoctor.stores import art, steam
    monkeypatch.setattr(art, "covers", lambda *a, **k: pytest.fail("a store's cover cache was read"))
    monkeypatch.setattr(steam, "find_steam_folder", lambda: pytest.fail("this PC's Steam was looked for"))
    app = _art_app(tmp_path, None)
    assert len(app.scan_games()) == 3 and app.art_ids() == frozenset()


def test_covers_past_the_apps_total_are_left_out_and_a_failing_read_keeps_the_tiles(tmp_path, monkeypatch):
    from lagdoctor.stores import art
    monkeypatch.setattr(art, "MAX_TOTAL_BYTES", len(app_demo.COVER[1]) * 2 - 1)
    big = app_demo.COVER
    app = _art_app(tmp_path, lambda games: {(g.store, g.id): big for g in games})
    app.scan_games()
    assert len(app.art_ids()) == 1                        # the first fits, the next would pass the total

    def broken(games):
        raise OSError("the cache could not be read")
    app = _art_app(tmp_path / "b", broken)
    assert len(app.scan_games()) == 3 and app.art_ids() == frozenset()


def test_a_folder_whose_forms_cannot_be_worked_out_is_taken_as_its_store_wrote_it():
    def refuse(folder):
        raise ValueError("it leads onto a network share")
    (one,) = library.installed([app_demo.INSTALLED[0]], refuse)
    assert one.forms == ("C:\\Games\\Demo Racer",) and one.store_name == "Steam"


def _load(entry):
    from lagdoctor.model import Capture
    cap = Capture.load(entry.capture)
    return cap, Diagnosis.from_json(library.read_diagnosis(entry)), main_chain(cap)


def test_results_list_the_causes_ruled_out_for_one_reason_on_one_line(demo):
    home, _ = demo
    entry = next(e for e in entries_of(home) if e.game == app_demo.MARKUP_TITLE)
    cap, d, main = _load(entry)
    d.cleared = {"power_plan": "its own reason", "packet_loss": "one reason", "bufferbloat": "one reason"}
    v = views.results_view(entry, d, cap, main, has_report=True)
    assert v["cleared"] == [[t, why] for t, why in labels.group_cleared(d.cleared)]
    assert [why for _, why in v["cleared"]].count("one reason") == 1 and len(v["cleared"]) == 2


def test_results_offer_apply_for_the_fixes_the_window_applies_and_dated_ones_on_the_last_recording_only(demo):
    from lagdoctor.fixes import flow
    from lagdoctor.model import FixSuggestion
    home, _ = demo
    entry = next(e for e in entries_of(home) if e.game == app_demo.MARKUP_TITLE)
    cap, d, main = _load(entry)
    for is_last in (True, False):                             # a GPU preference names its program: from any recording
        v = views.results_view(entry, d, cap, main, has_report=True, apply_ids=flow.known(), is_last=is_last)
        assert [fx["title"] for f in v["findings"] for fx in f["fixes"] if fx["apply"]] and v["fix_note"] == ""
        assert all(fx["can_apply"] for f in v["findings"] for fx in f["fixes"] if fx["apply"])
    # A refresh rate an older lag-doctor offered names its screen only by the name Windows gave it then: Apply on the
    # last recording only, and an older one's Results says why. With its monitor noted, Apply on any.
    screen = {"device": "\\\\.\\DISPLAY1", "hz": 144}
    d.findings[0].fixes[:] = [FixSuggestion("Set it to 144 Hz", fix_id="refresh_rate", params=dict(screen)),
                              FixSuggestion("Set it to 144 Hz", fix_id="refresh_rate",
                                            params=dict(screen, monitor="\\\\?\\DISPLAY#ABC1234#5&1&0&UID1#{x}"))]
    last = views.results_view(entry, d, cap, main, has_report=True, apply_ids=flow.known(), is_last=True)
    assert [fx["apply"] for fx in last["findings"][0]["fixes"]] == [True, True] and last["fix_note"] == ""
    older = views.results_view(entry, d, cap, main, has_report=True, apply_ids=flow.known())
    assert [fx["apply"] for fx in older["findings"][0]["fixes"]] == [False, True]
    assert older["fix_note"] == views.LAST_ONLY_FIX
    none = views.results_view(entry, d, cap, main, has_report=True)      # a window that applies none
    assert none["fix_note"] == ""
    assert not [fx for f in none["findings"] for fx in f["fixes"] if fx["apply"]]
    assert not [fx for f in last["findings"] for fx in f["fixes"] if "command" in fx]      # no terminal command now
    assert last["game"] == app_demo.MARKUP_TITLE                # text, as it came: the page shows it as text
    assert last["note"] == ""                                     # recorded without a note


def test_results_show_the_recordings_note_as_its_capture_keeps_it(demo):
    home, _ = demo
    # the newest: the one with a note
    entry = next(e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    cap, d, main = _load(entry)
    assert views.results_view(entry, d, cap, main, has_report=True)["note"] == app_demo.MARKUP_NOTE
    cap.note = "a" + chr(7) + "b"                               # a Capture made in code: cleaned all the same
    assert views.results_view(entry, d, cap, main, has_report=True)["note"] == "a b"


def test_results_name_every_chart_series_in_words_and_say_why_a_source_is_missing(demo):
    home, _ = demo
    entry = next(e for e in entries_of(home) if e.game == app_demo.MARKUP_TITLE)
    cap, d, main = _load(entry)
    v = views.results_view(entry, d, cap, main, has_report=False)
    by_id = {c["id"]: c for c in v["charts"]}
    assert [s["label"] for s in by_id["cpu_gpu"]["series"]][:1] == ["the game's GPU use (%)"]
    assert by_id["nv_clock"]["missing"].startswith("Not measured: the game renders on the Intel GPU")
    assert all(len(s["values"]) == len(by_id["cpu_gpu"]["t"]) for s in by_id["cpu_gpu"]["series"])
    assert v["events"] and all(e["t"] is not None for e in v["events"])
    assert [e["t"] for e in v["events"]] == sorted(e["t"] for e in v["events"])


NV_CARDS = {"nv_clock", "nv_temp", "nv_slow"}


def test_results_leave_out_the_nvidia_cards_on_a_pc_listing_no_nvidia_gpu_and_say_why_once(demo):
    from lagdoctor.capture.session import NO_NVIDIA
    from lagdoctor.model import SourceStatus
    home, _ = demo
    entry = next(e for e in entries_of(home) if e.game == app_demo.MARKUP_TITLE)
    cap, d, main = _load(entry)
    kept = views.results_view(entry, d, cap, main, has_report=False)     # a game on the Intel GPU: NVIDIA's is there
    assert NV_CARDS <= {c["id"] for c in kept["charts"]}
    cap.sources["gpu"] = SourceStatus("off", NO_NVIDIA)
    v = views.results_view(entry, d, cap, main, has_report=False)
    assert [c["id"] for c in v["charts"]] == [c["id"] for c in kept["charts"] if c["id"] not in NV_CARDS]
    assert "cpu_gpu" in {c["id"] for c in v["charts"]}
    assert ["NVIDIA telemetry (NVML)", NO_NVIDIA] in v["not_measured"]
    assert json.dumps(v).count(NO_NVIDIA) == 1                            # said once, in Not measured


def test_the_frame_times_go_over_as_doubles_times_first_with_gaps_as_nan():
    main = {"t": [0.0, 0.01, "junk", 0.03, 0.04], "frame_ms": [10.0, None, 7.0, -1.0, 12.5]}
    data, n = views.frame_bytes(main)
    assert n == 4
    values = array.array("d")
    values.frombytes(data)
    assert list(values[:4]) == [0.0, 0.01, 0.03, 0.04]
    assert values[4] == 10.0 and math.isnan(values[5]) and math.isnan(values[6]) and values[7] == 12.5


def test_a_moments_cause_says_what_the_whole_check_of_it_found_in_the_list_and_the_moment(demo):
    home, _ = demo
    entry = next(e for e in entries_of(home) if e.game == "Demo Racer" and e.summary["lag_type"] == "stutter")
    cap, d, main = _load(entry)
    ev = max((e for e in d.events if e.kind == "stutter"), key=lambda e: e.severity)
    ev.causes, ev.detail["cause_check"] = ["cpu_throttle"], "ruled_out"
    said = f"{labels.cause_text('cpu_throttle')} ({labels.CAUSE_CHECK_TAGS['ruled_out']})"
    listed = next(x for x in views.results_view(entry, d, cap, main, has_report=True)["events"] if x["id"] == ev.id)
    assert listed["causes"] == said, listed
    assert views.moment_view(cap, d, main, ev.id)["causes"] == [said]


def test_a_moment_shows_the_samples_around_it_and_why_its_cause_was_named(demo):
    home, _ = demo
    entry = next(e for e in entries_of(home) if e.game == "Demo Racer" and e.summary["lag_type"] == "stutter")
    cap, d, main = _load(entry)
    ev = max((e for e in d.events if e.kind == "stutter"), key=lambda e: e.severity)
    m = views.moment_view(cap, d, main, ev.id)
    assert m["span"] == [pytest.approx(max(0.0, ev.t_start - views.MOMENT_PAD_S)),
                         pytest.approx(ev.t_end + views.MOMENT_PAD_S)]
    assert m["why"] == ev.detail["why"] and m["frames"] is not None
    assert all(m["span"][0] <= t <= m["span"][1] for t in m["frames"]["t"])
    assert views.moment_view(cap, d, main, 10 ** 6) is None


def test_compare_puts_the_conditions_beside_the_numbers_and_says_which_is_better(demo):
    home, _ = demo
    a, b = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    v = views.compare_view(a, b)
    rows = {r["name"]: r for r in v["numbers"]}
    assert rows["Average FPS"]["better"] == ("a" if views.numbers(a)["avg_fps"] > views.numbers(b)["avg_fps"] else "b")
    assert rows["Stutters / min"]["better"] == "a"              # the smooth recording, newer, stuttered less
    names = [r["name"] for r in v["conditions"]]
    assert names == ["Your note", "Power plan and mode", "Refresh rate", "Frames timed", "Measured length",
                     "Game's exe file", "Drop-in files", "Unreal settings files", "Windows", "BIOS",
                     "NVIDIA GeForce RTX 3070 Laptop GPU driver", "Intel(R) UHD Graphics driver", "GPU scheduling",
                     "Memory integrity", "Game Mode", "Variable refresh rate (Windows setting)",
                     "NVIDIA driver settings", "lag-doctor"]
    assert v["note"] == ""
    # the demo's made-up driver caps both recordings at 60 FPS (tests/app_demo.py): shown, and no change
    nv = next(r for r in v["conditions"] if r["name"] == "NVIDIA driver settings")
    assert (nv["a"], nv["b"], nv["differs"]) == ("Max Frame Rate 60",) * 2 + (False,)


def test_compare_shows_what_limited_each_recording_and_how_close_the_next_limit_was(demo):
    home, _ = demo
    a, b = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    cpu = dict(ROOM_STATS, bound="cpu_main", steady_fps=40.0, bound_gpu_ms=10.5, bound_frame_ms=25.0,
               busiest_thread_pct=95.0, gpu_clock_mhz=None, gpu_heat_pct=None, headroom=None)
    a = dataclasses.replace(a, summary=dict(a.summary, **ROOM_STATS))
    b = dataclasses.replace(b, summary=dict(b.summary, **cpu))
    v = views.compare_view(a, b)
    rows = {r["name"]: r for r in v["numbers"]}
    assert rows["FPS outside lag moments"] == {"name": "FPS outside lag moments", "a": "58", "b": "40", "better": "a"}
    assert rows["Limited by"] == {"name": "Limited by", "a": "GPU", "b": "CPU (1 thread)", "better": None}
    assert (rows["GPU busy per frame"]["a"], rows["GPU busy per frame"]["b"]) == ("16.1 of 16.9 ms", "10.5 of 25.0 ms")
    assert (rows["Busiest game thread"]["a"], rows["Busiest game thread"]["b"]) == ("75% of a CPU", "95% of a CPU")
    assert rows["Busiest game thread"]["better"] is None
    assert (rows["NVIDIA GPU clock"]["a"], rows["NVIDIA GPU clock"]["b"]) == ("780 of 2,100 MHz", "-")
    assert rows["NVIDIA GPU held down"] == {"name": "NVIDIA GPU held down", "a": "97% of the time, by heat", "b": "-",
                                            "better": None}
    braked = dataclasses.replace(b, summary=dict(b.summary, gpu_heat_pct=64.0, gpu_held_by="heat or its power brake"))
    assert {r["name"]: r for r in views.compare_view(a, braked)["numbers"]}["NVIDIA GPU held down"]["b"] == (
        "64% of the time, by heat or its power brake")
    assert (rows["Headroom"]["a"], rows["Headroom"]["b"]) == (HEADROOM, "-")
    assert v["note"] == labels.HEADROOM_NOTE                               # what the figures rest on, once
    # the demo's own recordings: LagLab capped at 120 FPS on the Intel GPU, so no limiting part and no NVIDIA clock
    plain = views.compare_view(*(e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording))
    rows = {r["name"]: r for r in plain["numbers"]}
    assert rows["Limited by"]["a"] == rows["Limited by"]["b"] == "FPS cap"
    assert rows["Headroom"]["a"] == rows["NVIDIA GPU clock"]["a"] == "-" and plain["note"] == ""
    # a summary from before the headroom figures: dashes
    old = dataclasses.replace(a, summary={k: v for k, v in a.summary.items() if k not in ROOM_STATS})
    rows = {r["name"]: r for r in views.compare_view(old, b)["numbers"]}
    assert all(rows[name]["a"] == "-" for name in ("FPS outside lag moments", "Limited by", "GPU busy per frame",
                                                    "Busiest game thread", "NVIDIA GPU clock", "NVIDIA GPU held down",
                                                    "Power drawn (median)", "Watts at the heat limit (fans full)",
                                                    "Headroom"))


def test_compare_shows_what_changed_in_the_game_between_the_two_recordings(demo):
    home, _ = demo
    # newest first: after the fix, before it
    a, b = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    rows = {r["name"]: r for r in views.compare_view(a, b)["conditions"]}
    assert rows["Drop-in files"] == {"name": "Drop-in files", "a": "dxgi.dll, scripts\\FrameFix.asi",
                                     "b": "none found", "better": None, "differs": True}
    # Settings changed in the game's own menu: the same file in another copy, marked on both sides.
    assert rows["Unreal settings files"]["a"] == rows["Unreal settings files"]["b"] == \
        "Engine.ini, GameUserSettings.ini (different copy)"
    assert rows["Unreal settings files"]["differs"] is True
    assert rows["Game's exe file"] == {"name": "Game's exe file", "a": "77.5 MB, dated 30 Oct 2026, 09:12",
                                       "b": "77.5 MB, dated 30 Oct 2026, 09:12", "better": None, "differs": False}
    same = {r["name"]: r["differs"] for r in views.compare_view(b, b)["conditions"]}
    assert not any(same.values())


def test_compare_shows_each_recordings_note_and_marks_two_notes_that_differ(demo):
    home, _ = demo
    # newest first: the one with a note
    a, b = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    row = views.compare_view(a, b)["conditions"][0]
    assert row == {"name": "Your note", "a": app_demo.MARKUP_NOTE, "b": "-", "better": None, "differs": False}
    assert views.compare_view(b, a)["conditions"][0]["a"] == "-"
    assert views.compare_view(a, a)["conditions"][0]["differs"] is False   # the same note on both sides
    other = dataclasses.replace(b, summary=dict(b.summary, note="shadows to low"))
    assert views.compare_view(a, other)["conditions"][0] == {
        "name": "Your note", "a": app_demo.MARKUP_NOTE, "b": "shadows to low", "better": None, "differs": True}
    old = next(e for e in entries_of(home) if e.summary is None)          # no summary at all: no note either
    assert views.compare_view(a, old)["conditions"][0]["b"] == "-"


def test_compare_shows_a_dash_for_a_recording_from_before_lag_doctor_looked_at_the_game(demo):
    home, _ = demo
    racer = next(e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    older = next(e for e in entries_of(home) if e.summary is not None and e.game != "Demo Racer")
    assert older.summary["drop_ins"] is None                       # a capture with no folder check
    v = views.compare_view(racer, older)
    rows = {r["name"]: r for r in v["conditions"]}
    for name in ("Game's exe file", "Drop-in files", "Unreal settings files"):
        assert rows[name]["b"] == "-" and rows[name]["a"] != "-" and rows[name]["differs"] is False
    assert v["note"] == views.OLDER_FILES_NOTE


def _files(*rows, state=summary.CHECKED, more=0):
    return {"state": state, "why": None, "files": [list(r) for r in rows], "more": more}


DLL = ("dxgi.dll", "a" * 16, 2048, "2026-11-01T10:00:00+00:00")


@pytest.mark.parametrize("a, b, differs", [
    (_files(DLL), _files(DLL), False),
    (_files(DLL), _files(("DXGI.DLL",) + DLL[1:]), False),                        # Windows ignores the case
    (_files(DLL), _files(DLL[:1] + ("b" * 16,) + DLL[2:]), True),                 # another copy, same size and date
    (_files(DLL), _files(DLL[:1] + (None,) + DLL[2:]), False),                    # one not hashed: size and date
    (_files(DLL), _files(DLL[:1] + (None, 2049) + DLL[3:]), True),
    (_files(DLL[:1] + (None,) + DLL[2:]), _files(DLL[:3] + ("2026-11-02T10:00:00+00:00",)), True),
    (_files(DLL, DLL), _files(DLL), True),                                        # one copy more
    (_files(DLL, more=1), _files(DLL), True),
    (_files(), _files(DLL), True),
    (_files(state=summary.NOT_UNREAL), _files(state=summary.NOT_UNREAL), False),
    (_files(state=summary.NOT_CHECKED), _files(DLL), False),                      # unread: no difference claimed
    (None, _files(DLL), False),
])
def test_two_lists_of_files_differ_unless_each_file_has_its_match(a, b, differs):
    assert views.files_row("Drop-in files", a, b, "none found")["differs"] is differs
    assert views.files_row("Drop-in files", b, a, "none found")["differs"] is differs


def test_a_files_row_says_what_it_could_not_read_and_what_did_not_fit():
    unread = {"state": summary.NOT_CHECKED, "why": "C:\\Games\\scripts could not be read: Access is denied",
              "files": [], "more": 0}
    row = views.files_row("Drop-in files", unread, _files(DLL, more=2), "none found")
    assert row["a"] == "not read: C:\\Games\\scripts could not be read: Access is denied"
    assert row["b"] == "dxgi.dll, and 2 more"
    assert views.files_row("Unreal settings files", _files(state=summary.NOT_UNREAL), None, "none found")["a"] == \
        views.NOT_UNREAL_TEXT
    assert views.exe_row({"state": summary.NOT_CHECKED, "why": None, "bytes": None, "modified": None},
                         None)["a"] == "not read"
    exe = {"state": summary.CHECKED, "why": None, "bytes": 100, "modified": "2026-11-01T10:00:00+00:00"}
    assert views.exe_row(exe, dict(exe))["differs"] is False
    assert views.exe_row(exe, dict(exe, modified="2026-11-02T10:00:00+00:00"))["differs"] is True   # an update
    assert views.exe_row(exe, dict(exe, bytes=101))["differs"] is True


# A capture's inventory as the folder check leaves it (capture/gamefiles.py, capture/inventory.py).
SHA = "0123456789abcdef" * 4


def _inv(**game) -> dict:
    base = {"exe": "D:\\Games\\Racer\\Racer\\Binaries\\Win64\\Racer.exe", "exe_bytes": 81_234_567,
            "exe_modified": "2026-10-30T09:12:44-07:00",
            "drop_ins": {"folder": "D:\\Games\\Racer\\Racer\\Binaries\\Win64", "more": 0, "files": [
                {"path": "D:\\Games\\Racer\\Racer\\Binaries\\Win64\\dxgi.dll", "name": "dxgi.dll", "bytes": 1_843_200,
                 "modified": "2026-11-02T18:00:00-07:00", "sha256": SHA, "why": None}]},
            "unreal": {"found": True, "project": "Racer", "looked_in": [], "config_more": 0, "mods_more": 1,
                       "config": [{"path": "C:\\Users\\Jo Tester\\AppData\\Local\\Racer\\Saved\\Config\\Windows\\"
                                           "Engine.ini", "name": "Engine.ini", "bytes": 412,
                                   "modified": "2026-10-30T09:20:01-07:00", "sha256": None, "why": "out of time"}],
                       "mods": [{"path": "x", "name": "~mods\\Sky_P.pak", "bytes": 40 << 20, "modified": None,
                                 "sha256": None, "why": "larger than 32 MB"}]}}
    base.update(game)
    return {"game": base, "errors": {}}


def test_the_summary_keeps_each_game_file_by_name_short_hash_size_and_date():
    out = summary.game_files(_inv())
    assert out["game_exe"] == {"state": "checked", "why": None, "bytes": 81_234_567,
                               "modified": "2026-10-30T09:12:44-07:00"}       # a size charts.number would refuse
    assert out["drop_ins"] == {"state": "checked", "why": None, "more": 1, "files": [
        ["dxgi.dll", SHA[:16], 1_843_200, "2026-11-02T18:00:00-07:00"], ["~mods\\Sky_P.pak", None, 40 << 20, None]]}
    assert out["unreal_config"] == {"state": "checked", "why": None, "more": 0, "files": [
        ["Engine.ini", None, 412, "2026-10-30T09:20:01-07:00"]]}


def test_the_summary_tells_an_unread_folder_from_an_older_capture_and_from_another_engine():
    assert summary.game_files({"game": {"exe": "D:\\x.exe", "drive": "D:"}}) == dict.fromkeys(summary.GAME_FILE_KEYS)
    inv = _inv(drop_ins=None, unreal=None, exe_bytes=None)
    inv["errors"] = {"game.drop_ins": "OSError: D:\\Games could not be read: Access is denied",
                     "game.unreal": "OSError: Windows did not say where this account's AppData and Documents "
                                    "folders are (failed)"}
    out = summary.game_files(inv)
    assert out["drop_ins"] == {"state": "not_checked", "why": "D:\\Games could not be read: Access is denied",
                               "files": [], "more": 0}
    assert out["unreal_config"]["state"] == "not_checked" and out["unreal_config"]["why"].startswith("Windows did")
    assert out["game_exe"] == {"state": "not_checked", "why": None, "bytes": None, "modified": None}
    no_exe = summary.game_files(_inv(exe=None, drop_ins=None, unreal=None))
    assert no_exe["drop_ins"]["why"] == no_exe["unreal_config"]["why"] == labels.NO_EXE
    other = summary.game_files(_inv(unreal={"found": False, "project": None, "looked_in": [], "config": [],
                                            "config_more": 0, "mods": [], "mods_more": 0}))
    assert other["unreal_config"]["state"] == "not_unreal" and [f[0] for f in other["drop_ins"]["files"]] == \
        ["dxgi.dll"]


def test_the_summary_keeps_at_most_its_listed_files_and_counts_the_rest():
    many = [{"name": f"f{i}.asi", "bytes": 1, "modified": None, "sha256": None} for i in range(summary.MAX_LISTED + 3)]
    out = summary.game_files(_inv(drop_ins={"files": many, "more": 2}, unreal=None))
    assert len(out["drop_ins"]["files"]) == summary.MAX_LISTED and out["drop_ins"]["more"] == 5


def test_the_game_files_read_back_and_a_damaged_field_reads_as_missing(tmp_path):
    good = summary.game_files(_inv())
    base = {"schema": summary.SCHEMA, "kind": "watch"}
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps({**base, **good}), encoding="utf-8")
    back = summary.read(tmp_path)
    assert {k: back[k] for k in summary.GAME_FILE_KEYS} == good
    for bad in ({"state": "checked", "why": None, "files": "dxgi.dll", "more": 0},
                {"state": "fine", "why": None, "files": [], "more": 0},
                {"state": "checked", "why": None, "files": [["dxgi.dll", None, 1]], "more": 0},
                {"state": "checked", "why": None, "files": [[5, None, 1, None]], "more": 0},
                {"state": "checked", "why": None, "files": [["a", None, 1, None]] * (summary.MAX_LISTED + 1),
                 "more": 0}):
        (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps({**base, "drop_ins": bad}), encoding="utf-8")
        assert summary.read(tmp_path)["drop_ins"] is None, bad
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps(base), encoding="utf-8")       # from before the check
    assert all(summary.read(tmp_path)[k] is None for k in summary.GAME_FILE_KEYS)


def test_compare_says_when_an_older_recording_has_no_conditions(demo):
    home, _ = demo
    old = next(e for e in entries_of(home) if e.summary is None)
    v = views.compare_view(old, old)
    assert v["note"] and v["conditions"][0]["a"] == "-"


def test_readiness_says_whether_frame_timing_works_and_whether_windows_will_ask():
    # Without the capture service (`service` False by default) the app's recordings ask (they run with --elevate):
    # one in Performance Log Users, for the tracker alone.
    assert views.readiness_view(True, "", "now")["text"].endswith("asks Windows once, for the game-server check")
    assert views.readiness_view(True, "", "no")["text"].endswith("each recording asks Windows once")
    assert views.readiness_view(True, "", "unknown")["text"].endswith("each recording asks Windows once")
    off = views.readiness_view(False, "PresentMon 2.6.0 is not installed", "now")
    assert not off["ok"] and "lagdoctor setup" in off["text"] and off["detail"].startswith("PresentMon")


def test_with_the_capture_service_installed_the_strip_says_a_recording_needs_no_prompt():
    # watch records through the service before any UAC prompt (relay.client.via_service), whatever the account's rights.
    for rights in ("now", "no", "unknown"):
        on = views.readiness_view(True, "", rights, True)
        assert on["ok"] and "capture service, with no prompt" in on["text"] and "asks Windows" not in on["text"]
        assert on["detail"] == "If the service cannot record for this window, a recording asks Windows once instead."
    plain = views.readiness_view(True, "", "no", False)
    assert plain["text"].endswith("each recording asks Windows once") and plain["detail"] == ""
    unknown = views.readiness_view(True, "", "no", None)
    assert unknown["text"].endswith("each recording asks Windows once")
    assert unknown["detail"] == "lag-doctor could not tell whether its capture service can record here."
    missing = views.readiness_view(False, "PresentMon 2.6.0 is not installed", "no", True)
    assert not missing["ok"] and "lagdoctor setup" in missing["text"]


def test_the_apps_strip_asks_its_own_service_seam_and_only_run_gives_it_the_real_one(demo, monkeypatch):
    import ast
    import inspect

    from lagdoctor import setup
    from lagdoctor.app import main as app_main
    from lagdoctor.winapi import elevation
    home, _ = demo
    monkeypatch.setattr(setup, "ensure_presentmon", lambda allow_download=False: None)
    monkeypatch.setattr(elevation, "trace_rights", lambda: "no")
    asked = []

    def installed() -> bool:
        asked.append("asked")
        return True

    def app(**seams):
        return app_main.App(home=home, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None,
                            log=lambda s: None, play=lambda n: None, flash=lambda on: None, **seams)
    with_service = app(service=installed).get_readiness()
    assert asked == ["asked"] and "capture service, with no prompt" in with_service["text"]
    assert app().get_readiness()["text"].endswith("each recording asks Windows once")
    assert inspect.signature(app_main.App).parameters["service"].default is None
    calls = [n for n in ast.walk(ast.parse(inspect.getsource(app_main.run)))
             if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "App"]
    assert len(calls) == 1
    assert {k.arg: ast.unparse(k.value) for k in calls[0].keywords}.get("service") == "client.service_ready"


# ------------------------------------------------------------------------------------- diagnosis.json --

def test_a_saved_diagnosis_reads_back_whole():
    s = synth.laglab("hitch", duration_s=30.0)
    d = diagnose(s.cap)
    back = Diagnosis.from_json(json.loads(json.dumps(d.to_json())))
    assert back.to_json() == d.to_json()
    assert isinstance(back.findings[0], Finding) and isinstance(back.events[0], LagEvent)
    assert all(isinstance(x, Evidence) for x in back.findings[0].evidence)
    assert all(isinstance(x, FixSuggestion) for f in back.findings for x in f.fixes)


def test_a_newer_diagnosis_keeps_what_this_build_knows():
    d = Diagnosis.from_json({"lag_type": "none", "headline": "ok", "new_field": 1,
                             "events": [{"id": 1, "kind": "stutter", "t_start": 1.0, "t_end": 1.1, "severity": 80,
                                         "later": True}]})
    assert d.events[0].severity == 80


@pytest.mark.parametrize("data", [None, [], {"headline": "x"}, {"lag_type": "none"}, {"lag_type": 1, "headline": "x"},
                                  {"lag_type": "none", "headline": "x", "events": {}},
                                  {"lag_type": "none", "headline": "x", "events": [1]},
                                  {"lag_type": "none", "headline": "x", "events": [{"id": 1}]},
                                  {"lag_type": "none", "headline": "x", "stats": []},
                                  {"lag_type": "none", "headline": "x", "findings": [{"cause": "a", "title": "t",
                                   "category": "fps", "confidence": "high", "score": 1, "summary": "s",
                                   "evidence": "e"}]}])
def test_anything_else_is_no_diagnosis(data):
    with pytest.raises(ValueError):
        Diagnosis.from_json(data)


# ------------------------------------------------------------------------------------ analysis.window --

def _cap():
    return synth.capture(frames={"t": [0.5, 1.0, 1.5, 2.0, 2.5], "frame_ms": [5, 6, 7, 8, 9]},
                         system={"t": [1.0, 2.0, float("nan"), 3.0], "cpu_total_pct": [10, 20, 30, 40]},
                         gpu={"t": [0.2, 2.0, "x"], "nv_temp_c": [70]}, network={"t": []},
                         others=[[1.0, [[1, "a.exe", 5.0, 0, 0]]], [2.6, []], "junk", [None, []]],
                         marks=[1.2, "x", 2.0, 9.0])


def test_window_keeps_every_tables_rows_inside_the_span_both_ends_included():
    w = window(_cap(), 1.0, 2.0)
    assert w["t0"] == 1.0 and w["t1"] == 2.0
    assert w["frames"] == {"t": [1.0, 1.5, 2.0], "frame_ms": [6, 7, 8]}
    assert w["system"] == {"t": [1.0, 2.0], "cpu_total_pct": [10, 20]}         # a NaN time is no time
    assert w["gpu"] == {"t": [2.0], "nv_temp_c": [None]}                        # a short column reads as None
    assert w["network"] == {"t": []}
    assert w["others"] == [[1.0, [[1, "a.exe", 5.0, 0, 0]]]] and w["marks"] == [1.2, 2.0]


def test_window_cuts_the_frame_table_it_is_given():
    w = window(_cap(), 0.0, 1.0, frames={"t": [0.9, 1.1], "frame_ms": [3, 4]})
    assert w["frames"] == {"t": [0.9], "frame_ms": [3]}


@pytest.mark.parametrize("t0, t1", [(2.0, 1.0), (float("nan"), 1.0), (0.0, float("inf")), ("0", 1.0), (True, 2.0)])
def test_window_refuses_what_is_not_a_span(t0, t1):
    with pytest.raises(ValueError):
        window(_cap(), t0, t1)


def test_window_changes_nothing_in_the_capture():
    cap = _cap()
    before = json.dumps(cap.to_json(), sort_keys=True)
    window(cap, 0.0, 10.0)["system"]["t"].append(99)
    assert json.dumps(cap.to_json(), sort_keys=True) == before


# ------------------------------------------------------------------------------------------- chart labels --

def test_every_model_column_but_t_is_charted_with_a_label_or_listed_as_not_charted():
    columns = {c for cls in COLUMN_CLASSES for c in cls.ALL} - {"t"}
    assert set(labels.COLUMNS) | labels.NOT_CHARTED == columns
    assert not set(labels.COLUMNS) & labels.NOT_CHARTED
    for col, (label, unit) in labels.COLUMNS.items():
        assert label and label == label.strip() and isinstance(unit, str), col


def test_a_series_is_named_with_its_unit():
    assert labels.column_text("frame_ms") == "time between frames (ms)"
    assert labels.column_text("game_focused") == "the game in front (1) or not (0)"
    assert labels.column_text("made_up") == "made up"


def test_compare_names_the_better_side_whichever_order_the_two_come_in(demo):
    home, _ = demo
    a, b = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    forward = {r["name"]: r["better"] for r in views.compare_view(a, b)["numbers"]}
    backward = {r["name"]: r["better"] for r in views.compare_view(b, a)["numbers"]}
    assert forward["Stutters / min"] == "a" and backward["Stutters / min"] == "b"
    assert {k: {"a": "b", "b": "a", None: None}[v] for k, v in forward.items()} == backward


def test_a_moments_programs_are_averaged_over_every_sample_and_an_idle_one_is_left_out():
    # Browser.exe is listed on all 4 samples (for the memory it holds) and busy on one; Burst.exe is listed only on the
    # one it was busy on: both used 10 % on average there. Averaged over the samples each appears in, the browser read
    # 10 % and the burst 40 %. Idle.exe, listed for its memory alone, did nothing and is not shown.
    def entry(pid, name, cpu, io=0.0, gpu=0.0):
        return [pid, name, cpu, io, gpu, 1, None, 1, False, 900, 900, 0]

    rows = [[0.25 * k, [entry(1, "Browser.exe", 40.0 if k == 1 else 0.0), entry(3, "Idle.exe", 0.0)]
             + ([entry(2, "Burst.exe", 40.0)] if k == 1 else [])] for k in range(1, 5)]
    rows.append([1.25, "not a row"])
    shown = views._programs(rows)
    assert [(p["name"], p["cpu"]) for p in shown] == [("Browser.exe", "10%"), ("Burst.exe", "10%")]
    disk = views._programs([[0.25, [entry(4, "Copy.exe", 0.0, io=8e6)]], [0.5, []]])
    assert disk == [{"name": "Copy.exe", "cpu": "0%", "gpu": "0%", "disk": "4.0 MB/s"}]
    assert views._programs([]) == [] and views._programs([[0.25, []]]) == []


# ------------------------------------------------------------- a terminal recording measured from its start key ---

def _keyed_session(home: Path, chains=None):
    cap = synth.startup_then_smooth(startup_s=60.0, total_s=180.0)
    cap.target = {"pid": 20000, "create_time": 5, "name": "Friend.exe"}
    cap.marks = [20.0, 100.0]                                # one press in the startup, one in the measured part
    cap.start_key = {"key": "ctrl+alt+s", "registered": True, "window_s": 60.0, "at": 70.0}
    if chains:                                               # each frame's swap chain, by its time
        cap.frames[F.SWAP_CHAIN] = [chains(t) for t in cap.frames[F.T]]
    folder = home / "sessions" / "20261110-010000-friend"
    folder.mkdir(parents=True)
    cap.save(folder / library.CAPTURE_NAME)
    [entry] = library.scan(home / "sessions")
    return cap, entry


def test_results_say_which_part_a_start_key_measured_and_draw_only_its_presses(tmp_path):
    from lagdoctor.analysis.crop import crop
    cap, entry = _keyed_session(tmp_path)
    part = views.results_view(entry, diagnose(crop(cap, 70.0, 130.0, how="key")), cap, main_chain(cap),
                              has_report=False)
    assert part["part"].startswith("Analysed 1m, from 1m 10s to 2m 10s of the recording (measured from your start "
                                   "key)") and part["part"].endswith(" It is shaded on the charts.")
    assert part["frames"]["marks"] == [100.0]
    # The rest is shaded on every chart (to the recording's last sample, the system table's), and the press there is
    # drawn apart.
    assert part["frames"]["rest"] == [[0.0, 70.0], [130.0, cap.system["t"][-1]]] and part["frames"]["outside"] == [20.0]
    later = views.results_view(entry, diagnose(crop(cap, 130.0, 180.0, how="key")), cap, main_chain(cap),
                               has_report=False)
    assert later["frames"]["marks"] == []                 # a part without a press: never the presses it left out
    whole = views.results_view(entry, diagnose(cap), cap, main_chain(cap), has_report=False)
    assert whole["part"] == "" and whole["frames"]["marks"] == [20.0, 100.0]
    assert (whole["frames"]["rest"], whole["frames"]["outside"]) == ([], [])
    # The header's figures: the part's length beside the part's frames, as the HTML report's header says them.
    assert (part["length"], part["analysed"], whole["analysed"]) == ("3m", "1m analysed", "")
    assert part["frames_text"] != whole["frames_text"] and part["frames_text"].endswith(" frames")


def test_the_rest_is_shaded_to_the_last_sample_when_a_chart_runs_past_the_recordings_length(tmp_path):
    from lagdoctor.analysis.crop import crop
    cap, entry = _keyed_session(tmp_path)
    cap.duration_s = 179.0                                  # a sampler's last row came after the length was taken
    d = diagnose(crop(cap, 70.0, 130.0, how="key"))
    last_system = cap.system["t"][-1]
    assert last_system > 179.0
    v = views.results_view(entry, d, cap, main_chain(cap), has_report=False)
    assert v["frames"]["rest"] == [[0.0, 70.0], [130.0, last_system]]
    # And to the last frame, when the frames run on past every other table and the length.
    cap.system = {name: column[:len(column) // 2] for name, column in cap.system.items()}
    cap.duration_s, last_frame = 150.0, cap.frames["t"][-1]
    v = views.results_view(entry, d, cap, main_chain(cap), has_report=False)
    assert last_frame > max([150.0] + [c["t"][-1] for c in v["charts"] if c.get("t")])
    assert v["frames"]["rest"] == [[0.0, 70.0], [130.0, last_frame]]


def test_a_part_that_leaves_nothing_out_says_nothing_is_shaded(tmp_path):
    from lagdoctor.analysis.crop import crop
    cap, entry = _keyed_session(tmp_path)
    v = views.results_view(entry, diagnose(crop(cap, 0.0, 200.0, how="set")), cap, main_chain(cap),
                           has_report=False)
    assert v["frames"]["rest"] == [] and v["part"].startswith("Analysed 3m") and "shaded" not in v["part"]


def test_the_frame_charts_scale_is_the_reports_from_the_frames_the_analysis_counted(tmp_path):
    """A short part that starts inside a load (tests/test_report.py's capture): the frame that carried the wait is in
    the part by its time, yet the analysis leaves it out (crop.frames_inside), and so must the scale, which a part of
    fewer than a thousand frames would take from it. The app's top is the HTML report's own (html.frame_scale)."""
    from lagdoctor.analysis.crop import crop
    from lagdoctor.report import html
    from tests.test_report import _loading_capture
    cap = _loading_capture()
    cap.target = {"pid": 20000, "create_time": 5, "name": "Friend.exe"}
    folder = tmp_path / "sessions" / "20261110-010000-friend"
    folder.mkdir(parents=True)
    cap.save(folder / library.CAPTURE_NAME)
    [entry] = library.scan(tmp_path / "sessions")
    load_end = cap.frames[F.T][600]
    d = diagnose(crop(cap, load_end - 0.5, load_end + 12.0, how="set"))
    v = views.results_view(entry, d, cap, main_chain(cap, d.stats.get("main_chain")), has_report=False)
    t, ms = html._main_frames(d, cap)
    assert v["frames"]["top"] == html.frame_scale(d, cap, t, ms)[0] < 100.0     # the wait was 5000 ms
    whole = diagnose(cap)
    cap.frames = {name: [] for name in cap.frames}                              # no frames: the page's own fallback
    assert views.results_view(entry, whole, cap, main_chain(cap), has_report=False)["frames"]["top"] is None


@pytest.mark.parametrize("key, why", [
    ({"key": "ctrl+alt+s", "registered": True, "window_s": 60.0, "at": None}, "was not pressed in time"),
    ({"key": "ctrl+alt+s", "registered": False, "window_s": 60.0, "at": None}, "could not be registered"),
])
def test_a_start_key_that_measured_nothing_says_the_whole_recording_was_analysed(tmp_path, key, why):
    # The owner's choice for the app (DECISIONS 2026-11-17): the whole recording, labelled, as in the terminal; the
    # terminal's own advice (a command to type) is not the window's.
    cap, entry = _keyed_session(tmp_path)
    cap.start_key = key
    v = views.results_view(entry, diagnose(cap), cap, main_chain(cap), has_report=False)
    assert v["part"] == (f"The start key Ctrl+Alt+S {why}, so the whole recording was analysed, startup included.")
    assert v["analysed"] == "" and v["frames"]["rest"] == [] and "lagdoctor" not in v["part"]
    cap.start_key = None                                    # no start key at all: nothing to say
    assert views.results_view(entry, diagnose(cap), cap, main_chain(cap), has_report=False)["part"] == ""


def test_a_moment_at_a_parts_edge_shades_what_the_part_left_out(tmp_path):
    from lagdoctor.analysis.crop import crop
    from lagdoctor.model import LagEvent
    cap, entry = _keyed_session(tmp_path)
    cap.marks = [67.0, 72.0]                                # one press just before the part, one in it
    d = diagnose(crop(cap, 70.0, 130.0, how="key"))
    d.events.append(LagEvent(id=999, kind="stutter", t_start=71.0, t_end=71.1, severity=80.0))
    m = views.moment_view(cap, d, main_chain(cap), 999)
    assert m["span"] == [66.0, 76.1] and m["rest"] == [[0.0, 70.0], [130.0, 180.0]]
    assert (m["marks"], m["outside"]) == ([72.0], [67.0])
    whole = views.moment_view(cap, diagnose(cap), main_chain(cap), next(e.id for e in diagnose(cap).events
                                                                         if e.kind != "mark"))
    assert whole["rest"] == [] and whole["outside"] == []


def test_a_part_with_no_frames_of_its_own_says_so_while_the_chart_draws_the_rest(tmp_path):
    from lagdoctor.analysis.crop import crop
    cap, entry = _keyed_session(tmp_path)
    kept = [i for i, t in enumerate(cap.frames["t"]) if t < 50.0]          # PresentMon stopped at 50 s
    cap.frames = {name: [column[i] for i in kept] for name, column in cap.frames.items()}
    part = views.results_view(entry, diagnose(crop(cap, 70.0, 130.0, how="key")), cap, main_chain(cap),
                              has_report=False)
    assert part["frames_text"] == "no frame timing in the measured part" and part["analysed"] == "1m analysed"
    assert views.frame_bytes(main_chain(cap))[1] > 0                       # the frames the chart is sent


def test_without_its_diagnosis_the_app_analyses_the_part_the_start_key_measured(tmp_path):
    from lagdoctor.app import main as app_main
    _, entry = _keyed_session(tmp_path)                   # no diagnosis.json: the watch's analysis never finished
    app = app_main.App(home=tmp_path, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None,
                       log=lambda s: None, play=lambda name: None, flash=lambda on: None,
                       launcher=lambda *a, **k: None, recorder=lambda: ["unused"])
    _, _, d, _ = app.load(entry.id)
    assert d.stats["span"] == {"from_s": 70.0, "to_s": 130.0, "recorded_s": 180.0, "how": "key"}


def test_the_app_draws_the_swap_chain_its_diagnosis_analysed(tmp_path):
    """A part on another swap chain than the whole recording's main one (a game that made a new chain for its play):
    the charts and a moment's frames take the chain the part's analysis used, so the part's own frames are drawn."""
    from lagdoctor.app import main as app_main
    cap, entry = _keyed_session(tmp_path, chains=lambda t: "0xB" if 70.0 <= t <= 130.0 else "0xA")
    assert set(main_chain(cap)[F.SWAP_CHAIN]) == {"0xA"}   # the whole recording's main chain is the other one
    app = app_main.App(home=tmp_path, runtime={"version": "1.0.0.0", "build": 4000}, create_fn=None,
                       log=lambda s: None, play=lambda name: None, flash=lambda on: None,
                       launcher=lambda *a, **k: None, recorder=lambda: ["unused"])
    _, _, d, main = app.load(entry.id)
    assert d.stats["main_chain"] == "0xB" and set(main[F.SWAP_CHAIN]) == {"0xB"}
    assert views.frame_bytes(main)[1] == sum(1 for c in cap.frames[F.SWAP_CHAIN] if c == "0xB")
    # Asked for a chain the capture does not have, or for none, it is the whole recording's main chain.
    assert set(main_chain(cap, "0xC")[F.SWAP_CHAIN]) == set(main_chain(cap, None)[F.SWAP_CHAIN]) == {"0xA"}


def test_undo_all_names_each_change_with_an_undo_newest_first_up_to_its_cap():
    from types import SimpleNamespace
    from lagdoctor.app import bridge

    def entry(i, fix_id="power_plan", state="applied"):
        return SimpleNamespace(id=f"{i:012x}", fix_id=fix_id, state=state, session_only=False, target="t",
                               created_at="2026-11-26T12:00:00+00:00")

    def about(e):
        return ("Power plan", "")
    assert views.changes_view([entry(1)], about)["all"] == []          # one change: its own Undo is enough
    assert views.changes_view([entry(1, "game_setting"), entry(2, state="conflict"), entry(3)], about)["all"] == []
    many = [entry(i) for i in range(bridge.MAX_UNDO_ALL + 5)]
    assert views.changes_view(many, about)["all"] == [e.id for e in many[:bridge.MAX_UNDO_ALL]]
    assert views.changes_view([entry(1), entry(2, "game_setting"), entry(3)], about)["all"] == [entry(1).id, entry(3).id]
    assert views.changes_view([], None, "paused")["all"] == []


# --------------------------------------------------------------------------- what changed since it ran well --

NV_GPU = "NVIDIA GeForce RTX 3070 Laptop GPU"
PC_INV = {"os": {"name": "Windows 11 Home", "build": 26200, "ubr": 4321, "version": "25H2"},
          "bios": {"version": "X123.45", "date": "2021-04-07"},
          "adapters": [{"name": NV_GPU, "vendor": "nvidia", "driver_version": "32.0.15.9186",
                        "driver_date": "2026-01-20", "hags": True},
                       {"name": "Intel(R) UHD Graphics", "vendor": "intel", "driver_version": "31.0.101.5555",
                        "driver_date": "2023-06-15", "hags": False}],
          # The game's GPU's own scheduling (settings.hags): the integrated one here, which does not run it.
          "settings": {"hags": False, "memory_integrity": False, "game_mode": True, "vrr": None, "game_dvr": True},
          "nvidia": {"name": NV_GPU, "driver": "591.86"},
          "lagdoctor": {"version": "0.1.0", "kind": "installer", "commit": "0123456789abcdef0123456789abcdef01234567"}}
PC = {"windows": "Windows 11 Home", "windows_version": "25H2", "build": "26200.4321", "bios": "X123.45",
      "bios_date": "2021-04-07",
      "gpus": [{"name": NV_GPU, "driver": "32.0.15.9186", "date": "2026-01-20", "nvidia": "591.86"},
               {"name": "Intel(R) UHD Graphics", "driver": "31.0.101.5555", "date": "2023-06-15", "nvidia": None}],
      "hags": True, "memory_integrity": False, "game_mode": True, "vrr": None, "nvidia_settings": None,
      "tool_version": "0.1.0", "tool_kind": "installer", "tool_commit": "0123456789abcdef0123456789abcdef01234567"}


def test_a_summary_keeps_what_the_pc_ran():
    assert summary.pc_facts(PC_INV) == PC
    s = synth.laglab("smooth", duration_s=4.0)
    s.cap.inventory = dict(s.cap.inventory, **PC_INV)
    assert summary.build(diagnose(s.cap), s.cap, "watch")[summary.PC_KEY] == PC


def test_an_older_capture_keeps_what_it_recorded_and_the_rest_reads_unknown():
    # synth's inventory is a capture's from before the driver, update and firmware reads
    pc = summary.pc_facts(synth.laglab("smooth", duration_s=4.0).cap.inventory)
    assert (pc["windows"], pc["windows_version"], pc["build"], pc["bios"], pc["bios_date"]) == (
        "Windows 11 Home", None, None, None, None)
    assert [(g["name"], g["driver"], g["date"], g["nvidia"]) for g in pc["gpus"]] == [
        (NV_GPU, None, None, None), ("Intel(R) UHD Graphics", None, None, None)]
    # synth's NVIDIA GPU runs GPU scheduling and its Intel one does not: Windows' setting is on
    assert (pc["hags"], pc["memory_integrity"], pc["game_mode"], pc["vrr"]) == (True, True, True, None)
    assert summary.pc_facts({}) == dict.fromkeys(PC)                  # no inventory: nothing known, not "none"


@pytest.mark.parametrize("each, hags", [([True, False], True), ([False, True], True), ([True, None], True),
                                        ([False, False], False), ([False, None], None), ([None], None), ([], None)])
def test_gpu_scheduling_is_on_when_any_gpu_runs_it(each, hags):
    adapters = [{"name": f"GPU {i}", "hags": h} for i, h in enumerate(each)]
    assert summary.pc_facts({"adapters": adapters, "settings": {"hags": not hags}})["hags"] is hags


def test_a_damaged_inventory_gives_what_it_can_and_never_raises():
    damaged = {"os": "Windows", "bios": ["X123.45"], "settings": "on", "nvidia": 7, "lagdoctor": "0.1.0",
               "adapters": ["not an adapter", {"name": 5}, {"name": "GPU", "driver_version": 5, "hags": "on"}]
               + [{"name": f"G{i}"} for i in range(summary.MAX_GPUS + 4)]}
    pc = summary.pc_facts(damaged)
    assert [g["name"] for g in pc["gpus"]] == ["GPU"] + [f"G{i}" for i in range(summary.MAX_GPUS - 1)]
    assert pc["gpus"][0] == {"name": "GPU", "driver": None, "date": None, "nvidia": None}
    assert {k: v for k, v in pc.items() if k != "gpus"} == dict.fromkeys(k for k in PC if k != "gpus")
    assert summary.pc_facts(dict(damaged, adapters="RTX"))["gpus"] is None


def test_nvidias_number_goes_only_to_an_nvidia_gpu():
    assert [g["nvidia"] for g in summary.pc_facts(PC_INV)["gpus"]] == ["591.86", None]
    assert [g["nvidia"] for g in summary.pc_facts(dict(PC_INV, nvidia=None))["gpus"]] == [None, None]
    assert [g["nvidia"] for g in summary.pc_facts(dict(PC_INV, nvidia={"driver": "591.86; x"}))["gpus"]] == [
        None, None]


@pytest.mark.parametrize("change, part, read", [
    ({"build": "26200"}, "build", None), ({"build": 26200.4321}, "build", None),
    ({"windows_version": "25H2;"}, "windows_version", None), ({"bios": "x" * 65}, "bios", None),
    ({"bios_date": "2023-02-30"}, "bios_date", None), ({"bios_date": "7 Apr 2021"}, "bios_date", None),
    ({"bios_date": "20210407"}, "bios_date", None),
    ({"hags": "yes"}, "hags", None), ({"vrr": 1}, "vrr", None),
    ({"gpus": [{"name": 5}]}, "gpus", None), ({"gpus": "NVIDIA"}, "gpus", None),
    ({"gpus": [{"name": "G"}] * (summary.MAX_GPUS + 1)}, "gpus", None),
    ({"tool_version": "0.1"}, "tool_version", None), ({"tool_kind": "admin"}, "tool_kind", None),
    ({"tool_commit": "0123456789ABCDEF0123456789ABCDEF01234567"}, "tool_commit", None),
    ({"gpus": [{"name": "G", "driver": "32.0.15", "date": "2026-1-20", "nvidia": "591"}]}, "gpus",
     [{"name": "G", "driver": None, "date": None, "nvidia": None}])])
def test_the_pc_facts_read_back_and_a_damaged_part_reads_as_missing(tmp_path, change, part, read):
    base = {"schema": summary.SCHEMA, "kind": "watch"}
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps({**base, summary.PC_KEY: PC}), encoding="utf-8")
    assert summary.read(tmp_path)[summary.PC_KEY] == PC
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps({**base, summary.PC_KEY: {**PC, **change}}),
                                                 encoding="utf-8")
    back = summary.read(tmp_path)[summary.PC_KEY]
    assert back[part] == read
    assert {k: v for k, v in back.items() if k != part} == {k: v for k, v in PC.items() if k != part}


@pytest.mark.parametrize("pc", ["Windows", 5, None, []])
def test_a_summary_without_pc_facts_reads_them_as_none(tmp_path, pc):
    base = {"schema": summary.SCHEMA, "kind": "watch"}
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps({**base, summary.PC_KEY: pc}), encoding="utf-8")
    assert summary.read(tmp_path)[summary.PC_KEY] is None
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps(base), encoding="utf-8")       # from before the pc facts
    assert summary.read(tmp_path)[summary.PC_KEY] is None


def gpu(driver="32.0.15.9186", date="2026-01-20", nvidia="591.86", name=NV_GPU) -> dict:
    return {"name": name, "driver": driver, "date": date, "nvidia": nvidia}


def rows_of(pa, pb) -> dict:
    return {r["name"]: (r["a"], r["b"], r["differs"]) for r in views.pc_rows(pa, pb)}


def row_of(pa, pb, name: str) -> tuple:
    """One pc row, its GPU named in either spelling."""
    return next((r["a"], r["b"], r["differs"]) for r in views.pc_rows(pa, pb) if r["name"].casefold() == name.casefold())


def test_the_pc_rows_say_what_each_recording_ran():
    rows = rows_of(PC, PC)
    assert list(rows) == ["Windows", "BIOS", f"{NV_GPU} driver", "Intel(R) UHD Graphics driver", "GPU scheduling",
                          "Memory integrity", "Game Mode", "Variable refresh rate (Windows setting)",
                          "NVIDIA driver settings", "lag-doctor"]
    assert rows["lag-doctor"] == ("0.1.0, built from commit 0123456789ab",) * 2 + (False,)
    assert rows["NVIDIA driver settings"] == ("-", "-", False)                       # not read: no change
    assert rows["Windows"] == ("Windows 11 Home 25H2, build 26200.4321",) * 2 + (False,)
    assert rows["BIOS"] == ("X123.45, dated 7 Apr 2021",) * 2 + (False,)
    assert rows[f"{NV_GPU} driver"] == ("591.86 (32.0.15.9186), dated 20 Jan 2026",) * 2 + (False,)
    assert rows["Intel(R) UHD Graphics driver"] == ("31.0.101.5555, dated 15 Jun 2023",) * 2 + (False,)
    assert rows["GPU scheduling"] == ("on", "on", False) and rows["Memory integrity"] == ("off", "off", False)
    assert rows["Variable refresh rate (Windows setting)"] == ("-", "-", False)          # never read: no change


NV_ROW = f"{NV_GPU} driver"
NV_NOW = "591.86 (32.0.15.9186), dated 20 Jan 2026"


@pytest.mark.parametrize("b, row, want", [
    ({"build": "26200.10011"}, "Windows", ("Windows 11 Home 25H2, build 26200.4321",
                                           "Windows 11 Home 25H2, build 26200.10011", True)),
    ({"build": None, "windows_version": None}, "Windows", ("Windows 11 Home 25H2, build 26200.4321",
                                                           "Windows 11 Home", False)),
    ({"bios": "X123.50"}, "BIOS", ("X123.45, dated 7 Apr 2021", "X123.50, dated 7 Apr 2021", True)),
    ({"bios_date": "2024-01-02"}, "BIOS", ("X123.45, dated 7 Apr 2021", "X123.45, dated 2 Jan 2024", True)),
    ({"bios": None, "bios_date": None}, "BIOS", ("X123.45, dated 7 Apr 2021", "-", False)),
    # a date read on one side only: the same BIOS, the same driver
    ({"bios_date": None}, "BIOS", ("X123.45, dated 7 Apr 2021", "X123.45", False)),
    ({"bios": "X123.50", "bios_date": None}, "BIOS", ("X123.45, dated 7 Apr 2021", "X123.50", True)),
    ({"gpus": [gpu(date=None), PC["gpus"][1]]}, NV_ROW, (NV_NOW, "591.86 (32.0.15.9186)", False)),
    # Windows' form not read on a side: NVIDIA's own number tells them apart
    ({"gpus": [gpu(driver=None, date=None), PC["gpus"][1]]}, NV_ROW, (NV_NOW, "591.86", False)),
    ({"gpus": [gpu(driver=None, date=None, nvidia="581.94"), PC["gpus"][1]]}, NV_ROW, (NV_NOW, "581.94", True)),
    ({"gpus": [gpu("32.0.15.8194", "2025-11-19", "581.94"), PC["gpus"][1]]}, NV_ROW,
     (NV_NOW, "581.94 (32.0.15.8194), dated 19 Nov 2025", True)),
    # the same driver, read once with NVML and once without: no change
    ({"gpus": [gpu(nvidia=None), PC["gpus"][1]]}, NV_ROW, (NV_NOW, "32.0.15.9186, dated 20 Jan 2026", False)),
    ({"gpus": [gpu(date="2026-01-21"), PC["gpus"][1]]}, NV_ROW,
     (NV_NOW, "591.86 (32.0.15.9186), dated 21 Jan 2026", True)),
    ({"gpus": [gpu(driver=None, date=None, nvidia=None), PC["gpus"][1]]}, NV_ROW, (NV_NOW, "not read", False)),
    ({"gpus": [PC["gpus"][1]]}, NV_ROW, (NV_NOW, views.NOT_IN_PC, True)),
    ({"gpus": None}, NV_ROW, (NV_NOW, "-", False)),
    ({"gpus": [dict(gpu(), name=NV_GPU.upper()), PC["gpus"][1]]}, NV_ROW, (NV_NOW, NV_NOW, False)),
    ({"hags": False}, "GPU scheduling", ("on", "off", True)), ({"hags": None}, "GPU scheduling", ("on", "-", False)),
    ({"memory_integrity": True}, "Memory integrity", ("off", "on", True)),
    ({"game_mode": False}, "Game Mode", ("on", "off", True)),
    ({"vrr": True}, "Variable refresh rate (Windows setting)", ("-", "on", False)),
    # which build of lag-doctor made each
    ({"tool_commit": "fedcba9876543210fedcba9876543210fedcba98"}, "lag-doctor",
     ("0.1.0, built from commit 0123456789ab", "0.1.0, built from commit fedcba987654", True)),
    ({"tool_kind": "checkout"}, "lag-doctor",
     ("0.1.0, built from commit 0123456789ab", "0.1.0, a checkout at commit 0123456789ab", False)),
    ({"tool_commit": None, "tool_kind": "other"}, "lag-doctor", ("0.1.0, built from commit 0123456789ab", "0.1.0",
                                                                 False)),
    ({"tool_version": "0.2.0", "tool_commit": None}, "lag-doctor",
     ("0.1.0, built from commit 0123456789ab", "0.2.0", True)),
    ({"tool_version": None, "tool_kind": None, "tool_commit": None}, "lag-doctor",
     ("0.1.0, built from commit 0123456789ab", "-", False))])
def test_a_pc_row_differs_only_when_both_recordings_read_it(b, row, want):
    assert rows_of(PC, {**PC, **b})[row] == want
    assert row_of({**PC, **b}, PC, row) == (want[1], want[0], want[2])           # either way round


def test_a_gpu_only_the_newer_recording_lists_is_a_row_of_its_own():
    rows = rows_of(PC, {**PC, "gpus": PC["gpus"] + [gpu(name="Radeon RX 7600", driver="32.0.21001.9024",
                                                         date="2025-10-01", nvidia=None)]})
    assert rows["Radeon RX 7600 driver"] == (views.NOT_IN_PC, "32.0.21001.9024, dated 1 Oct 2025", True)
    assert list(rows).index("Radeon RX 7600 driver") == 4             # after the GPUs both list
    assert rows_of(None, None)["Windows"] == ("-", "-", False) and len(views.pc_rows(None, None)) == 8


FORCE_ON, PASSIVE = 0x47814940, 0x60925292      # NvApiDriverSettings.h: VSYNCMODE_FORCEON, VSYNCMODE_PASSIVE
NV_DEFAULTS = {"max_fps": 0, "vsync": PASSIVE, "vsync_tear_control": 0x96861077, "prerender": 0, "power": 5,
               "shader_cache": 1, "shader_cache_size": 0x4000, "gsync": 0, "optimus": 0x10}   # each _DEFAULT there


def nv_profile(scope="game", **game) -> dict:
    """The inventory's nvidia_profile (capture/inventory.py) of a made-up driver: each setting at its default but
    those given for the game; the global profile caps the frame rate at 40."""
    glob = dict(NV_DEFAULTS, max_fps=40)
    values = dict(NV_DEFAULTS, **game)
    return {"state": "read", "why": None, "scope": scope, "own_profile": True if scope == "game" else None,
            "profile": "Some Game" if scope == "game" else None, "global_profile": "Base Profile",
            "settings": {k: {"game": values[k] if scope == "game" else None,
                             "from": "game" if scope == "game" else None, "global": glob[k]} for k in NV_DEFAULTS}}


def nv(scope="game", **changed) -> dict:
    return {"scope": scope, "values": dict(NV_DEFAULTS, **changed)}


def test_a_summary_keeps_the_nvidia_settings_that_applied_to_the_game():
    assert NV_DEFAULTS == {k: d for k, (_, d) in nvapi.SETTINGS.items()}
    pc = summary.pc_facts(dict(PC_INV, nvidia_profile=nv_profile(max_fps=40, vsync=FORCE_ON)))
    assert pc == dict(PC, nvidia_settings=nv(max_fps=40, vsync=FORCE_ON))
    # without the game's program only the global profile was read: its values, and the scope says so
    pc = summary.pc_facts(dict(PC_INV, nvidia_profile=nv_profile("global")))
    assert pc["nvidia_settings"] == nv("global", max_fps=40)
    for unread in (inventory.nvidia_unavailable("no NVIDIA driver: made up"), None, "read",
                   dict(nv_profile(), settings=None), dict(nv_profile(), state="unavailable"),
                   dict(nv_profile(), scope="all")):
        assert summary.pc_facts(dict(PC_INV, nvidia_profile=unread))["nvidia_settings"] is None, unread


@pytest.mark.parametrize("kept, read", [
    (nv(max_fps=40), nv(max_fps=40)),
    (nv("global", vsync=FORCE_ON), nv("global", vsync=FORCE_ON)),
    # a damaged value reads as not read, and a key the summary does not know is dropped
    (nv(max_fps=True, vsync=-1, power=2 ** 32, gsync="0", other=7), dict(nv(), values=dict(
        NV_DEFAULTS, max_fps=None, vsync=None, power=None, gsync=None))),
    ({"scope": "game", "values": {"max_fps": 40}}, {"scope": "game", "values": dict.fromkeys(NV_DEFAULTS) | {
        "max_fps": 40}}),
    (nv("everything"), None), ({"scope": "game", "values": [40]}, None), ({"values": NV_DEFAULTS}, None), ("60", None),
])
def test_the_nvidia_settings_read_back_and_a_damaged_part_reads_as_missing(tmp_path, kept, read):
    base = {"schema": summary.SCHEMA, "kind": "watch"}
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps({**base, summary.PC_KEY: dict(PC, nvidia_settings=kept)}),
                                                 encoding="utf-8")
    back = summary.read(tmp_path)[summary.PC_KEY]
    assert back["nvidia_settings"] == read and back["windows"] == PC["windows"]


@pytest.mark.parametrize("a, b, want", [
    (nv(max_fps=40, vsync=FORCE_ON), nv(max_fps=40, vsync=FORCE_ON),
     ("Max Frame Rate 40, Vertical sync forced on", "Max Frame Rate 40, Vertical sync forced on", False)),
    # every setting at the driver's default, or none read: "-" on that side
    (nv(), nv(max_fps=60), ("-", "Max Frame Rate 60", True)),
    (None, nv(max_fps=60), ("-", "Max Frame Rate 60", False)),
    (nv(max_fps=None), nv(max_fps=60), ("-", "Max Frame Rate 60", False)),     # a setting one side did not read
    # only the global profile read on one side: said so, and no change against the game's own values
    (nv("global", max_fps=40), nv(max_fps=60), ("Max Frame Rate 40 (the global profile's)", "Max Frame Rate 60",
                                                False)),
    (nv("global", max_fps=40), nv("global"), ("Max Frame Rate 40 (the global profile's)", "-", True)),
    # values NVIDIA's header names, in words; one it does not name, as its number
    (nv(power=1, prerender=3, gsync=1, optimus=0, shader_cache=0, shader_cache_size=4096,
        vsync_tear_control=0x99941284),
     nv(vsync=0x12345678),
     ("Vertical sync tear control on, Max pre-rendered frames 3, Power management mode prefer maximum performance, "
      "Shader cache off, Shader cache size 4096, G-SYNC forced off, Optimus integrated GPU",
      "Vertical sync 305419896", True)),
])
def test_the_nvidia_row_names_each_setting_not_at_the_drivers_default(a, b, want):
    assert row_of(dict(PC, nvidia_settings=a), dict(PC, nvidia_settings=b), "NVIDIA driver settings") == want
    assert row_of(dict(PC, nvidia_settings=b), dict(PC, nvidia_settings=a), "NVIDIA driver settings") == (
        want[1], want[0], want[2])


def test_since_names_each_nvidia_setting_that_changed(demo):
    home, _ = demo
    newer, older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    files = {k: older.summary[k] for k in summary.GAME_FILE_KEYS}
    before = dataclasses.replace(older, summary=dict(older.summary, pc=dict(PC, nvidia_settings=nv(
        max_fps=40, vsync=FORCE_ON))))
    after = dataclasses.replace(newer, summary=dict(newer.summary, **files, pc=dict(PC, nvidia_settings=nv(
        power=1))))
    since = views.since_view(before, after)
    assert since["changes"] == ["NVIDIA Max Frame Rate: 40 → off",
                                "NVIDIA Vertical sync: forced on → set by the game",
                                "NVIDIA Power management mode: optimal power → prefer maximum performance"]
    assert since["text"].endswith("What changed:")
    same = dataclasses.replace(after, summary=dict(after.summary, pc=before.summary["pc"]))
    assert views.since_view(before, same)["changes"] == []
    # a recording from before the driver's settings were read changes nothing here
    unread = dataclasses.replace(after, summary=dict(after.summary, pc=PC))
    assert views.since_view(before, unread)["changes"] == []


def test_compare_lists_what_the_pc_ran_after_the_games_files(demo):
    home, _ = demo
    a, b = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    names = [r["name"] for r in views.compare_view(a, b)["conditions"]]
    assert names[-10:] == [r["name"] for r in views.pc_rows(a.summary["pc"], b.summary["pc"])]
    assert names[:-10] == ["Your note", "Power plan and mode", "Refresh rate", "Frames timed", "Measured length",
                           "Game's exe file", "Drop-in files", "Unreal settings files"]
    older = dataclasses.replace(b, summary=dict(b.summary, pc=None))
    v = views.compare_view(a, older)
    assert views.OLDER_PC_NOTE in v["note"]
    assert not any(r["differs"] for r in v["conditions"][-10:])
    assert views.OLDER_PC_NOTE not in views.compare_view(a, b)["note"]


def test_the_previous_recording_is_the_games_one_before(demo):
    home, _ = demo
    entries = entries_of(home)
    newer, older = (e for e in entries if e.game == "Demo Racer" and e.is_recording)
    assert newer.started > older.started
    assert views.previous_recording(entries, newer) == older
    assert views.previous_recording(entries, older) is None
    for other in (e for e in entries if e.game_key != newer.game_key):
        prev = views.previous_recording(entries, other)
        assert prev is None or prev.game_key == other.game_key
    # A re-analysis or a check-up is no recording of the game, and another game's recording is never its.
    assert views.previous_recording([dataclasses.replace(e, kind="analyze") if e.id == older.id else e
                                     for e in entries], newer) is None
    assert views.previous_recording([dataclasses.replace(e, game_key="other") if e.id == older.id else e
                                     for e in entries], newer) is None
    assert views.previous_recording([e for e in entries if e.id != newer.id], newer) is None


def test_since_names_what_changed_beside_how_the_numbers_moved(demo):
    home, _ = demo
    newer, older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    files = {k: older.summary[k] for k in summary.GAME_FILE_KEYS}
    before = dataclasses.replace(older, summary=dict(older.summary, pc=PC, note="before"))
    # Another note, another length and frames timed another way: no change made to the PC or the game, so none is
    # named.
    # And another build of lag-doctor: Compare shows it, and it is how the recording measured, not a change made.
    after = dataclasses.replace(newer, summary=dict(newer.summary, **files, note="after", duration_s=300.0,
                                                    frames_source="present", pc={**PC, "tool_commit": "f" * 40}))
    assert {c["name"] for c in views.compare_view(before, after)["conditions"] if c.get("differs")} == {
        "Your note", "Measured length", "Frames timed", "lag-doctor"}
    lo, hi = views.numbers(before), views.numbers(after)
    head = (f"Since the game's previous recording ({views.when_text(older.started)}): "
            f"1% low FPS {views.fmt(lo['low1_fps'])} → {views.fmt(hi['low1_fps'])}, "
            f"average FPS {views.fmt(lo['avg_fps'])} → {views.fmt(hi['avg_fps'])}.")
    assert views.since_view(before, after) == {"text": f"{head} {views.SINCE_NOTHING}", "changes": []}
    updated = dataclasses.replace(after, summary=dict(after.summary, pc={
        **PC, "build": "26200.10011", "gpus": [gpu("32.0.15.8194", "2025-11-19", "581.94"), PC["gpus"][1]]}))
    assert views.since_view(before, updated) == {"text": f"{head} What changed:", "changes": [
        "Windows: Windows 11 Home 25H2, build 26200.4321 → Windows 11 Home 25H2, build 26200.10011",
        f"{NV_ROW}: {NV_NOW} → 581.94 (32.0.15.8194), dated 19 Nov 2025"]}
    # The demo's own pair: a fix was installed beside the game in between.
    assert [c.split(":")[0] for c in views.since_view(older, newer)["changes"]] == ["Drop-in files",
                                                                                    "Unreal settings files"]


def test_since_a_recording_older_than_the_pc_facts_says_so(demo):
    home, _ = demo
    newer, older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    for prev in (dataclasses.replace(older, summary=dict(older.summary, pc=None)),
                 dataclasses.replace(older, summary=None)):
        text = views.since_view(prev, newer)["text"]
        assert views.SINCE_OLDER in text and views.SINCE_NOTHING not in text, text


def test_since_never_says_nothing_changed_when_this_recordings_pc_was_not_read(demo):
    home, _ = demo
    newer, older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    for this in (dataclasses.replace(newer, summary=dict(newer.summary, pc=None)),
                 dataclasses.replace(newer, summary=None)):
        text = views.since_view(older, this)["text"]
        assert views.SINCE_UNREAD in text and views.SINCE_NOTHING not in text and views.SINCE_OLDER not in text, text


def test_since_leaves_out_the_numbers_a_recording_lacks(demo):
    home, _ = demo
    newer, older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    files = {k: older.summary[k] for k in summary.GAME_FILE_KEYS}
    before = dataclasses.replace(older, summary=dict(older.summary, low1_fps=None))
    after = dataclasses.replace(newer, summary=dict(newer.summary, **files, avg_fps=None))
    text = views.since_view(before, after)["text"]
    assert text == f"Since the game's previous recording ({views.when_text(older.started)}). {views.SINCE_NOTHING}"


def test_since_says_how_the_gpus_clock_moved_and_how_long_heat_held_it(demo):
    # A laptop at its heat limit in both recordings: what cooling changed shows in the clock, which Results named
    # nowhere (a real pair read 990 and 780 MHz with nothing else changed), beside the share of the time held down
    home, _ = demo
    newer, older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    files = {k: older.summary[k] for k in summary.GAME_FILE_KEYS}
    gpu_a = {"gpu_clock_mhz": 1245.0, "gpu_heat_pct": 95.0, "gpu_held_by": "heat"}
    gpu_b = {"gpu_clock_mhz": 780.0, "gpu_heat_pct": 97.4, "gpu_held_by": "heat"}

    def since(a, b):
        before = dataclasses.replace(older, summary=dict(older.summary, **a))
        after = dataclasses.replace(newer, summary=dict(newer.summary, **files, **b))
        lo, hi = views.numbers(before), views.numbers(after)
        fps = (f"1% low FPS {views.fmt(lo['low1_fps'])} → {views.fmt(hi['low1_fps'])}, "
               f"average FPS {views.fmt(lo['avg_fps'])} → {views.fmt(hi['avg_fps'])}")
        text = views.since_view(before, after)["text"]
        head = f"Since the game's previous recording ({views.when_text(older.started)}): {fps}"
        assert text.startswith(head) and text.endswith(views.SINCE_NOTHING), text
        return text[len(head):-len(views.SINCE_NOTHING) - 1]

    assert since(gpu_a, gpu_b) == ", NVIDIA GPU clock 1,245 → 780 MHz (held down by heat 95% → 97% of the time)."
    brake = dict(gpu_b, gpu_held_by="heat or its power brake")      # either side's reasons named the brake
    assert since(gpu_a, brake) == (", NVIDIA GPU clock 1,245 → 780 MHz (held down by heat or its power brake 95% → "
                                   "97% of the time).")
    assert since(dict(gpu_a, gpu_held_by=None), gpu_b).endswith("(held down by heat or its power brake 95% → 97% "
                                                                 "of the time).")
    assert since(gpu_a, dict(gpu_b, gpu_heat_pct=None)) == ", NVIDIA GPU clock 1,245 → 780 MHz."
    assert since(dict(gpu_a, gpu_clock_mhz=None), gpu_b) == "."            # a side without the clock: no GPU line
    assert since(gpu_a, dict(gpu_b, gpu_clock_mhz=None)) == "."


def test_results_say_what_changed_since_the_games_last_recording(demo):
    home, _ = demo
    newer, older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    cap, d, main = _load(newer)
    v = views.results_view(newer, d, cap, main, has_report=True, previous=older)
    assert v["since"] == views.since_view(older, newer)
    assert views.results_view(newer, d, cap, main, has_report=True)["since"] is None


# ----------------------------------------------------------------------------------- setup saves (watch --setup-only) --

def _save(home):
    (save,) = (e for e in entries_of(home) if e.is_setup)
    return save


def test_a_setup_saves_summary_fills_builds_fields_from_the_inventory_alone(tmp_path):
    s = app_demo.setup_summary(app_demo.SETUPS[0])
    recorded = synth.laglab("smooth", duration_s=4.0)
    assert set(s) == set(summary.build(diagnose(recorded.cap), recorded.cap, "watch"))      # the same fields
    assert s["kind"] == summary.SETUP_KIND and s["game"] == "Demo Racer" and s["exe_name"] == "demoracer.exe"
    assert s["refresh_hz"] == pytest.approx(synth.REFRESH_HZ) and s["frames_measured"] is False
    assert s["power_plan"] == "Balanced" and s["power_mode"] == "best_performance" and s["launcher"] == "steam"
    assert s["pc"]["build"] == "26200.4321" and s["pc"]["nvidia_settings"]["values"]["max_fps"] == 60
    assert s["drop_ins"]["state"] == summary.CHECKED and s["game_exe"]["bytes"] == 81_234_567
    assert all(s[k] is None for k in summary.NUMBERS if k != "refresh_hz")
    assert all(s[k] is None for k in ("lag_type", "headline", "top_cause", "frames_source", "note", "headroom",
                                      "bound", "recorded_s", summary.PART_HOW_KEY))
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps(s), encoding="utf-8")
    back = summary.read(tmp_path)
    assert back is not None and {k: back[k] for k in s} == s                    # read back whole
    with pytest.raises(ValueError):                                             # never written by build()
        summary.build(diagnose(recorded.cap), recorded.cap, summary.SETUP_KIND)


def test_a_setup_save_of_a_capture_holding_nothing_reads_unknown_and_never_raises():
    from lagdoctor.model import Capture
    s = summary.setup(Capture(started_at="x", clock_origin=0.0, duration_s=0.0, target={}, sources={}, inventory={}))
    assert s["game"] == "your game" and s["exe"] is None and s["refresh_hz"] is None and s["pc"]["build"] is None
    odd = summary.setup(Capture(started_at=None, clock_origin=0.0, duration_s=0.0, target=None, sources=None,
                                inventory={"displays": "many", "power": 5, "game": []}))
    assert odd["power_plan"] is None and odd["refresh_hz"] is None and odd["game_exe"] is None


def test_a_setup_save_is_listed_under_its_game_beside_its_recordings_and_leaves_the_tiles_to_them(demo):
    home, _ = demo
    entries, games = entries_of(home), _installed()
    save = _save(home)
    assert save.kind == summary.SETUP_KIND and not save.is_recording and save.is_kept
    assert save.id == "20261031-200000-demoracer" and save.game_key == "demoracer"
    racer = _store_id(app_demo.INSTALLED[0])
    assert library.joined(entries, games)[save.id].game_id == racer            # joined as a recording is
    v = views.library_view(entries, READY, games)
    tile = next(g for g in v["games"] if g["id"] == racer)
    assert tile["recordings"] == 2 and tile["last"] == "3 Nov 2026, 21:00"   # counts and dates: recordings only
    assert v["recordings"] == 4
    page = views.game_view(entries, racer, None, games)
    assert page["last"]["session"] == "20261103-210000-demoracer"
    assert page["sessions"][-1] == {"id": save.id, "when": "31 Oct 2026, 20:00", "length": "-",
                                    "lag_type": views.SETUP_SAVED, "lag_key": "setup", "avg_fps": "-",
                                    "low1_fps": "-", "stutters_per_min": "-", "top_cause": "-", "note": "",
                                    "is_last": False, "setup": True}
    assert save.id in [e.id for e in views.game_entries(entries, racer, games)]   # Delete takes it
    later = dataclasses.replace(save, id="20261102-120000-demoracer", started=datetime(2026, 11, 2, 12, 0, 0))
    rows = views.game_view(sorted(entries + [later], key=library._sort_key, reverse=True), racer, None, games)
    assert [(s["id"], s["setup"]) for s in rows["sessions"]] == [        # newest first, saves among the recordings
        ("20261103-210000-demoracer", False), (later.id, True), ("20261101-201500-demoracer", False), (save.id, True)]


def test_only_a_setup_summary_with_no_capture_beside_it_is_a_save(tmp_path):
    sessions = tmp_path / "sessions"
    folder = app_demo.write_setup(sessions, app_demo.SETUPS[0])
    (only,) = library.scan(sessions)
    assert only.is_setup and only.is_kept and not only.is_recording
    (folder / library.CAPTURE_NAME).write_bytes(b"")
    (beside,) = library.scan(sessions)
    assert not beside.is_setup and not beside.is_recording and not beside.is_kept
    (folder / library.CAPTURE_NAME).unlink()
    (folder / summary.SUMMARY_NAME).write_text("{}", encoding="utf-8")
    (unread,) = library.scan(sessions)
    assert not unread.is_setup and unread.kind == "unknown"


def test_a_game_known_only_from_its_setup_saves_is_listed_with_the_games_not_recorded(demo, tmp_path):
    home, _ = demo
    sessions = tmp_path / "sessions"
    app_demo.write_setup(sessions, app_demo.DemoSetup("Kite Harbour", "D:\\Play\\Kite Harbour\\kite.exe",
                                                       datetime(2026, 11, 20, 18, 0, 0)))
    entries = entries_of(home) + library.scan(sessions)
    v = views.library_view(entries, READY)
    assert [(g["name"], g["recordings"]) for g in v["games"]][-1] == ("Kite Harbour", 0)
    assert v["games"][-1]["exe_name"] == "kite.exe" and v["games"][-1]["id"] not in v["recent"]
    page = views.game_view(entries, v["games"][-1]["id"], None)
    assert page["last"] is None and [s["setup"] for s in page["sessions"]] == [True]
    assert page["exe_name"] == "kite.exe" and page["store"] == "Steam"        # its save names its launcher
    assert v["games"][-1]["store"] == "Steam"                                 # and so does its tile
    # Never recorded: nothing says to record it "again", and its saves are listed below the line.
    assert page["play_note"] == views.PLAY_NOTE_SAVES and "again" not in page["play_note"]
    assert page["no_recordings"] == dict.fromkeys(("record", "setup"),
                                                  "No recordings of this game yet; its setup saves are below.")
    unnamed = app_demo.setup_summary(app_demo.DemoSetup("Kite Harbour", "D:\\Play\\Kite Harbour\\kite.exe",
                                                         datetime(2026, 11, 20, 18, 0, 0)))
    (save,) = library.scan(sessions)
    (save.folder / summary.SUMMARY_NAME).write_text(json.dumps(dict(unnamed, launcher=None)), encoding="utf-8")
    tile = views.library_view(entries_of(home) + library.scan(sessions), READY)["games"][-1]
    assert tile["name"] == "Kite Harbour" and tile["store"] == ""             # no launcher named: no store


def test_the_entry_before_a_save_is_a_recording_or_a_save_and_before_a_recording_a_recording(demo):
    home, _ = demo
    entries = entries_of(home)
    save = _save(home)
    newer, older = (e for e in entries if e.game == "Demo Racer" and e.is_recording)
    later = dataclasses.replace(save, id="20261210-090000-demoracer", started=datetime(2026, 12, 10, 9, 0, 0))
    listed = [later] + entries
    assert views.previous_kept(listed, later) == newer
    assert views.previous_kept(listed, older) == save                    # a save takes its place before a recording
    assert views.previous_recording(listed, older) is None               # Results: recordings only
    assert views.previous_recording(listed, later) == newer
    assert views.previous_kept(listed, save) is None
    other = dataclasses.replace(save, game_key="other")
    assert views.previous_kept([later] + [other if e.id == save.id else e for e in entries], older) is None
    assert views.previous_kept([e for e in listed if e.id != later.id], later) is None


def test_since_is_worded_by_whether_each_side_is_a_setup_save(demo):
    home, _ = demo
    save = _save(home)
    newer, older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    since = views.since_view(save, older)
    assert since["text"].startswith("Since the game's previous setup save (31 Oct 2026, 20:00).")
    assert [c.split(":")[0] for c in since["changes"]] == []                 # its folder as before the fix: the same
    assert since["text"].endswith(views.SINCE_NOTHING_SAVED)
    after = views.since_view(save, newer)
    assert [c.split(":")[0] for c in after["changes"]] == ["Drop-in files", "Unreal settings files"]
    later = dataclasses.replace(save, id="20261210-090000-demoracer", started=datetime(2026, 12, 10, 9, 0, 0))
    back = views.since_view(newer, later)
    assert back["text"].startswith("Since the game's previous recording (3 Nov 2026, 21:00). ")
    same = dataclasses.replace(newer, summary=dict(newer.summary, **{k: save.summary[k] for k in
                                                                     summary.GAME_FILE_KEYS}))
    assert views.since_view(same, later)["text"].endswith(views.SINCE_NOTHING_SAVED)
    unkept = dataclasses.replace(save, summary=dict(save.summary, pc=None))
    assert views.SINCE_OLDER_SAVE in views.since_view(unkept, newer)["text"]
    assert views.SINCE_UNREAD_SAVE in views.since_view(newer, dataclasses.replace(later, summary=dict(
        later.summary, pc=None)))["text"]
    # Two recordings keep their own words, byte for byte.
    assert views.since_view(older, newer)["text"].startswith("Since the game's previous recording (1 Nov 2026, 20:15)")
    two = dataclasses.replace(newer, summary=dict(newer.summary, **{k: older.summary[k] for k in summary.GAME_FILE_KEYS}))
    assert views.since_view(older, two)["text"].endswith(views.SINCE_NOTHING)


def test_a_setup_saves_page_holds_the_rows_compare_shows_of_it_and_what_changed_since(demo):
    home, _ = demo
    save = _save(home)
    newer, _older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    first = views.setup_view(save, None)
    assert first["id"] == save.id and first["when"] == "31 Oct 2026, 20:00" and first["game"] == "Demo Racer"
    assert first["since"] == {"text": "No recording or setup save of demoracer.exe came before this one, so there "
                                      "is nothing to set it beside.", "changes": []}
    shown = {c["name"]: c["a"] for c in views.compare_view(save, save)["conditions"]}
    assert [r["name"] for r in first["rows"]] == [n for n in shown if n not in views.NOT_SETUP_ROWS]
    names = {r["name"] for r in first["rows"]}
    assert not names & {"Your note", "Frames timed", "Measured length"}       # nothing a save holds of its own
    rows = {r["name"]: r["value"] for r in first["rows"]}
    assert rows["Power plan and mode"] == "Balanced, power mode best performance" and rows["Refresh rate"] == "144 Hz"
    assert rows["Windows"] == "Windows 11 Home 25H2, build 26200.4321" and rows["NVIDIA driver settings"] == (
        "Max Frame Rate 60")
    later = dataclasses.replace(save, id="20261210-090000-demoracer", started=datetime(2026, 12, 10, 9, 0, 0))
    assert views.setup_view(later, newer)["since"] == views.since_view(newer, later)


def test_compare_with_a_setup_save_reads_setup_saved_and_names_no_better_side(demo):
    home, _ = demo
    save = _save(home)
    newer, older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    v = views.compare_view(save, newer)
    assert v["a"]["lag_type"] == views.SETUP_SAVED and v["b"]["lag_type"] == "No lag found"
    assert v["what"] == views.COMPARE_WHAT[1] and views.compare_view(save, save)["what"] == views.COMPARE_WHAT[2]
    assert views.compare_view(older, newer)["what"] == views.COMPARE_WHAT[0]
    assert all(n["a"] == "-" and n["better"] is None for n in v["numbers"])
    assert {c["name"] for c in v["conditions"] if c.get("differs")} >= {"Drop-in files", "Unreal settings files"}


def test_the_no_recordings_line_is_worded_by_what_is_listed_what_starts_the_game_and_the_choice(demo, tmp_path):
    assert views.no_recordings(False, "play") == {
        "record": "No recordings of this game yet. Press Play with lag-doctor: once the recording is analysed, it "
                  "appears here.",
        "setup": "No recordings of this game yet. Press Play with lag-doctor: once the game runs, its setup is saved "
                 "and listed here."}
    assert views.no_recordings(False, "wait") == {
        "record": "No recordings of this game yet. Press Record when it starts: once the recording is analysed, it "
                  "appears here.",
        "setup": "No recordings of this game yet. Press Save the setup when it starts: once the game runs, its setup "
                 "is saved and listed here."}
    for how in ("play", "wait", None):                     # saves listed: they are below, whatever starts the game
        assert views.no_recordings(True, how) == dict.fromkeys(
            ("record", "setup"), "No recordings of this game yet; its setup saves are below.")
    assert views.no_recordings(False, None) == dict.fromkeys(("record", "setup"), "No recordings of this game yet.")
    home, _ = demo
    entries, games = entries_of(home), _installed()
    lantern = next(g for g in app_demo.INSTALLED if g.title == "Lantern Drift")
    racer = next(g for g in app_demo.INSTALLED if g.title == "Demo Racer")
    assert views.game_view(entries, _store_id(lantern), None, games)["no_recordings"] == views.no_recordings(False,
                                                                                                          "play")
    assert views.game_view(entries, _store_id(racer), None, games)["no_recordings"] is None    # it has recordings
    sessions = tmp_path / "sessions"
    app_demo.write_setup(sessions, app_demo.DemoSetup("Lantern Drift", lantern.folder + "\\lanterndrift.exe",
                                                       datetime(2026, 11, 20, 18, 0, 0)))
    saved = views.game_view(entries + library.scan(sessions), _store_id(lantern), None, games)
    assert saved["no_recordings"] == views.no_recordings(True, "play") and saved["play_note"] == ""


def test_delete_counts_setup_saves_apart_and_says_recordings_alone_as_it_always_did(demo):
    home, _ = demo
    save = _save(home)
    rec = next(e for e in entries_of(home) if e.is_recording)
    gone = "Unless Windows asked to delete them for good, they are in the Recycle Bin, where Windows can put them back."
    assert views.deleted_view(2, [], True)["text"] == "2 recordings were deleted. " + gone
    assert views.deleted_view(1, [], True, 0)["text"] == views.DELETED_ONE
    assert views.deleted_view(1, [], True, 1)["text"] == (
        "The setup save was deleted. Unless Windows asked to delete it for good, it is in the Recycle Bin, where "
        "Windows can put it back.")
    assert views.deleted_view(3, [], True, 1)["text"] == "2 recordings and 1 setup save were deleted. " + gone
    assert views.deleted_view(2, [], True, 1)["text"] == "1 recording and 1 setup save were deleted. " + gone
    assert views.deleted_view(2, [], True, 2)["text"] == "2 setup saves were deleted. " + gone
    said = views.deleted_view(0, [(save, "it was cancelled"), (rec, "it was not tried")], True)["text"]
    assert said == ("The setup save of 31 Oct 2026, 20:00 was not deleted: it was cancelled. "
                    f"The recording of {views.when_text(rec.started)} was not deleted: it was not tried.")


def test_compare_words_its_conditions_by_what_is_compared_and_never_flags_a_saves_frames(demo):
    home, _ = demo
    save = _save(home)
    newer, older = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    v = views.compare_view(save, newer)
    assert v["conditions_text"] == ("What the recording ran under and what the setup save held: a difference here may "
                                    "be what changed between them.")
    assert views.compare_view(older, newer)["conditions_text"] == (
        "What each recording ran under: a difference here can explain a difference above.")
    assert views.compare_view(save, save)["conditions_text"] == (
        "What each setup save held: a difference here is what changed between them.")
    frames = next(c for c in v["conditions"] if c["name"] == "Frames timed")
    assert frames["a"] == "-" and frames["b"] != "-" and frames["differs"] is False   # a save timed none
    two = next(c for c in views.compare_view(older, newer)["conditions"] if c["name"] == "Frames timed")
    assert two["a"] == two["b"] != "-"


def test_a_saves_file_that_claims_figures_shows_none_and_keeps_its_setup(demo, tmp_path):
    home, _ = demo
    newer = next(e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)
    made = app_demo.setup_summary(app_demo.SETUPS[0])
    assert {k for k, v in made.items() if v is None} == set(summary.SETUP_BLANK)     # what setup() leaves None
    claims = dict(made, avg_fps=144.0, low1_fps=120.0, stutters_per_min=0.0, worst_frame_ms=9.0, duration_s=600.0,
                  frames=86400, lag_type="none", headline="Smooth.", top_cause="gpu", frames_source="display",
                  note="after the new driver", steady_fps=150.0, bound="gpu", headroom="Plenty.", recorded_s=600.0)
    folder = tmp_path / "sessions" / "20261031-200000-demoracer"
    folder.mkdir(parents=True)
    (folder / summary.SUMMARY_NAME).write_text(json.dumps(claims), encoding="utf-8")
    back = summary.read(folder)
    assert all(back[k] is None for k in summary.SETUP_BLANK) and back["frames_measured"] is False
    assert back["refresh_hz"] == pytest.approx(synth.REFRESH_HZ) and back["power_plan"] == "Balanced"
    (claimed,) = library.scan(tmp_path / "sessions")
    v = views.compare_view(claimed, newer)
    assert all(n["a"] == "-" and n["better"] is None for n in v["numbers"])
    assert next(c for c in v["conditions"] if c["name"] == "Your note")["a"] == "-"
    rows = {r["name"]: r["value"] for r in views.setup_view(claimed, None)["rows"]}
    assert rows["Refresh rate"] == "144 Hz" and rows["Power plan and mode"] == "Balanced, power mode best performance"
