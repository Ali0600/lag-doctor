"""The small summary of an analysed session, summary.json, written beside its diagnosis at analysis time.

The app's library lists every recorded game from these, so it never loads a capture to draw a tile
(docs/LAUNCHER-PLAN.md, M1). It holds who and when (game, exe, start, tool version, kind) and the numbers the game page
and Compare show (the verdict's figures and the conditions a recording ran under, the game's own files among them),
and the player's note on the recording (watch --note), and what limited its frame rate with how close the other
parts were to theirs (the headroom figures and sentence, DESIGN Headroom), the fans' speeds, the processor's and the
GPU's watts, and what the PC ran: Windows with its update, the BIOS, each GPU's driver, four Windows settings and
NVIDIA's driver settings for the game (pc, which Compare and Results line up).
A session saved before summaries existed has none; the library then reads its folder's name
(lagdoctor/app/library.py). Keys added to the schema later are optional: an older summary reads back with them None.

A setup save (`watch --setup-only`, kind "setup") is a session folder holding only this file: what the PC ran when the
game started (`setup`, the same fields from the inventory alone), with every frame, stat and verdict field None.
"""
from __future__ import annotations

import json
import ntpath
import re
from pathlib import Path
from typing import Any

from lagdoctor import __version__
from lagdoctor.model import Capture, Diagnosis, clean_note
from lagdoctor.report import labels
from lagdoctor.report.charts import number
from lagdoctor.winapi import nvapi

SUMMARY_NAME = "summary.json"
SCHEMA = "lagdoctor.summary/1"
RECORDED_KINDS = ("watch", "analyze")        # a recording, or a saved capture analysed again (analyze): build()'s
SETUP_KIND = "setup"                          # a game's setup saved when it started, with nothing recorded: setup()'s
KINDS = RECORDED_KINDS + (SETUP_KIND,)        # what read() takes
MAX_BYTES = 64 * 1024                 # a summary is a few hundred bytes: anything larger is not one
MAX_TEXT = 300                        # longest text field kept (a game's own window title can be anything)
NUMBERS = ("duration_s", "frames", "avg_fps", "low1_fps", "stutters_per_min", "worst_frame_ms", "refresh_hz")
TEXTS = ("kind", "tool_version", "capture_tool_version", "game", "exe", "exe_name", "started_at", "lag_type",
         "headline", "top_cause", "frames_source", "power_plan", "power_mode", "launcher")
# The measured part (analysis/crop.py), added with M5: duration_s is the length the numbers cover, recorded_s the
# whole recording's, and measured_from_s, measured_to_s and measured_how the part analysed (all None for the whole
# recording). Optional like the rest.
PART_HOW_KEY = "measured_how"
BOOLS = ("frames_measured",)
# What the game's folders held (capture/gamefiles.py), added after the schema's first build: a summary written
# before them has none of these keys, and reads back with each None.
GAME_FILE_KEYS = ("game_exe", "drop_ins", "unreal_config")
NOTE_KEY = "note"                     # the player's note (model.clean_note), added after the folder check: optional too
# What limited the frame rate and how close the other sides were (Diagnosis.stats, DESIGN Headroom), added after the
# note for Compare: optional too, each None in a summary from before them.
HEADROOM_NUMBERS = ("steady_fps", "bound_gpu_ms", "bound_frame_ms", "busiest_thread_pct", "gpu_ceiling_fps",
                    "cpu_ceiling_low_fps", "cpu_ceiling_high_fps", "speedup_low", "speedup_high", "gpu_clock_mhz",
                    "gpu_clock_max_mhz", "gpu_power_w", "gpu_power_limit_w", "gpu_heat_pct")
FAN_NUMBERS = ("fan_cpu_rpm", "fan_gpu_rpm")    # each fan's median speed (attribute.fan_stats), ASUS laptops only
# The processor package's median power (attribute.cpu_power_stats), and the watts the GPU and the processor gave off
# at the heat limit with the fans at full speed, at the GPU's temperature (attribute.heat_watts): added after the fans
WATT_NUMBERS = ("cpu_power_w", "heat_gpu_w", "heat_cpu_w", "heat_temp_c")
CHOICES = {"bound": tuple(labels.BOUND), "next_limit": ("cpu", "gpu", "display", "cpu_or_display"),
           "gpu_held_by": ("heat", "heat or its power brake")}     # attribute.held_by's two answers
HEADROOM_KEY = "headroom"             # the sentence (rules.headroom_text), when a finding carried it
# What the PC ran (docs/ROADMAP.md, "What changed since it ran well"): Windows with its update, the BIOS, each GPU's
# driver and four Windows settings, from the capture's inventory; added after the headroom keys, so None in a summary
# before it.
PC_KEY = "pc"
PC_FLAGS = ("hags", "memory_integrity", "game_mode", "vrr")
# NVIDIA's driver settings that applied to the game (the inventory's nvidia_profile, winapi/nvapi.py): {scope, values:
# {setting: number}}, the game's values, or the global profile's where the game's program was not known (scope
# "global"); None when not read, on a PC without an NVIDIA driver, and in a summary from before it.
NV_SETTINGS_KEY = "nvidia_settings"
NV_SCOPES = ("game", "global")
MAX_GPUS = 8
MAX_FIRMWARE_TEXT = 64
_BUILD = re.compile(r"\d{4,6}\.\d{1,10}")                 # 26200.4321: the build and its update revision
_WINDOWS_VERSION = re.compile(r"[0-9A-Za-z]{2,8}")        # 25H2
_DRIVER = re.compile(r"\d{1,5}(\.\d{1,5}){3}")            # Windows' form of a driver version: 32.0.15.9186
_NV_DRIVER = re.compile(r"\d{2,4}\.\d{1,4}")              # NVIDIA's own: 591.86
# Which build of lag-doctor made the recording (lagdoctor/build.py): its version, how it ran, its commit.
TOOL_KINDS = ("installer", "checkout", "other")
_TOOL_VERSION = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,6}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
CHECKED, NOT_CHECKED, NOT_UNREAL = "checked", "not_checked", "not_unreal"
MAX_LISTED = 30                       # files a list keeps; the rest are counted
SHA_CHARS = 16                        # of a file's SHA-256: enough to tell two copies apart
NO_EXE = labels.NO_EXE


def _text(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    v = "".join(ch if ch.isprintable() else " " for ch in v).strip()
    return v[:MAX_TEXT] or None


def _count(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _choice(key: str, v: Any) -> str | None:
    """A CHOICES field: one of its words, else None (a damaged file's other text is no verdict)."""
    return v if isinstance(v, str) and v in CHOICES[key] else None


def headroom_fields(stats: dict[str, Any]) -> dict[str, Any]:
    """The summary's bound, headroom, fan and watt keys from Diagnosis.stats (or a summary read back), each checked."""
    out: dict[str, Any] = {key: number(stats.get(key)) for key in HEADROOM_NUMBERS + FAN_NUMBERS + WATT_NUMBERS}
    out.update({key: _choice(key, stats.get(key)) for key in CHOICES})
    out[HEADROOM_KEY] = _text(stats.get(HEADROOM_KEY))
    return out


# What a setup save (setup()) holds no value for, since nothing was recorded: every frame, stat and verdict field, the
# measured part, the note and the headroom keys; the refresh rate it keeps. setup() writes each None, and read() reads
# each back as None from a file of kind "setup" whatever it says, so a save never shows a figure or a better side.
SETUP_BLANK = (tuple(k for k in NUMBERS if k != "refresh_hz")
               + ("recorded_s", "measured_from_s", "measured_to_s", PART_HOW_KEY, "lag_type", "headline", "top_cause",
                  "frames_source", NOTE_KEY)
               + tuple(headroom_fields({})))


def _sha(v: Any) -> str | None:
    return v.lower()[:SHA_CHARS] if isinstance(v, str) and len(v) >= SHA_CHARS and all(
        ch in "0123456789abcdefABCDEF" for ch in v) else None


def _not_checked(game: dict, errors: dict, section: str) -> dict[str, Any]:
    why = labels.error_text(errors.get(f"game.{section}"))
    return {"state": NOT_CHECKED, "why": _text(why) or (NO_EXE if not game.get("exe") else None), "files": [],
            "more": 0}


def _listed(files: list, more: int) -> dict[str, Any]:
    """[[name, sha, bytes, modified], ...] of the first MAX_LISTED good entries, and how many more there were."""
    rows = []
    for f in files:
        name = _text(f.get("name")) if isinstance(f, dict) else None
        if name is None:
            continue
        if len(rows) >= MAX_LISTED:
            more += 1
            continue
        rows.append([name, _sha(f.get("sha256")), labels.byte_count(f.get("bytes")), _text(f.get("modified"))])
    return {"state": CHECKED, "why": None, "files": rows, "more": more}


def game_files(inv: dict) -> dict[str, Any]:
    """The summary's game_exe, drop_ins and unreal_config from a capture's inventory; each None when the capture
    is older than the folder check."""
    game = inv.get("game") if isinstance(inv.get("game"), dict) else {}
    errors = inv.get("errors") if isinstance(inv.get("errors"), dict) else {}
    out: dict[str, Any] = dict.fromkeys(GAME_FILE_KEYS)
    if "exe_bytes" in game:
        if labels.byte_count(game.get("exe_bytes")) is None:
            nc = _not_checked(game, errors, "exe_file")
            out["game_exe"] = {"state": NOT_CHECKED, "why": nc["why"], "bytes": None, "modified": None}
        else:
            out["game_exe"] = {"state": CHECKED, "why": None, "bytes": labels.byte_count(game["exe_bytes"]),
                               "modified": _text(game.get("exe_modified"))}
    if "drop_ins" not in game:
        return out
    drop, ue = game.get("drop_ins"), game.get("unreal")
    ue = ue if isinstance(ue, dict) else None
    if isinstance(drop, dict) and isinstance(drop.get("files"), list):
        # An Unreal game's ~mods paks are drop-in files too.
        is_ue = ue is not None and ue.get("found") is True and isinstance(ue.get("mods"), list)
        out["drop_ins"] = _listed(drop["files"] + (ue["mods"] if is_ue else []),
                                  _count(drop.get("more")) + (_count(ue.get("mods_more")) if is_ue else 0))
    else:
        out["drop_ins"] = _not_checked(game, errors, "drop_ins")
    if ue is None or not isinstance(ue.get("config"), list):
        out["unreal_config"] = _not_checked(game, errors, "unreal")
    elif ue.get("found") is not True:
        out["unreal_config"] = {"state": NOT_UNREAL, "why": None, "files": [], "more": 0}
    else:
        out["unreal_config"] = _listed(ue["config"], _count(ue.get("config_more")))
    return out


def _read_files(v: Any, states: tuple[str, ...]) -> dict[str, Any] | None:
    """A drop_ins or unreal_config field as read back: None unless every part has its type."""
    if not isinstance(v, dict) or v.get("state") not in states or not isinstance(v.get("files"), list) \
            or len(v["files"]) > MAX_LISTED:
        return None
    rows = []
    for row in v["files"]:
        if not isinstance(row, list) or len(row) != 4 or _text(row[0]) is None:
            return None
        rows.append([_text(row[0]), _sha(row[1]), labels.byte_count(row[2]), _text(row[3])])
    return {"state": v["state"], "why": _text(v.get("why")), "files": rows, "more": _count(v.get("more"))}


def _read_exe(v: Any) -> dict[str, Any] | None:
    if not isinstance(v, dict) or v.get("state") not in (CHECKED, NOT_CHECKED):
        return None
    return {"state": v["state"], "why": _text(v.get("why")), "bytes": labels.byte_count(v.get("bytes")),
            "modified": _text(v.get("modified"))}


def _shaped(pattern: re.Pattern, v: Any) -> str | None:
    return v if isinstance(v, str) and pattern.fullmatch(v) else None


def _flag(v: Any) -> bool | None:
    return v if isinstance(v, bool) else None


def _nv_settings(v: Any) -> dict[str, Any] | None:
    """The pc's nvidia_settings as kept and as read back: None unless it names its scope and holds its values in a
    dict; each setting nvapi.SETTINGS lists, a 32-bit number or None; any other key is dropped."""
    if not isinstance(v, dict) or v.get("scope") not in NV_SCOPES or not isinstance(v.get("values"), dict):
        return None
    values = v["values"]
    return {"scope": v["scope"], "values": {key: labels.nvidia_number(values.get(key)) for key in nvapi.SETTINGS}}


def _read_pc(v: Any) -> dict[str, Any] | None:
    """The pc field as kept and as read back: each part of its shape or None; the GPUs None unless each names one."""
    if not isinstance(v, dict):
        return None
    gpus: list[dict] | None = None
    if isinstance(v.get("gpus"), list) and len(v["gpus"]) <= MAX_GPUS:
        gpus = []
        for g in v["gpus"]:
            name = _text(g.get("name")) if isinstance(g, dict) else None
            if name is None:
                gpus = None
                break
            gpus.append({"name": name, "driver": _shaped(_DRIVER, g.get("driver")),
                         "date": g.get("date") if labels.day_text(g.get("date")) else None,
                         "nvidia": _shaped(_NV_DRIVER, g.get("nvidia"))})
    bios = _text(v.get("bios"))
    return {"windows": _text(v.get("windows")), "windows_version": _shaped(_WINDOWS_VERSION, v.get("windows_version")),
            "build": _shaped(_BUILD, v.get("build")),
            "bios": bios if bios is not None and len(bios) <= MAX_FIRMWARE_TEXT else None,
            "bios_date": v.get("bios_date") if labels.day_text(v.get("bios_date")) else None,
            "gpus": gpus, **{key: _flag(v.get(key)) for key in PC_FLAGS},
            NV_SETTINGS_KEY: _nv_settings(v.get(NV_SETTINGS_KEY)),
            "tool_version": _shaped(_TOOL_VERSION, v.get("tool_version")),
            "tool_kind": v.get("tool_kind") if v.get("tool_kind") in TOOL_KINDS else None,
            "tool_commit": _shaped(_COMMIT, v.get("tool_commit"))}


def _whole(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _nv_from(profile: dict) -> dict[str, Any] | None:
    """nvidia_settings from the inventory's nvidia_profile: the game's values, or the global profile's when only it
    was read; None unless it was read."""
    settings = profile.get("settings")
    if profile.get("state") != "read" or profile.get("scope") not in NV_SCOPES or not isinstance(settings, dict):
        return None
    side = "game" if profile["scope"] == "game" else "global"
    return {"scope": profile["scope"],
            "values": {key: s.get(side) for key, s in settings.items() if isinstance(s, dict)}}


def pc_facts(inv: dict) -> dict[str, Any]:
    """The summary's pc field from a capture's inventory: what an older capture did not record is None (its adapters
    without a driver, its Windows without the update revision, no BIOS)."""
    def part(key: str) -> dict:
        return inv.get(key) if isinstance(inv.get(key), dict) else {}

    os_, bios, settings, nvidia = part("os"), part("bios"), part("settings"), part("nvidia")
    tool = part("lagdoctor")
    build, ubr = _whole(os_.get("build")), _whole(os_.get("ubr"))
    adapters = inv.get("adapters")
    gpus = None
    # Windows' GPU scheduling setting, which each GPU able to run it follows: on when any GPU runs it, off when every GPU
    # listed says it does not. settings.hags is the game's GPU's alone, which moves with the game's GPU.
    each = [a.get("hags") for a in adapters if isinstance(a, dict)] if isinstance(adapters, list) else []
    hags = True if any(h is True for h in each) else False if each and all(h is False for h in each) else None
    if isinstance(adapters, list):
        # NVML names the one NVIDIA driver a PC runs, for every NVIDIA GPU in it.
        gpus = [{"name": a.get("name"), "driver": a.get("driver_version"), "date": a.get("driver_date"),
                 "nvidia": nvidia.get("driver") if a.get("vendor") == "nvidia" else None}
                for a in adapters if isinstance(a, dict) and _text(a.get("name"))][:MAX_GPUS]
    return _read_pc({"windows": os_.get("name"), "windows_version": os_.get("version"),
                     "build": f"{build}.{ubr}" if build is not None and ubr is not None else None,
                     "bios": bios.get("version"), "bios_date": bios.get("date"), "gpus": gpus,
                     **{key: settings.get(key) for key in PC_FLAGS}, "hags": hags,
                     NV_SETTINGS_KEY: _nv_from(part("nvidia_profile")),
                     "tool_version": tool.get("version"), "tool_kind": tool.get("kind"),
                     "tool_commit": tool.get("commit")})


def _read_part(data: dict) -> dict[str, Any]:
    """recorded_s and the measured part as read back: the part's three keys all None unless they make a part of the
    recording (labels.measured_part's check), so a damaged file never shows a part that cannot be."""
    rec = number(data.get("recorded_s"))
    part = labels.measured_part({"span": {"from_s": data.get("measured_from_s"), "to_s": data.get("measured_to_s"),
                                          "recorded_s": rec, "how": data.get(PART_HOW_KEY)}})
    return {"recorded_s": rec, "measured_from_s": part["from_s"] if part else None,
            "measured_to_s": part["to_s"] if part else None, PART_HOW_KEY: part["how"] if part else None}


def build(d: Diagnosis, cap: Capture, kind: str) -> dict[str, Any]:
    """The summary of one analysed capture. `kind` is "watch" (a recording) or "analyze"; a setup save's is setup()'s."""
    if kind not in RECORDED_KINDS:
        raise ValueError(f"unknown session kind {kind!r}")
    target = cap.target if isinstance(cap.target, dict) else {}
    stats = d.stats if isinstance(d.stats, dict) else {}
    inv = cap.inventory if isinstance(cap.inventory, dict) else {}
    power = inv.get("power") if isinstance(inv.get("power"), dict) else {}
    game = inv.get("game") if isinstance(inv.get("game"), dict) else {}
    exe = _text(target.get("exe"))
    frames_src = cap.sources.get("frames") if isinstance(cap.sources, dict) else None
    top = d.findings[0] if d.findings else None
    part = labels.measured_part(stats)          # `cap` is the whole recording; the diagnosis may cover a part of it
    out: dict[str, Any] = {
        "schema": SCHEMA,
        "kind": kind,
        "tool_version": __version__,
        "capture_tool_version": _text(cap.tool_version),
        "game": _text(labels.game_name(target)),
        "exe": exe,
        "exe_name": _text(target.get("name")) or (_text(ntpath.basename(exe)) if exe else None),
        "started_at": _text(cap.started_at),
        "duration_s": number(part["to_s"] - part["from_s"]) if part else number(cap.duration_s),
        "recorded_s": number(cap.duration_s),
        "measured_from_s": part["from_s"] if part else None,
        "measured_to_s": part["to_s"] if part else None,
        PART_HOW_KEY: part["how"] if part else None,
        "lag_type": _text(d.lag_type),
        "headline": _text(d.headline),
        "frames": number(stats.get("frames")),
        "avg_fps": number(stats.get("avg_fps")),
        "low1_fps": number(stats.get("low1_fps")),
        "stutters_per_min": number(stats.get("stutters_per_min")),
        "worst_frame_ms": number(stats.get("worst_frame_ms")),
        "top_cause": _text(top.cause) if top else None,
        "frames_source": _text(stats.get("frames_source")),
        # A part's frame timing is the diagnosis's to say: PresentMon may have recorded only outside it.
        "frames_measured": (str((d.measured if isinstance(d.measured, dict) else {}).get("frames", "")).startswith(
                                ("ok", "partial")) if part else
                            getattr(frames_src, "state", None) in ("ok", "partial")),
        "refresh_hz": number(stats.get("refresh_hz")),
        "power_plan": _text(power.get("scheme_name")),
        "power_mode": _text(labels.power_mode(power)),
        "launcher": _text(game.get("launcher")),
        **game_files(inv),
        NOTE_KEY: clean_note(cap.note),
        **headroom_fields(stats),
        PC_KEY: pc_facts(inv),
    }
    return out


def setup(cap: Capture) -> dict[str, Any]:
    """The summary of a setup save (watch --setup-only): build()'s fields, read from the capture's target and inventory
    alone (it holds no table), with the refresh rate of the game's own screen (frames.refresh_hz, which needs only the
    inventory's displays and the target's monitor), and every frame, stat and verdict field None."""
    from lagdoctor.analysis.frames import refresh_hz
    target = cap.target if isinstance(cap.target, dict) else {}
    inv = cap.inventory if isinstance(cap.inventory, dict) else {}
    power = inv.get("power") if isinstance(inv.get("power"), dict) else {}
    game = inv.get("game") if isinstance(inv.get("game"), dict) else {}
    exe = _text(target.get("exe"))
    return {
        "schema": SCHEMA,
        "kind": SETUP_KIND,
        "tool_version": __version__,
        "capture_tool_version": _text(cap.tool_version),
        "game": _text(labels.game_name(target)),
        "exe": exe,
        "exe_name": _text(target.get("name")) or (_text(ntpath.basename(exe)) if exe else None),
        "started_at": _text(cap.started_at),
        **dict.fromkeys(SETUP_BLANK),
        "frames_measured": False,
        "refresh_hz": number(refresh_hz(cap)),
        "power_plan": _text(power.get("scheme_name")),
        "power_mode": _text(labels.power_mode(power)),
        "launcher": _text(game.get("launcher")),
        **game_files(inv),
        PC_KEY: pc_facts(inv),
    }


def read(folder: Path) -> dict[str, Any] | None:
    """The summary in `folder`, every field checked (one of the wrong type reads as None), or None when there is
    none, it is too large, or it is not a summary of this schema."""
    path = Path(folder) / SUMMARY_NAME
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or data.get("kind") not in KINDS:
        return None
    out: dict[str, Any] = {"schema": SCHEMA}
    for key in TEXTS:
        out[key] = _text(data.get(key))
    for key in NUMBERS:
        out[key] = number(data.get(key))
    for key in BOOLS:
        out[key] = data.get(key) if isinstance(data.get(key), bool) else None
    out.update(_read_part(data))
    out["game_exe"] = _read_exe(data.get("game_exe"))
    out["drop_ins"] = _read_files(data.get("drop_ins"), (CHECKED, NOT_CHECKED))
    out["unreal_config"] = _read_files(data.get("unreal_config"), (CHECKED, NOT_CHECKED, NOT_UNREAL))
    out[NOTE_KEY] = clean_note(data.get(NOTE_KEY))
    out.update(headroom_fields(data))
    out[PC_KEY] = _read_pc(data.get(PC_KEY))
    if out["kind"] == SETUP_KIND:          # nothing recorded: whatever its file says, no figure or verdict
        out.update(dict.fromkeys(SETUP_BLANK))
    return out
