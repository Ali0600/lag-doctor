"""Session rules and scoring: what the whole capture says about each cause of lag.

DESIGN.md "Session rules" and "Scoring" (LC 4, 5; NE 2, 7). Each Rule is a pure function fn(cap, ctx) that
collects evidence items, each in one evidence family and weighted by LC 5.1's points, and hands them to the
scorer. The scorer returns a Finding (with a confidence), a Cleared entry (what was measured that rules the
cause out), an Unchecked entry (why it could not be checked), or None when the measurements said nothing
either way ("evidence or silence", DESIGN principle 2). run_rules() checks each rule's sources first and
holds side-specific findings to the bound verdict's gate (LC 5.1).

Constants cite their research section: LC = docs/research/lag-causes.md, NE = network-and-etw.md,
WT = windows-telemetry.md, PM = presentmon.md. Thresholds tagged [inferred] there are defaults to tune.

A capture can come from disk, so every value read here is checked (a non-number counts as missing), and
nothing taken from the capture (process names, adapter names, paths) is trusted beyond being text.
"""
from __future__ import annotations

import bisect
import math
import ntpath
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from lagdoctor.analysis import attribute, crop
from lagdoctor.analysis import events as ev_mod
from lagdoctor.analysis import frames as fa
from lagdoctor.analysis import stats as st
from lagdoctor.model import F, G, N, S, Capture, Evidence, Finding, FixSuggestion, LagEvent
from lagdoctor.report import labels

# ---- scoring (LC 5.1, 5.3) -----------------------------------------------------------------------
W_STATIC = 1.0               # LC 5.1: a static setting that makes a cause more likely
W_STEADY = 2.0               # LC 5.1: a steady-state metric past its threshold
W_EVENT_STRONG = 3.0         # LC 5.1, 5.2: an event-linked signal with lift >= 4
W_DIRECT = 4.0               # LC 5.1: a direct readout of the cause
STATIC_CAP = 2.0             # LC 5.1: static configuration adds at most +2 (so it never makes "likely" alone)
LIKELY_S = 4.0               # LC 5.3: Likely needs S >= 4 ...
LIKELY_COVERAGE = 0.6        # LC 5.3: ... the key family supporting, and coverage >= 0.6
POSSIBLE_S = 2.0             # LC 5.3: Possible: 2 <= S < 4
CLEARED_S = -2.0             # LC 5.3: Checked, fine: S <= -2 ...
CLEARED_COVERAGE = 0.6       # LC 5.3: ... and coverage >= 0.6
MIN_COVERAGE = 0.5           # LC 5.3: Not enough data below coverage 0.5
CONTRA_WEIGHT = 2.0          # LC 5.2: an event-linked "contradicts" weighs 2
HALF = 0.5                   # LC 5.2: marks stand in for frame events at half weight

# Side-specific causes need a bound verdict on their side (LC 5.1; DESIGN, Session rules). "gpu_event" is for
# a GPU-side stutter cause: the stutter's own frame split already chose its side (attribute.py), but no
# GPU-side cause is reported while one CPU thread or every core limits the game.
GATES = {
    "gpu": frozenset({"gpu", "mixed"}),
    "cpu": frozenset({"cpu_main", "cpu_all", "mixed", "unknown"}),
    "gpu_event": frozenset({"gpu", "mixed", "capped", "vsync", "waiting", "unknown"}),
}

# ---- limits (LC 3.1, 3.4, 4.1, 4.4, 4.14) --------------------------------------------------------
LIMIT_FPS_FRAC = 0.90        # [inferred, LC 4.14's 0.9 x refresh]: at or above it the display sets the pace,
                             # so a GPU or CPU limit costs nothing the player sees
ENGINE_BUSY_PCT = 90.0       # LC 4.1: the game's 3D engine >= 90 % on its render adapter
ENGINE_IDLE_PCT = 50.0       # [inferred] a 3D engine under half busy cannot be the limit
ENGINE_PROBABLE_PCT = fa.ENGINE_GPU_PCT   # LC 3.4: no frame timing -> 3D engine >= 95 % = "GPU-limited (probable)"
NV_UTIL_PCT = 95.0           # LC 4.1: utilization.gpu >= 95 %
THREAD_WAITING = 0.60        # LC 3.2: "Neither" (waiting) needs the busiest thread below 0.6 of a CPU; from here to
                             # frames.THREAD_BOUND (0.85) is a grey zone where the CPU is not ruled out (A6)
OTHER_GPU_PCT = fa.SHARED_GPU_PCT             # LC 4.6, 10 row 4.6: another process on the game adapter's engine >= 10 %
# [measured 2026-11-30, this laptop] with "Record what happened" on, Game Bar's service held the game GPU's VideoEncode
# engine at 6-27 % (1 s means) for as long as the game ran; Windows itself (System) read 0.01 % in single samples,
# only as a recording started or stopped, which a 1 s mean keeps under this. Video encoding by another program counts
# from here (sysmon.ENCODE_LIST_PCT lists every one that does)
ENCODE_PCT = 0.5
ENCODE_SHARE = 0.1            # [inferred] encoding in this share of the part or more is steady recording, not a moment
ENCODERS_SHOWN = 3            # besides the program that encoded most, the others a finding names
GAME_BAR_SERVICE = "bcastdvruserservice"     # "GameDVR and Broadcast User Service", a per-user service whose running
                                             # instance is BcastDVRUserService_<suffix> [measured: this PC's SCM]
_SETTINGS = object()          # _game_dvr_measured's "the encoder cannot tell: let the settings decide"
# ---- headroom (frames.headroom; DESIGN, Headroom) -------------------------------------------------
HEADROOM_CAUSES = ("gpu_limit", "cpu_limit")  # the findings whose evidence carries the headroom sentence
POWER_AT_LIMIT = 0.95        # [inferred] a GPU drawing 95 % of its power limit or more draws at it
STEP_ON_FRAC = 0.01          # [inferred] a frame rate within 1 % of a screen's even step is on that step
# ---- throttling (LC 4.2, 4.5, 10) ----------------------------------------------------------------
NV_THROTTLE_PCT = attribute.NV_THROTTLE_PCT   # LC 10 (4.2): held down by heat or power >= 30 % of the time
CPU_LIMIT_SHARE = attribute.LIMIT_SHARE       # LC 4.5: % Performance Limit < 100 on >= 25 % of samples
CPU_PERF_DROP = attribute.PERF_DROP_FRAC      # LC 4.5: % Processor Performance >= 20 % below the start
CPU_BUSY_FOR_THROTTLE = 0.70  # LC 4.5: throttling matters when the game is CPU-bound or near it (thread >= 0.7)
PERF_BASE_S = 120.0          # LC 4.5: "the run's first two minutes"
PERF_MIN_SAMPLES = 8         # [inferred] fewer samples on either side of the comparison say nothing
CPU_SLOW_PCT = 100.0 * (1.0 - CPU_PERF_DROP)   # [inferred, LC 4.5's 20 % drop measured against the base clock]: a
                             # median % Processor Performance at or below 80 % of base ran below full speed most of the
                             # time. The first real capture: median 70 % for 14 minutes in a quiet mode Windows
                             # reported no limit for (% Performance Limit 100 throughout)
# ---- memory (LC 4.3, 4.7) ------------------------------------------------------------------------
VRAM_FULL_FRAC = attribute.VRAM_FULL_FRAC     # LC 4.3: dedicated VRAM >= 90 % of its size
SHARED_SPILL_MB = 512.0      # LC 4.3: the game's shared GPU memory > 512 MiB ...
SHARED_RISE_MB_PER_MIN = 256.0   # LC 4.3: ... or rising >= 256 MiB per minute
RAM_WARN_FRAC = attribute.RAM_LOW_FRAC        # LC 4.7 (PAL, S30): available < 10 % of RAM is a warning
RAM_CRIT_FRAC = 0.05         # LC 4.7 (PAL, S30): < 5 % is critical ...
RAM_CRIT_MB = attribute.RAM_LOW_MB            # LC 4.7 (PAL, S30): ... as is < 64 MB
FAULTS_WARN_PS = attribute.FAULTS_RISE_PS     # LC 4.7 (PAL, S30): Pages Input/sec > 1000 is a warning
COMMIT_WARN_PCT = 80.0       # LC 4.7 (PAL, S30): % Committed Bytes In Use > 80 % warning ...
COMMIT_CRIT_PCT = 90.0       # LC 4.7 (PAL, S30): ... > 90 % critical
DISK_READ_WARN_MS = attribute.DISK_READ_MS    # LC 4.8 (PAL, S30): Avg. Disk sec/Read > 15 ms is a warning
# ---- display and pacing (LC 2.4, 3.3, 4.13, 4.14; DESIGN) ----------------------------------------
REFRESH_SLACK_HZ = 1.0       # [inferred] 143.98 Hz on a "144 Hz" mode is the maximum, not below it
JUDDER_SHARE = 0.10          # LC 2.4: VSync judder = median D one period and >= 10 % of intervals at 2 periods
QUANTISED_PCT = 100.0 * fa.VSYNC_SHARE        # LC 3.3: >= 90 % of displayed intervals on whole refresh periods
CAP_FRAC = 0.90              # LC 4.14: a cap at C < 0.9 x refresh is misconfigured ...
CAP_R_MAX = 0.70             # LC 4.14: ... when r < 0.7 (the GPU has room to go faster)
UNEVEN_SHARE = 0.10          # DESIGN: uneven pacing covers >= 10 % of the capture
UNEVEN_PRESENT_PCT = 100.0 * ev_mod.PACING_SHARE   # LC 2.4's "> 10 % of swings >= 4 ms", on the game's presents
EVEN_FIT = 0.02              # [inferred] a refresh rate shows a game evenly where rate / k, k whole, is within 2 % of
                             # its frame rate: about 59 FPS holds two refreshes at 120 Hz, under 4 % of frames three
DROPPED_PCT = 100.0 * JUDDER_SHARE   # [inferred, LC 2.4's 10 % judder share] frames never shown while the game
                             # presents faster than a fixed refresh: dropped-frame judder (A11)
# ---- background, focus, disk, shaders (DESIGN; LC 4.6, 4.8, 4.9, 4.19) ---------------------------
HOG_MIN_CPU_PCT = 25.0       # DESIGN: non-game processes summing >= 25 % of one CPU across the lag events
UNFOCUSED_SHARE = 0.10       # [inferred] not the foreground window for >= 10 % of the capture
NOT_FOCUSED_DROP = 0.10      # [inferred] behind another window the game made frames >= 10 % slower than with its own
                             # window in front: a cost, not noise (its CPU use that much lower is no cost by itself)
NOT_FOCUSED_MIN_FRAMES = 100 # [inferred] a side (behind, in front) is compared from 100 frames ...
NOT_FOCUSED_MIN_S = 2.0      # [inferred] ... and 2 s (eight sampler ticks for the CPU) of it
SIDE_SHARE = 0.70            # [inferred] the CPU side was slow in >= 70 % of a cause's events
EARLY_FRACTION = 1.0 / 3.0   # LC 4.9: shader stutter bunches up early ("first minutes") ...
EARLY_SHARE = 0.60           # [inferred] ... here: >= 60 % of the game's own stutters in the first third
MIN_EVENTS = attribute.LIFT_MIN_EVENTS        # LC 2.6, 5.2: a stutter cause needs >= 5 events
# ---- network (NE 2.2, 2.3, 3.3, 3.5, 7) ----------------------------------------------------------
INET_NOTICEABLE_MS = 60.0    # NE 2.2: internet / server RTT p50 >= 60 ms is noticeable ...
INET_BAD_MS = 100.0          # NE 2.2: ... > 100 ms is bad
GW_BAD_P95_MS = 30.0         # NE 2.2: gateway RTT on Wi-Fi p95 > 30 ms is bad ...
GW_GOOD_P95_MS = 10.0        # NE 2.2: ... < 10 ms is good
GW_LOCAL_MS = 10.0           # [inferred] a router median above this means the delay starts on the local hop
RSSI_WEAK_DBM = -70.0        # NE 7 row 2: RSSI < -70 dBm is a weak signal
BLOAT_UTIL = 0.70            # NE 2.3: loaded = throughput >= 70-80 % of capacity
BLOAT_IDLE_UTIL = 0.20       # NE 2.3: the idle baseline is taken while throughput < 20 %
BLOAT_RISE_MS = 30.0         # NE 2.3: anchor RTT p50 - idle baseline >= 30 ms
BLOAT_MIN_BPS = 1e6          # [inferred] a peak under 1 MB/s (8 Mbit/s) never loaded a broadband link
BLOAT_MIN_ROWS = 4           # [inferred] loaded and idle rounds each needed to compare
SCAN_BEFORE_S = 3.0          # NE 3.5, 7 row 1 (corrected window): a scan's cost shows in [-3 s, +1 s] ...
SCAN_AFTER_S = 1.0
SCAN_SPIKE_MS = 20.0         # [inferred] ... as a router ping >= 20 ms above (and >= 2x) its normal level
SCAN_ALIGNED_MIN = 3         # NE 7 row 1: high when >= 3 aligned spikes
ROAM_SPIKE_S = 3.0           # [inferred] a ping spike this close to an access-point change goes with it
SERVER_GAPS_MIN = 3          # [inferred] repeated gaps, not one, point at the server or its route
SERVER_COVER = 0.5           # [inferred] "the server's packets kept arriving" needs them seen over most of the capture
SERVER_GAP_KINDS = ("delay", "loss")   # NE 4.6, DESIGN net_flows: the server's packets late (a burst after), or lost
TALKER_MIN_BPS = 1e6         # [inferred] a non-game process moving >= 1 MB/s on average is a bandwidth user
NIC_MIN_ROWS = 10            # [inferred] probe rounds with the adapter's byte counters read, to clear a bandwidth hog
DOWNLOAD_NEAR_S = 5.0        # [inferred] pings this close to a logged download rate count as "during" it

OK_STATES = ("ok", "partial")
BALANCED_GUID = "381b4222-f694-41f0-9685-ff5bb260df2e"   # WT 7.1: GUID_TYPICAL_POWER_SAVINGS (Balanced)
QUIET_PLAN_WORDS = ("silent", "quiet", "power saver", "battery saver", "eco", "whisper")   # [inferred] whole words
PERFORMANCE_PLAN_WORDS = ("performance", "turbo")        # [inferred] plans worth switching to; whole words
# A plan's processor settings (inventory power.plan, winapi/power.PLAN_SETTINGS). An ASUS plan named "Silent" here
# set the CPU exactly as Balanced does (powercfg, 2026-11-05), so a plan is judged by these when they were read.
PLAN_FULL_CPU = 100          # maximum processor state, %
PLAN_BOOST_OFF = 0           # PERFBOOSTMODE 0 = Disabled
PLAN_COOLING_PASSIVE = 0     # SYSCOOLPOL 0 = Passive: slow the CPU before speeding up the fans (Windows' battery default)
LOW_POWER_MODES = ("battery_saver", "better_battery")    # LC 4.12: effective mode 0 / 1
PLAN_KINDS = frozenset({"plan_cpu", "plan_cooling", "plan_name"})   # _power_problems' kinds a plan switch fixes
EFFECTIVE_MODES_MASKING = ("game_mode", "mixed_reality")   # Windows' effective mode while a game or headset has the PC
BOTH_READS = ", read when the recording started and again when it stopped"   # power_plan: inventory power and power_end
HARD_DISK = "HDD"            # DESIGN inventory game.media (WT 9.5)
SOLID_STATE = "SSD"
# Values that end up in a fix's params come from the capture file, so they are checked for shape first.
DEVICE_RE = re.compile(r"\\\\\.\\DISPLAY\d{1,3}")                  # DESIGN refresh_rate: "\\.\DISPLAY1"
GUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
EXE_MAX_CHARS = 1024         # [inferred] longer than any real install path, short enough to bound
MONITOR_MAX_CHARS = 127      # DESIGN refresh_rate: a monitorDevicePath is WCHAR[128]; fixes/refresh_rate checks the same

_num = fa._num


def _monitor_path(value: Any) -> bool:
    """Whether a display's "monitor" has the shape the refresh-rate fix takes (fixes/refresh_rate._monitor)."""
    return isinstance(value, str) and 0 < len(value) <= MONITOR_MAX_CHARS and value.isprintable()


# ------------------------------------------------------------------------------- results ---

@dataclass
class Cleared:
    """A cause that was checked and ruled out, with what was measured. `firm`: a reason that stands even where
    the capture holds the cause open (_holds_open), e.g. the frame rate already reaching the display."""

    cause: str
    text: str
    firm: bool = False


@dataclass
class Unchecked:
    """A cause that could not be checked, with why."""

    cause: str
    text: str


@dataclass
class Rule:
    """DESIGN's rule record. `family` is the key family (LC 10); `alt` families may stand in for it, but only
    to support a cause (LC 4.1: "probable" from utilisation alone). `needs` are sources that must all have been
    measured ("a|b": either one); `gate` names the bound-verdict gate a Finding must pass."""

    cause: str
    family: str
    needs: tuple[str, ...]
    gate: str | None
    fn: Callable[[Capture, dict], Any]
    category: str = "setup"
    alt: tuple[str, ...] = ()


@dataclass
class _Item:
    family: str
    weight: float
    sign: int                 # +1 supports, -1 contradicts, 0 measured and neutral
    text: str
    value: float | None = None
    unit: str = ""
    threshold: float | None = None


# ------------------------------------------------------------------------- the capture ---

def _fin(v: Any) -> float | None:
    """A finite number within attribute.MAX_COUNT, else None: a corrupt 1e308 is missing, never evidence (A15)."""
    n = _num(v)
    return float(n) if n is not None and abs(n) <= attribute.MAX_COUNT else None


def _text(v: Any, limit: int = 200) -> str | None:
    """A string from the capture, cut to a sane length; None when it is not a non-empty string."""
    if not isinstance(v, str) or not v.strip():
        return None
    s = "".join(ch for ch in v.strip() if ch.isprintable())
    return s[:limit] or None


def _dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def no_frames_why(stats: dict) -> str:
    """Why frame timing that ran judged no frame: the rules and the Not measured list (diagnose.measured) say the same.
    Frames behind another window are left out (frames.HIDDEN), so a capture taken that way has frames yet none judged;
    a measured part (stats["span"], analysis/crop.py) says so of itself, never of the whole recording."""
    if (_fin(stats.get("hidden_s")) or 0.0) > 0:
        noun = "measured part" if isinstance(stats.get("span"), dict) else "capture"
        return (f"every frame of the {noun} came while another window was in front, and Windows showed almost none of "
                "them")
    return "PresentMon ran but recorded no frames from the game"


class _Env:
    """What every rule reads, derived once per capture."""

    def __init__(self, cap: Capture, ctx: dict) -> None:
        ctx = ctx if isinstance(ctx, dict) else {}
        self.cap = cap
        self.fr = _dict(ctx.get("frames"))
        self.stats = _dict(ctx.get("stats"))
        self.bound = _dict(ctx.get("bound"))
        self.events = [e for e in ctx.get("events") or [] if isinstance(e, LagEvent)]
        self.causes = _dict(ctx.get("event_causes"))
        v = self.bound.get("verdict")
        self.verdict = v if isinstance(v, str) and v else "unknown"
        self.inv = _dict(cap.inventory)
        self.target = _dict(cap.target)
        self.sources = cap.sources if isinstance(cap.sources, dict) else {}
        self.attributed = [e for e in self.events if e.kind in attribute.ATTRIBUTED_KINDS]
        # item 11: the events attribution judged, the user's marks when they stood in for the frames (half weight)
        self.half = any(isinstance(v, dict) and v.get("half_weight") for v in self.causes.values())
        self.judged = [e for e in self.events if e.kind == "mark"] if self.half and not self.attributed \
            else self.attributed
        self.tick_spans = fa.not_steady_spans(self.events, self.fr, pad=fa.TICK_PAD_S)   # what bound() leaves out too
        dur = fa._bounded(cap.duration_s)
        self.duration = float(dur) if dur is not None and dur > 0 else None
        # A capture cut to the measured part (analysis/crop.py) keeps the recording's own times: a rule that counts
        # from the start counts from `start`, and its words name `part`, never the whole recording.
        span = getattr(cap, "span", None)
        start = fa._bounded(span.get("from_s")) if isinstance(span, dict) else None
        self.start = float(start) if start is not None else 0.0
        self.cropped = isinstance(span, dict)
        self.part_noun = "measured part" if self.cropped else "capture"
        self.part = "the " + self.part_noun
        self.memo: dict[str, Any] = {}         # values more than one rule reads, worked out once
        self.refresh = fa.refresh_hz(cap)
        self.display = fa.game_display(cap)
        self.adapters = [a for a in self.inv.get("adapters") or [] if isinstance(a, dict) and a.get("software") is not True]
        self.game_adapter = self.adapter(self.target.get("adapter_luid"))
        self.power = _dict(self.inv.get("power"))
        # The same settings read again as the recording stopped; None in a capture saved before that read existed, or
        # where it failed outright (a section it could not read is None inside it, as at the start).
        end = self.inv.get("power_end")
        self.power_end = end if isinstance(end, dict) and end else None
        # The inventory's "laptop" (power.battery_present): True with a system battery, False for a PC without one (a
        # desktop), None when unknown. Advice meant for a laptop says so only for True; None words fit both kinds.
        laptop = self.inv.get("laptop")
        self.laptop = laptop if isinstance(laptop, bool) else None
        self.settings = _dict(self.inv.get("settings"))
        self.game = _dict(self.inv.get("game"))
        self.offline = ev_mod.game_offline(cap)       # the game received nothing over the network (events.py)

    # sources ------------------------------------------------------------------------------
    def _rows(self, name: str) -> int:
        table = {"frames": self.fr, "system": self.cap.system, "gpu": self.cap.gpu, "network": self.cap.network,
                 "fans": self.cap.fans}
        if name == "frames":
            n = _num(self.stats.get("frames"))
            return int(n) if n is not None else 0
        if name in table:
            return len(fa._col(table[name], "t"))
        return 1

    def measured(self, name: str) -> bool:
        s = self.sources.get(name)
        return s is not None and getattr(s, "state", None) in OK_STATES and self._rows(name) > 0

    def why(self, name: str) -> str:
        s = self.sources.get(name)
        if s is None:
            return "not recorded in this capture"
        if getattr(s, "state", None) in OK_STATES:
            return "it ran but recorded nothing" if name != "frames" else no_frames_why(self.stats)
        return _text(getattr(s, "detail", None), 300) or str(getattr(s, "state", "not measured"))

    def need(self, name: str) -> str:
        # the source's own reason is in the Not measured list, once; one that recorded only outside a measured part
        # (analysis/crop.py) did record, so it is never said to have been "not recorded"
        detail = getattr(self.sources.get(name), "detail", None)
        return labels.needs_source(name, in_part=self.cropped and detail == crop.EMPTY_IN_SPAN)

    @property
    def frames_measured(self) -> bool:
        return self.measured("frames")

    # columns ------------------------------------------------------------------------------
    def sys_rows(self, column: str) -> list[tuple[float, float]]:
        t, v = fa._col(self.cap.system, S.T), fa._col(self.cap.system, column)
        out = [(float(a), float(b)) for a, b in ((fa._bounded(ti), attribute.read(column, fa._at(v, i)))
                                                 for i, ti in enumerate(t))
               if a is not None and b is not None]
        out.sort(key=lambda p: p[0])
        return out

    def sys(self, column: str) -> list[float]:
        return [v for _, v in self.sys_rows(column)]

    def steady(self, column: str) -> list[float]:
        """1 s means of a 4 Hz column, leaving out windows that touch a stutter or FPS drop."""
        return fa._window_means(self.cap, column, self.tick_spans)

    def gpu(self, column: str) -> list[float]:
        t, v = fa._col(self.cap.gpu, G.T), fa._col(self.cap.gpu, column)
        return [x for x in (attribute.read(column, fa._at(v, i)) for i, ti in enumerate(t)
                            if fa._bounded(ti) is not None) if x is not None]

    def gpu_text(self, column: str) -> list[str]:
        return [x for x in fa._col(self.cap.gpu, column) if isinstance(x, str)]

    def net(self, column: str) -> list[tuple[float, float | None]]:
        """An RTT column: events.py's reading, where a value <= 0 is a lost or unsent probe (None)."""
        return ev_mod._net_rows(self.cap, column)

    def net_values(self, column: str) -> list[float]:
        return [v for _, v in self.net(column) if v is not None]

    def net_readings(self, column: str) -> list[float]:
        """Every sane value of an N column whose readings can be zero or negative (RSSI in dBm, quality)."""
        t, v = fa._col(self.cap.network, N.T), fa._col(self.cap.network, column)
        return [x for x in (attribute.read(column, fa._at(v, i)) for i, ti in enumerate(t)
                            if fa._bounded(ti) is not None) if x is not None]

    # inventory ----------------------------------------------------------------------------
    def adapter(self, luid: Any) -> dict | None:
        if not isinstance(luid, str):
            return None
        return next((a for a in self.adapters if isinstance(a.get("luid"), str) and a["luid"].lower() == luid.lower()), None)

    @property
    def avg_fps(self) -> float | None:
        return _fin(self.stats.get("avg_fps"))

    def flows(self) -> dict:
        return _dict(self.cap.net_flows)

    def on_wifi(self) -> bool | None:
        kind = _dict(self.inv.get("network")).get("kind")
        if kind == "wifi":
            return True
        if kind in ("ethernet", "other"):
            return False
        if self.net_readings(N.WIFI_RSSI_DBM) or self.net_readings(N.WIFI_SIGNAL_PCT):
            return True
        return None


def _env(cap: Capture, ctx: dict) -> _Env:
    """The derived view, cached in ctx so the rules of one run_rules() call share it."""
    if isinstance(ctx, dict):
        env = ctx.get("_env")
        if isinstance(env, _Env) and env.cap is cap:
            return env
        env = _Env(cap, ctx)
        ctx["_env"] = env
        return env
    return _Env(cap, {})


def _is_integrated(a: dict | None) -> bool:
    return isinstance(a, dict) and (a.get("integrated") is True or a.get("hybrid") == "integrated")


def _is_discrete(a: dict | None) -> bool:
    return isinstance(a, dict) and a.get("software") is not True and (a.get("integrated") is False
                                                                      or a.get("hybrid") == "discrete")


def _name(a: dict | None, fallback: str = "a GPU") -> str:
    return _text(a.get("name"), 80) if isinstance(a, dict) and _text(a.get("name"), 80) else fallback


def _exe_path(v: Any) -> str | None:
    """The game's exe as a fix may use it: an absolute Windows path to an .exe, printable, no '..' parts."""
    if not isinstance(v, str) or not v or len(v) > EXE_MAX_CHARS or not v.isprintable():
        return None
    if not ntpath.isabs(v) or not v.lower().endswith(".exe") or ".." in re.split(r"[\\/]", v):
        return None
    return v


def _union_s(spans: Iterable[tuple[float, float]]) -> float:
    total, end = 0.0, -math.inf
    for a, b in sorted(spans):
        if b <= end:
            continue
        total += b - max(a, end)
        end = b
    return total


# --------------------------------------------------------------------------------- scoring ---

class _Case:
    """One rule's evidence for one capture, and LC 5's verdict on it."""

    def __init__(self, cap: Capture, ctx: dict, cause: str) -> None:
        self.env = _env(cap, ctx)
        self.cause = cause
        self.rule = RULE_BY_CAUSE[cause]
        # the key family: the rule's, unless a rule that reads its cause directly on some captures names another for
        # those (game_dvr: "gpu_engine" where the capture recorded video encoding)
        self.family = self.rule.family
        self.items: list[_Item] = []
        self.missing: dict[str, tuple[float, str]] = {}

    def support(self, family: str, weight: float, text: str, value: float | None = None, unit: str = "",
                threshold: float | None = None) -> None:
        self.items.append(_Item(family, weight, +1, text, value, unit, threshold))

    def against(self, family: str, weight: float, text: str, value: float | None = None, unit: str = "",
                threshold: float | None = None) -> None:
        self.items.append(_Item(family, weight, -1, text, value, unit, threshold))

    def neutral(self, family: str, text: str, value: float | None = None, unit: str = "",
                threshold: float | None = None, weight: float = W_STEADY) -> None:
        self.items.append(_Item(family, weight, 0, text, value, unit, threshold))

    def lack(self, family: str, weight: float, why: str) -> None:
        """A family this rule would have used but that was not measured (it lowers coverage)."""
        if family not in self.missing:
            self.missing[family] = (weight, why)

    def score(self) -> tuple[float, float, dict[str, list[_Item]]]:
        """(S, coverage C, items by family): per family only the strongest supporting and the strongest
        contradicting item count, static support is capped at +2 (LC 5.1, 5.3)."""
        fams: dict[str, list[_Item]] = {}
        for it in self.items:
            fams.setdefault(it.family, []).append(it)
        s = 0.0
        for fam, its in fams.items():
            sup = max((i.weight for i in its if i.sign > 0), default=0.0)
            con = max((i.weight for i in its if i.sign < 0), default=0.0)
            if fam == "static":
                sup = min(sup, STATIC_CAP)
            s += sup - con
        got = sum(max(i.weight for i in its) for its in fams.values())
        lost = sum(w for fam, (w, _) in self.missing.items() if fam not in fams)
        coverage = got / (got + lost) if got + lost > 0 else 0.0
        return s, coverage, fams

    def conclude(self, title: str = "", summary: str = "", fixes: Iterable[FixSuggestion] = (),
                 event_ids: Iterable[int] = ()) -> Any:
        s, coverage, fams = self.score()
        rule = self.rule
        key_measured = self.family in fams or any(i.sign > 0 for f in rule.alt for i in fams.get(f, []))
        if not key_measured:
            why = next((self.missing[f][1] for f in (self.family,) + rule.alt if f in self.missing), None)
            return Unchecked(self.cause, why or "not measured")
        if coverage < MIN_COVERAGE:
            gaps = "; ".join(w for f, (_, w) in self.missing.items() if f not in fams)
            return Unchecked(self.cause, f"not enough data: {gaps}")
        key_supports = any(i.sign > 0 for i in fams.get(self.family, []))
        if s >= LIKELY_S and key_supports and coverage >= LIKELY_COVERAGE:
            conf = "high"
        elif s >= POSSIBLE_S:
            conf = "medium"
        elif s > 0:
            conf = "low"
        elif s <= CLEARED_S and coverage >= CLEARED_COVERAGE:
            against = sorted((i for i in self.items if i.sign < 0), key=lambda i: -i.weight)
            return Cleared(self.cause, _sentence("; ".join(i.text for i in against[:2])))
        else:
            return None                      # measured, but no evidence either way: silence
        ordered = (sorted((i for i in self.items if i.sign > 0), key=lambda i: -i.weight)
                   + [i for i in self.items if i.sign == 0]
                   + sorted((i for i in self.items if i.sign < 0), key=lambda i: -i.weight))
        evidence = [Evidence(_sentence(i.text), i.value, i.unit, i.threshold) for i in ordered]
        fixes = list(fixes)
        ids = sorted({int(i) for i in event_ids})
        attributed = {e.id for e in self.env.attributed}
        share = len(attributed & set(ids)) / len(attributed) if attributed else 0.0
        return Finding(cause=self.cause, title=title or labels.cause_text(self.cause).capitalize(),
                       category=rule.category, confidence=conf,
                       score=_score(conf, s, share, any(f.fix_id for f in fixes)),
                       summary=summary, evidence=evidence, fixes=fixes, event_ids=ids)


TIERS = {"low": 0, "medium": 1, "high": 2}


def _score(conf: str, s: float, share: float, has_fix: bool) -> float:
    """0..1 in DESIGN's ranking order: label, then S, then explained share of events, then an auto-fix.
    Each key outweighs everything after it: S moves in steps of 0.5 (20 points), more than a whole share
    (10 points); one event in 1,000 of share (0.01 points) outweighs the auto-fix bonus (0.005)."""
    tier = TIERS.get(conf, 0)
    raw = (tier * 1000.0 + min(max(s, 0.0), 20.0) * 40.0 + min(max(share, 0.0), 1.0) * 10.0
           + (0.005 if has_fix else 0.0))
    return round(raw / (2 * 1000.0 + 20.0 * 40.0 + 10.0 + 0.005), 9)


def _sentence(text: str) -> str:
    """Capitalised, with a full stop; a first word that is a file or process name ("python.exe") keeps its case."""
    text = text.strip()
    if not text:
        return text
    first = text.split(" ", 1)[0]
    if "." not in first.rstrip(".,;:") and "\\" not in first:
        text = text[0].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else text + "."


def _advice(title: str, detail: str = "") -> FixSuggestion:
    return FixSuggestion(title=title, detail=detail)


# ------------------------------------------------------------------------------- run_rules ---

def run_rules(cap: Capture, ctx: dict) -> tuple[list[Finding], dict[str, str], dict[str, str]]:
    """Every rule over one capture: (findings best first, cleared {cause: what was measured},
    unchecked {cause: why it could not be checked}). ctx is DESIGN's {"frames", "stats", "bound", "events",
    "event_causes"}."""
    env = _env(cap, ctx)
    findings: list[Finding] = []
    cleared: dict[str, str] = {}
    unchecked: dict[str, str] = {}
    for rule in RULES:
        res = run_rule(rule, cap, ctx, env)
        if isinstance(res, Finding):
            findings.append(res)
        elif isinstance(res, Cleared):
            cleared[rule.cause] = res.text
        elif isinstance(res, Unchecked):
            unchecked[rule.cause] = res.text
    _hold_unexplained_pacing(env, findings, cleared, unchecked)
    findings = _one_rate(env, findings)
    findings.sort(key=lambda f: -f.score)
    return findings, cleared, unchecked


def run_rule(rule: Rule, cap: Capture, ctx: dict, env: _Env | None = None) -> Any:
    """One rule: its sources first (not measured -> Unchecked), then the rule, then its gate; a cause the
    capture holds open is never checked and fine (_holds_open)."""
    env = env or _env(cap, ctx)
    if rule.category == "network" and env.offline:       # before its sources: no ping of its own is needed either
        return Cleared(rule.cause, offline_text(env))
    for need in rule.needs:
        names = need.split("|")
        if not any(env.measured(n) for n in names):
            return Unchecked(rule.cause, env.need(names[0]))
    try:
        res = rule.fn(cap, ctx)
        if isinstance(res, Finding) and rule.gate and env.verdict not in GATES[rule.gate]:
            res = _gated(rule, env, res)
        elif isinstance(res, Finding) and rule.gate == "cpu" and _fps_reaches_display(env):
            res = _display_paces(rule, env)          # any verdict the gate lets through: the display sets the pace
        held = _holds_open(rule.cause, env) if isinstance(res, Cleared) and not res.firm else None
    except Exception as exc:  # noqa: BLE001 - one broken rule must not hide the rest; it says it failed
        return Unchecked(rule.cause, f"the check failed ({type(exc).__name__}: {exc})")
    return Unchecked(rule.cause, held) if held else res


def offline_text(e: _Env) -> str:
    """What a network rule says when the game received nothing over the network (events.game_offline): one reason
    for every one of them, which the reports list once (labels.group_cleared). A count over the whole recording
    that is 0 is 0 in a measured part too, so it names the part."""
    return (f"the game received nothing over the network during {e.part}, so it was not playing online and the "
            "network could not slow it down")


def _holds_open(cause: str, e: _Env) -> str | None:
    """Why `cause` must not be listed as checked and fine in this capture even where its own evidence says so:
    the measurement it would be cleared on cannot tell. One predicate for every Cleared path of a rule, its gate's
    included."""
    if cause == "gpu_limit":
        m = _contention(e)
        if m is not None:      # A7: the game's GPU time was shared, so "the GPU is not the limit" cannot be told
            return (f"other programs kept the game's GPU {m:.0f}% busy (median of 1 s windows), so whether the "
                    "game's own GPU work is the limit could not be told")
    if cause == "cpu_limit":
        return _cpu_not_ruled_out(e)
    return None


def _cpu_not_ruled_out(e: _Env) -> str | None:
    """Why the CPU cannot be ruled out in this capture, whatever a cause's own evidence says, or None: LC 3.2's grey
    zone (A6), a saturated thread under VSync at one refresh a frame (which never tests the thread), and an older
    capture's per-tick thread past VSync's work edge. Never under frame timing's GPU, nor at the display's rate,
    where a CPU limit costs nothing the player sees (LIMIT_FPS_FRAC). One predicate for cpu_limit's held-open reason,
    the cpu gate, not_focused's CPU side and cpu_throttle's thread line."""
    if (e.verdict == "gpu" and not _gpu_by_engine(e)) or _fps_reaches_display(e):
        return None
    busiest = _fin(e.bound.get("busiest_thread"))
    if busiest is not None and THREAD_WAITING <= busiest < fa.THREAD_BOUND:      # A6, LC 3.2
        return (f"the game's busiest thread ran {100 * busiest:.0f}% of a CPU, between "
                f"{100 * THREAD_WAITING:.0f}% (waiting) and {100 * fa.THREAD_BOUND:.0f}% (CPU-bound): the CPU "
                "may be close to its limit, so it is not ruled out")
    if busiest is not None and busiest >= fa.THREAD_BOUND and e.verdict == "vsync":   # one refresh: no cpu_main
        return (f"the game's busiest thread ran {100 * busiest:.0f}% of a CPU ({100 * fa.THREAD_BOUND:.0f}% or "
                "more), and VSync at one refresh a frame does not tell whether it is what makes frames miss a "
                "refresh, so the CPU is not ruled out")
    return next((n for n in e.bound.get("notes") or [] if isinstance(n, str) and fa.THREAD_UPPER_NOTE in n), None)


def _contention(e: _Env) -> float | None:
    """A7 (LC 4.6): the median 1 s share other programs kept the game adapter's engine busy, outside lag events,
    when it is OTHER_GPU_PCT or more; else None. frames.gpu_shared, the predicate the bound verdict reads too."""
    if "contention" not in e.memo:
        e.memo["contention"] = fa.gpu_shared(e.cap, e.tick_spans)
    return e.memo["contention"]


def _hold_unexplained_pacing(e: _Env, findings: list[Finding], cleared: dict[str, str],
                             unchecked: dict[str, str]) -> None:
    """A11: uneven pacing that no finding claims, over UNEVEN_SHARE of the capture or more, leaves the pacing
    causes open: "frame pacing: checked and fine" would deny what the frames showed."""
    claimed = {i for f in findings for i in f.event_ids}
    loose = [ev for ev in e.events if ev.kind == "pacing" and ev.id not in claimed]
    if not loose or e.duration is None:
        return
    share = min(1.0, _union_s((ev.t_start, ev.t_end) for ev in loose) / e.duration)
    if share < UNEVEN_SHARE:
        return
    worst = max(loose, key=lambda ev: ev.severity)
    why = (f"uneven pacing covered {100 * share:.0f}% of {e.part} (worst "
           f"{labels.severity_text('pacing', worst.severity, worst.detail)}) and no rule explained it, so it is not "
           "ruled out")
    jerky = [ev for ev in loose if _dict(ev.detail).get("criterion") in ("anim", "both")]
    anim = max((x for x in (_fin(_dict(ev.detail).get("anim_p95_ms")) for ev in jerky) if x is not None),
               default=None)
    even = _evenly_shown(e, _spans(jerky)) if anim is not None else None
    if even is not None:
        # The screen held the frames evenly, so what stays open is the motion inside them: "uneven pacing covered
        # 97 %" read as if a real recording at 120 Hz had juddered, where three windows in four were the animation
        # error's alone
        jerky_share = min(1.0, _union_s(_spans(jerky)) / e.duration)
        why = (f"the screen showed {100 * even[1]:.0f}% of the frames for {_count_word(even[0])} refreshes each, but "
               f"the game's animation error reached {anim:.1f} ms (p95) over {100 * jerky_share:.0f}% of {e.part} and "
               "no rule explained it, so it is not ruled out")
    for cause in ("uneven_pacing", "vsync_judder", "dropped_frames"):
        if cause in cleared:
            del cleared[cause]
            unchecked[cause] = why


def _gated(rule: Rule, env: _Env, finding: Finding) -> Any:
    """LC 5.1: the bound verdict is a gate, not evidence. Without frame timing a GPU-side finding still passes where
    the GPU probably was the limit for part of the capture (_probable_gpu), saying so in its evidence."""
    v = env.verdict
    side = "the CPU" if rule.gate == "cpu" else "the GPU"
    probable = _probable_gpu(env)       # an unknown verdict reaches here only through the gpu gate (GATES)
    if probable is not None and probable[0]:
        finding.evidence.append(Evidence(_sentence(probable[1])))
        return finding
    fallback = rule.gate == "cpu" and _gpu_by_engine(env)        # the 3D engine named the GPU: no CPU verdict
    if fallback and _fps_reaches_display(env):     # the display sets the pace, as cpu_limit clears it at that rate
        return _display_paces(rule, env)
    if v == "unknown" or fallback:
        notes = [n for n in env.bound.get("notes") or [] if isinstance(n, str)]
        why = notes[:1] + ([probable[1]] if probable is not None else [])
        # never a ";" inside: the lists group a reason by what comes before its first one (labels.group_unchecked)
        return Unchecked(rule.cause, f"whether {side} limits the frame rate could not be judged"
                         + (f" ({', '.join(w.replace(';', ',') for w in why)})" if why else ""))
    held = _cpu_not_ruled_out(env) if rule.gate == "cpu" else None
    if held is not None:            # the CPU may be close to its limit: never "not what limits the frame rate"
        return Unchecked(rule.cause, held)
    return Cleared(rule.cause, _sentence(f"{side} is not what limits the frame rate: "
                                         f"it is limited by {labels.BOUND.get(v, v)}"))


def _display_paces(rule: Rule, env: _Env) -> Cleared:
    """A CPU-side finding at the display's rate (LIMIT_FPS_FRAC), whatever the verdict says of the CPU: the display
    sets the pace, so the CPU costs nothing the player sees, as cpu_limit clears itself there."""
    return Cleared(rule.cause, _sentence(f"the CPU is not what limits the frame rate: at {env.avg_fps:.0f} FPS the "
                                         f"game already reaches the {env.refresh:.0f} Hz display"))


def _probable_gpu(e: _Env) -> tuple[bool, str] | None:
    """Item 1, LC 3.4 per second: without frame timing, (whether the GPU probably limited the frame rate for enough
    of the capture for a GPU-side cause to matter, the measured words for it), from frames.probable_gpu; None when
    frame timing was measured or the bound verdict is not unknown."""
    p = _dict(e.bound.get("gpu_probable"))
    seconds, share, n, busy = (_fin(p.get(k)) for k in ("seconds", "share", "marks", "marks_busy"))
    if e.frames_measured or e.verdict != "unknown" or seconds is None or share is None:
        return None
    if not n or busy is None:
        marks = ""
    elif n == 1:
        marks = " and at the moment you marked" if busy else ", though not at the moment you marked"
    else:
        marks = f" and at {busy:.0f} of the {n:.0f} moments you marked" if busy else \
            f", though at none of the {n:.0f} moments you marked"
    if p.get("holds") is True:
        return True, (f"frame timing was not measured, but the game kept its GPU's 3D engine "
                      f"{fa.ENGINE_GPU_PCT:.0f}% or more busy for {seconds:.0f} s ({100 * share:.0f}% of {e.part})"
                      f"{marks}, so the GPU probably limited the frame rate then")
    return False, (f"the game kept its GPU's 3D engine {fa.ENGINE_GPU_PCT:.0f}% or more busy for only {seconds:.0f} s "
                   f"({100 * share:.0f}% of {e.part}){marks}")


# ----------------------------------------------------------------------------- GPU and CPU ---

def _wrong_gpu(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "wrong_gpu")
    e = c.env
    if not e.adapters:
        c.lack("gpu_engine", W_DIRECT, "the list of graphics adapters was not read")
        return c.conclude()
    discrete = [a for a in e.adapters if _is_discrete(a)]
    if not discrete:
        c.against("gpu_engine", W_DIRECT, f"this PC has no discrete GPU ({', '.join(_name(a) for a in e.adapters)}), "
                                          "so the game cannot be on the wrong one")
        return c.conclude()
    game = e.game_adapter
    if game is None:
        why = e.need("system") if not e.measured("system") else "the game's 3D engine was never seen busy"
        c.lack("gpu_engine", W_DIRECT, f"which GPU the game rendered on is unknown: {why}")
        return c.conclude()
    if _is_discrete(game):
        c.against("gpu_engine", W_DIRECT, f"the game rendered on {_name(game)}, the discrete GPU")
        return c.conclude()
    if not _is_integrated(game):
        c.lack("gpu_engine", W_DIRECT, f"whether {_name(game)} is the integrated or the discrete GPU is unknown")
        return c.conclude()
    best = max(discrete, key=lambda a: _fin(a.get("vram_mb")) or 0.0)
    c.support("gpu_engine", W_DIRECT, f"the game's 3D work ran on {_name(game)} (integrated) although "
                                      f"{_name(best)} (discrete) is in this PC")
    v, fps = e.verdict, e.avg_fps
    paced = _gpu_reaches_display(e)    # as gpu_limit clears itself there: the integrated GPU costs no frames seen
    if not e.frames_measured:
        c.lack("frame_timing", W_STEADY, e.need("frames"))
    elif paced:                        # before the engine's fallback, which gpu_limit clears there too
        c.against("frame_timing", W_STEADY, f"at {fps:.0f} FPS the game already reaches the {e.refresh:.0f} Hz "
                                            "display, so the faster GPU would mostly add headroom")
    elif _engine_fallback(e):          # the 3D engine named the GPU, not frame timing: no second point for one reading
        c.neutral("frame_timing", _engine_fallback(e))
    elif v == "gpu":
        c.support("frame_timing", W_STEADY, "and the integrated GPU is what limits the frame rate"
                  + (f" ({fps:.0f} FPS)" if fps else ""))
    elif v == "mixed":
        c.neutral("frame_timing", "the integrated GPU shares the limit with the CPU")
    elif v == "unknown":
        c.lack("frame_timing", W_STEADY, "whether the GPU limits the frame rate could not be judged")
    elif _other_limit(e):              # the same predicate as the headline's (costs_no_frames)
        c.against("frame_timing", W_STEADY, f"right now the frame rate is limited by {labels.BOUND.get(v, v)}, "
                                            "not by the GPU, so the faster GPU would mostly add headroom"
                  if v != "waiting" else "right now the game is waiting on something, not on the GPU, so the "
                                         "faster GPU would mostly add headroom")
    fixes = [_gpu_preference_fix(e, best)]
    limited = v == "gpu" and not paced
    summary = (f"Windows ran the game on {_name(game)} instead of {_name(best)}. "
               + ("That integrated GPU is probably what holds the frame rate down: its 3D engine stayed busy."
                  if limited and _gpu_by_engine(e) else
                  "That integrated GPU is what holds the frame rate down." if limited else
                  f"At {fps:.0f} FPS the game already reaches the {e.refresh:.0f} Hz display, so that integrated "
                  "GPU costs it no frames now, but the discrete GPU would give it far more headroom." if paced else
                  "It is not the limit at the moment, but the discrete GPU would give the game far more headroom."
                  if _other_limit(e) else
                  "That integrated GPU shares the limit with the CPU, and the discrete GPU would give the game far "
                  "more headroom." if v == "mixed" and e.frames_measured else
                  "That integrated GPU probably held the frame rate down at times: frame timing was not measured, "
                  "but its 3D engine stayed busy long enough. The discrete GPU would give the game far more "
                  "headroom." if (_probable_gpu(e) or (False,))[0] else
                  "Whether it holds the frame rate down could not be judged, but the discrete GPU would give the "
                  "game far more headroom."))
    return c.conclude(f"The game ran on the integrated GPU, not on {_name(best)}", summary, fixes)


def _gpu_preference_fix(e: _Env, best: dict) -> FixSuggestion:
    exe = _exe_path(e.target.get("exe")) or _exe_path(e.game.get("exe"))
    pref = _num(e.game.get("gpu_preference"))
    if pref == 2:
        return _advice(f"Pick {_name(best)} in the game's own settings or in the GPU maker's control panel",
                       "Windows is already set to High performance for this game, yet it still rendered on the "
                       "integrated GPU: OpenGL and Vulkan games may ignore the Windows setting.")   # WT 8
    if exe:
        return FixSuggestion(
            title=f"Run the game on {_name(best)} (Windows graphics preference: High performance)",
            detail="The registry format behind this setting is "
                   "community-documented, not Microsoft-documented; OpenGL and Vulkan games may ignore it.",   # WT 8
            fix_id="gpu_preference", params={"exe": exe, "preference": 2}, needs_restart="game")
    return _advice("Set the game to High performance in Settings > System > Display > Graphics",
                   "lag-doctor could not tell which program file the game runs from, so it cannot set this itself.")


def _hybrid_copy(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "hybrid_copy")
    e = c.env
    game = e.game_adapter
    if game is None:
        c.lack("static", W_DIRECT, "which GPU the game rendered on is unknown"
               + (f": {e.need('system')}" if not e.measured("system") else ""))
        return c.conclude()
    disp = e.display
    shown_on = e.adapter(disp.get("adapter_luid")) if disp else None
    if shown_on is None:
        c.lack("static", W_DIRECT, "which GPU drives the game's display is unknown")
        return c.conclude()
    screen = _screen_name(disp)
    if shown_on is game:
        c.against("static", W_DIRECT, f"the game renders on {_name(game)}, which also drives {screen}: "
                                      "no copy between GPUs")
        return c.conclude()
    c.support("static", W_DIRECT, f"the game renders on {_name(game)} but {screen} is driven by {_name(shown_on)}, "
                                  "so every frame is copied across")
    hybrid = [_num(x) for x in e.fr.get(F.HYBRID) or []]
    if any(x == 1 for x in hybrid):
        c.support("frame_timing", W_DIRECT, "PresentMon marked the game's frames as cross-adapter presents "
                                            "(HybridPresent = 1)")
    elif e.frames_measured:
        c.neutral("frame_timing", "PresentMon did not mark the frames as cross-adapter, but it only can when the "
                                  "game creates its swap chain while lag-doctor records")   # PM 9
    oem = [t for t in _dict(e.inv.get("oem")).get("tools") or [] if isinstance(t, str)]
    armoury = any("armoury" in t.lower() for t in oem)
    ultimate = " (Armoury Crate GPU mode \"Ultimate\")" if armoury else ""
    if _is_discrete(shown_on) and not _is_discrete(game):     # the screen is already on the card: the game is not
        fixes = [_advice(f"Run the game on {_name(shown_on)}",
                         "The screen is already on that GPU, so a game rendering there needs no copy: set the game "
                         "to High performance in Windows' graphics settings or the GPU maker's control panel.")]
    elif e.laptop is False:         # a desktop: the screen hangs off the motherboard's port, so move the cable
        card = (_name(game, "") if _is_discrete(game) else "") or "the graphics card"
        fixes = [_advice("Plug the monitor into the graphics card",
                         f"Use a port on {card} itself, not the motherboard's: its frames then need no copy.")]
    elif e.laptop is None:          # either kind: the card's own port, or a laptop's MUX
        fixes = [_advice("Let the discrete GPU drive the screen directly",
                         "Plug the screen into the graphics card's own port, or on a laptop use its MUX / dGPU-only "
                         f"mode{ultimate}; switching usually needs a reboot."),
                 _advice("Or play on a monitor wired to the discrete GPU", "Its frames then need no copy.")]
    else:
        fixes = [_advice("Let the discrete GPU drive the screen directly",
                         "Use the laptop's MUX / dGPU-only mode" + ultimate + "; switching usually needs a reboot."),
                 _advice("Or play on a monitor wired to the discrete GPU", "Its frames then need no copy.")]
    cost = (f"At {e.avg_fps:.0f} FPS the game already reaches the {e.refresh:.0f} Hz display, so the copy costs it no "
            "frames now, but it adds delay." if _gpu_reaches_display(e) else "That costs frame rate and adds delay.")
    return c.conclude(f"Frames are copied from {_name(game)} to {_name(shown_on)}, which drives the screen",
                      "The game renders on one GPU while the screen hangs off the other, so every frame is copied "
                      f"across before it is shown. {cost}", fixes)


def _fps_reaches_display(e: _Env) -> bool:
    fps, hz = e.avg_fps, e.refresh
    return fps is not None and hz is not None and fps >= LIMIT_FPS_FRAC * hz


def _gpu_reaches_display(e: _Env) -> bool:
    """Frame timing names the GPU the limit or a share of it ("gpu", "mixed", the 3D engine's fallback too), yet the
    game already reaches the display (LIMIT_FPS_FRAC): the display sets the pace, so the GPU costs no frames the
    player sees. One predicate for gpu_limit's firm clear there, what wrong_gpu and hybrid_copy say then
    (PACED_BY_DISPLAY) and the headline (costs_no_frames), which never lets those two explain a low frame rate there."""
    return e.frames_measured and e.verdict in ("gpu", "mixed") and _fps_reaches_display(e)


PACED_BY_DISPLAY = ("wrong_gpu", "hybrid_copy")     # where _gpu_reaches_display holds, they say they cost no frames
OTHER_LIMITS = ("capped", "vsync", "cpu_main", "cpu_all", "waiting")   # every verdict naming a limit but the GPU's


def _other_limit(e: _Env) -> bool:
    """Frame timing names a limit other than the GPU (OTHER_LIMITS: a cap, VSync, the CPU, waiting): wrong_gpu says
    the integrated GPU is not the limit at the moment then. Never the 3D engine's fallback, a "gpu" verdict."""
    return e.frames_measured and e.verdict in OTHER_LIMITS


def costs_no_frames(e: _Env) -> tuple[str, ...]:
    """The causes whose own text says that in this capture they cost no frames now, which the headline never lets
    explain a low frame rate: wrong_gpu and hybrid_copy at the display's rate (PACED_BY_DISPLAY), and wrong_gpu
    under another limit (_other_limit; hybrid_copy is gated off the GPU side there)."""
    if _gpu_reaches_display(e):
        return PACED_BY_DISPLAY
    return ("wrong_gpu",) if _other_limit(e) else ()


def _gpu_by_engine(e: _Env) -> bool:
    """A "gpu" verdict the 3D engine gave, never frame timing: r never computed (too few steady frames, or none). It
    says nothing of the CPU, so no CPU-side cause is gated, cleared or ruled out by it."""
    return e.verdict == "gpu" and _fin(e.bound.get("r")) is None


def _engine_fallback(e: _Env) -> str | None:
    """bound()'s fallback, a "gpu" verdict with r never computed (too few steady frames: the 3D engine at 95 % named the
    GPU, not frame timing), in the words the rules use for it; None for any other verdict."""
    if not e.frames_measured or e.verdict != "gpu" or _fin(e.bound.get("r")) is not None:
        return None
    notes = [n for n in e.bound.get("notes") or [] if isinstance(n, str)]
    return ("frame timing could not judge the limit" + (f" ({notes[0]})" if notes else "")
            + ", so the verdict comes from the GPU's 3D engine")


def _gpu_limit(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "gpu_limit")
    e = c.env
    b, v = e.bound, e.verdict
    r = _fin(b.get("r"))
    fallback = _engine_fallback(e)
    if _gpu_reaches_display(e):
        return Cleared("gpu_limit", _sentence(f"the GPU sets the pace, but at {e.avg_fps:.0f} FPS the game "
                                              f"already reaches the {e.refresh:.0f} Hz display"), firm=True)
    if e.frames_measured:
        g, ft = _fin(b.get("gpu_ms")), _fin(b.get("ft_ms"))
        detail = f" (r = {r:.2f})" if r is not None else ""
        notes = [n for n in b.get("notes") or [] if isinstance(n, str)]
        rounds = next((n for n in notes if n.startswith("VSync rounds")), None)
        if v == "gpu" and r is not None:
            busy = (f"the GPU was busy {g:.1f} ms of each {ft:.1f} ms frame" if g is not None and ft is not None
                    else f"the GPU was busy {100 * r:.0f}% of each frame")
            if r >= fa.R_GPU:
                c.support("frame_timing", W_STEADY, f"{busy}{detail}; GPU-bound at {fa.R_GPU:.2f} or more", r, "",
                          fa.R_GPU)
            elif b.get("vsync") is True and rounds:     # A6: VSync holds it at refresh / k, the GPU past k - 1 periods;
                c.support("frame_timing", W_STEADY, rounds)    # the note's raw GPU time (busy here is after HAGS)
            else:         # A14: under 0.90, the frame within 1 ms of the GPU's busy time leaves the GPU the limit
                c.support("frame_timing", W_STEADY, f"{busy}{detail}: the GPU idled {fa.GPU_GAP_MS:.0f} ms a frame or "
                                                    "less, so it sets the pace", ft - g if g is not None and ft
                          is not None else None, "ms", fa.GPU_GAP_MS)
        elif fallback:        # bound's fallback: too few steady frames, so the 3D engine named the GPU, not frame timing
            c.neutral("frame_timing", fallback)
        elif v == "mixed":
            c.support("frame_timing", W_STATIC, f"borderline: the GPU was busy for {100 * (r or 0):.0f}% of each "
                                                f"frame (between {100 * fa.R_CPU:.0f}% and {100 * fa.R_GPU:.0f}%)",
                      r, "", fa.R_GPU)
        elif v == "unknown":
            notes = [n for n in b.get("notes") or [] if isinstance(n, str)]
            c.lack("frame_timing", W_STEADY, "the frame-rate limit could not be judged" + (f": {notes[0]}" if notes else ""))
        else:
            c.against("frame_timing", W_STEADY, f"the frame rate is limited by {labels.BOUND.get(v, v)}{detail}")
    else:
        c.lack("frame_timing", W_STEADY, e.need("frames"))
    engine = e.steady(S.GAME_GPU_PCT)
    if engine:
        m = st.median(engine)
        probable = not e.frames_measured or fallback is not None      # the verdict's own 95 %, not 90 %
        need = ENGINE_PROBABLE_PCT if probable else ENGINE_BUSY_PCT
        if m >= need:
            c.support("gpu_engine", W_STEADY, f"the game kept its GPU's 3D engine {m:.0f}% busy ({need:.0f}% or more)"
                      + (": probably GPU-limited" if probable else ""), m, "%", need)
        elif m < ENGINE_IDLE_PCT:
            c.against("gpu_engine", W_STEADY, f"the game's 3D engine was only {m:.0f}% busy", m, "%", ENGINE_IDLE_PCT)
        else:
            c.neutral("gpu_engine", f"the game's 3D engine was {m:.0f}% busy", m, "%", ENGINE_BUSY_PCT)
    elif not e.measured("system"):
        c.lack("gpu_engine", W_STEADY, e.need("system"))
    shared = _contention(e)
    if shared is not None:
        c.neutral("gpu_engine", f"other programs kept the same GPU {shared:.0f}% busy as well (median of 1 s "
                                "windows), so the game shares it", shared, "%", OTHER_GPU_PCT)
    util = e.gpu(G.UTIL_PCT) if e.measured("gpu") else []
    if util:
        m = st.median(util)
        if m >= NV_UTIL_PCT:
            c.support("gpu_telemetry", W_STEADY, f"NVIDIA reported the GPU {m:.0f}% busy ({NV_UTIL_PCT:.0f}% or more)",
                      m, "%", NV_UTIL_PCT)
        heat = _heat_share(e)
        if heat is not None and heat[1] >= NV_THROTTLE_PCT:
            c.neutral("gpu_telemetry", f"the GPU was also held down by {attribute.held_by(e.cap)} "
                                       f"{heat[1]:.0f}% of the time{_held_clock(e)} (see GPU throttling)")
    fps = e.avg_fps
    fixes = [_advice("Lower the render resolution, or use an upscaler (DLSS, FSR or XeSS)"),
             _advice("Turn down the heaviest graphics settings", "Ray tracing, shadows and volumetric effects first."),
             _advice("Cap the frame rate a few FPS below the refresh rate if the screen supports VRR",
                     "An even frame rate feels smoother than one that swings at the GPU's limit.")]
    title = "The graphics card (GPU) is at its limit" + (f" at {fps:.0f} FPS" if fps else "")
    return _with_headroom(e, c.conclude(title, "The GPU is busy for practically the whole of every frame, so it "
                                               "decides the frame rate. Lighter graphics settings are the way to more "
                                               "FPS.", fixes))


def _cpu_limit(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "cpu_limit")
    e = c.env
    b, v = e.bound, e.verdict
    # the 3D engine's "gpu" too: it says nothing of the CPU, and at this rate nothing the CPU does is seen
    if (v in ("cpu_main", "cpu_all", "mixed", "unknown") or _gpu_by_engine(e)) and _fps_reaches_display(e):
        return Cleared("cpu_limit", _sentence(f"at {e.avg_fps:.0f} FPS the game already reaches the "
                                              f"{e.refresh:.0f} Hz display"))    # _cpu_not_ruled_out holds none here
    r, busiest = _fin(b.get("r")), _fin(b.get("busiest_thread"))
    rounds = next((n for n in b.get("notes") or [] if isinstance(n, str) and n.startswith("VSync rounds")), None)
    held = b.get("vsync") is True and v == "cpu_main" and rounds is not None   # A6: VSync holds it at refresh / k
    if v in ("cpu_main", "cpu_all") and r is not None and r > fa.R_CPU:    # VSync at k refreshes: up to (k - 1) / k
        c.neutral("frame_timing", f"the GPU was busy {100 * r:.0f}% of each frame (r = {r:.2f})", r, "", fa.R_CPU)
    elif v in ("cpu_main", "cpu_all") and r is not None:
        c.support("frame_timing", W_STEADY, f"the GPU was busy only {100 * r:.0f}% of each frame "
                                            f"(r = {r:.2f}, {fa.R_CPU:.2f} or less): it waits on the CPU",
                  r, "", fa.R_CPU)
    elif v in ("cpu_main", "cpu_all"):   # the bound named the CPU without the GPU's split: never counted against it
        c.neutral("frame_timing", "the GPU's busy time was not measured, so its share of each frame is unknown")
    elif v == "mixed":
        c.support("frame_timing", W_STATIC, f"borderline: the GPU was busy {100 * (r or 0):.0f}% of each frame")
    elif v == "unknown":
        notes = [n for n in b.get("notes") or [] if isinstance(n, str)]
        c.lack("frame_timing", W_STEADY, "the frame-rate limit could not be judged" + (f": {notes[0]}" if notes else ""))
    elif _engine_fallback(e):          # the 3D engine named the GPU: frame timing never ruled the CPU out
        c.neutral("frame_timing", _engine_fallback(e))
    else:
        c.against("frame_timing", W_STEADY, f"the frame rate is limited by {labels.BOUND.get(v, v)}")
    if busiest is not None:
        if busiest >= fa.THREAD_BOUND:
            c.support("cpu_threads", W_STEADY, f"the game's busiest thread ran {100 * busiest:.0f}% of a CPU "
                                               f"({100 * fa.THREAD_BOUND:.0f}% or more, 1 s windows)",
                      100 * busiest, "%", 100 * fa.THREAD_BOUND)
        elif held:         # a thread VSync holds waits for the refresh: its own time a frame is the measure
            c.support("cpu_threads", W_STEADY, rounds)
        elif v == "cpu_all":
            c.support("cpu_threads", W_STEADY, "the game kept every CPU core busy")
        else:          # in LC 3.2's grey zone (0.6 to 0.85) this still never clears the cause: _holds_open
            c.against("cpu_threads", W_STEADY, f"the game's busiest thread ran only {100 * busiest:.0f}% of a CPU",
                      100 * busiest, "%", 100 * fa.THREAD_BOUND)
    else:
        c.lack("cpu_threads", W_STEADY, "the game's thread CPU use was not measured")
    others = _others_steady(e)
    if others is not None and others >= attribute.OTHERS_ONE_PCT:
        c.neutral("background", f"other programs used {others:.0f}% of a CPU meanwhile (100% = one logical CPU)")
    fps = e.avg_fps
    one = v != "cpu_all"
    fixes = [_advice("Turn down CPU-heavy settings", "Crowd density, view distance, simulation detail and physics."),
             _cpu_advice(e),
             _advice("Frame generation can smooth the picture", "Only if the base frame rate is already acceptable: "
                                                                "the delay stays tied to the base rate.")]
    unsaturated = held and busiest is not None and busiest < fa.THREAD_BOUND
    if unsaturated:          # VSync rounds the thread's rate down to refresh / k: without it the thread runs faster
        fixes = [_advice("Turn on VRR (G-SYNC or FreeSync) if the screen supports it",
                         "The thread's frames then show as soon as they are ready, not at the next refresh."),
                 _advice("Or turn VSync off", "That trades the rounding down for tearing.")] + fixes
    title = ("One game thread is too slow for every refresh" if unsaturated else
             "One game thread maxes out the CPU" if one else "The CPU is maxed out on every core") + \
            (f" at {fps:.0f} FPS" if fps else "")
    summary = ("With VSync on, a frame that misses a refresh waits for the next one, and the game's busiest thread "
               "needs more than a refresh's time for each frame, so the CPU decides the frame rate." if unsaturated
               else "The GPU sits idle for most of each frame while the game's CPU work finishes, so the CPU decides "
                    "the frame rate." if r is not None and r < 0.5
               else "The game's CPU work takes longer than the GPU's each frame, so the CPU decides the frame rate."
               if r is not None           # the GPU's time unmeasured: no comparison with it
               else ("The game's busiest thread runs at its limit" if one else "The game keeps every CPU core busy")
               + ", so the CPU decides the frame rate.")
    return _with_headroom(e, c.conclude(title, summary, fixes))


# ------------------------------------------------------------------------------------ headroom ---

def _pair(v: Any) -> tuple[float, float] | None:
    """A [low, high] figure of frames.headroom: two finite numbers within MAX_COUNT, else None."""
    if not isinstance(v, (list, tuple)) or len(v) != 2:
        return None
    lo, hi = _fin(v[0]), _fin(v[1])
    return (lo, hi) if lo is not None and hi is not None else None


def _fps_text(lo: float, hi: float | None = None) -> str:
    a, b = f"{lo:,.0f}", f"{lo if hi is None else hi:,.0f}"
    return f"{a} FPS" if a == b else f"{a}-{b} FPS"


def _x_text(x: float) -> str:
    return f"{x:.0f}" if round(x, 1) >= 10 else f"{x:.1f}"


def _faster(speedup: tuple[float, float] | None) -> str | None:
    """A speedup range as words: "about 1.1-1.3x"; "at most about 1.2x" when its low end rounds to 1; None when its
    high end does too (the part would reach the next limit without getting faster) or it is not known."""
    if speedup is None:
        return None
    lo, hi = _x_text(speedup[0]), _x_text(speedup[1])
    if float(hi) <= 1.0:
        return None
    if float(lo) <= 1.0:
        return f"at most about {hi}x"
    return f"about {lo}x" if lo == hi else f"about {lo}-{hi}x"


def _held_clock(e: _Env) -> str:
    """", at a median 780 of its 2,100 MHz top clock": the NVIDIA GPU's clock while heat or its power brake held it
    down (attribute.nvidia_depth); "" without the clocks."""
    d = attribute.nvidia_depth(e.cap, attribute.heat_named)
    if d is None or not d["clock_max_mhz"]:
        return ""
    return f", at a median {d['clock_mhz']:,.0f} of its {d['clock_max_mhz']:,.0f} MHz top clock"


def _fans_text(e: _Env, verdict: attribute.FanVerdict | None) -> str | None:
    """How fast the laptop's fans ran while heat held the NVIDIA GPU down (attribute.fans_while), and the fastest
    each ran in the part, then what that says of them (`verdict`, _fan_verdict_text); None without fan readings
    near those NVIDIA readings."""
    fans = attribute.fans_while(e.cap, attribute.heat_named)
    if not fans:
        return None
    (first, med, _), rest = fans[0], fans[1:]
    ran = f"the {first} ran at a median {med:,.0f} RPM" + "".join(
        f"{' and' if i == len(rest) - 1 else ','} the {words} at {m:,.0f} RPM" for i, (words, m, _) in enumerate(rest))
    tops = [top for _, _, top in fans]
    fastest = ", ".join(f"{x:,.0f}" for x in tops[:-1]) + (" and " if len(tops) > 1 else "") + f"{tops[-1]:,.0f}"
    said = _sentence(f"while {attribute.held_by(e.cap)} held it down, {ran}; the fastest "
                     f"{'it' if len(fans) == 1 else 'they'} ran in {e.part} was {fastest} RPM")
    verdict_text = _fan_verdict_text(e, verdict)
    line = f"{said} {verdict_text}" if verdict_text else said
    watts = _heat_watts_text(e)          # in the last sentence: the console shows a finding's first three lines only
    return f"{line.removesuffix('.')}; {watts}." if watts else line


def _heat_watts_text(e: _Env) -> str:
    """"from 4 minutes after heat first held it, with the CPU and GPU fans at full speed, the GPU gave off a median
    62 W at 87 °C and the processor 27 W" (attribute.heat_watts; the processor only where its power was read); ""
    without the figure. What it gave off says how much heat the cooling carried away at its limit, nothing more."""
    hot = attribute.heat_watts(e.cap)
    if hot is None:
        return ""
    temp = f" at {hot['temp_c']:.0f} °C" if hot["temp_c"] is not None else ""
    cpu = f" and the processor {hot['cpu_w']:.0f} W" if hot["cpu_w"] is not None else ""
    return (f"from {attribute.HEAT_SOAK_S / 60:.0f} minutes after heat first held it, with the CPU and GPU fans at full "
            f"speed, the GPU gave off a median {hot['gpu_w']:.0f} W{temp}{cpu}")


def _fan_names(words: tuple[str, ...]) -> str:
    """("GPU fan",) as "the GPU fan"; ("CPU fan", "GPU fan") as "the CPU and GPU fans"; three as "the CPU, GPU and
    middle fans"."""
    if len(words) == 1:
        return f"the {words[0]}"
    short = [w.removesuffix(" fan") for w in words]
    return "the " + ", ".join(short[:-1]) + " and " + short[-1] + " fans"


def _fan_verdict_text(e: _Env, v: attribute.FanVerdict | None) -> str:
    """The fan line's second sentence: the CPU and GPU fans likely at full speed (so the cooler is likely the limit),
    one held back (each named, with why), or that the speeds alone cannot tell; "" without a verdict."""
    if v is None:
        return ""
    if v.kind == "held":
        parts = []
        if v.stopped:
            parts.append(f"{_fan_names(v.stopped)} stood still")
        if v.slow:
            parts.append(f"{_fan_names(v.slow)} ran under {attribute.FAN_SLOW_RPM:,.0f} RPM, well under the slowest "
                         f"top speed known for an ASUS laptop fan ({attribute.FAN_TOP_MIN_RPM:,.0f} RPM)")
        if v.slowed:
            parts.append(f"{_fan_names(v.slowed)} ran well under {'its' if len(v.slowed) == 1 else 'their'} fastest "
                         f"in {e.part}")
        held = v.stopped + v.slow + v.slowed
        them = "it" if len(held) == 1 else "them"
        if v.stopped and not (v.slow or v.slowed):
            why = f"a fan curve, the firmware or a faulty fan likely stopped {them}"
        elif v.stopped:
            why = f"a quiet mode, a fan curve or a faulty fan likely held {them} back"
        else:
            why = f"a quiet mode or a fan curve likely held {them} back"
        return _sentence(", and ".join(parts) + f", so {why}")
    if v.kind == "full":
        one = len(v.topped) == 1
        rest = ("; the middle fan, which tops out higher, is not judged" if len(v.fans) > len(v.topped) else "")
        return _sentence(f"{_fan_names(v.topped)} held near {'its' if one else 'their'} fastest, at or past "
                         f"{attribute.FAN_TOP_MIN_RPM:,.0f} RPM, the slowest top speed known for an ASUS laptop fan, so "
                         f"{'it was' if one else 'they were'} likely at full speed, and the cooler itself, not a fan "
                         f"setting, likely the limit{rest}")
    one = len(v.fans) == 1
    return _sentence(f"whether {_fan_names(v.fans)} ran at full speed then cannot be told from "
                     f"{'its speed' if one else 'their speeds'} alone")


def _nv_depth_text(e: _Env, power: bool = False) -> str | None:
    """How deep the NVIDIA GPU was held down: its median clock against its top clock and the power it drew against
    its limit, over the readings that named what held it (heat or the power brake; with power=True the power cap),
    else over every reading that was not idle. None without its clock and top clock."""
    keep = attribute.power_cap_named if power else attribute.heat_named
    held = attribute.nvidia_depth(e.cap, keep)
    d = held or attribute.nvidia_depth(e.cap)
    if d is None or not d["clock_max_mhz"]:
        return None
    clock, top = d["clock_mhz"], d["clock_max_mhz"]
    by = attribute.held_by(e.cap)
    lead = ("at its power cap, " if power else f"while {by} held it down, ") if held else ""
    text = f"{lead}it ran at a median {clock:,.0f} MHz, {100 * clock / top:.0f}% of its {top:,.0f} MHz top clock"
    w, limit = d["power_w"], d["power_limit_w"]
    if w and limit:
        if w >= POWER_AT_LIMIT * limit:
            text += f", drawing {w:.0f} W, at its {limit:.0f} W power limit"
        else:
            text += f", drawing {w:.0f} W of its {limit:.0f} W power limit"
            if held and not power and by == "heat":
                text += ", so heat held it back, not its power limit"
    return _sentence(text)


def _cooler(e: _Env, speedup: tuple[float, float]) -> str | None:
    """"heat held this one at 37% of its top clock, so keeping it cooler may be enough": said only when heat (never
    the power brake, which cooling does not lift) held the NVIDIA GPU down NV_THROTTLE_PCT of the time or more and its
    top clock is at least the speedup's high end above the clock it was held at. The frame rate rises less than the
    clock, hence "may"."""
    heat = _heat_share(e)
    if heat is None or heat[1] < NV_THROTTLE_PCT or attribute.held_by(e.cap) != "heat":
        return None
    d = attribute.nvidia_depth(e.cap, attribute.heat_named)
    if d is None or not d["clock_max_mhz"] or d["clock_max_mhz"] / d["clock_mhz"] < speedup[1]:
        return None
    return f"heat held this one at {100 * d['clock_mhz'] / d['clock_max_mhz']:.0f}% of its top clock, so keeping it " \
           "cooler may be enough"


def headroom_text(e: _Env) -> str | None:
    """The bound's headroom (frames.headroom) in one plain sentence: for the evidence of gpu_limit and cpu_limit, and
    through Diagnosis.stats["headroom"] for the console summary and Compare (headroom_line). None without a GPU, CPU
    or borderline verdict and its figures. Worked out once per capture."""
    if "headroom" not in e.memo:
        e.memo["headroom"] = _headroom(e)
    return e.memo["headroom"][0]


def _headroom(e: _Env) -> tuple[str | None, bool]:
    """(the sentence, whether it gives figures, so that labels.HEADROOM_NOTE goes with it)."""
    h = _dict(e.bound.get("headroom"))
    steady = _fin(h.get("steady_fps"))
    if steady is None or steady <= 0:
        return None, False
    gpu, cpu, hz = _fin(h.get("gpu_fps")), _pair(h.get("cpu_fps")), _fin(h.get("display_fps"))
    if e.verdict == "mixed":
        sides = ([f"the GPU could draw about {_fps_text(gpu)}"] if gpu else []) + \
                ([f"the CPU could feed about {_fps_text(*cpu)}"] if cpu else [])
        if not sides:
            return None, False
        return _sentence(f"at these settings {' and '.join(sides)}, against the {steady:.0f} FPS it ran at"), True
    limit, nxt, speedup = h.get("limit"), h.get("next"), _pair(h.get("speedup"))
    faster = _faster(speedup)
    screen = f"the {hz:.0f} Hz screen" if hz else "the screen"
    if limit == "gpu":
        if cpu is None:
            return _sentence("how much a faster GPU would help is unknown: the game's thread CPU use was not "
                             "measured"), False
        feed = f"at these settings the CPU could feed about {_fps_text(*cpu)}"
        if nxt == "cpu":
            text = (f"{feed}, so a GPU {faster} faster would make the CPU the limit" if faster else
                    f"{feed}, so it is at its limit too: a faster GPU alone would gain little")
        elif nxt == "display":
            text = (f"{feed}, more than {screen} shows, so a GPU {faster} faster would reach the screen's limit"
                    if faster else f"{feed}, more than {screen} shows, and the game already reaches the screen's rate")
        elif nxt == "cpu_or_display":
            text = (f"{feed}, so a GPU {faster} faster would make the CPU or {screen} the limit" if faster else
                    f"{feed}, so the CPU or {screen} is close to the limit too")
        else:
            return None, False
        cool = _cooler(e, speedup) if faster and speedup else None
        return _sentence(text + (f"; {cool}" if cool else "")), True
    if limit == "cpu":
        u = _fin(e.bound.get("busiest_thread"))
        if nxt is None and e.verdict == "cpu_main" and u is not None and u < fa.THREAD_BOUND:
            return None, False       # VSync's verdict on an unsaturated thread (A6): no edge to size a faster CPU
        if gpu is None and nxt is None:
            why = ("other programs shared the game's GPU, so its own time per frame says too little"
                   if _contention(e) is not None else "the GPU's own time per frame was not measured")
            return _sentence(f"how much a faster CPU would help is unknown: {why}"), False
        per = " per core" if e.verdict == "cpu_main" else ""
        if gpu is None:        # busy no longer than the HAGS margin: the screen comes first (frames.headroom)
            draw = "at these settings the GPU was nearly idle"
            text = (f"{draw}, so a CPU {faster} faster{per} would reach {screen}'s limit" if faster else
                    f"{draw}, and the game already reaches {screen}'s rate")
            return (_sentence(text), True) if nxt == "display" else (None, False)
        draw = f"at these settings the GPU could draw about {_fps_text(gpu)}"
        if nxt == "gpu":
            text = (f"{draw}, so a CPU {faster} faster{per} would make the GPU the limit" if faster else
                    f"{draw}, so it is at its limit too: a faster CPU alone would gain little")
        elif nxt == "display":
            text = (f"{draw}, more than {screen} shows, so a CPU {faster} faster{per} would reach the screen's "
                    "limit" if faster else f"{draw}, more than {screen} shows, and the game already reaches the "
                                           "screen's rate")
        else:
            return None, False
        return _sentence(text), True
    return None, False


def _steps_text(e: _Env) -> str | None:
    """The even steps of a screen whose frames sit on whole refreshes (frames.headroom steps_fps): every step above the
    steady rate and the first at or below it. None where frames do not sit on whole refreshes."""
    h = _dict(e.bound.get("headroom"))
    steady, hz = _fin(h.get("steady_fps")), _fin(h.get("display_fps"))
    raw = h.get("steps_fps")
    steps = [x for x in (_fin(s) for s in raw) if x is not None and x > 0] if isinstance(raw, list) else []
    if steady is None or not hz or not steps:
        return None
    on = steady * (1.0 + STEP_ON_FRAC)
    shown = [s for s in steps if s > on] + [s for s in steps if s <= on][:1]
    names = [f"{s:.0f}" for s in shown]
    listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]
    return _sentence(f"on this {hz:.0f} Hz screen each frame shows for whole refreshes, so the pace is even at "
                     f"{listed} FPS and uneven in between")


def _with_headroom(e: _Env, res: Any) -> Any:
    """gpu_limit's or cpu_limit's Finding with the headroom sentence second, after its frame-timing line, so the first
    lines a summary shows hold it; the screen's even steps after it; and labels.HEADROOM_NOTE last when the sentence
    gives figures. Added after scoring: they are context, never evidence for or against the cause."""
    if not isinstance(res, Finding):
        return res
    text = headroom_text(e)
    if text is None:
        return res
    steps = _steps_text(e)
    res.evidence[1:1] = [Evidence(text)] + ([Evidence(steps)] if steps else [])
    if e.memo["headroom"][1]:
        res.evidence.append(Evidence(labels.HEADROOM_NOTE))
    return res


def headroom_line(e: _Env, findings: Iterable[Finding]) -> tuple[str | None, str | None]:
    """(Diagnosis.stats' "headroom", "headroom_note"): the headroom sentence and labels.HEADROOM_NOTE, each only when
    a gpu_limit or cpu_limit finding carries it, so the console summary and Compare never show a line the report's
    findings do not."""
    text = headroom_text(e)
    held = [x.text for f in findings if f.cause in HEADROOM_CAUSES for x in f.evidence]
    return (text if text is not None and text in held else None,
            labels.HEADROOM_NOTE if labels.HEADROOM_NOTE in held else None)


def _gpu_contention(cap: Capture, ctx: dict) -> Any:
    """A7 (LC 4.6 steady signature, LC 10 row 4.6): other programs keep the game adapter's engine busy. CUDA
    compute counts as 3D (WT verify log), so an ML job on the game's GPU shows here. No gate: whichever side
    limits the game, a shared GPU is worth knowing."""
    c = _Case(cap, ctx, "gpu_contention")
    e = c.env
    m = fa.gpu_others_median(cap, e.tick_spans)
    if m is None:
        c.lack("gpu_engine", W_STEADY, "other programs' use of the game's GPU was not measured"
               + ("" if e.target.get("adapter_luid") else ": which GPU the game rendered on is unknown"))
        return c.conclude()
    if _contention(e) is None:
        c.against("gpu_engine", W_STEADY, f"other programs used the game's GPU only {m:.0f}% of the time (median of "
                                          f"1 s windows; under {OTHER_GPU_PCT:.0f}%)", m, "%", OTHER_GPU_PCT)
        return c.conclude()
    c.support("gpu_engine", W_STEADY, f"other programs kept the game's GPU {m:.0f}% busy (median of 1 s windows; "
                                      f"{OTHER_GPU_PCT:.0f}% or more)", m, "%", OTHER_GPU_PCT)
    starved = _starved(e)
    if starved:
        c.support("frame_timing", W_STEADY, starved)
    top = _top_gpu_user(e)
    name = None
    if top is not None:
        name, pid, pct, anywhere = top
        if anywhere:           # an older capture: the table's GPU figure is the busiest engine on any adapter
            c.neutral("background", f"the busiest other GPU user in the process table was {name} (process {pid}, "
                                    f"its busiest engine {pct:.0f}% busy, median); that figure covers any GPU, so it "
                                    "may be on another one", pct, "%", OTHER_GPU_PCT)
        else:
            c.neutral("background", f"the busiest other user of the game's GPU in the process table was {name} "
                                    f"(process {pid}, its busiest engine there {pct:.0f}% busy, median)",
                      pct, "%", OTHER_GPU_PCT)
    else:
        c.neutral("background", "which program it was is not in the process table (it lists the 8 busiest by CPU"
                                + (", and of the rest the 4 busiest by disk and the 4 holding the most of each kind of "
                                   "memory)" if _lists_memory(e) else
                                   " and the 4 busiest of the rest by disk)" if _where(e)[1] else ")"))
    store = _store_of(e, name) if name else None
    if name and _windows_itself(name):
        first = _windows_advice(name, f" (process {pid})")
    elif name and _windows_own(e, pid, name):         # the Desktop Window Manager draws every window, for one
        first = _part_advice(name, f" (process {pid})")
    elif store:
        first = _store_advice(name, f" (process {pid})", store)
    else:
        like = LOOKALIKE if name and _lookalike(e, pid, name) else ""
        first = _advice(f"Pause or close {name}{like} while you play" if name else "Find and pause the GPU-heavy program",
                        "Training, rendering, mining or video encoding on the same GPU takes time the game needs; "
                        "lag-doctor never closes programs itself.")
    # Windows' own work cannot move to another GPU, and the store app's is no work to move
    own = bool(name) and (_windows_own(e, pid, name) or store is not None)
    fixes = [first] + ([] if own else [_advice("Or let that work run on another GPU, if this PC has one")])
    return c.conclude(f"Another program kept the game's GPU {m:.0f}% busy" + (f": {_shown_as(name)}" if name else ""),
                      "Other programs used the same GPU as the game, so the game's frames had to wait for it.", fixes)


def _starved(e: _Env) -> str | None:
    """The game looks starved of its GPU (PM 3.2: other processes' work shows as lower GPU busy): under 90 % of
    the refresh, its own GPU work short of each frame (r <= R_CPU) and no CPU thread saturated."""
    fps, hz, r = e.avg_fps, e.refresh, _fin(e.bound.get("r"))
    busiest = _fin(e.bound.get("busiest_thread"))
    if not e.frames_measured or fps is None or not hz or r is None:
        return None
    if fps >= LIMIT_FPS_FRAC * hz or r > fa.R_CPU or (busiest is not None and busiest >= fa.THREAD_BOUND):
        return None
    return (f"and the game ran at {fps:.0f} FPS on a {hz:.0f} Hz screen with its own GPU work only {100 * r:.0f}% of "
            "each frame and no CPU thread saturated: it waited for the GPU")


def _top_gpu_user(e: _Env) -> tuple[str, int, float, bool] | None:
    """(name, pid, median %, measured on any adapter?) of the other process with the most GPU in the others table,
    a tick it was not listed on counting as 0: its use of the game's adapter where the table has it, else of any
    adapter (attribute.game_gpu_pct, A10). Never the game's own processes or lag-doctor's (A10). Where the table lists
    the memory holders (since 2026-11-16), only its rows that read memory count: they list a program holding video
    memory with little CPU, which the rows between leave out, and over every row its median would read 0."""
    game = attribute.game_pids(e.cap)
    tool_pids, tool_names = attribute.tool_processes(e.cap)
    only_memory = _lists_memory(e)
    ticks = 0
    anywhere = False
    seen: dict[tuple[int, str], list[float]] = {}
    for row in e.cap.others if isinstance(e.cap.others, list) else []:
        if not (isinstance(row, (list, tuple)) and len(row) == 2 and fa._bounded(row[0]) is not None
                and isinstance(row[1], (list, tuple))):
            continue
        if only_memory and not _memory_row(row[1]):
            continue
        ticks += 1
        for p in row[1]:
            if not (isinstance(p, (list, tuple)) and len(p) >= 5 and attribute._is_pid(p[0]) and isinstance(p[1], str)):
                continue
            if p[0] in game or p[0] in tool_pids or p[1].lower() in tool_names:
                continue
            gpu, any_adapter = attribute.game_gpu_pct(p)
            anywhere = anywhere or any_adapter
            seen.setdefault((p[0], p[1]), []).append(gpu)
    best = None
    for (pid, name), vals in seen.items():
        m = st.median(vals + [0.0] * (ticks - len(vals)))
        if m > 0 and (best is None or m > best[2]):
            best = (_text(name, 80) or f"process {pid}", pid, m, anywhere)
    return best


def _others_steady(e: _Env) -> float | None:
    """Median CPU of the listed non-game processes per tick (100 = one logical CPU), lag-doctor's own left out as in
    attribute's background signals (item 10)."""
    tool_pids, tool_names = attribute.tool_processes(e.cap)
    sums = []
    for row in e.cap.others if isinstance(e.cap.others, list) else []:
        if isinstance(row, (list, tuple)) and len(row) == 2 and isinstance(row[1], (list, tuple)):
            sums.append(math.fsum(float(x) for x in (fa._bounded(p[2]) for p in row[1]
                                                     if isinstance(p, (list, tuple)) and len(p) >= 3
                                                     and not ((attribute._is_pid(p[0]) and p[0] in tool_pids)
                                                              or (isinstance(p[1], str) and p[1].lower() in tool_names)))
                                  if x is not None and x >= 0))
    return st.median(sums) if sums else None


def _heat_share(e: _Env) -> tuple[float, float, int, int] | None:
    """attribute.heat_share of the capture: one figure for this rule and Diagnosis.stats' gpu_heat_pct."""
    return attribute.heat_share(e.cap)


def _gpu_throttle(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "gpu_throttle")
    e = c.env
    heat = _heat_share(e)                  # heat and the HW power brake only: the power cap has its own column
    old = attribute.cap_in_throttle(cap)   # ... except in a capture saved before that split (item 11)
    limited = _power_cap_item(c)
    if heat is not None:
        full, share, named, n = heat
        if share >= NV_THROTTLE_PCT:
            c.support("gpu_telemetry", W_DIRECT, f"the NVIDIA GPU was held down by {attribute.held_by(cap)} "
                                                 f"{share:.0f}% of the time ({NV_THROTTLE_PCT:.0f}% or more)"
                      + (f", counting only the {named} of {n} readings that named one, since this capture's "
                         "throttle share also held the power cap" if old else ""), share, "%", NV_THROTTLE_PCT)
        elif old and full >= NV_THROTTLE_PCT:      # the share may be the normal power cap of a GPU-bound laptop
            c.lack("gpu_telemetry", W_DIRECT, f"this capture was saved by an earlier lag-doctor, whose throttle share "
                                              f"({full:.0f}% of the time) also held the GPU's normal power cap, and "
                                              f"only {named} of {n} readings named heat or the power brake, so "
                                              "throttling could not be told from the power cap")
        elif limited:        # held down by a lowered power cap instead: no heat is no evidence against that
            c.neutral("gpu_telemetry", f"heat and its power brake held it down only {share:.0f}% of the time",
                      share, "%", NV_THROTTLE_PCT)
        else:                # in a capture saved before the split the share held the power cap too: at most this
            c.against("gpu_telemetry", W_STEADY, f"the GPU was held down by heat or its power brake only "
                                                 f"{full:.0f}% of the time (under {NV_THROTTLE_PCT:.0f}%"
                                                 + (", the power cap included" if old else "") + ")",
                      full, "%", NV_THROTTLE_PCT)
    elif not limited:
        idle, rows = attribute.idle_readings(cap), len(attribute.throttle_readings(cap))
        if idle:          # the counters keep growing at idle, so those readings say nothing either way (item 8)
            c.lack("gpu_telemetry", W_DIRECT, f"the NVIDIA GPU was idle in {'all' if idle == rows else idle} of its "
                                              f"{rows} readings" + ("" if idle == rows else ", and the rest held no "
                                                                    "throttle share") + ", so whether heat held it "
                                              "down could not be told")
        else:
            c.lack("gpu_telemetry", W_DIRECT, "NVML reported no throttle readings")
    temps = e.gpu(G.TEMP_C)
    target = _fin(_dict(e.inv.get("nvidia")).get("temp_target_c"))
    if temps and target:
        hot = st.percentile(temps, 95.0)
        if hot >= target:
            c.support("gpu_telemetry", W_STEADY, f"the GPU reached {hot:.0f} °C, at or above its {target:.0f} °C "
                                                 "target temperature", hot, "°C", target)
    # LC 4.2: a steady cause, whose event-linked variant (FPS sagging with the clock) can only support it. LC 5.2's
    # "contradicts" is for stutter causes: a GPU held down nearly all the time cannot rise at a stutter, and a real
    # recording held down 97 % of the time read as contradicted and dropped out of the summary. A lift that does not
    # support adds nothing, not even a line: "0 of 12 coincided" under "held down 97 %" read as never slowed.
    if _dict(e.causes.get("gpu_throttle")).get("label") == "supports":
        _event_link(c, "gpu_throttle", "gpu_telemetry", "the GPU slowing down")
    _quiet_power_hint(c, gpu=True)
    held = heat is not None and heat[1] >= NV_THROTTLE_PCT
    # what the fans say of it changes the advice and the fan line, never the score
    verdict = attribute.fan_verdict(cap) if held else None
    res = c.conclude("The GPU slows down from heat or power limits",
                     f"The NVIDIA driver held the GPU's clock down for much of {c.env.part}, which lowers the frame "
                     "rate while the GPU is the limit.", _heat_fixes(verdict, e.laptop),
                     _first_cause_ids(e, ("gpu_throttle",)))
    if isinstance(res, Finding):        # how deep, second: context after scoring, never a point for or against
        depth = _nv_depth_text(e, power=limited and not held)
        if depth:
            res.evidence.insert(1, Evidence(depth))
        fans = _fans_text(e, verdict) if held else None     # what the fans did meanwhile, third: never scored
        if fans:
            res.evidence.insert(2 if depth else 1, Evidence(fans))
    return res


def _cooling_advice(laptop: bool | None) -> list[FixSuggestion]:
    """More air, then the power source and mode, worded for the kind of PC (_Env.laptop): a laptop's (True), a
    desktop's (False: no charger and no maker's quiet mode, so that item goes), or words that fit both (None)."""
    if laptop is False:
        return [_advice("Give the case more air flow", "Keep its fans and dust filters clean and unblocked, and check "
                        "the graphics card's own fans speed up when it is hot.")]
    if laptop is None:
        return [_advice("Give the PC more air", "Keep its vents and fans clear of dust; raise a laptop's back."),
                _advice("On a laptop, plug in and use the maker's performance mode rather than a quiet or silent one")]
    return [_advice("Give the laptop more air", "Raise its back, keep the vents clear and clean."),
            _advice("Plug in, and use the maker's performance mode rather than a quiet or silent one")]


def _heat_fixes(v: attribute.FanVerdict | None, laptop: bool | None) -> list[FixSuggestion]:
    """The GPU heat finding's advice, led by what the fans say (attribute.fan_verdict): cleaning when the CPU and GPU
    fans likely ran at full speed, the maker's own fan mode when one was held back, else air first. Only an ASUS
    laptop's fans are read, so those two keep a laptop's words; air first is worded for the kind of PC."""
    air = _advice("Give the laptop more air", "Raise its back, keep the vents clear and clean.")
    plug = _advice("Plug in, and use the maker's performance mode rather than a quiet or silent one")
    cap = _advice("Cap the frame rate a little lower", "A capped GPU runs cooler and holds its clock.")
    if v is not None and v.kind == "full":
        fans = _fan_names(v.topped)
        return [_advice("Clean the laptop's vents and fans", f"{fans[0].upper()}{fans[1:]} likely ran at full speed "
                        "already, so a fan setting is unlikely to help: blow the dust out, and on an older laptop "
                        "fresh thermal paste helps too."), air, plug, cap]
    if v is not None and v.kind == "held":
        fans = _fan_names(v.stopped + v.slow + v.slowed)
        return [_advice("Let the fans run faster", "Use the laptop maker's own fan mode, not a quiet mode or a custom "
                        f"fan curve: {fans} did not keep up while the GPU was hot."
                        + (" A fan that still stands still there needs a repair." if v.stopped else "")),
                air, plug, cap]
    return _cooling_advice(laptop) + [cap]


def _power_cap_item(c: _Case) -> bool:
    """The software power cap (nv_power_cap_pct). While GPU-bound it is the design limit, not throttling, so it
    is context (LC 4.1, 4.2); it counts only as LC 4.2's power-limit variant, the enforced limit held below the
    GPU's default (battery, a quiet mode). The default comes from the inventory's nvidia "power_default_w".
    A reading's share counts only where its own reasons named the cap (attribute.power_cap_readings): the counter
    alone once read 42 % over readings that never named it. True when that variant holds."""
    e = c.env
    rows = attribute.power_cap_readings(e.cap)
    if not rows:
        return False
    share = st.mean([x for _, x, _, _ in rows])
    named = sum(1 for *_, n in rows if n)
    moved = any(raw > 0 and not n for _, _, raw, n in rows)        # the counter moved where the reasons never named it
    only = (f", counting only the {named} of {len(rows)} readings that named it (the driver's counter also moved in "
            "readings that did not)" if moved else "")
    limits = [w for w in e.gpu(G.POWER_LIMIT_W) if w > 0]
    limit = st.median(limits) if limits else None
    default = _fin(_dict(e.inv.get("nvidia")).get("power_default_w"))
    if share >= NV_THROTTLE_PCT and limit is not None and default and limit < default:
        # a desktop has no battery, so its lower cap comes from a quiet mode or a tuning tool (an overclocking utility)
        lowered = "set lower by a quiet mode or a tuning tool" if e.laptop is False else "on battery or in a quiet mode"
        c.support("gpu_telemetry", W_STEADY, f"the GPU sat at its power cap {share:.0f}% of the time with the cap at "
                                             f"{limit:.0f} W, below its {default:.0f} W default ({lowered}){only}",
                  share, "%", NV_THROTTLE_PCT)   # LC 4.2
        return True
    if share > 0:
        c.neutral("gpu_telemetry", f"the GPU sat at its software power cap {share:.0f}% of the time: the normal limit "
                                   "of a GPU running flat out, not throttling"   # LC 4.1
                  + ("" if default else "; whether the cap was below the GPU's default was not recorded") + only,
                  share, "%", NV_THROTTLE_PCT)
    return False


def _quiet_power_hint(c: _Case, *, gpu: bool) -> None:
    """LC 4.2, 4.5, 4.12: a quiet power plan, battery or power saving make throttling more likely (static, +1). For
    the GPU never a CPU-only plan setting (its cap, boost off): a Windows plan sets no GPU limit."""
    held, held_end = _power_split(c.env)[:2]
    for kind, why in held + held_end:        # what held, on either read's word
        if gpu and kind == "plan_cpu":
            continue
        c.support("static", W_STATIC, why)
        return


def _cpu_throttle(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "cpu_throttle")
    e = c.env
    limit = e.sys(S.CPU_PERF_LIMIT_PCT)
    thermal = e.sys(S.THERMAL_LIMIT_PCT)
    perf_rows = e.sys_rows(S.CPU_PERF_PCT)
    held = False
    if limit:
        share = sum(1 for x in limit if x < 100.0) / len(limit)
        if share >= CPU_LIMIT_SHARE:
            held = True
            c.support("cpu_limits", W_STEADY, f"the CPU was held below full speed (% Performance Limit under 100) in "
                                              f"{100 * share:.0f}% of samples ({100 * CPU_LIMIT_SHARE:.0f}% or more)",
                      100 * share, "%", 100 * CPU_LIMIT_SHARE)
    if thermal and min(thermal) < 100.0:
        held = True
        c.support("cpu_limits", W_STEADY, f"the CPU's thermal zone limited it to {min(thermal):.0f}% (passive limit)",
                  min(thermal), "%", 100.0)
    level = st.median([v for _, v in perf_rows]) if perf_rows else None
    slow = level is not None and level <= CPU_SLOW_PCT
    if slow:          # item 2: the level itself; the limit flags and the drop below can all miss a mode set outside Windows
        c.support("cpu_limits", W_STEADY, f"the CPU ran at a median {level:.0f}% of its base clock ({CPU_SLOW_PCT:.0f}% "
                                          f"or less), below full speed for most of {e.part}"
                  + ("" if held else ", though Windows reported no power or thermal limit"), level, "%", CPU_SLOW_PCT)
    dropped = None                        # None: too few speed samples to compare the start with the rest
    if len(perf_rows) >= 2 * PERF_MIN_SAMPLES:
        t0 = perf_rows[0][0]
        split = t0 + min(PERF_BASE_S, (perf_rows[-1][0] - t0) / 3.0)
        first = [v for t, v in perf_rows if t <= split]
        rest = [v for t, v in perf_rows if t > split]
        if len(first) >= PERF_MIN_SAMPLES and len(rest) >= PERF_MIN_SAMPLES:
            a, b = st.median(first), st.median(rest)
            dropped = a > 0 and b <= (1.0 - CPU_PERF_DROP) * a
            if dropped:
                held = True
                c.support("cpu_limits", W_STEADY, f"the CPU's speed fell from {a:.0f}% to {b:.0f}% of its base clock "
                                                  f"({100 * CPU_PERF_DROP:.0f}% or more down)", b, "%", (1 - CPU_PERF_DROP) * a)
    if not (limit or thermal or perf_rows):
        c.lack("cpu_limits", W_STEADY, "no CPU speed or limit counters were read")
    elif not (held or slow):              # say what was measured: "full speed" once stood for a median 70 % of base
        speed = "" if level is None else f", and the CPU ran at a median {level:.0f}% of its base clock" + \
            (" with no speed drop" if dropped is False else "")
        c.against("cpu_limits", W_STEADY, "Windows reported no power or thermal limit" + speed)
    busiest = _fin(e.bound.get("busiest_thread"))
    upper = any(isinstance(n, str) and fa.THREAD_UPPER_NOTE in n for n in e.bound.get("notes") or [])
    # A6: under the CPU verdicts (every core busy is CPU-bound too, LC 4.5) and an older capture's figure past VSync's
    # work edge, a thread's share of a CPU is not what decides whether CPU speed matters
    if busiest is not None and busiest < CPU_BUSY_FOR_THROTTLE and e.verdict not in ("cpu_main", "cpu_all") \
            and not upper:
        open_ = _cpu_not_ruled_out(e) is not None       # never "not what holds it back" beside "not ruled out"
        used = math.floor(100 * busiest)                 # under the 70 %: never shown as 70 (learnings)
        c.against("cpu_threads", W_STEADY,
                  (f"the game's busiest thread used {used}% of a CPU, under the "
                   f"{100 * CPU_BUSY_FOR_THROTTLE:.0f}% at which CPU speed starts to matter") if open_ else
                  (f"the game's busiest thread used only {used}% of a CPU, so CPU speed is not what holds it back"),
                  100 * busiest, "%", 100 * CPU_BUSY_FOR_THROTTLE)
    if _dict(e.causes.get("cpu_throttle")).get("label") == "supports":       # LC 4.5: as gpu_throttle
        _event_link(c, "cpu_throttle", "cpu_limits", "the CPU slowing down")
    _quiet_power_hint(c, gpu=False)
    if e.laptop is False:                 # a desktop: no charger or maker's quiet mode, its cooler instead
        cooling = [_advice("Check the CPU cooler", "Make sure its fan spins and its heatsink and the case's filters are "
                           "free of dust.")]
        outside = "a power limit or eco mode set outside Windows, in the BIOS or the board maker's tool,"
    else:                                 # the power source and mode first here, then air
        cooling = _cooling_advice(e.laptop)[::-1]
        outside = ("a power mode set outside Windows, such as the laptop maker's quiet mode," if e.laptop else
                   "a power mode set outside Windows, such as a laptop maker's quiet mode or a power limit in the BIOS,")
    fixes = cooling + [_advice("Cap the frame rate a little lower", "Less CPU work per second means less heat.")]
    if slow and not held:                 # only the level: no limit Windows saw, so no heat or power claim either
        return c.conclude("The CPU ran below its base clock",
                          f"The processor ran below its base clock for most of {e.part} while Windows reported no "
                          f"limit; {outside} can hold it there.", fixes, _first_cause_ids(e, ("cpu_throttle",)))
    return c.conclude("The CPU slows down from heat or power limits",
                      "Windows reported the processor running below its full speed while the game needed it.", fixes,
                      _first_cause_ids(e, ("cpu_throttle",)))


def _vram_overflow(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "vram_overflow")
    e = c.env
    game = e.game_adapter
    if _is_integrated(game):
        return Cleared("vram_overflow", _sentence(f"the game runs on {_name(game)}, an integrated GPU that uses system "
                                                  "memory by design, so its video memory cannot overflow"))
    size = _fin(game.get("vram_mb")) if game else None
    used = e.sys(S.VRAM_USED_MB)
    shared_rows = e.sys_rows(S.GAME_SHARED_MB)
    full = False
    if not size or size <= 0:
        c.lack("gpu_engine", W_STEADY, "the video memory size of the game's GPU is unknown")
    elif used:
        top = st.percentile(used, 95.0)
        full = top >= VRAM_FULL_FRAC * size
        if full:
            c.support("gpu_engine", W_STEADY, f"video memory was {top / 1024:.1f} of {size / 1024:.1f} GB full "
                                              f"({100 * top / size:.0f}%, {100 * VRAM_FULL_FRAC:.0f}% or more)",
                      100 * top / size, "%", 100 * VRAM_FULL_FRAC)
        else:
            c.against("gpu_engine", W_STEADY, f"video memory was at most {100 * top / size:.0f}% full",
                      100 * top / size, "%", 100 * VRAM_FULL_FRAC)
    else:
        c.lack("gpu_engine", W_STEADY, "the GPU memory counters were not read")
    if shared_rows and full:     # LC 4.3: shared use only means a spill while dedicated memory is pinned
        vals = [v for _, v in shared_rows]
        peak = max(vals)
        k = max(1, len(vals) // 10)            # the median of the first and of the last tenth, a step apart in time
        head, tail = shared_rows[:k], shared_rows[-k:]
        minutes = (st.median([t for t, _ in tail]) - st.median([t for t, _ in head])) / 60.0
        rise = ((st.median([v for _, v in tail]) - st.median([v for _, v in head])) / minutes
                if minutes > 0 else 0.0)
        if peak > SHARED_SPILL_MB:
            c.support("gpu_engine", W_STEADY, f"the game spilled {peak:.0f} MB into shared system memory "
                                              f"(over {SHARED_SPILL_MB:.0f} MB)", peak, "MB", SHARED_SPILL_MB)
        elif rise >= SHARED_RISE_MB_PER_MIN:
            c.support("gpu_engine", W_STEADY, f"the game's shared GPU memory grew {rise:.0f} MB a minute "
                                              f"({SHARED_RISE_MB_PER_MIN:.0f} or more)", rise, "MB/min",
                      SHARED_RISE_MB_PER_MIN)
    _event_link(c, "vram_overflow", "gpu_engine", "video memory spilling over")
    when = _when(e, S.VRAM_USED_MB, lambda v: v >= VRAM_FULL_FRAC * size) if full else []
    fixes = [_advice("Lower texture quality and the render resolution"),
             _advice("Turn off ray tracing or frame generation", "Both take extra video memory."),
             _held_advice(e, "vram", VRAM_ADVICE, when or EVERYWHERE,
                          "while video memory was full" if when else f"during {e.part}", VRAM_MIN_MB)]
    return c.conclude("Video memory is full", "The game needs more video memory than the GPU has, so data spills "
                                              "into slower system memory and frames stall while it moves.", fixes,
                      _first_cause_ids(e, ("vram_overflow",)))


def _ram_pressure(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "ram_pressure")
    e = c.env
    ram_gb = _fin(e.inv.get("ram_gb"))
    avail = e.sys(S.RAM_AVAIL_MB)
    commit = e.sys(S.COMMIT_PCT)
    commit_top = max(commit) if commit else None
    roomy = False                         # RAM stayed free: what ran short, if anything, was the commit limit
    if avail:
        low = min(avail)
        total = ram_gb * 1024.0 if ram_gb and ram_gb > 0 else None
        if total and low < RAM_CRIT_FRAC * total or low < RAM_CRIT_MB:
            c.support("memory", W_STEADY, f"free RAM fell to {low:.0f} MB" + (f" of {total / 1024:.1f} GB" if total else "")
                      + f" (critical: under {100 * RAM_CRIT_FRAC:.0f}% or {RAM_CRIT_MB:.0f} MB)", low, "MB",
                      RAM_CRIT_FRAC * total if total else RAM_CRIT_MB)
        elif total and low < RAM_WARN_FRAC * total:
            c.support("memory", W_STEADY, f"free RAM fell to {low:.0f} MB of {total / 1024:.1f} GB "
                                          f"(under {100 * RAM_WARN_FRAC:.0f}%)", low, "MB", RAM_WARN_FRAC * total)
        elif total and commit_top is not None and commit_top > COMMIT_CRIT_PCT:
            # item 7: the commit limit is RAM plus the page file, so free RAM is no evidence against reaching it
            # (the first real capture: 89-99.9 % committed all session with 7.9 GB or more of RAM free)
            roomy = True
            c.neutral("memory", f"at least {low / 1024:.1f} GB of {total / 1024:.1f} GB RAM stayed free "
                                f"({100 * low / total:.0f}%), so what ran short was the page file", low, "MB",
                      RAM_WARN_FRAC * total)
        elif total:
            c.against("memory", W_STEADY, f"at least {low / 1024:.1f} GB of {total / 1024:.1f} GB RAM stayed free "
                                          f"({100 * low / total:.0f}%)", low, "MB", RAM_WARN_FRAC * total)
        else:
            c.neutral("memory", f"at least {low:.0f} MB of RAM stayed free (the RAM size is unknown)")
    faults = e.sys(S.HARD_FAULTS_PS)
    if faults:
        hi = st.percentile(faults, 95.0)
        if hi > FAULTS_WARN_PS and roomy:    # LC 4.7: file reads count as hard faults too: with RAM free, no pressure
            c.neutral("memory", f"Windows read {hi:,.0f} pages a second from disk, which with RAM free is file reads "
                                "more than memory pressure", hi, "/s", FAULTS_WARN_PS)
        elif hi > FAULTS_WARN_PS:
            c.support("memory", W_STEADY, f"Windows read {hi:,.0f} pages a second from disk to satisfy memory "
                                          f"(over {FAULTS_WARN_PS:,.0f})", hi, "/s", FAULTS_WARN_PS)
    if commit_top is not None:
        if commit_top > COMMIT_CRIT_PCT:
            c.support("memory", W_STEADY, f"committed memory reached {commit_top:.0f}% of the limit (critical over "
                                          f"{COMMIT_CRIT_PCT:.0f}%)", commit_top, "%", COMMIT_CRIT_PCT)
        elif commit_top > COMMIT_WARN_PCT:
            c.support("memory", W_STATIC, f"committed memory reached {commit_top:.0f}% of the limit (over "
                                          f"{COMMIT_WARN_PCT:.0f}%)", commit_top, "%", COMMIT_WARN_PCT)
    if not (avail or faults or commit):
        c.lack("memory", W_STEADY, "no memory counters were read")
    # attribution counts paging only while RAM is nearly full, so with RAM free it can never coincide with the events:
    # its "contradicts" then says nothing about the page file (a real recording's 99.9 % commit charge cancelled out)
    _event_link(c, "memory_paging", "memory", "Windows paging memory to disk", contradict=not roomy)
    if roomy:
        fixes = [_advice("Let Windows manage the page file size, or make it larger",
                         "Search the Start menu for \"View advanced system settings\", then Performance: Settings > "
                         "Advanced > Virtual memory."),
                 _commit_advice(e)]
        return c.conclude("Windows nearly ran out of memory to hand out: the page file is small",
                          "Programs had reserved almost all the memory Windows can promise (RAM plus the page file) "
                          "while RAM itself stayed free. At that limit a program that asks for more, the game "
                          "included, can stall while the page file grows, or fail to get it.", fixes,
                          _first_cause_ids(e, ("memory_paging",)))
    total = ram_gb * 1024.0 if ram_gb and ram_gb > 0 else None
    low_mb = max(RAM_WARN_FRAC * total, RAM_CRIT_MB) if total else RAM_CRIT_MB      # the finding's own floors
    when = _when(e, S.RAM_AVAIL_MB, lambda v: v < low_mb)
    if when:
        held = _held_advice(e, "ram", MEM_ADVICE, when, "while free RAM was low", MEM_MIN_MB, BROWSERS)
    elif commit_top is not None and commit_top > COMMIT_WARN_PCT:   # made by the commit charge: who reserved it
        held = _commit_advice(e)
    else:
        held = _held_advice(e, "ram", MEM_ADVICE, EVERYWHERE, f"during {e.part}", MEM_MIN_MB, BROWSERS)
    fixes = [held, _advice("Keep the page file system-managed"), _advice("Add RAM if this happens often")]
    return c.conclude("The PC is low on RAM", "Free memory ran short, so Windows moved memory to and from the disk "
                                              "while the game ran, which stalls frames.", fixes,
                      _first_cause_ids(e, ("memory_paging",)))


# ---------------------------------------------------------------------------------- setup ---

def _power_problems(e: _Env, p: dict | None = None) -> list[tuple[str, str]]:
    """What in the power settings holds the PC back, as (kind, plain words). Kinds: "battery", "saver", "mode",
    "mode_saver" (Windows' effective mode under battery saver), "plan_cpu" (the plan caps the CPU or turns boost off:
    CPU only), "plan_cooling", "oem" (the maker's quiet mode, seen through the plan its tool switches to), "plan_name"
    (a quiet name, in a capture without the plan's settings). `p`: the power settings to judge (inventory power or
    power_end), the start's by default."""
    p = e.power if p is None else p
    out: list[tuple[str, str]] = []
    if p.get("on_battery") is True:
        pct = fa._bounded(p.get("battery_pct"))
        out.append(("battery", f"the {'laptop' if e.laptop else 'PC'} ran on battery"
                    + (f" ({pct:.0f}%)" if pct is not None else "")))
    if p.get("saver") is True:
        out.append(("saver", "battery saver is on"))
    mode = p.get("effective_mode")
    if mode in LOW_POWER_MODES:          # battery saver's own mode is that setting's ("mode_saver"), not the slider's
        out.append(("mode_saver" if mode == "battery_saver" else "mode",
                    f"Windows' effective power mode is {str(mode).replace('_', ' ')}"))
    if labels.power_mode(p) == "best_efficiency":
        out.append(("mode", "the power mode is set to Best power efficiency"))
    name = _text(p.get("scheme_name"), 80)
    plan = "the active power plan" + (f" \"{name}\"" if name else "")
    held = _plan_held_back(e, p)
    for kind in ("plan_cpu", "plan_cooling"):
        said = [text for k, text in held or [] if k == kind]
        if said:
            out.append((kind, f"{plan} " + " and ".join(said)))
    quiet_mode = _oem_quiet_mode(e, p)
    if quiet_mode:
        out.append(("oem", f"Armoury Crate's quiet mode looks to be on: the active power plan \"{quiet_mode}\" is the "
                           "one it switches to in that mode, which lowers fan speed and power limits outside Windows' "
                           "own plan settings"))
    elif held is None and name and _has_word(name, QUIET_PLAN_WORDS):      # its settings unknown: its name only
        out.append(("plan_name", f"the active power plan is \"{name}\", a quiet, power-saving plan"))
    return out


def _plan_held_back(e: _Env, p: dict | None = None) -> list[tuple[str, str]] | None:
    """What the active plan's own processor settings hold back on the power source in use, as ("plan_cpu" or
    "plan_cooling", words) ([] = nothing); None when the capture has none of them (saved before lag-doctor read them,
    or Windows would not say). The performance-core cap counts only on a hybrid CPU, the only kind it limits."""
    p = e.power if p is None else p
    plan = _dict(p.get("plan"))
    battery = p.get("on_battery") is True
    side = "dc" if battery else "ac"
    max_cpu = _setting_index(plan.get(f"max_cpu_{side}"), PLAN_FULL_CPU)
    max_p = _setting_index(plan.get(f"max_cpu1_{side}"), PLAN_FULL_CPU)
    boost = _setting_index(plan.get(f"boost_{side}"), 6)
    cooling = _setting_index(plan.get(f"cooling_{side}"), 1)
    if max_cpu is None and max_p is None and boost is None and cooling is None:
        return None
    out = []
    if max_cpu is not None and max_cpu < PLAN_FULL_CPU:
        out.append(("plan_cpu", f"caps the CPU at {max_cpu}% of its speed"))
    if max_p is not None and max_p < PLAN_FULL_CPU and _dict(e.inv.get("cpu")).get("hybrid") is True:
        out.append(("plan_cpu", f"caps the CPU's performance cores at {max_p}% of their speed"))
    if boost == PLAN_BOOST_OFF:
        out.append(("plan_cpu", "turns CPU boost off"))
    if not battery and cooling == PLAN_COOLING_PASSIVE:     # on battery, passive is Windows' own default
        out.append(("plan_cooling", "slows the CPU before it speeds up the fans"))
    return out


def _oem_quiet_mode(e: _Env, p: dict | None = None) -> str | None:
    """The active plan's name when the maker's quiet mode looks to be on, else None. Armoury Crate switches the
    Windows plan to one named for its operating mode (Silent, Performance, Turbo: 163 such switches by
    ArmouryCrate.UserSessionHelper.exe in this laptop's System log, read 2026-11-05), so a quiet-named active plan
    while Armoury Crate runs is its quiet mode, whatever the plan's own Windows settings say."""
    name = _text((e.power if p is None else p).get("scheme_name"), 80)
    tools = [t for t in _dict(e.inv.get("oem")).get("tools") or [] if isinstance(t, str)]
    if e.laptop is False:      # the plan switching was read on a laptop only: a desktop's plan is judged by its settings
        return None
    if name and _has_word(name, QUIET_PLAN_WORDS) and any("armoury" in t.lower() for t in tools):
        return name
    return None


def _ghelper(e: _Env) -> bool:
    """G-Helper ran while lag-doctor recorded (inventory oem.tools), under its own name or a renamed download such as
    "GHelper (1).exe". A tool alone is never a problem: only what it set is."""
    tools = _dict(e.inv.get("oem")).get("tools")
    return isinstance(tools, list) and any(isinstance(t, str) and t.lower().startswith("ghelper") for t in tools)


def _gpu_limit_lowered(e: _Env) -> tuple[float, float] | None:
    """(the GPU's enforced power limit for most of the capture, its default) when the first is below the second
    (NVML; the default from inventory nvidia.power_default_w), else None."""
    limits = [w for w in e.gpu(G.POWER_LIMIT_W) if w > 0]
    default = _fin(_dict(e.inv.get("nvidia")).get("power_default_w"))
    if not limits or not default:
        return None
    limit = st.median(limits)
    return (limit, default) if limit < default else None


def _setting_index(value: Any, top: int) -> int | None:
    """A power setting's stored index, an int from 0 to `top`; anything else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= top else None


def _has_word(name: str, words: Iterable[str]) -> bool:
    """`name` holds one of `words` as a whole word: "eco" is in "Eco mode", never in "ASUS Recommended"."""
    return any(re.search(rf"\b{re.escape(w)}\b", name, flags=re.IGNORECASE) for w in words)


def _better_scheme(e: _Env, p: dict | None = None) -> tuple[str, str] | None:
    """The plan to switch to: Balanced if this PC lists it (LC 4.12), else a listed performance plan. `p`: the power
    settings whose active plan it replaces, the start's by default."""
    active = str((e.power if p is None else p).get("scheme_guid") or "").lower()
    schemes = []
    for s in e.power.get("schemes") or []:
        if isinstance(s, (list, tuple)) and len(s) == 2 and isinstance(s[0], str) and isinstance(s[1], str):
            guid = s[0].strip("{}").lower()
            if GUID_RE.fullmatch(guid):
                schemes.append((guid, _text(s[1], 80) or guid))
    for guid, name in schemes:
        if guid == BALANCED_GUID and guid != active:
            return guid, name
    for guid, name in schemes:
        if guid != active and _has_word(name, PERFORMANCE_PLAN_WORDS):
            return guid, name
    return None


def _power_group(kind: str) -> str:
    """The setting a kind of _power_problems is about: the plan's own settings and its name are one, the plan, and
    Windows' effective mode under battery saver is battery saver's."""
    return "plan" if kind in PLAN_KINDS else "saver" if kind == "mode_saver" else kind


def _unread_power_kinds(e: _Env, p: dict) -> set[str]:
    """The kinds of _power_problems that the power settings `p` cannot show either way, since what each is judged from
    was not read there, or never shows it: a read missing a kind tells nothing of it, so the kind never counts as gone
    or new by that read. A plan whose own settings were read is never judged by its name, and one whose settings were
    not, never by them; on battery a passive plan is Windows' own default, never a problem there. Windows' effective
    mode while a game or a headset has the PC says nothing of the power mode set, so it judges nothing."""
    out = set()
    if p.get("on_battery") is None:
        out.add("battery")
    if p.get("saver") is None:
        out |= {"saver", "mode_saver"}
    # Without the slider a plan's power mode is Windows' effective mode, which a High performance type plan lowers
    # only under battery saver, its own setting: so read there, it judges the mode whatever a game made Windows say.
    if labels.power_mode(p) is None and not (labels.plan_has_power_mode(p) is False and (
            p.get("effective_mode") not in (None,) + EFFECTIVE_MODES_MASKING
            or p.get("personality") == "high_performance" and p.get("saver") is not None)):
        out.add("mode")
    out |= {"plan_cpu", "plan_cooling"} if _plan_held_back(e, p) is None else {"plan_name"}
    if p.get("on_battery") is True:
        out.add("plan_cooling")
    if _text(p.get("scheme_name"), 80) is None:
        out |= {"oem", "plan_name"}
    return out


def _power_split(e: _Env) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]],
                                   list[tuple[str, str]], set[str]]:
    """The power problems from the settings read as the recording started and again as it stopped (inventory
    power_end), compared by the setting each is about (_power_group): (held, held on the stop's word, start only, stop
    only, the settings both reads showed a problem of). Held: both reads show the setting holding the PC back, said in
    the start's words, or the start's read alone does where the stop's could not judge the kinds it showed. Held on the
    stop's word: the stop's read alone shows it, where the start's could not judge it. Start only and stop only: the
    other read could judge it and showed nothing of it. A capture without the stop's read holds the start's alone."""
    start = _power_problems(e)
    if e.power_end is None:
        return start, [], [], [], set()
    end = _power_problems(e, e.power_end)
    unread_start, unread_end = _unread_power_kinds(e, e.power), _unread_power_kinds(e, e.power_end)
    start_groups, end_groups = {_power_group(k) for k, _ in start}, {_power_group(k) for k, _ in end}

    def judged(items: list[tuple[str, str]], group: str, unread: set[str]) -> bool:
        """The other read could judge every kind of `group` that `items` show."""
        return not ({k for k, _ in items if _power_group(k) == group} & unread)
    return ([(k, t) for k, t in start
             if _power_group(k) in end_groups or not judged(start, _power_group(k), unread_end)],
            [(k, t) for k, t in end
             if _power_group(k) not in start_groups and not judged(end, _power_group(k), unread_start)],
            [(k, t) for k, t in start
             if _power_group(k) not in end_groups and judged(start, _power_group(k), unread_end)],
            [(k, t) for k, t in end
             if _power_group(k) not in start_groups and judged(end, _power_group(k), unread_start)],
            start_groups & end_groups)


def _power_fixes(e: _Env, p: dict, kinds: set[str]) -> list[FixSuggestion]:
    """The fixes for the power problems of `kinds`, as the power settings `p` show them (the start's, or the stop's for
    a problem only it showed)."""
    fixes: list[FixSuggestion] = []
    name = _text(p.get("scheme_name"), 80)
    # Switch plans only for a plan whose own settings hold the PC back. Under Armoury Crate the plan only marks its
    # mode: switching the Windows plan would not change the fan and power mode it sets.
    better = _better_scheme(e, p) if kinds & PLAN_KINDS else None
    if better:
        fixes.append(FixSuggestion(title=f"Switch the power plan from \"{name}\" to \"{better[1]}\"",
                                   detail="A standard Windows setting; lag-doctor saves the current plan first.",
                                   fix_id="power_plan", params={"scheme": better[0]}))
    if "battery" in kinds:
        fixes.append(_advice("Plug in the charger while gaming", "Windows and the GPU driver cap power on battery."))
    if "saver" in kinds:
        fixes.append(_advice("Turn off battery saver while gaming"))
    # Never point at a control the plan does not have: a High performance or Power saver type plan has no power mode.
    if kinds & {"mode", "mode_saver"} and labels.plan_has_power_mode(p) is not False:
        fixes.append(_advice("Set the power mode to Best performance", "Settings > System > Power & battery."))
        # G-Helper's Silent mode switches Windows' power mode to Best power efficiency by default, and sets it again
        # each time it applies its own mode (G-Helper's source at f4b1435: app/Mode/ModeControl.cs, SetPerformanceMode;
        # app/Mode/PowerNative.cs, SetPowerMode), so its own mode is the one to change, first.
        if _ghelper(e) and (labels.power_mode(p) == "best_efficiency" or p.get("effective_mode") == "better_battery"):
            fixes.insert(0, _advice("Switch G-Helper to Balanced or Turbo",
                                    "G-Helper looks to have set this: by default it pairs its Silent mode with "
                                    "Windows' Best power efficiency, and Silent also lowers the laptop's own fan and "
                                    "power mode, which Windows' power mode setting does not change."))
    if "oem" in kinds:
        fixes.append(_advice("Set Armoury Crate's operating mode to Performance or Turbo",
                             "Its quiet mode lowers fan speed and power limits, which no Windows plan setting shows."))
    return fixes


def _both_reads_fixes(e: _Env, from_start: list[tuple[str, str]],
                      from_end: list[tuple[str, str]]) -> list[FixSuggestion]:
    """_power_fixes for the problems the start's read showed, then for those the stop's read showed, each fix once:
    the power mode's fix serves both it and battery saver's own mode, which may come one from each read."""
    fixes = _power_fixes(e, e.power, {k for k, _ in from_start})
    if e.power_end is not None and from_end:
        fixes += [f for f in _power_fixes(e, e.power_end, {k for k, _ in from_end})
                  if all(f.title != g.title for g in fixes)]
    return fixes


def _cleared_power_parts(e: _Env, p: dict) -> dict[str, str]:
    """What power_plan's cleared text says of the power settings `p`, by setting, in the order it says them."""
    out = {"source": ("on mains power" if e.laptop is False else "plugged in")      # a desktop has nothing to unplug
                     if p.get("on_battery") is False else "power source unknown"}
    if p.get("saver") is False and e.laptop is not False:               # nor a battery to save
        out["saver"] = "battery saver off"
    name = _text(p.get("scheme_name"), 80)
    if name:
        out["plan"] = f"power plan \"{name}\"" + (", whose own settings let the CPU run at full speed"
                                                  if _plan_held_back(e, p) == [] else "")
    mode = labels.power_mode(p)          # a plan type without the slider has no power mode to cite
    if mode:
        out["mode"] = f"power mode {mode.replace('_', ' ')}"
    return out


def _power_plan(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "power_plan")
    e = c.env
    p = e.power
    known = [k for k in ("on_battery", "saver", "slider", "effective_mode", "scheme_name") if p.get(k) is not None]
    if not known:
        c.lack("static", W_DIRECT, "the power settings were not read")
        return c.conclude()
    held_start, held_end, gone, came, both = _power_split(e)
    problems = held_start + held_end
    end_items = _power_problems(e, e.power_end) if e.power_end is not None else []
    if not problems and not gone and not came:
        said = _cleared_power_parts(e, p)
        text = ", ".join(said.values())
        if e.power_end is not None:
            end = _cleared_power_parts(e, e.power_end)
            changed = [v for k, v in end.items() if said.get(k) != v]
            text += (BOTH_READS if end == said else
                     f"; when the recording stopped, {', '.join(changed)}" if changed else "")
        c.against("static", W_DIRECT, text)
        return c.conclude()
    moved = ([f"{'; '.join(t for _, t in gone)}. That was so when the recording started, but no longer when it "
              "stopped"] if gone else []) + \
        ([f"{'; '.join(t for _, t in came)}. That was so when the recording stopped, though not when it started"]
         if came else [])
    if not problems and not (gone and came):
        # One read only showed it: it held for some part, and when it changed was not recorded, so it is static support
        # at its lowest weight, and the CPU's limits are no evidence for it: they may have had any other cause.
        c.support("static", W_STATIC, " ".join(_sentence(m) for m in moved))
        lead = ("Power saving was on when the recording started but not when it stopped" if gone else
                "Power saving was off when the recording started but on when it stopped")
        held_back = ("the CPU" if all(k in ("plan_cpu", "plan_cooling") for k, _ in gone + came) else
                     "the CPU and GPU")       # a Windows plan's own settings hold the CPU alone
        return c.conclude("Power saving was on only part of the time",
                          f"{lead}, so it held {held_back} back for part of the time. lag-doctor reads the power "
                          "settings only at those two moments, so when it changed is not known.",
                          _both_reads_fixes(e, gone, came))
    # Each held setting once, in order: both reads named only for the words both reads said; each read's words where
    # they share none (another battery level, another plan); the rest, and what one read alone could judge, on its
    # word, as before.
    same: list[str] = []
    differ: list[str] = []
    once: list[str] = []
    if not problems:
        # Power saving at both reads, by other settings (Best power efficiency at the start, battery saver at the stop):
        # it held the PC back throughout, said as each read found it, and fixed as the PC is now.
        differ.append(f"{'; '.join(t for _, t in gone)} when the recording started, and "
                      f"{'; '.join(t for _, t in came)} when it stopped")
        moved = []
    for group in dict.fromkeys(_power_group(k) for k, _ in problems):
        said = [t for k, t in problems if _power_group(k) == group]
        if group not in both:
            once += said
            continue
        end_said = [t for k, t in end_items if _power_group(k) == group]
        common = [t for t in said if t in end_said]
        if common:
            same += common
            once += [t for t in said if t not in common] + [t for t in end_said if t not in said]
        else:
            differ.append(f"{'; '.join(said)} when the recording started, and {'; '.join(end_said)} when it stopped")
    told = differ + once
    c.support("static", W_DIRECT, "; ".join(([f"{'; '.join(same)}{BOTH_READS}"] if same else []) + told))
    for text in moved:
        c.neutral("static", text)
    limit = e.sys(S.CPU_PERF_LIMIT_PCT)
    if limit:
        share = sum(1 for x in limit if x < 100.0) / len(limit)
        if share >= CPU_LIMIT_SHARE:
            c.support("cpu_limits", W_STEADY, f"and the CPU was held below full speed in {100 * share:.0f}% of samples",
                      100 * share, "%", 100 * CPU_LIMIT_SHARE)
    # No GPU heat here: a Windows plan sets no GPU limit, and a hot GPU is gpu_throttle's evidence, not the plan's.
    # Counting it once made a plan that set the CPU exactly as Balanced does the top cause, with a switch to
    # Balanced that changed only the screen brightness. The maker's quiet mode does set the GPU's power limit, so a
    # limit held below the GPU's default counts for it, and for it alone.
    quiet_mode = _oem_quiet_mode(e) or (_oem_quiet_mode(e, e.power_end) if e.power_end is not None else None)
    lowered = _gpu_limit_lowered(e) if any(k == "oem" for k, _ in problems) else None
    if lowered:
        c.support("gpu_telemetry", W_STEADY, f"the GPU's power limit sat at {lowered[0]:.0f} W for most of "
                                             f"{e.part}, below its {lowered[1]:.0f} W default", lowered[0], "W",
                  lowered[1])
    # A setting both reads showed is fixed as the stop's read found it: the later read, and the PC as it is now.
    fixes = (_both_reads_fixes(e, [(k, t) for k, t in held_start if _power_group(k) not in both],
                               held_end + [(k, t) for k, t in end_items if _power_group(k) in both]) if problems else
             _both_reads_fixes(e, [], came))
    windows = [text for kind, text in problems + gone + came if kind != "oem"]
    if not windows:                           # only the maker's quiet mode
        return c.conclude(f"Armoury Crate's quiet mode is holding the {'laptop' if e.laptop else 'PC'} back",
                          f"The active power plan \"{quiet_mode}\" is the one Armoury Crate switches to in its quiet "
                          "mode, which lowers fan speed and power limits, so the CPU and GPU run slower to stay quiet.",
                          fixes)
    return c.conclude("Power saving is holding the PC back", _sentence("; ".join(same + told)) +
                      " Power saving lowers how fast the CPU and GPU may run.", fixes)


def _refresh_rate(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "refresh_rate")
    e = c.env
    d = e.display
    if d is None:
        c.lack("static", W_DIRECT, "the game's display was not found")
        return c.conclude()
    hz, top = _fin(d.get("hz")), _fin(d.get("max_hz"))
    screen = _screen_name(d)
    if hz is None or top is None or hz <= 0 or top <= 0:
        c.lack("static", W_DIRECT, f"the refresh rates of {screen} were not read")
        return c.conclude()
    if top - hz <= REFRESH_SLACK_HZ:
        c.against("static", W_DIRECT, f"{screen} already runs at its maximum, {hz:.0f} Hz", hz, "Hz", top)
        return c.conclude()
    even = _evenly_shown(e)
    own = _own_fps(e) if even is not None else None
    if even is not None and own is not None:
        # The rate shows the game evenly and the maximum could not show it as fast evenly: a real recording at
        # 120 Hz was told to go back to the 144 Hz that juddered. Where VSync only rounded a slower game down to
        # the even rate (30 FPS on a 60 Hz screen, a GPU that could make 45), the maximum shows it faster: offered.
        rate = hz / even[0]
        best = top / math.ceil(top / (own * (1 + EVEN_FIT)))
        if best < rate * (1 - EVEN_FIT):
            limit = (f"the game is capped at {own:.0f} FPS" if e.verdict == "capped" else
                     f"the game could make about {own:.0f} FPS")
            return Cleared("refresh_rate", _sentence(
                f"{screen} runs at {hz:.0f} Hz, below its {top:.0f} Hz maximum, but there {100 * even[1]:.0f}% of "
                f"the game's frames stayed on screen for {_count_word(even[0])} refreshes each, an even {rate:.0f} "
                f"FPS; {limit}, which {top:.0f} Hz can show evenly only at {best:.0f} FPS"))
    c.support("static", W_DIRECT, f"{screen} runs at {hz:.0f} Hz but offers {top:.0f} Hz at this resolution",
              hz, "Hz", top)
    fps = e.avg_fps
    if e.frames_measured and (e.verdict == "vsync" or (fps is not None and fps >= LIMIT_FPS_FRAC * hz)):
        c.support("frame_timing", W_STEADY, f"and the game's {fps:.0f} FPS is held to that {hz:.0f} Hz refresh"
                  if fps else "and the game is held to that refresh rate")
    battery = e.power.get("on_battery") is True
    note = " A lower rate saves battery, so keep it if that is on purpose." if battery else ""
    return c.conclude(f"The screen runs at {hz:.0f} Hz, below its {top:.0f} Hz maximum",
                      "The display refreshes less often than it can, so it can show fewer frames per second than "
                      "the game makes.", [_rate_fix(d, screen, int(round(top)), tail=note)])


def _own_fps(e: _Env) -> float | None:
    """The frame rate the game itself could hold whatever the refresh: its cap under a cap, else the lower of what its
    GPU's and its CPU's work a frame allow (frames.headroom: gpu_fps, the high end of cpu_fps); None where neither was
    measured."""
    if e.verdict == "capped":
        cap = _fin(e.bound.get("cap_fps"))
        return cap if cap is not None and cap > 0 else None
    h = _dict(e.bound.get("headroom"))
    cpu = h.get("cpu_fps")
    sides = [_fin(h.get("gpu_fps")), _fin(cpu[1]) if isinstance(cpu, list) and len(cpu) == 2 else None]
    sides = [x for x in sides if x is not None and x > 0]
    return min(sides) if sides else None


def _judder_rate(e: _Env) -> tuple[int, int] | None:
    """The refresh rate vsync_judder offers first, and k: the one the game's steady frame rate divides
    (_even_mode); one call for the rule and for _one_rate."""
    return _even_mode(e, _fin(e.bound.get("steady_fps"))) if e.display is not None else None


def _one_rate(e: _Env, findings: list[Finding]) -> list[Finding]:
    """One refresh rate per report: where vsync_judder offers the rate the game's frame rate divides, refresh_rate's
    offer of the maximum goes, finding and all. The maximum shows that game with the same judder (60 FPS at 165 Hz),
    and `lagdoctor fix refresh_rate --yes` applied both offers in turn, the last one winning."""
    if _judder_rate(e) is None or not any(f.cause == "vsync_judder" for f in findings):
        return findings
    return [f for f in findings if f.cause != "refresh_rate"]


def _spans(evs: Iterable[LagEvent]) -> list[tuple[float, float]]:
    return [(float(ev.t_start), float(ev.t_end)) for ev in evs]


def _holds_in(e: _Env, spans: list[tuple[float, float]]) -> Counter:
    """The displayed frames inside `spans` counted by how many whole refreshes each stayed on screen
    (_refresh_holds' count, there only)."""
    hz = e.refresh
    _, t, d, source = fa.display_series(e.fr)
    merged = _merge(spans)
    if not hz or source != "display" or not merged:
        return Counter()
    starts, period = [a for a, _ in merged], 1000.0 / hz
    return Counter(max(1, round(x / period)) for ti, x in zip(t, d) if fa._in_spans(ti, merged, starts))


def _screen_name(d: dict) -> str:
    """The game's display as a player knows it: the monitor's name, else Windows' name for the display."""
    return _text(d.get("name"), 80) or _text(d.get("device"), 40) or "the game's display"


def _rate_fix(d: dict, screen: str, hz: int, lead: str = "", tail: str = "") -> FixSuggestion:
    """Set the game's display to `hz`: the refresh-rate fix where the display's name is one that fix takes, else
    advice. One offer for refresh_rate and vsync_judder, so both name the screen and the monitor alike."""
    device = d.get("device") if isinstance(d.get("device"), str) and DEVICE_RE.fullmatch(d["device"]) else None
    if device is None:
        return _advice(f"Set {screen} to {hz} Hz", lead + "Settings > System > Display > Advanced display." + tail)
    params: dict[str, Any] = {"device": device, "hz": hz}
    if _monitor_path(d.get("monitor")):       # which monitor the name showed: the fix follows it to the name it has now
        params["monitor"] = d["monitor"]
    return FixSuggestion(title=f"Set {screen} to {hz} Hz", detail=lead + "Windows tests the mode first." + tail,
                         fix_id="refresh_rate", params=params)


def _even_mode(e: _Env, fps: float | None) -> tuple[int, int] | None:
    """(a refresh rate the game's display lists, k) where that rate shows a game held at `fps` evenly: rate / k within
    EVEN_FIT of `fps`, k whole and 2 or more. The highest such rate at or below the display's maximum, never the one
    it runs at; None without one. k = 1 is left out: the screen then refreshes only as often as the game makes frames,
    so every late frame waits a whole frame (a 60 Hz mode for 60 FPS), and a cap at the refresh flip-flops with it."""
    d = e.display
    if d is None or fps is None or fps <= 0:
        return None
    hz, top, modes = _fin(d.get("hz")), _fin(d.get("max_hz")), d.get("modes_hz")
    if hz is None or top is None or not isinstance(modes, list):
        return None
    best: tuple[int, int] | None = None
    for m in modes:
        m = _fin(m)
        if m is None or m <= 0 or m > top + REFRESH_SLACK_HZ or abs(m - hz) <= REFRESH_SLACK_HZ:
            continue
        k = round(m / fps)
        if k >= 2 and abs(m / k - fps) <= EVEN_FIT * fps and (best is None or m > best[0]):
            best = (int(round(m)), k)
    return best


def _refresh_holds(e: _Env) -> tuple[Counter, int] | None:
    """(the displayed frames counted by how many whole refreshes each stayed on screen, the shorter of the two
    adjacent counts that hold the most of them); None when the refresh rate or the displayed frame times are unknown.
    Worked out once per capture: vsync_judder and uneven_pacing read the same holds."""
    if "holds" not in e.memo:
        hz = e.refresh
        _, _, d, source = fa.display_series(e.fr)
        if not hz or source != "display" or not d:
            e.memo["holds"] = None
        else:
            period = 1000.0 / hz
            held = Counter(max(1, round(x / period)) for x in d)
            e.memo["holds"] = (held, max(sorted(held), key=lambda n: held[n] + held[n + 1]))
    return e.memo["holds"]


def _judder(e: _Env) -> tuple[Counter, int, int, int, float, float] | None:
    """(holds, lo, the usual hold, the other count of its pair, the share of frames past the usual hold on the other
    count's side (0 unless at least half of them sit at that count, or, around a usual hold of two or more, it holds
    JUDDER_SHARE of all frames itself), the share held for any count but the usual one);
    None without holds. The first is the judder the
    rule names: frames alternating between the usual count and the one beside it. The second, both sides, only keeps
    "no judder" from a game whose holds slip both ways (5 % one fewer and 5 % one more around a cap at refresh / 2):
    neither the alternation the texts name nor steady."""
    holds = _refresh_holds(e)
    if holds is None:
        return None
    held, lo = holds
    usual, other = (lo, lo + 1) if held[lo] >= held[lo + 1] else (lo + 1, lo)
    n = sum(held.values())
    side = sum(v for h, v in held.items() if (h > usual if other > usual else h < usual))   # k = 1: held 2+
    # the pair named only where its other count holds at least half of that side, or (two refreshes or more) is
    # judder on its own: frames past it are another stretch, and a lone frame there names no alternation
    alternates = 2 * held[other] >= side or (usual >= 2 and held[other] >= JUDDER_SHARE * n)
    share = side / n if alternates else 0.0
    spread = (n - held[usual]) / n
    return held, lo, usual, other, share, spread


def _vsync_shaped(e: _Env) -> bool:
    """The screen's refresh shapes what it shows: on a fixed refresh that quantises the display (no cap, VRR not seen,
    QUANTISED_PCT on whole periods), VSYNC_SHARE of the displayed frames stay up for one of two adjacent whole numbers
    of refreshes, most often two or more. Swings in the game's own presents then reach the screen as VSync judder; a
    game whose frame times swing further spreads its holds over three counts or more (LagLab's pace mode: 64 % on
    two). Where most frames take one refresh, uneven presents stay uneven_pacing's case, as before. One predicate for
    vsync_judder and uneven_pacing, true only where vsync_judder then finds judder, so a pacing lag it silences is
    never one that rule calls fine nor leaves unchecked (a shared GPU, A7)."""
    j, q = _judder(e), _fin(e.bound.get("quantised_pct"))
    if j is None or e.verdict == "capped" or q is None or q < QUANTISED_PCT or e.bound.get("vrr") is True:
        return False
    if e.verdict == "unknown" and _contention(e) is not None:     # vsync_judder's A7 branch: it decides nothing
        return False
    held, lo, usual, _, share, _ = j
    return (usual >= 2 and (held[lo] + held[lo + 1]) / sum(held.values()) >= fa.VSYNC_SHARE
            and share >= JUDDER_SHARE)


def _evenly_shown(e: _Env, spans: list[tuple[float, float]] | None = None) -> tuple[int, float] | None:
    """(the usual hold, the share of the displayed frames on it) where the screen showed the game evenly: on a fixed
    refresh that quantises the display (VRR not seen, QUANTISED_PCT on whole periods), under JUDDER_SHARE of the
    displayed frames held any other number of refreshes than the usual one, and that one is two or more. Swings in
    the game's own presents then never reached the screen. One predicate for three rules: vsync_judder finds no
    judder there (never leaving it to uneven_pacing), uneven_pacing clears, and refresh_rate keeps a rate whose
    maximum would judder. A real recording at 120 Hz looked smoother to its player than the same game's at 144 Hz,
    with 95 % of its frames held two refreshes, while its presents swung by 4 ms or more on up to 60 % of frames and
    uneven_pacing called that the game's own jerky pacing. None otherwise. At one refresh a frame, uneven presents
    stay uneven_pacing's, as before: the game may make frames there that are never shown. With `spans` (the uneven
    stretches a rule speaks of), the frames inside them must hold the same way, and the share is theirs: an even
    majority never clears a stretch that juddered."""
    j, q = _judder(e), _fin(e.bound.get("quantised_pct"))
    if j is None or q is None or q < QUANTISED_PCT or e.bound.get("vrr") is True:
        return None
    held, _, usual, _, _, spread = j
    if usual < 2 or spread >= JUDDER_SHARE:
        return None
    if spans is None:
        return usual, held[usual] / sum(held.values())
    inside = _holds_in(e, spans)
    n = sum(inside.values())
    if n < ev_mod.PACING_MIN_SAMPLES or (n - inside[usual]) / n >= JUDDER_SHARE:
        return None
    return usual, inside[usual] / n


def _count_word(n: int) -> str:
    return ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine")[n - 1] if 1 <= n <= 9 else str(n)


def _part_of_refresh(n: int) -> str:
    return {2: "half the refresh", 3: "a third of the refresh", 4: "a quarter of the refresh"}.get(
        n, f"the refresh divided by {n}")


def _vsync_judder(cap: Capture, ctx: dict) -> Any:
    """LC 2.4, 4.14: VSync on a fixed refresh with the game between two whole divisors of it, so frames alternate
    between k and k + 1 refreshes: one and two above half the refresh rate, two and three just below it (58 FPS on
    144 Hz). A steady lock at one count (72 FPS on 144 Hz) is no judder. Frames dropped because the game runs faster
    than the screen are dropped_frames'."""
    c = _Case(cap, ctx, "vsync_judder")
    e = c.env
    if e.verdict == "capped":
        return None                        # a cap that does not divide the refresh: the frame_cap rule's case
    q = _fin(e.bound.get("quantised_pct"))
    hz = e.refresh
    if not hz:
        c.lack("frame_timing", W_STEADY, "the display's refresh rate is unknown")
        return c.conclude()
    if q is None:
        notes = [n for n in e.bound.get("notes") or [] if isinstance(n, str)]
        c.lack("frame_timing", W_STEADY, "whether frames sat on whole refresh periods was not judged"
               + (f": {notes[0]}" if notes else ""))
        return c.conclude()
    if e.bound.get("vrr") is True or q < QUANTISED_PCT:
        c.against("frame_timing", W_STEADY, f"frames are not tied to refresh periods ({q:.0f}% on whole periods): "
                                            "VRR or VSync off", q, "%", QUANTISED_PCT)
        return c.conclude()
    period = 1000.0 / hz
    j = _judder(e)
    if j is None:
        c.lack("frame_timing", W_STEADY, "the displayed frame times were not measured")
        return c.conclude()
    held, lo, usual, other, share, spread = j
    if _uneven_presents(e) and not _vsync_shaped(e) and _evenly_shown(e, _spans(_uneven_present_events(e))) is None:
        return None                        # the game's own uneven frames: the uneven_pacing rule's case
    n = sum(held.values())
    held_for = (f"{other} or more refreshes" if other > usual else
                f"{other} or fewer refreshes" if other > 1 else "one refresh")
    most = "most" if 2 * held[usual] > n else f"{100 * held[usual] / n:.0f}%"
    ids = [ev.id for ev in e.events if ev.kind == "pacing"]
    shared = _contention(e)
    if share >= JUDDER_SHARE and shared is not None and e.verdict == "unknown":
        # A7: a shared GPU hid whether a cap (frame_cap's case, above), VSync or the GPU itself sets the cadence
        return Unchecked("vsync_judder", f"{100 * share:.0f}% of frames stayed on screen for {held_for}, but "
                                         f"other programs kept the game's GPU {shared:.0f}% busy, so whether VSync, a "
                                         "frame-rate cap or the shared GPU sets that cadence could not be told")
    if share >= JUDDER_SHARE:
        c.support("frame_timing", W_STEADY, f"{100 * share:.0f}% of frames stayed on screen for {held_for} "
                                            f"({other * period:.1f} ms) while {most} took {_count_word(usual)} "
                                            f"({usual * period:.1f} ms): judder "
                                            f"({100 * JUDDER_SHARE:.0f}% or more)", 100 * share, "%", 100 * JUDDER_SHARE)
    elif spread >= JUDDER_SHARE:
        return None                        # holds slip both ways: not the alternation named here, and not steady
    else:
        c.against("frame_timing", W_STEADY, f"{100 * held[usual] / n:.0f}% of frames were shown for "
                                            f"{_count_word(usual)} refresh{'es' if usual > 1 else ''}: no judder",
                  100 * share, "%", 100 * JUDDER_SHARE)
    # A rate the game's own frame rate divides comes first: every frame then stays up the same time, with no VRR, no
    # cap and no tearing (a real recording at 144 Hz held 40-44 % of its frames three refreshes; at 120 Hz, 3 %)
    mode = _judder_rate(e)
    fixes = ([_rate_fix(e.display, _screen_name(e.display), mode[0],
                        lead=f"The game runs at about {mode[0] / mode[1]:.0f} FPS, and {mode[0]} Hz is {mode[1]} times "
                             f"that, so each frame stays on screen for {_count_word(mode[1])} refreshes. ",
                        tail=" A lower refresh rate can add delay before each frame shows." if mode[0] < hz else "")]
             if mode is not None and e.display is not None else [])
    fixes += [_advice(("Or turn" if fixes else "Turn") + " on VRR (G-SYNC or FreeSync) if the screen supports it"),
              _advice(f"Or cap the frame rate at {hz / (lo + 1):.0f} FPS ({_part_of_refresh(lo + 1)})",
                      "Every frame then stays on screen for the same time."),
              _advice("Or turn VSync off", "That trades judder for tearing.")]
    why = ("The game runs a little slower than the screen refreshes, so with VSync some frames stay up twice as long "
           "as others, which looks jerky." if usual == 1 else
           f"The game runs between {hz / (lo + 1):.0f} and {hz / lo:.0f} FPS on a {hz:.0f} Hz screen, so with VSync "
           "some frames stay up one refresh longer than others, which looks jerky.")
    return c.conclude(f"VSync judder: frames alternate between {_count_word(lo)} and {_count_word(lo + 1)} refreshes",
                      why, fixes, ids)


@dataclass
class _Dropped:
    """A11: the game presents faster than a fixed refresh, so frames are never shown and motion jumps; only
    the animation error sees it (every shown frame holds one refresh)."""

    events: list[LagEvent]       # the pacing events only the animation-error test flagged
    share: float                 # of the capture they cover, 0..1
    present_fps: float
    dropped_pct: float
    anim_ms: float               # their worst animation-error p95


def _dropped_judder(e: _Env, cap_fps: float | None = None) -> _Dropped | None:
    """One predicate for dropped_frames and frame_cap: anim-only pacing events on whole refresh periods (their own
    quantised_pct, LC 3.3) over UNEVEN_SHARE of the capture or more, DROPPED_PCT of frames never shown, and the game
    presenting faster than a fixed refresh (VRR not seen) (A11, LC 2.4). It needs no bound verdict: a capture too
    short for one (LC 2.6) still shows this."""
    hz, dropped = e.refresh, _fin(e.stats.get("dropped_pct"))
    if not hz or e.duration is None or e.bound.get("vrr") is True or dropped is None or dropped < DROPPED_PCT:
        return None
    fps = cap_fps or _present_fps(e)
    if fps is None or fps <= hz + REFRESH_SLACK_HZ:
        return None
    evs = [ev for ev in e.events if ev.kind == "pacing" and _dict(ev.detail).get("criterion") == "anim"
           and (_fin(_dict(ev.detail).get("quantised_pct")) or 0.0) >= QUANTISED_PCT]
    share = min(1.0, _union_s((ev.t_start, ev.t_end) for ev in evs) / e.duration)
    if not evs or share < UNEVEN_SHARE:
        return None
    return _Dropped(evs, share, fps, dropped, max(float(ev.severity) for ev in evs))


def _dropped_frames(cap: Capture, ctx: dict) -> Any:
    """A11: the game makes frames faster than a fixed refresh, so some are never shown and motion jumps. Its own
    cause: VSync is not involved. Under a cap above the refresh the frame_cap rule claims it (one predicate,
    _dropped_judder); the measurement that rules it out is said in the order that predicate tests it."""
    c = _Case(cap, ctx, "dropped_frames")
    e = c.env
    if e.verdict == "capped":
        return None                        # frame_cap's case: a cap set above the refresh
    dj = _dropped_judder(e)
    if dj is not None:
        return _dropped_frames_finding(c, dj, cap_fps=None)
    hz, dropped, fps = e.refresh, _fin(e.stats.get("dropped_pct")), _present_fps(e)
    if not hz:
        c.lack("frame_timing", W_STEADY, "the display's refresh rate is unknown")
    elif e.bound.get("vrr") is True:
        c.against("frame_timing", W_STEADY, "VRR was on, which shows each frame as it comes instead of dropping it")
    elif fps is not None and fps <= hz + REFRESH_SLACK_HZ:
        c.against("frame_timing", W_STEADY, f"the game presented about {fps:.0f} FPS, no faster than the {hz:.0f} Hz "
                                            "refresh, so it made no frame the screen could not show", fps, "FPS", hz)
    elif dropped is None:
        c.lack("frame_timing", W_STEADY, "which frames reached the screen was not tracked")
    elif dropped < DROPPED_PCT:
        c.against("frame_timing", W_STEADY, f"only {dropped:.1f}% of the frames were never shown (under "
                                            f"{DROPPED_PCT:.0f}%)", dropped, "%", DROPPED_PCT)
    else:
        c.neutral("frame_timing", f"{dropped:.0f}% of the frames were never shown, but motion jumped over less than "
                                  f"{100 * UNEVEN_SHARE:.0f}% of {e.part}", dropped, "%", DROPPED_PCT)
    return c.conclude()


def _present_fps(e: _Env) -> float | None:
    """How fast the game presents: 1000 / the median MsBetweenPresents of its own frames, else the bound's FT."""
    fm, ft = e.fr.get(F.FRAME_MS) or [], _fin(e.bound.get("ft_ms"))
    ms = [float(x) for i, x in enumerate(fm) if fa._pos(x) and fa._is_app(e.fr, i)]
    if ms:
        return 1000.0 / st.median(ms)
    return 1000.0 / ft if ft and ft > 0 else None


def _dropped_frames_finding(c: _Case, dj: _Dropped, cap_fps: float | None) -> Any:
    """The finding for dropped-frame judder: dropped_frames' when the game runs uncapped, frame_cap's under a cap
    set above the refresh."""
    hz = c.env.refresh
    how = f"is capped at {cap_fps:.0f} FPS" if cap_fps is not None else f"presented about {dj.present_fps:.0f} FPS"
    c.support("frame_timing", W_STEADY, f"the game {how}, above the {hz:.0f} Hz refresh: {dj.dropped_pct:.0f}% of its "
                                        f"frames were never shown, and motion jumped (animation error up to "
                                        f"{dj.anim_ms:.1f} ms, p95) over {100 * dj.share:.0f}% of {c.env.part}",
              dj.dropped_pct, "%", DROPPED_PCT)
    fixes = [_advice(f"Cap the frame rate at {hz:.0f} FPS (the refresh rate)",
                     "In the game, the GPU driver or RTSS; then every frame made is a frame shown."),
             _advice("Or turn on VSync", "The game then waits for each refresh instead of making frames that are "
                                         "never shown."),
             _advice("Or turn on VRR (G-SYNC or FreeSync) if the screen supports it")]
    title = (f"A frame-rate cap above the refresh rate drops frames: {cap_fps:.0f} FPS on a {hz:.0f} Hz screen"
             if cap_fps is not None else
             f"Frames are dropped: the game runs faster than the {hz:.0f} Hz screen")
    return c.conclude(title, "The game makes more frames than the screen can show, so some are never shown and "
                             "motion jumps unevenly although every shown frame is on time.", fixes,
                      [ev.id for ev in dj.events])


def _uneven_present_events(e: _Env) -> list[LagEvent]:
    """Pacing events where the game's own presents swing, not just the display (frames.py's detail)."""
    out = []
    for ev in e.events:
        if ev.kind != "pacing":
            continue
        pct = _fin(ev.detail.get("present_swing_pct")) if isinstance(ev.detail, dict) else None
        if pct is not None and pct > UNEVEN_PRESENT_PCT:
            out.append(ev)
    return out


def _uneven_share(e: _Env) -> tuple[list[LagEvent], float | None]:
    """(the uneven-present pacing events, the share of the capture they cover); one predicate for both rules."""
    evs = _uneven_present_events(e)
    if e.duration is None:
        return evs, None
    return evs, min(1.0, _union_s((ev.t_start, ev.t_end) for ev in evs) / e.duration)    # A11: never past 100 %


def _uneven_presents(e: _Env) -> bool:
    _, share = _uneven_share(e)
    return share is not None and share >= UNEVEN_SHARE


def _uneven_pacing(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "uneven_pacing")
    e = c.env
    uneven, share = _uneven_share(e)
    if share is None:
        c.lack("frame_timing", W_STEADY, "the capture's length is unknown")
        return c.conclude()
    if share >= UNEVEN_SHARE and _vsync_shaped(e):
        return None                        # holds on two adjacent refresh counts: vsync_judder's case, never fine
    swing = max((_fin(ev.detail.get("present_swing_pct")) or 0.0 for ev in uneven), default=0.0)
    even = _evenly_shown(e, _spans(uneven)) if share >= UNEVEN_SHARE else None
    if even is not None:                   # the screen held its frames evenly: the swings never reached it
        c.against("frame_timing", W_STEADY, f"the game's own frame times swung by {ev_mod.PACING_SWING_MS:.0f} ms or "
                                            f"more on up to {swing:.0f}% of frames, but the screen showed "
                                            f"{100 * even[1]:.0f}% of them for {_count_word(even[0])} refreshes "
                                            "each, so the swings did not reach it",
                  100 * (1 - even[1]), "%", 100 * JUDDER_SHARE)
    elif share >= UNEVEN_SHARE:
        # A1: one frame-time pattern is a steady metric past its threshold, never a direct readout (LC 5.1)
        c.support("frame_timing", W_STEADY, f"the game's own frame times swung by {ev_mod.PACING_SWING_MS:.0f} ms or "
                                            f"more on up to {swing:.0f}% of frames, over "
                                            f"{100 * share:.0f}% of {e.part} ({100 * UNEVEN_SHARE:.0f}% or more)",
                  100 * share, "%", 100 * UNEVEN_SHARE)
    else:
        judder = [ev for ev in e.events if ev.kind == "pacing" and ev not in uneven]
        c.against("frame_timing", W_STEADY,
                  f"the game presented its frames evenly (uneven stretches: {100 * share:.0f}% of {e.part})"
                  + ("; the uneven display comes from the screen's refresh, not the game" if judder else ""),
                  100 * share, "%", 100 * UNEVEN_SHARE)
    fixes = [_advice("Cap the frame rate a little below what the PC can hold", "In the game, the GPU driver or RTSS: "
                                                                               "an even cadence feels smoother."),
             _advice("Turn on VRR (G-SYNC or FreeSync) if the screen supports it")]
    return c.conclude("Uneven frame pacing: frame times keep swinging",
                      "The game hands over its frames at uneven intervals, so motion looks jerky even when the "
                      "average frame rate is fine.", fixes, [ev.id for ev in uneven])


def _frame_cap(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "frame_cap")
    e = c.env
    v, b = e.verdict, e.bound
    if v == "unknown" or _gpu_by_engine(e):        # the engine's "gpu": the cadence was never judged
        notes = [n for n in b.get("notes") or [] if isinstance(n, str)]
        c.lack("frame_timing", W_STEADY, "the frame-rate limit could not be judged" + (f": {notes[0]}" if notes else ""))
        return c.conclude()
    if v != "capped":
        c.against("frame_timing", W_STEADY, f"no frame-rate cap: the frame rate is limited by {labels.BOUND.get(v, v)}")
        return c.conclude()
    fps, hz, r = _fin(b.get("cap_fps")), e.refresh, _fin(b.get("r"))
    if fps is None:
        c.lack("frame_timing", W_STEADY, "the cap's rate was not measured")
        return c.conclude()
    shared = _contention(e)
    if shared is not None:     # A7: a GPU other programs keep busy can pace the game as evenly as a cap does
        return Unchecked("frame_cap", f"the game ran at a steady {fps:.0f} FPS, but other programs kept its GPU "
                                      f"{shared:.0f}% busy, so that may be them rather than a frame-rate cap")
    if not hz:
        return Unchecked("frame_cap", f"the game is capped at {fps:.0f} FPS, but the display's refresh rate is "
                                      "unknown, so the cap cannot be compared with it")
    if fps > hz + REFRESH_SLACK_HZ:
        # A11: a cap above a fixed refresh is no sensible cap: the screen never shows the frames beyond it
        dropped = _dropped_judder(e, cap_fps=fps)
        if dropped is not None:
            return _dropped_frames_finding(c, dropped, cap_fps=fps)
        c.neutral("frame_timing", f"capped at {fps:.0f} FPS, above the {hz:.0f} Hz refresh: the screen shows at most "
                                  f"{hz:.0f} of those frames a second", fps, "FPS", hz)
        return c.conclude()
    if fps >= CAP_FRAC * hz:
        c.against("frame_timing", W_STEADY, f"capped at {fps:.0f} FPS, within {100 * (1 - CAP_FRAC):.0f}% of the "
                                            f"{hz:.0f} Hz refresh: a sensible cap", fps, "FPS", CAP_FRAC * hz)
        return c.conclude()
    if r is not None and r >= CAP_R_MAX:
        c.neutral("frame_timing", f"capped at {fps:.0f} FPS, but the GPU is already busy {100 * r:.0f}% of each "
                                  "frame, so raising the cap would gain little", fps, "FPS", CAP_FRAC * hz)
        return c.conclude()
    c.support("frame_timing", W_STEADY, f"the game is capped at {fps:.0f} FPS, under {100 * CAP_FRAC:.0f}% of the "
                                        f"{hz:.0f} Hz refresh ({CAP_FRAC * hz:.0f} FPS)", fps, "FPS", CAP_FRAC * hz)
    k = hz / fps
    if abs(k - round(k)) > 0.05:
        c.support("frame_timing", W_STEADY, f"{hz:.0f} is not a whole multiple of {fps:.0f}, so frames stay on screen "
                                            "for uneven times (some one refresh, some two)")
    ids = [ev.id for ev in e.events if ev.kind == "pacing"]
    fixes = [_advice(f"Raise the cap to {hz:.0f} FPS, or a few FPS below it with VRR",
                     "Caps live in the game's settings, the GPU driver (e.g. NVIDIA's Max Frame Rate) or RTSS."),
             _advice(f"Or cap at {hz / 2:.0f} FPS (half the refresh)", "Every frame then stays up equally long.")]
    return c.conclude(f"A frame-rate cap holds the game at {fps:.0f} FPS on a {hz:.0f} Hz screen",
                      "The game could run faster than its cap, and a cap that does not divide the refresh rate "
                      "shows frames for uneven times.", fixes, ids)


def _windowed_composition(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "windowed_composition")
    e = c.env
    mode = _text(e.stats.get("present_mode"), 80)
    runtime = _text(e.stats.get("runtime"), 20)
    if e.frames_measured and mode:
        if mode.startswith("Composed: Copy"):
            c.support("frame_timing", W_STEADY, f"PresentMon shows \"{mode}\" (blt model): every frame is copied "
                                                "before Windows composes the screen, which adds delay")
        else:
            c.against("frame_timing", W_STEADY, f"the game presents with \"{mode}\", not the slower copy (blt) model")
    elif e.frames_measured:
        c.lack("frame_timing", W_STEADY, "PresentMon reported no present mode")
    else:
        c.lack("frame_timing", W_STEADY, e.need("frames"))
    setting = e.settings.get("windowed_optimizations")
    if setting is False:
        c.support("static", W_STATIC, "Windows' \"Optimizations for windowed games\" is off")
    elif setting is True:
        c.neutral("static", "Windows' \"Optimizations for windowed games\" is on", weight=W_STATIC)
    fixes: list[FixSuggestion] = []
    if setting is False and runtime in (None, "DXGI"):
        fixes.append(FixSuggestion(title="Turn on Windows' \"Optimizations for windowed games\"",
                                   detail="It moves DirectX 10 and 11 games in windowed and borderless mode to the "
                                          "faster flip model. The registry format behind it is community-documented.",
                                   fix_id="windowed_optimizations_on", needs_restart="game"))   # WT 8
    fixes.append(_advice("Or switch the game to exclusive fullscreen, or borderless with flip model"))
    return c.conclude("Windowed mode adds a copy and delay", "The game's frames are copied and then composed with the "
                                                              "desktop, which adds delay and costs frame rate.", fixes)


def _encoding(e: _Env) -> tuple[int, int, list[tuple[str, tuple[str, ...] | None, int, float, str]]] | None:
    """Video encoding by programs other than the game (S.OTHER_ENCODE_PCT and the others table's field 12, both
    recorded since 2026-11-30): (ticks read, ticks of those at ENCODE_PCT or more, the programs listed at ENCODE_PCT or
    more as (name, services or None unread, ticks, highest %, "encode" if any reading was on a VideoEncode engine else
    "codec"), most ticks first). A program counts once a row however many of its processes the row lists, and never
    the game's own processes or lag-doctor's (A10). None for a capture without the column (older), or not one tick
    read."""
    if "encoding" not in e.memo:
        e.memo["encoding"] = None
        if S.OTHER_ENCODE_PCT in (e.cap.system if isinstance(e.cap.system, dict) else {}):
            read = e.sys(S.OTHER_ENCODE_PCT)
            game = attribute.game_pids(e.cap)
            tool_pids, tool_names = attribute.tool_processes(e.cap)
            rows = [row[1] for row in (e.cap.others if isinstance(e.cap.others, list) else [])
                    if isinstance(row, (list, tuple)) and len(row) == 2 and fa._bounded(row[0]) is not None
                    and isinstance(row[1], (list, tuple))]
            # the services each process (pid, create time) was read to run, for its rows that could not read them
            read_as = {_process_key(q): got[1] for entries in rows for q in entries
                       if (got := _encoder(q)) is not None and got[1] is not None}
            users: dict[tuple[str, tuple[str, ...] | None], list] = {}
            for entries in rows:
                in_row: set[tuple[str, tuple[str, ...] | None]] = set()
                for q in entries:
                    got = _encoder(q)
                    if got is None or q[0] in game or q[0] in tool_pids or got[0].casefold() in tool_names:
                        continue
                    name, services, pct, kind = got
                    if services is None:
                        services = read_as.get(_process_key(q))
                    u = users.setdefault((name, services), [0, 0.0, "codec"])
                    if (name, services) not in in_row:
                        in_row.add((name, services))
                        u[0] += 1
                    u[1] = max(u[1], pct)
                    u[2] = "encode" if kind == "encode" else u[2]
            ranked = sorted(((n, s, u[0], u[1], u[2]) for (n, s), u in users.items()),
                            key=lambda x: (-x[2], -x[3], x[0]))
            if read:
                e.memo["encoding"] = (len(read), sum(1 for v in read if v >= ENCODE_PCT), ranked)
    return e.memo["encoding"]


def _process_key(q: Any) -> tuple[Any, int | None]:
    """An others entry's process: its PID and create time (a reused PID is another process)."""
    return q[0], q[5] if isinstance(q[5], int) and not isinstance(q[5], bool) else None


def _encoder(q: Any) -> tuple[str, tuple[str, ...] | None, float, str] | None:
    """One others entry's video encoding (field 12: [%, kind, services]) as (name, services, %, kind), where it
    reached ENCODE_PCT; else None."""
    if not (isinstance(q, (list, tuple)) and len(q) >= 13 and attribute._is_pid(q[0]) and isinstance(q[1], str)
            and isinstance(q[12], (list, tuple)) and len(q[12]) == 3):
        return None
    pct, kind, services = fa._bounded(q[12][0]), q[12][1], q[12][2]
    if pct is None or pct < ENCODE_PCT or kind not in ("encode", "codec"):
        return None
    names = tuple(n for n in (_text(s, 80) for s in services) if n) if isinstance(services, (list, tuple)) else None
    return _text(q[1], 80) or "an unnamed program", names, float(pct), kind


def _game_bar(services: tuple[str, ...] | None) -> bool:
    return services is not None and any(s.casefold().startswith(GAME_BAR_SERVICE) for s in services)


def _encoder_text(name: str, services: tuple[str, ...] | None) -> str:
    """How a program that encoded video is named: Game Bar's recording service by what it is, any other service host
    with the services it ran."""
    if _game_bar(services):
        return f"Game Bar's recording service (Windows' GameDVR and Broadcast User Service, in {name})"
    if services:
        return f"{name} (running the Windows service{'s' if len(services) > 1 else ''} {', '.join(services)})"
    if services is None and name.casefold() == "svchost.exe":
        return f"{name} (a Windows service host; which service it ran could not be read)"
    return name


def _pct_text(v: float) -> str:
    """A percentage a player reads: whole from 10 up, one decimal below, so one at ENCODE_PCT never reads 0%."""
    return f"{v:.0f}%" if v >= 10 else f"{v:.1f}%"


def _game_dvr_measured(c: _Case, enc: tuple, background: bool | None, others: FixSuggestion) -> Any:
    """game_dvr where the capture recorded video encoding (_encoding): the encoding decides, and the settings only add
    to it. Game Bar's recording went on after its setting was turned off mid-game until the game closed (measured
    2026-11-30), so the setting never clears what the encoder shows. The program that encoded in the most readings
    leads (Game Bar's service on a tie); up to ENCODERS_SHOWN others are named beside it."""
    e = c.env
    read, busy, users = enc
    c.family = "gpu_engine"
    if not busy:
        c.against("gpu_engine", W_DIRECT, f"no other program used a GPU's video encoder during {e.part} (read 4 "
                                          "times a second)")
        return c.conclude()
    named = [u for u in users if u[4] == "encode" or _game_bar(u[1])]
    if not named:
        # only engines that play video as well as encode it (encode_kind's "codec"), or nobody the table names: the
        # encoder cannot tell, so the settings decide as on a capture without it
        c.family = c.rule.family
        if users:
            name, services, ticks, top, _kind = users[0]
            c.neutral("gpu_engine", f"{_encoder_text(name, services)} used a GPU video engine that plays video as "
                                    f"well as encoding it, in {_share_text(ticks / read)} of {e.part} (up to "
                                    f"{_pct_text(top)}), so whether it recorded the screen is unknown",
                      top, "%", ENCODE_PCT)
        else:
            c.neutral("gpu_engine", f"a GPU engine able to encode video was busy in {_share_text(busy / read)} of "
                                    f"{e.part}, though no one program the process table lists used one at "
                                    f"{_pct_text(ENCODE_PCT)} or more, so whether anything recorded the screen is "
                                    "unknown")
        return _SETTINGS
    gb = next((u for u in named if _game_bar(u[1])), None)
    lead = gb if gb is not None and gb[2] >= named[0][2] else named[0]
    for u in [lead] + [u for u in named if u is not lead][:ENCODERS_SHOWN]:
        share = u[2] / read
        c.support("gpu_engine", W_DIRECT if share >= ENCODE_SHARE else W_STATIC,
                  f"{_encoder_text(u[0], u[1])} {'' if u is lead else 'also '}used the GPU's video encoder in "
                  f"{_share_text(share)} of {e.part}, up to {_pct_text(u[3])}", u[3], "%", ENCODE_PCT)
    off = FixSuggestion(title="Turn off Game Bar capture and background recording",
                        detail="Changes two of your own Windows settings; the registry meaning is community-"
                               "documented. A recording Game Bar already started goes on until the game closes.",  # WT 8
                        fix_id="game_dvr_off", needs_restart="game")
    stop = _advice("Stop Game Bar's recording, or restart the game",
                   "Windows key + Alt + R stops a recording you started. Background recording is off now, but Game "
                   "Bar goes on recording a game it began recording until that game closes.")
    on = ("static", W_STEADY, "background recording (\"record what happened\") is on")
    name, services = lead[0], lead[1]
    if lead is not gb:
        host = name.casefold() == "svchost.exe"
        if host and services is None:                   # unread: it may be Game Bar's own
            if background is True:
                c.support(*on)
            title = "A Windows service host encoded video while you played"
            if background is True:
                fixes = [off]
            elif gb is not None:
                fixes = []                              # Game Bar's own fix follows
            elif background is False:
                fixes = [_advice("If Game Bar is recording, stop it or restart the game",
                                 "Background recording reads off, but a recording started with Windows key + Alt + R, "
                                 "or one Game Bar began before the setting went off, goes on until the game closes.")]
            else:
                fixes = [_advice("If Game Bar's \"Record what happened\" is on, turn it off and restart the game",
                                 "Game Bar records through a Windows service host like this one.")]
        elif host and services:                         # read, and not Game Bar's
            title = f"A Windows service encoded video while you played: {', '.join(services)}"
            fixes = [_advice("Stop what uses it while you play, if you do not need it",
                             "Remote Desktop, screen mirroring and casting run as Windows services like this one.")]
        else:
            title = f"Another program encoded video while you played: {name}"
            fixes = [_advice(f"Stop recording or streaming in {name} while you play, if you do not need it",
                             "Game Bar, NVIDIA Instant Replay, OBS and Discord all encode the screen this way.")]
        if gb is not None and off not in fixes:          # Game Bar encoded too, in fewer readings
            fixes.append(stop if background is False else off)
        return c.conclude(title, "Recording or streaming the screen uses GPU time the game could have.", fixes)
    if background is False:
        c.neutral("static", "background recording read off when lag-doctor read it: this was a recording started with "
                            "Game Bar (Windows key + Alt + R), or one it began before the setting went off, which goes "
                            "on until the game closes", weight=W_STATIC)
        fixes = [stop, others]
    else:
        if background is True:
            c.support(*on)
        fixes = [off, others]
    return c.conclude("Game Bar recorded the screen while you played",
                      "Windows' Game Bar encoded the screen while you played, for its background recording or a "
                      "recording started with it. That uses GPU time the game could have.", fixes)


def _game_dvr(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "game_dvr")
    e = c.env
    dvr, background = e.settings.get("game_dvr"), e.settings.get("background_recording")
    others = _advice("Also check NVIDIA Instant Replay or other recorders", "They cost the same kind of GPU time.")
    enc = _encoding(e)
    ticks = sum(1 for t in fa._col(e.cap.system, S.T) if fa._bounded(t) is not None)
    if enc is not None and (enc[1] or enc[0] == ticks):
        # some tick read encoding, or every tick of the part read and none did: the encoder decides
        got = _game_dvr_measured(c, enc, background, others)
        if got is not _SETTINGS:
            return got
    elif enc is not None:
        c.neutral("gpu_engine", f"the GPU's video engines could not be read in {ticks - enc[0]} of the {ticks} "
                                f"readings of {e.part}, so another program's video encoding then cannot be ruled out "
                                "(the other readings showed none)")
    if dvr is None and background is None:
        c.lack("static", W_DIRECT, "the Game Bar capture settings were not read")
        return c.conclude()
    if background is True:
        c.support("static", W_STEADY, "background recording (\"record what happened\") is on, so Windows keeps "
                                      "encoding the screen while you play")
        # CC-6: the automatic change only where background recording is known to be on, here by its setting; where
        # the capture recorded Game Bar's own service encoding, _game_dvr_measured offers it on that
        fixes = [FixSuggestion(title="Turn off Game Bar capture and background recording",
                               detail="Changes two of your own Windows settings; the registry meaning is community-"
                                      "documented.",   # WT 8
                               fix_id="game_dvr_off", needs_restart="game"), others]
        return c.conclude("Background recording is on", "Recording the screen in the background uses GPU time the "
                                                         "game could have.", fixes)
    if background is False:
        c.against("static", W_DIRECT, "background recording is off"
                  + (" (Game Bar capture itself is on, which costs nothing until you record)" if dvr is True else ""))
        return c.conclude()
    if dvr is not True:
        c.against("static", W_DIRECT, "Game Bar capture is off")
        return c.conclude()
    # CC-6: Windows' default state. The capture switch is on and the background setting was not there to read,
    # whose meaning is unverified (WT 8, LC 4.15), so this is advice to check, never an automatic change.
    c.support("static", W_STATIC, "Game Bar capture is on, and its background-recording setting was not there to "
                                  "read, so whether Windows records gameplay in the background is unknown")
    fixes = [_advice("Check whether Windows records gameplay in the background",
                     "In the Xbox Game Bar's capture settings, turn background recording off if you do not use it."),
             others]
    return c.conclude("Game Bar may be recording in the background",
                      "If Windows records gameplay in the background, that costs GPU time the game could have. "
                      "The setting could not be read, so check it.", fixes)


def _game_mode_off(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "game_mode_off")
    e = c.env
    mode = e.settings.get("game_mode")
    if mode is None:
        c.lack("static", W_DIRECT, "the Game Mode setting was not read")
        return c.conclude()
    if mode is True:
        c.against("static", W_DIRECT, "Game Mode is on")
        return c.conclude()
    c.support("static", W_STATIC, "Windows' Game Mode setting is off, so Windows does not favour the game over "
                                  "background work")     # never the title again, word for word (wording)
    fixes = [FixSuggestion(title="Turn Game Mode on", detail="A standard Windows setting (Settings > Gaming > Game "
                                                             "Mode).",
                           fix_id="game_mode_on")]
    return c.conclude("Game Mode is off", "Game Mode lets Windows favour the game over background work.", fixes)


def _not_focused(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "not_focused")
    e = c.env
    vals = [v for v in e.sys(S.GAME_FOCUSED) if v in (0.0, 1.0)]
    if not vals:
        c.lack("foreground", W_STEADY, "the foreground window was not recorded")
        return c.conclude()
    share = sum(1 for v in vals if v == 0.0) / len(vals)
    entry = _dict(e.causes.get("not_focused"))
    linked = entry.get("label") == "supports"
    a, n = _num(entry.get("a")) or 0, _num(entry.get("n")) or 0
    # item 3: lag moments that came while it was behind more often than the session share says are no sample of the
    # session; "in front 94 % of the time" was no evidence when 2 of 3 marks fell in its one stretch behind
    behind = a > 0 and n > 0 and a / n > share
    if share < UNFOCUSED_SHARE and not linked and behind and entry.get("label") == "too_few_events":
        what = "marked moments" if entry.get("half_weight") else "stutters and FPS drops"
        return Unchecked("not_focused", f"the game was the active window {100 * (1 - share):.0f}% of the time, but "
                                        f"{a:.0f} of the {n:.0f} {what} came while another window was in front: too "
                                        f"few to tell (at least {MIN_EVENTS} needed)")
    if share >= UNFOCUSED_SHARE:
        # A9 (LC 5.1): less CPU time for a window behind others costs frames only on the CPU side; the
        # event-linked item below still counts on any side. Time behind is no cost by itself: the game's own frame
        # rate and CPU use, behind and in front, say whether there was one (none, in the e2e runs' LagLab)
        cpu_side = e.verdict in GATES["cpu"] or _gpu_by_engine(e) or _cpu_not_ruled_out(e)
        fps, cpu = _focus_split(e)
        behind_pct = f"for {100 * share:.0f}% of {e.part}"
        if fps[0] is not None and fps[1] is not None:
            floor = (1.0 - NOT_FOCUSED_DROP) * fps[1]
            made = (f"with another window in front the game made {fps[0]:.0f} frames a second, against {fps[1]:.0f} "
                    "with its own window in front")
            if fps[0] > floor:
                c.against("foreground", W_STEADY, f"{made}, so being behind another window ({behind_pct}) cost it no "
                                                  "frames", fps[0], "FPS", floor)
            elif e.refresh and fps[0] >= LIMIT_FPS_FRAC * e.refresh:   # the frames it lost there never reach a screen
                c.against("foreground", W_STEADY, f"{made}, but {fps[0]:.0f} is within "
                                                  f"{100 * (1 - LIMIT_FPS_FRAC):.0f}% of the {e.refresh:.0f} Hz "
                                                  "display's rate, so its lower frame rate behind another window "
                                                  f"({behind_pct}) cost nothing you could see", fps[0], "FPS",
                          LIMIT_FPS_FRAC * e.refresh)
            elif cpu_side:
                c.support("foreground", W_STEADY, f"{made} ({behind_pct})", fps[0], "FPS", floor)
            else:
                c.neutral("foreground", f"{made}, but the frame rate is limited by "
                                        f"{labels.BOUND.get(e.verdict, e.verdict)}, so less CPU time is not what holds "
                                        "it back", fps[0], "FPS", floor)
        elif cpu[0] is not None and cpu[1] is not None and cpu[0] >= (1.0 - NOT_FOCUSED_DROP) * cpu[1]:
            c.against("foreground", W_STEADY, f"with another window in front ({behind_pct}) the game used "
                                              f"{cpu[0]:.0f}% of a CPU, against {cpu[1]:.0f}% with its own window in "
                                              "front, so it did not get less CPU time", cpu[0], "%",
                      (1.0 - NOT_FOCUSED_DROP) * cpu[1])
        elif not cpu_side:
            c.neutral("foreground", f"the game was not the active window {behind_pct}, but the frame rate is limited "
                                    f"by {labels.BOUND.get(e.verdict, e.verdict)}, so less CPU time is not what holds it "
                                    "back", 100 * share, "%", 100 * UNFOCUSED_SHARE)
        elif not linked:
            if share >= 1.0:
                why = (f"the game was behind another window for all of {e.part}, so how it ran has no time with its "
                       "own window in front to be compared with")
            elif cpu[0] is not None and cpu[1] is not None:     # a game may slow itself down behind a window
                why = (f"the game used {cpu[0]:.0f}% of a CPU behind another window ({behind_pct}) against "
                       f"{cpu[1]:.0f}% with its own window in front, but too few of its frames were recorded there to "
                       "tell whether that cost it frames")
            else:
                why = (f"the game was behind another window {behind_pct}, but too few of its frames were recorded "
                       "there or in front to compare how it ran")
            return Unchecked("not_focused", why)
    elif not linked and not behind:   # mostly in front is no evidence against lag that came while it was behind
        c.against("foreground", W_STEADY, f"the game was the active window {100 * (1 - share):.0f}% of the time",
                  100 * share, "%", 100 * UNFOCUSED_SHARE)
    _event_link(c, "not_focused", "foreground", "another window being in front")
    battery = e.power.get("on_battery") is True
    fixes = [_advice("Keep the game in front while you play", "Click into its window: Windows gives a program whose "
                                                              "window is not in front a lower performance level"
                     + (", and on battery an even lower speed." if battery else "."))]
    ids = _first_cause_ids(e, ("not_focused",))
    return c.conclude("The game was not the active window", "While another window was in front the game ran worse: "
                                                            "Windows gives a program whose window is not in front a "
                                                            "lower performance level, and some games slow themselves "
                                                            "down then.", fixes, ids)


def _focus_split(e: _Env) -> tuple[tuple[float | None, float | None], tuple[float | None, float | None]]:
    """((frames a second behind another window, in front), (% of a CPU behind, in front)) of the game, each None
    without NOT_FOCUSED_MIN_S of it. The frame rate is what its app frames made, shown on screen or not: their count
    over their summed MsBetweenPresents (a median of frame times that alternate between two values lands on one of
    them, 2x off). A frame takes the side of the first foreground reading at or after it, and a sampler tick its own:
    the few placed on the wrong side at each change of window are a tick's worth against 2 s or more."""
    if "focus_split" not in e.memo:
        readings = fa.focus_readings(e.cap)
        rt = [x for x, _ in readings]
        t, fm = e.fr.get(F.T) or [], e.fr.get(F.FRAME_MS) or []
        ms: dict[int, list[float]] = {0: [], 1: []}
        for i in range(len(t)):
            ti, f = fa._bounded(fa._at(t, i)), fa._bounded(fa._at(fm, i))
            if ti is None or f is None or f <= 0 or not fa._is_app(e.fr, i):
                continue
            k = bisect.bisect_left(rt, ti)
            if k < len(rt) and readings[k][1] is not None:
                ms[readings[k][1]].append(float(f))
        fps = tuple(1000.0 * len(ms[side]) / math.fsum(ms[side]) if len(ms[side]) >= NOT_FOCUSED_MIN_FRAMES
                    and math.fsum(ms[side]) / 1000.0 >= NOT_FOCUSED_MIN_S else None for side in (0, 1))
        cpu_at = dict(e.sys_rows(S.GAME_CPU_PCT))
        pct: dict[int, list[float]] = {0: [], 1: []}
        for x, f in readings:
            if f is not None and cpu_at.get(x) is not None:
                pct[f].append(cpu_at[x])
        cpu = tuple(st.median(pct[side]) if len(pct[side]) * fa.TICK_PAD_S >= NOT_FOCUSED_MIN_S else None
                    for side in (0, 1))
        e.memo["focus_split"] = (fps, cpu)
    return e.memo["focus_split"]


# ------------------------------------------------------------------------- background, disk ---

def _event_link(c: _Case, cause: str, family: str, phrase: str, contradict: bool = True) -> bool:
    """Add attribute()'s lift-test verdict for `cause` as an event-linked item (LC 5.2). True if it supports.
    "neutral" and "too_few_events" were measured but say nothing either way; "not_measured" lowers coverage."""
    entry = c.env.causes.get(cause)
    if not isinstance(entry, dict):
        return False
    label, a, n = entry.get("label"), _num(entry.get("a")), _num(entry.get("n"))
    if label == "not_measured":
        c.lack(family, W_STEADY, _text(entry.get("why"), 200) or f"{phrase} was not measured")
        return False
    if a is None or not n or entry.get("blind"):     # blind: no moment could rise above the rest, so no count says
        return False                                # anything (attribute._blind)
    half = bool(entry.get("half_weight"))
    what = "marked moments" if half else "stutters and FPS drops"
    lift = _fin(entry.get("lift"))
    share = 100 * a / n
    left = _num(entry.get("left_out"))       # moments where its move had another explanation (attribute._turbo_veto,
                                             # attribute._wait_veto)
    why_left = _text(entry.get("left_out_why"), 200) or "something else explained its move there"
    more = f"; {left:.0f} more {'is' if left == 1 else 'are'} left out: {why_left}" if left else ""
    if label == "supports":
        w = _fin(entry.get("weight")) or W_STEADY
        if entry.get("cap") == "possible":   # DESIGN: at most possible. Its lift weight stays 1 so it ranks last when
            w = W_STEADY * (HALF if half else 1.0)    # explaining away, but 1 point alone could never reach possible
        c.support(family, w, f"{a:.0f} of {n:.0f} {what} coincided with {phrase}"
                  + (f" (lift {lift:.1f})" if lift is not None else "") + more, share, "%",
                  100 * attribute.LIFT_MIN_SHARE)
        return True
    if label == "contradicts" and contradict:
        c.against(family, CONTRA_WEIGHT * (HALF if half else 1.0),
                  f"only {a:.0f} of {n:.0f} {what} coincided with {phrase}{more}", share, "%",
                  100 * attribute.CONTRA_MAX_SHARE)
    else:
        c.neutral(family, f"{a:.0f} of {n:.0f} {what} coincided with {phrase}{more}", share, "%",
                  100 * attribute.LIFT_MIN_SHARE)
    return False


def _first_cause_ids(e: _Env, causes: Iterable[str]) -> list[int]:
    """The judged events (the marks, when they stood in for the frames) whose best cause is one of `causes`. Read
    from the stutters and FPS drops alone, a capture with only marks named none, so the too-few-events branch never
    fired and the causes its marks named left both lists (item 11)."""
    want = set(causes)
    return [ev.id for ev in e.judged if ev.causes and ev.causes[0] in want]


def _name_cpu(e: _Env, name: str, spans: list[tuple[float, float]],
              pids: set[int] | None = None) -> tuple[float | None, float | None]:
    """(mean CPU % of the processes named `name` over the spans, median over the other ticks): 100 = one CPU.
    With `pids`, only those processes count, so a steady job of the same name never props up the figure (A5)."""
    during, normal = [], []
    starts = [a for a, _ in spans]
    away = fa.not_steady_spans([], e.fr, pad=fa.TICK_PAD_S)   # behind another window: never "normally", as attribution's
    away_starts = [a for a, _ in away]                          # quiet baseline leaves it out (attribute.attribute)
    for row in e.cap.others if isinstance(e.cap.others, list) else []:
        if not (isinstance(row, (list, tuple)) and len(row) == 2 and fa._bounded(row[0]) is not None
                and isinstance(row[1], (list, tuple))):
            continue
        t = float(row[0])
        total = math.fsum(float(x) for x in (fa._bounded(p[2]) for p in row[1] if isinstance(p, (list, tuple))
                                             and len(p) >= 3 and p[1] == name and (pids is None or p[0] in pids))
                          if x is not None and x >= 0)
        i = bisect.bisect_right(starts, t) - 1
        if i >= 0 and t <= spans[i][1]:
            during.append(total)
        elif not fa._in_spans(t, away, away_starts):
            normal.append(total)
    return (st.mean(during) if during else None), (st.median(normal) if normal else None)


@dataclass
class _Named:
    """A program the background_hogs finding names: the processes of one image name that rose (A5), the game's own
    child processes apart from other programs (A10)."""

    name: str                    # the image name exactly as the process table listed it
    role: str                    # "background", or "game_helper": a child process of the game
    events: list[LagEvent]
    pids: list[int]              # the biggest rise across the events first
    rise: dict[int, float]       # pid -> its median rise over the events it rose in
    col: str                     # what rose: "cpu", "io" or "gpu"


def _image_name(v: Any) -> str | None:
    """A process image name from the capture, exactly as listed, when it is one a fix may name: printable,
    1 to 260 characters, no path (fixes/priority.py checks it against the live process)."""
    if not isinstance(v, str) or not 0 < len(v) <= 260 or not v.isprintable() or v.strip() != v or "\\" in v:
        return None
    return v


def _same_image(a: str, b: str | None) -> bool:
    return b is not None and a.casefold() == b.casefold()          # Windows image names ignore case


def _named_programs(e: _Env, blamed: list[LagEvent]) -> list[_Named]:
    """The programs the background_* events blamed, most events first; within each, its processes ordered by how
    much they rose (attribute.py's process_rises), never by PID number (A5)."""
    groups: dict[tuple[str, str], list[LagEvent]] = {}
    for ev in blamed:
        d = _dict(ev.detail)
        name = _image_name(d.get("process"))
        if name:
            role = "game_helper" if d.get("process_role") == "game_helper" else "background"
            groups.setdefault((name, role), []).append(ev)
    out = []
    for (name, role), evs in groups.items():
        col = max(attribute.BLAME_COLUMNS.values(), key=lambda c: sum(
            1 for ev in evs if attribute.BLAME_COLUMNS.get(ev.causes[0]) == c))
        total: dict[int, float] = {}
        each: dict[int, list[float]] = {}
        for ev in evs:
            d = _dict(ev.detail)
            rises = [(p[0], _fin(p[1])) for p in d.get("process_rises") or []
                     if isinstance(p, (list, tuple)) and len(p) == 2 and attribute._is_pid(p[0])]
            if not rises:             # an older capture: its pids are listed biggest rise first, without numbers
                rises = [(p, None) for p in d.get("process_pids") or [] if attribute._is_pid(p)]
            same = attribute.BLAME_COLUMNS.get(ev.causes[0]) == col
            for pid, rise in rises:
                total.setdefault(pid, 0.0)
                if rise is not None and same:
                    total[pid] += rise
                    each.setdefault(pid, []).append(rise)
        pids = sorted(total, key=lambda p: -total[p])        # stable: ties keep the order they were listed in
        out.append(_Named(name, role, evs, pids, {p: st.median(v) for p, v in each.items()}, col))
    out.sort(key=lambda n: -len(n.events))
    return out


def _background_hogs(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "background_hogs")
    e = c.env
    if not e.attributed:
        return None                          # no stutter or FPS drop to explain
    kinds = ("background_cpu", "background_disk", "background_gpu")
    entries = {k: e.causes.get(k) for k in kinds if isinstance(e.causes.get(k), dict)}
    if entries and all(v.get("label") == "too_few_events" for v in entries.values()):
        n = len(e.attributed)
        what = "stutters and FPS drops" if n != 1 else "stutter or FPS drop"
        return Unchecked("background_hogs", f"only {n} {what}: linking them to another program needs at least "
                                            f"{MIN_EVENTS}")
    if not entries or all(v.get("label") == "not_measured" for v in entries.values()):
        few = next((w for v in entries.values() if attribute.few_quiet(w := _text(v.get("why"), 200))), None)
        c.lack("background", W_EVENT_STRONG, f"other programs' use was read, but {few}" if few else
               "no CPU, disk or GPU readings for other programs")
        return c.conclude()
    # Any one mechanism (CPU, disk, GPU) makes the cause; the others staying quiet is no evidence against it.
    some_support = any(v.get("label") == "supports" for v in entries.values())
    linked = False
    for k, phrase in (("background_cpu", "another program's CPU use rising"),
                      ("background_disk", "another program's disk use rising"),
                      ("background_gpu", "another program's GPU use rising")):
        linked = _event_link(c, k, "background", phrase, contradict=not some_support) or linked
    blamed = [ev for ev in e.attributed if ev.causes and ev.causes[0] in kinds]
    named = []
    for n in _named_programs(e, blamed):
        merged = _merge((ev.t_start - attribute.WINDOW_BEFORE_S, ev.t_end + attribute.WINDOW_AFTER_S) for ev in n.events)
        during, normal = _name_cpu(e, n.name, merged, set(n.pids) if n.pids else None)
        many = f" ({len(n.pids)} processes)" if len(n.pids) > 1 else ""
        shown = _text(n.name, 80) or "a program"
        who = shown if n.role == "background" else f"a helper process of the game, {shown}"
        if during is not None and during >= HOG_MIN_CPU_PCT:
            named.append(n)
            c.neutral("background", f"{who}{many} used {during:,.0f}% of a CPU during {len(n.events)} of "
                                    f"{len(e.attributed)} stutters and FPS drops, against {normal or 0:,.0f}% "
                                    "normally (100% = one logical CPU)", during, "%", HOG_MIN_CPU_PCT)
        elif during is None or n.col != "cpu":
            named.append(n)
            c.neutral("background", f"{who}{many} rose the most during {len(n.events)} of {len(e.attributed)} "
                                    "stutters and FPS drops (its disk or GPU use)")
    if not linked and named:
        c.support("background", W_STATIC, f"{len(blamed)} of {len(e.attributed)} stutters and FPS drops were best "
                                          "explained by another program, too few to be sure")
    if _dict(e.causes.get("background_cpu")).get("label") == "supports":
        _cpu_side_item(c, [ev.id for ev in blamed if ev.causes[0] == "background_cpu"])
    fixes = _hog_fixes(e, named)
    background = [n for n in named if n.role == "background"][:3]
    others = [_shown_as(_text(n.name, 80)) for n in background]
    helpers = [_text(n.name, 80) for n in named if n.role == "game_helper"][:3]
    if helpers and not others:     # A10: the game's own child processes are no background programs
        return c.conclude(f"The game's own helper processes got busy when it lagged: {', '.join(helpers)}",
                          "Processes the game itself started worked hard exactly when it stuttered or dropped frames, "
                          "taking CPU time its main thread needed.", fixes, [ev.id for ev in blamed])
    if background and not helpers and all(_windows_itself(n.name) for n in background):
        return c.conclude("Windows itself got busy when the game lagged: "
                          + ", ".join(_text(n.name, 80) for n in background),
                          "Windows' own work rose exactly when the game stuttered or dropped frames, taking time the "
                          "game needed.", fixes, [ev.id for ev in blamed])
    who = ", ".join(others) or "other programs"
    if helpers:
        who += f"; and the game's own {', '.join(helpers)}"
    return c.conclude(f"Background programs got busy when the game lagged: {who}",
                      "Other programs' work rose exactly when the game stuttered or dropped frames, taking time the "
                      "game needed.", fixes, [ev.id for ev in blamed])


RISE_TEXT = {"cpu": lambda r: f"{r:.0f}% of a CPU", "io": lambda r: f"{r / 1e6:.1f} MB/s",
             "gpu": lambda r: f"{r:.0f}% of a GPU engine"}

# Windows' own processes, listed without ".exe": the kernel (System, PID 4), the idle count, and the minimal
# processes of the registry, memory compression and the secure kernel. Their CPU use is Windows' or a driver's work,
# so there is nothing to close or lower (fixes/priority.py refuses them too): the report says what it means instead.
WINDOWS_ITSELF = frozenset({"system", "idle", "system idle process", "registry", "memory compression",
                            "secure system"})


def _windows_itself(name: str) -> bool:
    return name.casefold() in WINDOWS_ITSELF


def _shown_as(name: str) -> str:
    """A process as a finding's title names it: one of Windows' own as Windows itself, never as a program."""
    return f"Windows itself ({name})" if _windows_itself(name) else name


def _windows_advice(name: str, procs: str) -> FixSuggestion:
    """What one of Windows' own processes means, in place of advice to pause, close or lower it."""
    key = name.casefold()
    if key == "system":
        why = ("Its CPU use is work Windows' kernel does, often for a driver: update the graphics, Wi-Fi, storage "
               "and chipset drivers.")
    elif key == "memory compression":
        why = ("Windows compresses memory there when RAM runs short: close memory-heavy programs, such as a browser "
               "with many tabs, while you play.")
    else:
        why = "Its work is part of Windows, so there is nothing to close or lower."
    return _advice(f"{name}{procs} is Windows itself, not a program to close", why)


# ---- naming the programs behind "close other X-heavy programs" ------------------------------------------------------

# Windows' own programs that a list of programs to close may meet, by image name: what each name normally is, and what
# to do instead (WT 10's background-hog table; csrss.exe, audiodg.exe and dwm.exe from Microsoft's own pages, WT 10
# too). A capture since 2026-11-15 says where each listed process runs (its session, and whether its program sits in
# System32), so a look-alike of one of these names stays a program to close (_windows_own); an older one holds names
# only, so the text says what the name normally is, never that it is safe, and nothing here offers a fix.
_DEFENDER = ("Windows Security's virus scan", "If it is, leave it on.")
_UPDATE = ("Windows Update installing updates", "If it is, let it finish before you play.")
_SEARCH = ("Windows Search indexing files", "")
_VM = ("the memory and CPU of a virtual machine Windows runs, such as the one behind WSL 2",
       "If you are not using it, shutting that virtual machine down frees what it holds: for WSL, run "
       "wsl --shutdown in a terminal.")
WINDOWS_PARTS: dict[str, tuple[str, str]] = {
    "msmpeng.exe": _DEFENDER, "mpdefendercoreservice.exe": _DEFENDER, "nissrv.exe": _DEFENDER,
    "mpcmdrun.exe": _DEFENDER,
    "mousocoreworker.exe": _UPDATE, "tiworker.exe": _UPDATE, "trustedinstaller.exe": _UPDATE,
    "searchindexer.exe": _SEARCH, "searchprotocolhost.exe": _SEARCH, "searchfilterhost.exe": _SEARCH,
    "svchost.exe": ("a host for Windows' own services, such as Windows Update", ""),
    "csrss.exe": ("a core part of Windows", ""),
    "audiodg.exe": ("Windows' audio engine, which runs sound effects", ""),
    "dwm.exe": ("Windows' Desktop Window Manager, which draws every window on the screen", ""),
    "vmmem": _VM, "vmmemwsl": _VM,
    "explorer.exe": ("Windows' shell, which runs the taskbar, the Start menu and File Explorer", ""),
}
# Windows' own programs that Windows runs from the Windows folder itself, not System32 (explorer.exe). A capture
# whose folder check covered that folder (target windows_folder, since 2026-11-16) judges them by where they run; in
# an older one, False says only "not in System32", so their name decides
WINDOWS_FOLDER_PARTS = frozenset({"explorer.exe"})
CLOSE_CHECK = "not something you need first; lag-doctor never closes programs itself."
DISK_ADVICE = "Close other disk-heavy programs while playing"
CPU_ADVICE = "Close CPU-heavy programs while playing"
NET_ADVICE = "Pause or limit the download or upload while playing"
EVERYWHERE = [(-math.inf, math.inf)]     # spans covering the whole analysed part (a cropped capture holds only it)


LOOKALIKE = " (named like a part of Windows, but not where Windows runs it)"

# The store apps a game is started through (inventory game.launcher, from where the game is installed), with their
# programs by image name (WT 10's background-hog table): the game may need its store app running, so a list of
# programs to close says what they are instead
STORE_APPS = {
    "steam": ("Steam", frozenset({"steam.exe", "steamwebhelper.exe", "steamservice.exe"})),
    "epic": ("the Epic Games Launcher", frozenset({"epicgameslauncher.exe", "epicwebhelper.exe"})),
}


def _store_of(e: _Env, name: str) -> str | None:
    """The store app the game was started through, when `name` is one of its programs; else None."""
    game = e.inv.get("game") if isinstance(e.inv.get("game"), dict) else {}
    store = STORE_APPS.get(game.get("launcher")) if isinstance(game.get("launcher"), str) else None
    return store[0] if store and name.casefold() in store[1] else None


def _where(e: _Env) -> tuple[dict[tuple[int, str], tuple[int | None, bool | None]], bool]:
    """((pid, image name) -> (its Windows session, whether its program sits in System32 or SysWOW64, or explorer.exe in
    the Windows folder itself, where a capture's target windows_folder says that was checked), whether the
    others table also lists the busiest by reads and writes): both from rows of 9 fields, recorded since 2026-11-15
    (sysmon.top_others). A reading that is None never replaces one that is not."""
    if "where" not in e.memo:
        out: dict[tuple[int, str], tuple[int | None, bool | None]] = {}
        new = False
        for row in e.cap.others if isinstance(e.cap.others, list) else []:
            if not (isinstance(row, (list, tuple)) and len(row) == 2 and isinstance(row[1], (list, tuple))):
                continue
            for q in row[1]:
                if not (isinstance(q, (list, tuple)) and len(q) >= 9 and attribute._is_pid(q[0])
                        and isinstance(q[1], str)):
                    continue
                new = True
                session = q[7] if isinstance(q[7], int) and not isinstance(q[7], bool) and 0 <= q[7] < 2 ** 32 \
                    else None
                folder = q[8] if isinstance(q[8], bool) else None
                old = out.get((q[0], q[1]), (None, None))
                out[(q[0], q[1])] = (old[0] if session is None else session, old[1] if folder is None else folder)
        e.memo["where"] = (out, new)
    return e.memo["where"]


def _memory_row(entries: Any) -> bool:
    """Whether an others row read memory: some entry of 12 fields with a memory figure (the recorder reads memory
    once a second; the rows between say None there)."""
    return any(isinstance(q, (list, tuple)) and len(q) >= 12 and any(x is not None for x in q[9:12])
               for q in entries)


def _lists_memory(e: _Env) -> bool:
    """Whether the others table also lists the memory holders, with their memory (rows of 12 fields, since
    2026-11-16)."""
    if "lists_memory" not in e.memo:
        rows = e.cap.others if isinstance(e.cap.others, list) else []
        e.memo["lists_memory"] = any(isinstance(q, (list, tuple)) and len(q) >= 12 for row in rows
                                     if isinstance(row, (list, tuple)) and len(row) == 2
                                     and isinstance(row[1], (list, tuple)) for q in row[1])
    return e.memo["lists_memory"]


# Windows' own programs a player may start in their own session from outside System32: Defender's command-line
# scanner lives in Defender's own folder (WT 10), so where it runs says nothing, and its name decides
PLAYER_STARTS = frozenset({"mpcmdrun.exe"})


def _windows_own(e: _Env, pid: Any, name: str) -> bool:
    """Whether a listed process is Windows' own, never a program to close or lower: the kernel's minimal processes
    (WINDOWS_ITSELF), and a WINDOWS_PARTS name where Windows runs it: in session 0, where Windows runs its services and
    nothing a player starts runs (Defender keeps its programs outside System32), or from System32 (csrss.exe and
    dwm.exe run one in each player's session), or for explorer.exe from the Windows folder itself (WINDOWS_FOLDER_PARTS,
    in a capture whose check covered that folder). A WINDOWS_PARTS name in a player's session from another folder is a
    look-alike, so it stays a program to close. An older capture, or a process whose path was not read: by name alone.
    A program from System32 on no list is never Windows' own by where it runs: a backup service's robocopy.exe, or a
    player's cmd.exe, is closable. A service someone installed under a Windows name runs in session 0 and reads as
    Windows': installing one takes an administrator, and the priority fix refuses session 0 whatever it is."""
    if _windows_itself(name):
        return True
    key = name.casefold()
    if key not in WINDOWS_PARTS:
        return False
    session, folder = _where(e)[0].get((pid if attribute._is_pid(pid) else None, name), (None, None))
    if key in WINDOWS_FOLDER_PARTS and e.target.get("windows_folder") is not True:
        folder = None
    return session == 0 or folder is not False or key in PLAYER_STARTS


def _lookalike(e: _Env, pid: Any, name: str) -> bool:
    return name.casefold() in WINDOWS_PARTS and not _windows_own(e, pid, name)


def _part_advice(name: str, procs: str) -> FixSuggestion:
    """What one of Windows' own programs (a WINDOWS_PARTS name) is, in place of advice to pause, close or lower it;
    _windows_advice for the kernel's own."""
    role, tail = WINDOWS_PARTS[name.casefold()]
    return _advice(f"{name}{procs} is normally part of Windows, not a program to close",
                   f"That name is normally {role}, so lag-doctor does not suggest closing it." + (f" {tail}" if tail
                                                                                                  else ""))


def _store_advice(name: str, procs: str, store: str) -> FixSuggestion:
    """What a program of the store app the game was started through (_store_of) is, in place of advice to pause, close
    or lower it: the game may need it."""
    return _advice(f"{name}{procs} is part of {store}, which started the game",
                   "The game may need it running, so lag-doctor does not suggest closing it.")


@dataclass
class _Heavy:
    """Other programs' use of one resource (_heavy): (image name, mean, processes) each, the biggest first."""

    named: list[tuple[str, float, int]]     # at or past the floor: programs the player may close (3 at most)
    windows: list[tuple[str, float, int]]   # at or past the floor: Windows' own, never told to close (2 at most)
    most: tuple[str, float, bool] | None    # the biggest mean of any program, under the floor too, and whether it is
                                            # Windows' own (None: none used any)
    stores: dict[str, str] = field(default_factory=dict)   # name -> the store app the game was started through,
                                                           # for its programs (counted with Windows' own: _store_of)


def _merge(spans: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _event_spans(e: _Env, ids: Iterable[int]) -> list[tuple[float, float]]:
    """The windows attribution looked at around the judged events `ids` (LC 5.2), merged."""
    want = set(ids)
    return _merge((ev.t_start - attribute.WINDOW_BEFORE_S, ev.t_end + attribute.WINDOW_AFTER_S)
                  for ev in e.judged if ev.id in want)


def _heavy(e: _Env, col: str, spans: list[tuple[float, float]], floor: float,
           leave_out: frozenset[str] = frozenset()) -> _Heavy | None:
    """Which other programs used `col` most over `spans` (the recording's own times): "cpu" in % of one logical CPU,
    "io" in bytes/s, "ram", "commit" and "vram" in MiB held (attribute.MEMORY_FIELDS; since 2026-11-16 the table also
    lists the 4 holding the most of each). Each image name's readings in the others table are summed over the table's ticks inside the spans
    and divided by those ticks. A tick a program was not listed on counts as 0 (the table lists the 8 processes busiest
    on the CPU, and since 2026-11-15 the 4 busiest of the rest by reads and writes), so the mean is a lower bound, and
    the text says "at least". None when no tick there read `col`: not measured, never "none". The game, its own child
    processes, lag-doctor's own processes (attribute._others' roles) and any process with the game's image name are
    left out, as are the image names in `leave_out` (casefolded); a name's processes that are Windows' own
    (_windows_own) are counted apart from a look-alike's; the order is by mean, then name, never by PID."""
    if "others" not in e.memo:
        e.memo["others"] = attribute._others(e.cap)
    o = e.memo["others"]
    merged = _merge(spans)
    starts = [a for a, _ in merged]

    def inside(t: float) -> bool:
        i = bisect.bisect_right(starts, t) - 1
        return i >= 0 and t <= merged[i][1]

    probe = o.total if col == "cpu" else o.io_top if col == "io" else o.held_top[col]   # per tick: None when no
                                                                                        # process's reading was read
    ticks = sum(1 for t, v in zip(probe.t, probe.v) if v is not None and inside(t))
    if not ticks:
        return None
    game_name = _image_name(e.target.get("name"))
    sums: dict[tuple[str, bool], list[float]] = {}
    count: dict[tuple[str, bool], int] = {}
    for (pid, name), cols in o.per.items():
        if o.roles.get((pid, name)) != "background" or _image_name(name) is None or _same_image(name, game_name) \
                or name.casefold() in leave_out:
            continue
        key = (name, _windows_own(e, pid, name) or _store_of(e, name) is not None)
        vals = [x for t, x in zip(cols[col].t, cols[col].v) if inside(t)]
        sums.setdefault(key, []).extend(vals)
        if any(x > 0 for x in vals):
            count[key] = count.get(key, 0) + 1
    rows = [(name, own, math.fsum(v) / ticks, max(1, count.get((name, own), 0)))
            for (name, own), v in sums.items() if math.fsum(v) > 0]
    rows.sort(key=lambda r: (-r[2], r[0].casefold(), r[1]))
    over = [r for r in rows if r[2] >= floor]
    return _Heavy([(n, v, k) for n, own, v, k in over if not own][:3], [(n, v, k) for n, own, v, k in over if own][:2],
                  (rows[0][0], rows[0][2], rows[0][1]) if rows else None,
                  {n: s for n, own, _v, _k in rows if own and (s := _store_of(e, n))})


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _procs(n: int) -> str:
    return f" ({n} processes)" if n > 1 else ""


def _named_text(rows: list[tuple[str, float, int]], first: Callable[[float], str], rest: Callable[[float], str]) -> str:
    """"A (2 processes) <first>, and B <rest>": the first program's figure in full, the others' by their number. Rows
    are programs to close (_Heavy.named), so a WINDOWS_PARTS name among them is a look-alike, and says so."""
    parts = [f"{_text(n, 80)}{LOOKALIKE if n.casefold() in WINDOWS_PARTS else ''}{_procs(k)} "
             f"{(first if i == 0 else rest)(v)}" for i, (n, v, k) in enumerate(rows)]
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + ", and " + parts[-1]


def _itself_means(name: str, cpu: bool) -> str:
    """What one of Windows' own processes' work means, as _windows_advice says it, after "that is"."""
    key = name.casefold()
    if key == "memory compression":
        return ("Windows compressing memory because RAM runs short: close memory-heavy programs, such as a browser "
                "with many tabs, while you play.")
    if key == "system" and cpu:
        return ("work Windows' kernel does, often for a driver: update the graphics, Wi-Fi, storage and chipset "
                "drivers.")
    return "Windows' own work, so there is nothing to close."


def _windows_text(rows: list[tuple[str, float, int]], did: Callable[[float], str], also: bool = True,
                  cpu: bool = False, stores: dict[str, str] | None = None) -> str:
    """One sentence per Windows process over the floor, each led by a space: what it is, never advice to close it; a
    program of the store app the game was started through (`stores`) said to be that."""
    out = []
    too = " too" if also else ""
    for name, v, k in rows:
        shown = _text(name, 80)
        if (stores or {}).get(name):
            out.append(f" {shown}{_procs(k)} {did(v)}{too}: that is part of {stores[name]}, which started the game "
                       "and which it may need, so lag-doctor does not suggest closing it.")
        elif _windows_itself(name):
            out.append(f" Windows itself ({shown}) {did(v)}{too}: that is {_itself_means(name, cpu)}")
        else:
            role, tail = WINDOWS_PARTS[name.casefold()]
            out.append(f" {shown}{_procs(k)} {did(v)}{too}: that name is normally {role}, so lag-doctor does not "
                       "suggest closing it." + (f" {tail}" if tail else ""))
    return "".join(out)


def _cap(lead: str) -> str:
    return lead[:1].upper() + lead[1:]


def _close_named(h: _Heavy, lead: str, first: Callable[[float], str], rest: Callable[[float], str],
                 did: Callable[[float], str], note: str = "", cpu: bool = False) -> FixSuggestion:
    """The advice once programs passed the floor: "Pause or close A and B while you play", with their figures."""
    names = [(_text(n, 80) or "") + (LOOKALIKE if n.casefold() in WINDOWS_PARTS else "") for n, _, _ in h.named]
    them = "it is" if len(names) == 1 else "they are"
    return _advice(f"Pause or close {_and(names)} while you play",
                   f"{_cap(lead)}, besides the game, {_named_text(h.named, first, rest)}.{note} Check {them} "
                   f"{CLOSE_CHECK}{_windows_text(h.windows, did, cpu=cpu, stores=h.stores)}")


def _windows_only(title: str, h: _Heavy, lead: str, reached: str, did: Callable[[float], str],
                  note: str = "", who: str = "only Windows' own processes", cpu: bool = False) -> FixSuggestion:
    """The advice when only Windows' own processes passed the floor: the old title, and what each of them is."""
    if any(n in h.stores for n, _v, _k in h.windows):
        who = ("only the store app that started the game" if all(n in h.stores for n, _v, _k in h.windows)
               else "only Windows' own processes and the store app that started the game")
    return _advice(title, f"{_cap(lead)}, besides the game, {who} {reached}."
                          f"{_windows_text(h.windows, did, also=False, cpu=cpu, stores=h.stores)}{note}")


def _most_shown(name: str, own: bool, store: str | None = None) -> str:
    """The program that used the most, under the floor, as the advice names it (_Heavy.most): Windows' own said to be
    Windows, a look-alike said to be one, the store app the game was started through said to be it."""
    shown = _text(name, 80) or ""
    if store:
        shown += f" (part of {store}, which started the game)"
    elif _windows_itself(name):
        shown = f"Windows itself ({shown})"
    elif name.casefold() in WINDOWS_PARTS:
        shown += f" (normally {WINDOWS_PARTS[name.casefold()][0]})" if own else LOOKALIKE
    return shown


def _disk_advice(e: _Env, spans: list[tuple[float, float]], at: str) -> FixSuggestion:
    """asset_streaming's and hdd_streaming's "close other disk-heavy programs", naming the other programs that read
    and wrote the most `at` the spans, with their figures; the most any program did when none reached the floor
    (the owner's ask, 2026-11-15: "posting the second highest disk reading")."""
    if not spans:
        return _advice(DISK_ADVICE)
    h = _heavy(e, "io", spans, attribute.OTHERS_DISK_BPS)
    if h is None:
        return _advice(DISK_ADVICE, f"Which other programs read or wrote {at} was not measured.")
    floor = attribute._mbps(attribute.OTHERS_DISK_BPS)
    did = lambda v: f"read and wrote at least {attribute._mbps(v)}"
    if h.named:
        return _close_named(h, at, lambda v: f"{did(v)} on average", attribute._mbps, did,
                            " Windows counts network transfers and files read from memory in this too.")
    # an older capture's table lists the 8 busiest on the CPU only, so "saw no" needs its limit next to it; since
    # 2026-11-15 it lists the 4 busiest of the rest by reads and writes too (_where)
    missing = "" if _where(e)[1] else (" lag-doctor lists the 8 processes busiest on the CPU at each moment, so one "
                                       "that used the disk with little CPU can be missing.")
    if h.windows:
        return _windows_only(DISK_ADVICE, h, at, f"read and wrote {floor} or more on average", did, missing)
    most = ""
    if h.most:
        name, v, own = h.most
        fig = attribute._mbps(v)
        fig = ("under 0.1 MB/s" if v < 0.05e6 else f"just under {floor}" if fig == floor else f"at {fig}")
        most = f"; the most was {_most_shown(name, own, h.stores.get(name))}, {fig}"
    return _advice(DISK_ADVICE, f"lag-doctor saw no other program read and write {floor} or more on average "
                                f"{at}{most}.{missing}")


MEM_ADVICE = "Close memory-heavy programs while playing"
VRAM_ADVICE = "Close other GPU-heavy programs while playing"
BROWSERS = "Browsers with many tabs are the usual ones."
MEM_MIN_MB = 500.0           # [inferred] a program holding this much RAM, or memory reserved, on average is named
VRAM_MIN_MB = 250.0          # [inferred] ... and this much of the game GPU's video memory (a browser holds 100-500)
HELD = {   # col -> (the verb, its base form, what is held, a note on the figure)
    "ram": ("held", "hold", "of RAM", " Each figure is the RAM that program alone holds, as Task Manager's Memory "
                                      "column shows it."),
    "commit": ("reserved", "reserve", "of memory", " Reserved memory counts toward what Windows can promise even "
                                                   "where it is not in RAM: Task Manager's Commit size, on its "
                                                   "Details tab."),
    "vram": ("held", "hold", "of video memory on the game's GPU", ""),
}


def _size(mb: float) -> str:
    """MiB held as a player reads it: whole MB up to 999, then GB with one decimal (by the rounded figure, so 999.6
    is never "1000 MB")."""
    return f"{mb / 1024:.1f} GB" if round(mb) >= 1000 else f"{round(mb)} MB"


MEMORY_NEAR_S = 0.5      # half of sysmon.MEMORY_EVERY_S: the memory reading nearest a tick is at most this far away


def _when(e: _Env, column: str, test: Callable[[float], bool]) -> list[tuple[float, float]]:
    """The system table's ticks at which `test` held of `column`, as spans for _heavy, each reaching MEMORY_NEAR_S to
    either side: the recorder reads memory once a second, so a moment of low RAM between two readings is matched with
    the nearest (memory moves slowly), and only the rows that read memory count in a mean."""
    return _merge((t - MEMORY_NEAR_S, t + MEMORY_NEAR_S) for t, v in e.sys_rows(column) if test(v))


def _commit_advice(e: _Env) -> FixSuggestion:
    """ram_pressure's advice where the commit charge made the finding: who reserved the most while committed memory
    was over COMMIT_WARN_PCT, else over the whole part."""
    when = _when(e, S.COMMIT_PCT, lambda v: v > COMMIT_WARN_PCT)
    return _held_advice(e, "commit", MEM_ADVICE, when or EVERYWHERE,
                        "while committed memory was near the limit" if when else f"during {e.part}", MEM_MIN_MB,
                        BROWSERS)


HELD_LIMIT = (" lag-doctor lists the 4 processes holding the most at each moment, so a program split into many "
              "smaller processes, such as a browser, can hold more than that.")


def _held_advice(e: _Env, col: str, title: str, spans: list[tuple[float, float]], at: str, floor: float,
                 plain: str = "", leave_out: frozenset[str] = frozenset()) -> FixSuggestion:
    """ram_pressure's "close memory-heavy programs" and vram_overflow's "close other GPU-heavy programs", naming the
    other programs that held the most `col` (_heavy) `at` the spans, the ticks the finding's own condition held, with
    their figures; under `floor`, the most any program held. An older capture, whose table holds no memory, keeps the
    old line (`title`, `plain`)."""
    h = _heavy(e, col, spans, floor, leave_out)
    if h is None:
        return _advice(title, plain)
    verb, base, what, note = HELD[col]
    floor_text = _size(floor)
    did = lambda v: f"{verb} at least {_size(v)} {what}"
    if h.named:
        return _close_named(h, at, lambda v: f"{did(v)} on average", _size, did, note)
    if h.windows:
        return _windows_only(title, h, at, f"{verb} {floor_text} or more {what} on average", did, note)
    most = ""
    if h.most:
        name, v, own = h.most
        fig = "under 1 MB" if v < 0.5 else f"just under {floor_text}" if _size(v) == floor_text else _size(v)
        shown = _most_shown(name, own, h.stores.get(name))
        most = f"; the most was {shown}, {fig}"
    return _advice(title, (f"{plain} " if plain else "") + f"lag-doctor saw no other program {base} {floor_text} "
                                                         f"or more {what} on average {at}{most}.{HELD_LIMIT}")


def _cpu_advice(e: _Env) -> FixSuggestion:
    """cpu_limit's "close CPU-heavy programs", naming the other programs that used HOG_MIN_CPU_PCT or more of a CPU on
    average; the old line where none did or the table was not read (a program split into many small processes could
    still be there, and the finding's evidence already says what the others used together)."""
    h = _heavy(e, "cpu", EVERYWHERE, HOG_MIN_CPU_PCT)
    did = lambda v: f"used at least {v:.0f}% of a CPU"
    if h is None or not (h.named or h.windows):
        return _advice(CPU_ADVICE)
    one = " 100% is one logical CPU."
    if not h.named:
        return _windows_only(CPU_ADVICE, h, f"during {e.part}",
                             f"used {HOG_MIN_CPU_PCT:.0f}% of a CPU or more on average", did, one, cpu=True)
    return _close_named(h, f"during {e.part}", lambda v: f"{did(v)} on average", lambda v: f"{v:.0f}%", did, one,
                        cpu=True)


def _net_advice(e: _Env) -> FixSuggestion:
    """bufferbloat's "pause the download or upload", naming the other programs that moved TALKER_MIN_BPS or more
    on average (net_flows talkers); the old line without talkers (none in a measured part) or with none that busy."""
    talkers = e.flows().get("talkers")
    if not isinstance(talkers, list) or not e.duration:
        return _advice(NET_ADVICE)
    game = attribute.game_pids(e.cap)
    tool_pids, tool_names = attribute.tool_processes(e.cap)
    game_name = _image_name(e.target.get("name"))
    moved: dict[tuple[str, bool], float] = {}
    count: dict[tuple[str, bool], int] = {}
    for tk in talkers:
        name = _image_name(tk.get("name")) if isinstance(tk, dict) else None
        pid = tk.get("pid") if isinstance(tk, dict) else None
        if name is None or (attribute._is_pid(pid) and (pid in game or pid in tool_pids)) \
                or name.lower() in tool_names or _same_image(name, game_name):
            continue
        b = max(0.0, _fin(tk.get("rx_bytes")) or 0.0) + max(0.0, _fin(tk.get("tx_bytes")) or 0.0)
        if b / e.duration >= TALKER_MIN_BPS:      # each process on its own, as bandwidth_hog counts them
            key = (name, _windows_own(e, pid, name))     # where it runs, from the others table when it listed it
            moved[key] = moved.get(key, 0.0) + b
            count[key] = count.get(key, 0) + 1
    over = sorted(((n, own, b, count[(n, own)]) for (n, own), b in moved.items()),
                  key=lambda r: (-r[2], r[0].casefold(), r[1]))
    h = _Heavy([(n, b, k) for n, own, b, k in over if not own][:3], [(n, b, k) for n, own, b, k in over if own][:2],
               None)
    did = lambda b: f"moved {b / 1e6:,.0f} MB"
    if not h.named:
        if not h.windows:
            return _advice(NET_ADVICE)
        if e.flows().get("talkers_scope") == "session":       # through the relay: this Windows session's programs
            return _windows_only(NET_ADVICE, h, f"during {e.part}", f"moved {TALKER_MIN_BPS / 1e6:.0f} MB a second "
                                 "or more on average", did, " Programs outside your Windows session, Windows' own "
                                 "services among them, were not measured one by one.",
                                 who="only Windows' own processes in your Windows session")
        return _windows_only(NET_ADVICE, h, f"during {e.part}", f"moved {TALKER_MIN_BPS / 1e6:.0f} MB a second or "
                             "more on average", did)
    rate = lambda b: f"{b / 1e6:,.0f} MB ({8 * b / e.duration / 1e6:.0f} Mbit/s on average)"
    title = "Pause or limit the downloads and uploads of " \
            f"{_and([(_text(n, 80) or '') + (LOOKALIKE if n.casefold() in WINDOWS_PARTS else '') for n, _, _ in h.named])} " \
            "while playing"
    detail = _close_named(h, f"during {e.part}", lambda b: f"moved {rate(b)}", rate, did).detail
    return FixSuggestion(title=title, detail=detail)


def _hog_fixes(e: _Env, named: list[_Named]) -> list[FixSuggestion]:
    game = attribute.game_pids(e.cap)
    game_name = _image_name(e.target.get("name"))
    offer = _offerable(e)
    where = _where(e)[0]
    fixes: list[FixSuggestion] = []
    # programs the title names, never Windows' own nor the store app's that started the game
    for n in [n for n in named[:3] if not _all_own(e, n) and _store_of(e, n.name) is None][:2]:
        # SEC-2, A10: never the game or its children (the PID check below), nor a process with the game's own
        # image name (a sibling of a multi-process game is no child of the chosen process); the fix needs the PIDs
        if not game or _same_image(n.name, game_name):
            continue
        for pid in n.pids:
            ct = offer.get((pid, n.name))
            if pid in game or ct is None or not 0 < pid <= 0xFFFFFFFF:     # DESIGN: a valid, non-game PID
                continue
            # fixes/priority.py refuses Windows' own and every session-0 process (services): never offered then
            if _windows_own(e, pid, n.name) or where.get((pid, n.name), (None, None))[0] == 0:
                continue
            rise = n.rise.get(pid)
            up = f", up {RISE_TEXT[n.col](rise)} when the game lagged" if rise is not None else ""
            fixes.append(FixSuggestion(title=f"Lower the priority of {_text(n.name, 80)} (process {pid}{up}) for this "
                                             "session",
                                       detail="Below-normal priority until it exits. "
                                              "lag-doctor refuses services, protected processes and the game.",
                                       fix_id="background_priority",
                                       # the fix refuses these too: the game and its children, any process with the
                                       # game's name, and a live process whose image name is not `name`
                                       params={"pid": pid, "create_time": ct, "class": "below_normal",
                                               "exclude": sorted(game)[:4096], "name": n.name,
                                               "game_name": game_name}))
            break
    for n in named[:3]:
        procs = _pids_text(n.pids)
        name = _text(n.name, 80)
        if n.role == "game_helper":
            fixes.append(_advice(f"{name}{procs} is the game's own helper process",
                                 "The game started it, so lag-doctor does not suggest closing it. Its work (often "
                                 "compiling shaders or loading) usually settles; if it keeps happening, check the "
                                 "game's own settings and forums."))
        elif _windows_itself(n.name):
            fixes.append(_windows_advice(name, procs))
            if n.name.casefold() == "memory compression":
                fixes.extend(_compression_holders(e, n, named[:3]))
        elif _all_own(e, n):
            fixes.append(_part_advice(name, procs))
        elif store := _store_of(e, n.name):
            fixes.append(_store_advice(name, procs, store))
        elif mixed := [pid for pid in n.pids if _windows_own(e, pid, n.name)]:     # a look-alike beside the real one
            fake = [pid for pid in n.pids if pid not in mixed]
            fixes.append(_advice(f"Pause or close {name}{LOOKALIKE} while you play{_pids_text(fake)}",
                                 "Check it is not something you need first; lag-doctor never closes programs itself."))
            fixes.append(_part_advice(name, _pids_text(mixed)))
        elif _same_image(n.name, game_name):
            fixes.append(_advice(f"Check what {name}{procs} is before closing anything",
                                 "It has the game's own name, so it may be part of the game (a renderer or a launcher "
                                 "process); lag-doctor never closes programs itself."))
        else:
            like = LOOKALIKE if n.name.casefold() in WINDOWS_PARTS else ""
            fixes.append(_advice(f"Pause or close {name}{like} while you play{procs}",
                                 "Check it is not something you need first; lag-doctor never closes programs itself."))
    fixes.append(_advice("Pause downloads and updates while playing", "Steam, Epic, the browser, Windows Update."))
    return fixes


def _compression_holders(e: _Env, n: _Named, named: list[_Named]) -> list[FixSuggestion]:
    """After background_hogs says what Memory Compression is: the other programs that held the most RAM around the
    stutters and FPS drops it rose at (_held_advice), each window reaching MEMORY_NEAR_S further to meet the nearest
    memory reading; Memory Compression itself is left out, as it is what the advice explains. None where no row there
    read memory, as in an older capture, whose table holds none: its advice keeps the old line alone; none either
    where the line would only tell the player to close programs background_hogs already names (`named`)."""
    spans = _merge((ev.t_start - attribute.WINDOW_BEFORE_S - MEMORY_NEAR_S,
                    ev.t_end + attribute.WINDOW_AFTER_S + MEMORY_NEAR_S) for ev in n.events)
    leave_out = frozenset({n.name.casefold()})
    h = _heavy(e, "ram", spans, MEM_MIN_MB, leave_out)
    if h is None:
        return []
    blamed = {x.name.casefold() for x in named}
    if h.named and not h.windows and all(name.casefold() in blamed for name, _v, _k in h.named):
        return []
    return [_held_advice(e, "ram", MEM_ADVICE, spans, f"when {_text(n.name, 80)} got busy", MEM_MIN_MB, BROWSERS,
                         leave_out)]


def _pids_text(pids: list[int]) -> str:
    shown = ", ".join(str(p) for p in pids[:4]) + (" ..." if len(pids) > 4 else "")
    return f" (process {shown})" if shown else ""


def _all_own(e: _Env, n: _Named) -> bool:
    """A program background_hogs names is Windows' own when each of its processes is (_windows_own); without PIDs (an
    older capture), by its name."""
    return all(_windows_own(e, pid, n.name) for pid in n.pids) if n.pids else _windows_own(e, None, n.name)


def _offerable(e: _Env) -> dict[tuple[int, str], int]:
    """(pid, image name) -> creation time, for the processes a priority fix may name (SEC-2). From the others
    table's sixth field (older captures lack it), and only from the rows where that PID was listed under that
    name; none when that (pid, name) was listed with two creation times, or the PID was listed under another
    name later in the capture (a reused PID)."""
    times: dict[tuple[int, str], set[int]] = {}
    last: dict[int, tuple[float, str]] = {}
    for row in e.cap.others if isinstance(e.cap.others, list) else []:
        t = fa._bounded(row[0]) if isinstance(row, (list, tuple)) and len(row) == 2 else None
        if t is None or not isinstance(row[1], (list, tuple)):
            continue
        for p in row[1]:
            if not (isinstance(p, (list, tuple)) and len(p) >= 2 and attribute._is_pid(p[0])
                    and isinstance(p[1], str)):
                continue
            if p[0] not in last or t >= last[p[0]][0]:
                last[p[0]] = (t, p[1])
            ct = p[5] if len(p) >= 6 else None
            if isinstance(ct, int) and not isinstance(ct, bool) and 0 < ct < 2 ** 63:
                times.setdefault((p[0], p[1]), set()).add(ct)
    return {key: next(iter(cts)) for key, cts in times.items() if len(cts) == 1 and last[key[0]][1] == key[1]}


def _hdd_streaming(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "hdd_streaming")
    e = c.env
    media = e.game.get("media")
    drive = _text(e.game.get("drive"), 8)
    where = f" ({drive})" if drive else ""
    if media == SOLID_STATE:
        c.against("static", W_DIRECT, f"the game is installed on an SSD{where}")
        return c.conclude()
    if media != HARD_DISK:
        c.lack("static", W_DIRECT, "the type of the game's drive is unknown")
        return c.conclude()
    c.support("static", W_DIRECT, f"the game is installed on a hard disk (HDD){where}")
    _event_link(c, "asset_streaming", "disk", "the game reading from disk")
    lat = e.sys(S.DISK_READ_MS)
    if lat and st.percentile(lat, 95.0) > DISK_READ_WARN_MS:
        p95 = st.percentile(lat, 95.0)
        c.support("disk", W_STEADY, f"disk reads took up to {p95:.0f} ms (95th percentile; over "
                                    f"{DISK_READ_WARN_MS:.0f} ms is slow)", p95, "ms", DISK_READ_WARN_MS)
    streams = _first_cause_ids(e, ("asset_streaming",))
    fixes = [_advice("Move the game to an SSD", "Most launchers can move an installed game (Steam: Properties > "
                                                "Installed Files)."),
             _disk_advice(e, _event_spans(e, streams) if streams else EVERYWHERE,
                          (f"at those {'marked moments' if e.half else 'stutters and FPS drops'}" if streams
                           else f"during {e.part}"))]
    return c.conclude("The game is on a hard drive (HDD)", "Hard drives take far longer to load game data than "
                                                           "SSDs, so streaming new areas makes the game wait.",
                      fixes, streams)


def _shader_compile(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "shader_compile")
    e = c.env
    own = [ev for ev in e.attributed if ev.kind == "stutter" and ev.causes and ev.causes[0] == "game_cpu_spike"]
    if not own:
        return None
    if len(own) < MIN_EVENTS:
        return Unchecked("shader_compile", f"only {len(own)} stutter{'s' if len(own) != 1 else ''} came from the "
                                           "game's own work: too few to tell whether they bunch up at the start")
    if e.duration is None:
        c.lack("frame_timing", W_STEADY, "the capture's length is unknown")
        return c.conclude()
    # Counted from the start of what was analysed: a measured part keeps the recording's own times (analysis/crop.py).
    early = sum(1 for ev in own if ev.t_start - e.start < EARLY_FRACTION * e.duration)
    share = early / len(own)
    if share >= EARLY_SHARE:
        c.support("frame_timing", W_STATIC, f"{early} of {len(own)} stutters from the game's own work came in the first "
                                            f"third of {e.part} ({100 * EARLY_SHARE:.0f}% or more)",
                  100 * share, "%", 100 * EARLY_SHARE)
    else:
        c.against("frame_timing", W_STEADY, f"the game's own stutters were spread through {e.part} ({early} of "
                                            f"{len(own)} in the first third)", 100 * share, "%", 100 * EARLY_SHARE)
    fixes = [_advice("Let the game finish compiling shaders", "Many games do it in a loading step; play through "
                                                              "once and the stutter fades."),
             _advice("Record the same route a second time", "If the stutters drop by half or more, it was shader "
                                                            "compilation."),   # LC 4.9
             _advice("Expect it again after a game or GPU driver update", "Those clear the shader cache.")]
    return c.conclude(f"Possible shader-compilation stutter early in {e.part}",
                      f"The game's own stutters bunched up at the start of {e.part}, as when it compiles shaders the "
                      "first time it draws something.", fixes, [ev.id for ev in own])


# ------------------------------------------------------------------- stutter causes (LC 5.2) ---

STUTTER_CAUSES = {
    # cause: (key family, phrase, CPU side?, title, advice)
    "game_cpu_spike": ("cpu_threads", "the game's own CPU work", True,
                       "Stutters from the game's own CPU work",
                       [("Turn down CPU-heavy settings", "Simulation detail, crowds, view distance."),
                        ("Update the game and the GPU driver", "Loading and compile stutters are often fixed there.")]),
    "asset_streaming": ("disk", "the game reading from disk", True, "Stutters while the game loads from disk",
                        [("Install the game on a fast SSD", ""),
                         ("Lower texture quality or streaming settings", "Less data to load per second."),
                         (DISK_ADVICE, "")]),
    "driver_dpc": ("interrupts", "a driver holding up the CPU", False, "Stutters while a driver held up the CPU",
                   [("Update or briefly disable Wi-Fi, audio and RGB utilities, then test again", ""),
                    ("Run LatencyMon to name the driver", "It needs administrator rights; lag-doctor cannot name it.")]),
    "gpu_spike": ("frame_timing", "a moment of heavy GPU work", False, "Stutters from moments of heavy GPU work",
                  [("Turn down the heaviest graphics effects", "Spikes like these often come from effects or a "
                                                               "shader used for the first time.")]),
    "game_stall": ("frame_timing", "the game waiting on itself", True, "Stutters where the game waited on itself",
                   [("Nothing on this PC moved at those moments", "The game paused on its own (a lock, a sync, a "
                                                                  "server). Update the game; check its forums."),
                    ("Note where in the game it happens", "Stalls at the same spots point at the game.")]),
}
RESIDUAL_CAUSES = ("gpu_spike", "game_stall")
# The rule that judges each cause attribution names for a moment over the whole capture, where it is not the cause's
# own name (diagnose.cause_checks; a test holds every attribute.CAUSE_ORDER name to a rule)
CAUSE_RULE = {"background_cpu": "background_hogs", "background_disk": "background_hogs",
              "background_gpu": "background_hogs", "memory_paging": "ram_pressure"}


def cause_rule(cause: str) -> str:
    return CAUSE_RULE.get(cause, cause)
# game_stall's first advice where the game took in memory at enough of its stalls (attribute._memory)
STALL_MEMORY_ADVICE = ("As a game does when it loads or sets up data, where no other measured cause explained the "
                       "stall. Lower texture quality and view distance, which load less at once, and update the game: "
                       "patches often fix loading stalls.")
STALL_PAUSE_ADVICE = "A lock, a sync or a server. Update the game; check its forums."


def _stall_memory(entry: dict) -> tuple[int, int, float, int] | None:
    """(stalls, of how many judged, the quiet stretches' share, how many were left out) where attribution found the game
    taking in memory at its stalls more often than in quiet time (attribute._memory_test), else None."""
    mem = _dict(entry.get("memory"))
    a, n, b, left = _num(mem.get("a")), _num(mem.get("n")), _fin(mem.get("b")), _num(mem.get("left_out"))
    if mem.get("label") != "supports" or not a or not n or b is None:
        return None
    return round(a), round(n), b, max(0, round(left or 0))


def _share_text(b: float) -> str:
    """A quiet-time share in words: never a ratio to a share the lift test floors, which "50 times as often" read as."""
    return "none" if b <= 0 else ("under 1%" if b < 0.005 else f"{100 * b:.0f}%")


def _stutter_cause(cap: Capture, ctx: dict, cause: str) -> Any:
    c = _Case(cap, ctx, cause)
    e = c.env
    family, phrase, cpu_side, title, advice = STUTTER_CAUSES[cause]
    if not e.causes:
        if not e.frames_measured:
            return Unchecked(cause, e.need("frames") + "; press the lag key when it lags to mark moments instead")
        return None                          # no stutter or FPS drop to explain
    entry = e.causes.get(cause)
    if not isinstance(entry, dict):
        return None
    label, n = entry.get("label"), _num(entry.get("n")) or 0
    ids = _first_cause_ids(e, (cause,))
    half = bool(entry.get("half_weight"))
    what = "marked moments" if half else "stutters and FPS drops"
    if label == "not_measured":
        return Unchecked(cause, _text(entry.get("why"), 200) or "its signal was not measured")
    if label == "too_few_events":
        one = {"stutters and FPS drops": "stutter or FPS drop", "marked moments": "marked moment"}[what]
        return (Unchecked(cause, f"only {n:.0f} {one if n == 1 else what}: blaming a cause needs at least {MIN_EVENTS}")
                if ids else None)
    if cause in RESIDUAL_CAUSES:
        if half:
            return None                      # attribute.py works out no residual for marks: nothing was judged
        _residual_items(c, entry, ids, phrase, what)
    else:
        _event_link(c, cause, family, phrase)
        residual = (_num(entry.get("residual")) or 0) if cause == "game_cpu_spike" else 0
        worked = _num(entry.get("worked")) or 0
        steady = False
        if residual:      # named by attribute._residual, which the lift test's 1 s means could not see
            line = (f"in {residual:.0f} of {n:.0f} {what} nothing else explained them, and the game's busiest thread "
                    "was saturated or worked through the frozen frame")   # what moved there may have been ruled out
            # only the frames the ticks showed worked through are evidence of extra work: a thread saturated all along
            # says nothing of the moment
            steady = worked >= attribute.LIFT_MIN_A and bool(n) and worked / n >= attribute.LIFT_MIN_SHARE
            if steady:
                c.support(family, W_STEADY, line, 100 * worked / n, "%", 100 * attribute.LIFT_MIN_SHARE)
            else:          # they already count in "best explained by", below
                c.neutral(family, line, 100 * residual / n if n else None, "%", 100 * attribute.LIFT_MIN_SHARE)
        if label not in ("supports", "contradicts") and ids and not steady:
            c.support(family, W_STATIC, f"{len(ids)} of {n:.0f} {what} were best explained by {phrase}, too few to be "
                                        "sure")
    if cpu_side and not half:
        _cpu_side_item(c, ids)
    for ev in e.judged:
        if ev.id in ids and isinstance(ev.detail.get("why"), list) and len(ev.detail["why"]) > 1:
            c.neutral(family, f"for example at {ev.t_start:.1f} s: {_text(ev.detail['why'][1], 400)}")
            break
    took = _stall_memory(entry)
    if took:          # "Nothing on this PC moved" would deny the game's own memory, which did
        others = len(ids) - took[0]          # the rest keep what the old first advice said of every one
        advice = ([(f"The game was taking in memory at {took[0]} of them", STALL_MEMORY_ADVICE)]
                  + ([(f"At the other {others} it paused on its own", STALL_PAUSE_ADVICE)] if others > 0 else [])
                  + advice[1:])
    fixes = [_disk_advice(e, _event_spans(e, ids), f"at those {what}") if t == DISK_ADVICE else _advice(t, d)
             for t, d in advice]
    share = _fin(entry.get("share")) or 0.0
    if half and title.startswith("Stutters"):     # no stutter was measured: the moments are the user's own
        title = "Lag you marked" + title[len("Stutters"):]
    tail = f"; at {took[0]} of them it was taking in memory, {attribute.MEMORY_TAIL}" if took else ""
    return c.conclude(f"{title} ({len(ids)} of {n:.0f})",
                      _sentence(f"{len(ids)} of {n:.0f} {what} were best explained by {phrase} "
                                f"({100 * share:.0f}%){tail}"), fixes, ids)


def _cpu_side_item(c: _Case, ids: list[int]) -> None:
    """Frame-timing evidence for a CPU-side cause: in most of its events the slow frame's GPU busy share was low
    (attribute.py's per-event split, LC 3.1), a separate instrument from the CPU counters that named the cause."""
    if not ids:
        return
    want = set(ids)
    # A3: a side the overall verdict stood in for (its frames had no GPU timing) is no frame-timing evidence
    cpu = sum(1 for ev in c.env.attributed if ev.id in want and _dict(ev.detail).get("side") == "cpu"
              and _dict(ev.detail).get("side_source") != "verdict")
    if cpu / len(want) >= SIDE_SHARE:
        c.support("frame_timing", W_STEADY, f"the GPU sat idle through most of the slow frame in {cpu} of "
                                            f"{len(want)} of them, so the CPU side was slow",
                  100 * cpu / len(want), "%", 100 * SIDE_SHARE)


def _residual_items(c: _Case, entry: dict, ids: list[int], phrase: str, what: str) -> None:
    """gpu_spike / game_stall have no signal of their own: they are what is left when nothing measured moved."""
    e = c.env
    label, a, n = entry.get("label"), _num(entry.get("a")) or 0, _num(entry.get("n")) or 0
    if label == "supports":
        # "explained", not "moved": a move a veto ruled out there still moved (attribute._wait_veto, _turbo_veto)
        c.support("frame_timing", W_STEADY, f"in {a:.0f} of {n:.0f} {what} no other measured cause explained them, "
                                            f"which leaves {phrase}", 100 * a / n if n else None, "%",
                  100 * attribute.LIFT_MIN_SHARE)
    elif label == "contradicts":
        c.against("frame_timing", CONTRA_WEIGHT, f"only {a:.0f} of {n:.0f} {what} were left unexplained like this")
    elif ids:
        c.support("frame_timing", W_STATIC, f"{len(ids)} of {n:.0f} {what} were left unexplained like this, too few "
                                            "to be sure")
    else:
        c.neutral("frame_timing", f"{a:.0f} of {n:.0f} {what} were left unexplained like this")
    for other, (fam, _, _, _, _) in STUTTER_CAUSES.items():
        o = e.causes.get(other)
        if other not in RESIDUAL_CAUSES and isinstance(o, dict) and o.get("label") == "not_measured":
            why = _text(o.get("why"), 200)
            c.lack(fam, W_STEADY, f"{labels.cause_text(other)} could not be judged ({why}), so it was not ruled out"
                   if attribute.few_quiet(why) else
                   f"{labels.cause_text(other)} was not measured, so it was not ruled out")
    took = _stall_memory(entry)
    if took:          # what the game was doing, not evidence against another cause: its family's weight is unchanged
        left = f"; {took[3]} too long to judge against the quiet time were left out" if took[3] else ""
        c.neutral("frame_timing", f"in {took[0]} of {took[1]} of them the game took in memory faster than usual, "
                                  f"against {_share_text(took[2])} of the quiet stretches as long, "
                                  f"{attribute.MEMORY_TAIL}{left}")
    if c.cause == "game_stall" and ids:
        thread = e.sys_rows(S.GAME_TOP_THREAD_PCT)
        levels = []
        for ev in e.attributed:
            if ev.id in ids:
                xs = [v for t, v in thread if ev.t_start - attribute.WINDOW_BEFORE_S <= t <= ev.t_end + attribute.WINDOW_AFTER_S]
                if xs:
                    levels.append(max(xs))
        if levels and st.median(levels) < 100.0 * attribute.THREAD_BUSY:
            c.support("cpu_threads", W_STEADY, f"the game's busiest thread stayed under {100 * attribute.THREAD_BUSY:.0f}% "
                                               f"of a CPU through them (median peak {st.median(levels):.0f}%): it was "
                                               "waiting, not working", st.median(levels), "%", 100 * attribute.THREAD_BUSY)


def _stutter_rule(cause: str) -> Callable[[Capture, dict], Any]:
    def fn(cap: Capture, ctx: dict) -> Any:
        return _stutter_cause(cap, ctx, cause)
    fn.__name__ = f"_{cause}"
    return fn


# -------------------------------------------------------------------------------- network ---

def _not_wifi(c: _Case) -> Cleared | Unchecked | None:
    """For the Wi-Fi rules: the verdict when the PC is wired (ruled out) or its link type is unknown, else None."""
    on = c.env.on_wifi()
    if on is False:
        return Cleared(c.cause, "The PC is on a wired connection, not Wi-Fi.")
    if on is None:
        return Unchecked(c.cause, "no Wi-Fi readings: the PC may be wired, or its Wi-Fi could not be read")
    return None


def _wifi_weak(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "wifi_weak")
    e = c.env
    done = _not_wifi(c)
    if done is not None:
        return done
    rssi = [x for x in e.net_readings(N.WIFI_RSSI_DBM) if -120.0 <= x <= 0.0]
    if not rssi:     # NE 3.3 (verify #50): link quality 0..100 maps linearly onto -100..-50 dBm
        rssi = [-100.0 + q / 2.0 for q in e.net_readings(N.WIFI_SIGNAL_PCT) if 0 <= q <= 100]
    if rssi:
        m = st.median(rssi)
        if m < RSSI_WEAK_DBM:
            c.support("wifi", W_STEADY, f"the Wi-Fi signal was {m:.0f} dBm (weaker than {RSSI_WEAK_DBM:.0f} dBm)",
                      m, "dBm", RSSI_WEAK_DBM)
        else:
            c.against("wifi", W_STEADY, f"the Wi-Fi signal was {m:.0f} dBm (stronger than {RSSI_WEAK_DBM:.0f} dBm)",
                      m, "dBm", RSSI_WEAK_DBM)
    else:
        c.lack("wifi", W_STEADY, "the Wi-Fi signal strength was not read")
    gw = e.net_values(N.GW_RTT_MS)
    if len(gw) >= 10:
        p95 = st.percentile(gw, 95.0)
        if p95 > GW_BAD_P95_MS:
            c.support("network_path", W_STEADY, f"pings to your router took up to {p95:.0f} ms (95th percentile; over "
                                                f"{GW_BAD_P95_MS:.0f} ms is bad on Wi-Fi)", p95, "ms", GW_BAD_P95_MS)
        elif p95 < GW_GOOD_P95_MS:
            c.against("network_path", W_STEADY, f"pings to your router took at most {p95:.0f} ms (95th percentile)",
                      p95, "ms", GW_GOOD_P95_MS)
    fixes = [_advice("Move closer to the router, or remove what is in between"),
             _advice("Use the 5 GHz band", "It is faster and less crowded than 2.4 GHz."),
             _advice("Use a network cable", "Ethernet takes Wi-Fi out of the picture.")]
    return c.conclude("Weak Wi-Fi signal", "A weak signal makes Wi-Fi resend packets, which shows as ping spikes and "
                                           "lag.", fixes)


def _changes(values: list[Any]) -> int:
    seen = [v for v in values if v is not None]
    return sum(1 for a, b in zip(seen, seen[1:]) if a != b)


def _wifi_roaming(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "wifi_roaming")
    e = c.env
    done = _not_wifi(c)
    if done is not None:
        return done
    t = fa._col(cap.network, N.T)
    aps = [(float(ti), b) for ti, b in ((fa._bounded(ti), _text(x, 40))
                                        for ti, x in zip(t, fa._col(cap.network, N.WIFI_BSSID)))
           if ti is not None and b is not None]
    bssid = [b for _, b in aps]
    chans = [(fa._bounded(ti), attribute.read(N.WIFI_CHANNEL, ch)) for ti, ch in zip(t, fa._col(cap.network, N.WIFI_CHANNEL))]
    chans = [(float(a), int(b)) for a, b in chans if a is not None and b is not None]
    roams = _changes(bssid)
    hops = _changes([ch for _, ch in chans])
    if roams:       # never print the access point's address: it locates the user (NE 3.6)
        c.support("wifi", W_DIRECT, f"the PC switched Wi-Fi access points {roams} time{'s' if roams != 1 else ''} "
                                    f"during {e.part}")
    elif hops:
        c.support("wifi", W_STEADY, f"the Wi-Fi channel changed {hops} time{'s' if hops != 1 else ''} "
                                    f"({chans[0][1]} to {chans[-1][1]}): most likely a switch of access point")
    elif chans:
        c.against("wifi", W_STEADY, f"the PC stayed on Wi-Fi channel {chans[0][1]} throughout {e.part}"
                  + ("" if any(bssid) else " (the access point itself is only visible with location permission)"))
    else:
        c.lack("wifi", W_STEADY, "the Wi-Fi channel was not read")
    if roams or hops:
        series = aps if roams else chans          # when the switches happened, by what showed them
        times = [tb for (_, a), (tb, b) in zip(series, series[1:]) if a != b]
        spikes = [ev for ev in e.events if ev.kind in ("net_spike", "net_loss")]
        near = sum(1 for x in times if any(ev.t_start - ROAM_SPIKE_S <= x <= ev.t_end + ROAM_SPIKE_S for ev in spikes))
        if near:
            c.support("network_path", W_STEADY, f"pings spiked or were lost within {ROAM_SPIKE_S:.0f} s of {near} of "
                                                "those switches")
    fixes = [_advice("Stay close to one access point", "With a mesh or several access points, the PC hops between "
                                                       "them when the signal is borderline."),
             _advice("Use a network cable")]
    return c.conclude("Wi-Fi switched access points", "Each switch of access point briefly interrupts the "
                                                      "connection, which shows as a lag spike.", fixes)


def _peaks(rows: list[tuple[float, float | None]], times: list[float], before: float,
           after: float) -> list[float | None]:
    """The highest value of rows within [t - before, t + after] for each t."""
    ts = [t for t, _ in rows]
    out = []
    for x in times:
        lo, hi = bisect.bisect_left(ts, x - before), bisect.bisect_right(ts, x + after)
        vals = [v for _, v in rows[lo:hi] if v is not None]
        out.append(max(vals) if vals else None)
    return out


def _wifi_scan_spikes(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "wifi_scan_spikes")
    e = c.env
    done = _not_wifi(c)
    if done is not None:
        return done
    scans_raw = e.flows().get("wifi_scans")
    if not isinstance(scans_raw, list):
        c.lack("network_path", W_DIRECT, "Wi-Fi scan notifications were not recorded")
        return c.conclude()
    scans = sorted(float(x) for x in scans_raw if fa._bounded(x) is not None)
    if not scans:
        dur = f"{e.duration:.0f} s " if e.duration else ""
        return Unchecked("wifi_scan_spikes", f"no Wi-Fi background scan happened during the {dur}{e.part_noun} (they come "
                                             "about once a minute)")
    gw = e.net(N.GW_RTT_MS)

    def near_scan(t: float) -> bool:
        i = bisect.bisect_right(scans, t + SCAN_BEFORE_S) - 1      # the last scan that starts a window holding t
        return i >= 0 and scans[i] - SCAN_BEFORE_S <= t <= scans[i] + SCAN_AFTER_S

    quiet = [v for t, v in gw if v is not None and not near_scan(t)]
    if len(quiet) < 10:
        c.lack("network_path", W_DIRECT, "too few router pings outside the scans to compare with")
        return c.conclude()
    base = st.median(quiet)
    peaks = _peaks(gw, scans, SCAN_BEFORE_S, SCAN_AFTER_S)
    hits = [p for p in peaks if p is not None and p >= max(2.0 * base, base + SCAN_SPIKE_MS)]
    if len(hits) >= SCAN_ALIGNED_MIN and len(hits) / len(scans) >= 0.5:
        c.support("network_path", W_DIRECT, f"pings to the router spiked around {len(hits)} of {len(scans)} Wi-Fi "
                                            f"background scans (up to {max(hits):.0f} ms against {base:.0f} ms "
                                            f"normally; {SCAN_ALIGNED_MIN} or more)", len(hits), "", SCAN_ALIGNED_MIN)
    elif hits:
        c.support("network_path", W_STATIC, f"pings to the router spiked around {len(hits)} of {len(scans)} Wi-Fi "
                                            f"background scans (up to {max(hits):.0f} ms)", len(hits), "", SCAN_ALIGNED_MIN)
    else:
        c.against("network_path", W_STEADY, f"no ping spike around any of the {len(scans)} Wi-Fi background scans",
                  0, "", SCAN_ALIGNED_MIN)
    fixes = [_advice("Turn off Wi-Fi background scanning while gaming", "Some Wi-Fi tools call it a media streaming "
                                                                        "or gaming mode; Windows turns scanning back "
                                                                        "on when Wi-Fi reconnects."),
             _advice("Use a network cable")]
    return c.conclude("Ping spikes during Wi-Fi background scans", "About once a minute Windows has the Wi-Fi "
                                                                  "adapter look for other networks, and the "
                                                                  "connection stalls while it does.", fixes)


def _bufferbloat(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "bufferbloat")
    e = c.env
    t = fa._col(cap.network, N.T)
    names = (N.NIC_RX_BPS, N.NIC_TX_BPS, N.INET_RTT_MS, N.GW_RTT_MS)
    cols = [fa._col(cap.network, n) for n in names]
    rows = []
    for i, ti in enumerate(t):
        if fa._bounded(ti) is None:
            continue
        rx, tx, inet, gw = (attribute.read(n, fa._at(col, i)) for n, col in zip(names, cols))
        rows.append((rx, tx, inet if inet is not None and inet > 0 else None, gw if gw is not None and gw > 0 else None))
    rx_peak = max((r[0] for r in rows if r[0] is not None), default=None)
    tx_peak = max((r[1] for r in rows if r[1] is not None), default=None)
    if rx_peak is None and tx_peak is None:
        c.lack("network_path", W_EVENT_STRONG, "the network adapter's traffic counters were not read")
        return c.conclude()
    peak = max(rx_peak or 0.0, tx_peak or 0.0)
    if peak < BLOAT_MIN_BPS:
        return Unchecked("bufferbloat", f"the connection was never busy during {e.part} (peak "
                                        f"{8 * peak / 1e6:.1f} Mbit/s), so ping under load could not be measured")

    def util(r: tuple) -> float:
        return max((r[0] or 0.0) / rx_peak if rx_peak else 0.0, (r[1] or 0.0) / tx_peak if tx_peak else 0.0)

    loaded = [r for r in rows if util(r) >= BLOAT_UTIL]
    idle = [r for r in rows if util(r) < BLOAT_IDLE_UTIL]
    li, ii = [r[2] for r in loaded if r[2] is not None], [r[2] for r in idle if r[2] is not None]
    if len(li) < BLOAT_MIN_ROWS or len(ii) < BLOAT_MIN_ROWS:
        return Unchecked("bufferbloat", "the connection was busy too briefly to compare ping under load with idle")
    base, busy = min(ii), st.median(li)
    rise = busy - base
    lg, ig = [r[3] for r in loaded if r[3] is not None], [r[3] for r in idle if r[3] is not None]
    gw_rise = st.median(lg) - min(ig) if lg and ig else None
    mbps = 8 * peak / 1e6
    if rise >= BLOAT_RISE_MS and (gw_rise is None or gw_rise < GW_LOCAL_MS):
        c.support("network_path", W_EVENT_STRONG, f"while the connection was busy (up to {mbps:.0f} Mbit/s), ping to "
                                                  f"the internet rose {rise:.0f} ms over its idle {base:.0f} ms "
                                                  f"({BLOAT_RISE_MS:.0f} ms or more)"
                  + (f", while the router stayed within {gw_rise:.0f} ms" if gw_rise is not None else ""),
                  rise, "ms", BLOAT_RISE_MS)
    elif rise >= BLOAT_RISE_MS:
        c.neutral("network_path", f"ping rose {rise:.0f} ms under load, but so did the router's ({gw_rise:.0f} ms): "
                                  "the queue is on your own network (Wi-Fi), not the internet link")
    else:
        c.against("network_path", W_STEADY, f"while the connection was busy (up to {mbps:.0f} Mbit/s), ping rose only "
                                            f"{rise:.0f} ms", rise, "ms", BLOAT_RISE_MS)
    fixes = [_net_advice(e),
             _advice("Turn on smart queue management (SQM) or QoS on the router", "It keeps game packets from "
                                                                                    "waiting behind downloads.")]
    return c.conclude("Ping rises whenever the connection is busy (bufferbloat)",
                      "The router queues too much data when the line is full, so game packets wait behind downloads.",
                      fixes)


def _isp_latency(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "isp_latency")
    e = c.env
    inet, gw = e.net_values(N.INET_RTT_MS), e.net_values(N.GW_RTT_MS)
    targets = _dict(e.flows().get("targets"))
    anchor = _text(targets.get("internet"), 60) or "the internet"
    if len(inet) < 10:
        c.lack("network_path", W_STEADY, "too few pings to the internet were answered")
        return c.conclude()
    m = st.median(inet)
    g = st.median(gw) if gw else None
    if m >= INET_NOTICEABLE_MS and (g is None or g < GW_LOCAL_MS):
        c.support("network_path", W_STEADY, f"ping to {anchor} was {m:.0f} ms (median; {INET_NOTICEABLE_MS:.0f}-"
                                            f"{INET_BAD_MS:.0f} ms is noticeable, over {INET_BAD_MS:.0f} bad)"
                  + (f" while your router answered in {g:.0f} ms" if g is not None else ""), m, "ms", INET_NOTICEABLE_MS)
    elif m >= INET_NOTICEABLE_MS:
        c.neutral("network_path", f"ping to {anchor} was {m:.0f} ms, but your router itself took {g:.0f} ms: the delay "
                                  "starts on your own network")
    else:
        c.against("network_path", W_STEADY, f"ping to {anchor} was {m:.0f} ms (median; under "
                                            f"{INET_NOTICEABLE_MS:.0f} ms is good)", m, "ms", INET_NOTICEABLE_MS)
    fixes = [_advice("Check at another time of day", "If evenings are worse, the provider's network is busy."),
             _advice("Contact your internet provider if it is always high")]
    return c.conclude(f"High ping to the internet ({m:.0f} ms)", "Every packet takes long to reach the internet, "
                                                                 "before it even gets to the game server.", fixes)


OUTSIDE_THE_PART = "the game server's packets all came outside the measured part"


def _gone_at(ev: LagEvent) -> str:
    """When an open gap began, for the words: a gap a measured part clipped to its start keeps its real start
    ("since", analysis/crop.py), so the part's start is never named as the moment the server went quiet."""
    since = _fin(_dict(ev.detail).get("since"))
    return f"before the measured part, at {since:.0f} s" if since is not None else f"at {ev.t_start:.0f} s"


def _server_lag(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "server_lag")
    e = c.env
    server = e.net_values(N.SERVER_RTT_MS)
    flows_ok = e.measured("net_flows")
    if not flows_ok and not server:
        return Unchecked("server_lag", "needs the game's own network traffic (ETW rights) or a game server that "
                                       f"answers pings: {e.why('net_flows')}")
    flow = e.flows().get("server")
    flow = flow if isinstance(flow, dict) else None
    if flows_ok and flow is None and not server:
        # CC-1: the tracker follows UDP only, so a TCP-only or offline game never has a server flow to judge
        return Unchecked("server_lag", "no game-server UDP traffic was seen: a TCP-only or offline game?")
    elsewhere = flow is not None and flow.get("in_part") is False     # analysis/crop.py: seen, but not in this part
    if flows_ok and elsewhere and not server:
        return Unchecked("server_lag", OUTSIDE_THE_PART)
    inet = e.net_values(N.INET_RTT_MS)
    inet_med = st.median(inet) if inet else None
    inet_spikes = [ev for ev in e.events if ev.kind == "net_spike" and _dict(ev.detail).get("target") == "internet"]
    inet_lost = [ev for ev in e.events if ev.kind == "net_loss" and _dict(ev.detail).get("target") == "internet"]
    gaps = [ev for ev in e.events if ev.kind == "net_gap" and _dict(ev.detail).get("kind") in SERVER_GAP_KINDS]
    local = [ev for ev in e.events if ev.kind == "net_gap" and _dict(ev.detail).get("kind") == "local"]
    # CC-1: "unknown" (late packets hid whether our own sending paused too) is never read as local, nor as the server
    unsure = [ev for ev in e.events if ev.kind == "net_gap" and _dict(ev.detail).get("kind") not in
              SERVER_GAP_KINDS + ("local", "open")]
    lost = [ev for ev in e.events if ev.kind == "net_gap" and _dict(ev.detail).get("kind") == "open"]
    flat = [g for g in gaps if not any(s.t_start <= g.t_end and g.t_start <= s.t_end for s in inet_spikes)]
    gone = [g for g in lost if not any(s.t_start <= g.t_end and g.t_start <= s.t_end for s in inet_lost)]
    ids = [g.id for g in flat + gone]
    if flows_ok and flow is None:
        c.neutral("network_path", "no game-server UDP traffic was seen in the game's own traffic (a TCP-only game?)")
    elif flows_ok and elsewhere:
        c.neutral("network_path", OUTSIDE_THE_PART)
    elif flows_ok:
        if len(flat) >= SERVER_GAPS_MIN:
            c.support("network_path", W_STEADY, f"the game server went quiet {len(flat)} times (longest "
                                                f"{max(g.severity for g in flat):.0f} ms) while the internet answered "
                                                "normally", len(flat), "", SERVER_GAPS_MIN)
        elif flat:
            c.support("network_path", W_STATIC, f"the game server went quiet {len(flat)} time"
                                                f"{'s' if len(flat) != 1 else ''} (longest "
                                                f"{max(g.severity for g in flat):.0f} ms)", len(flat), "", SERVER_GAPS_MIN)
        if gone:       # CC-1: an "open" gap is the server falling silent for good while the game kept sending to it
            c.support("network_path", W_STEADY, f"the game server stopped answering for good {_gone_at(gone[0])} "
                                                "while the game kept sending to it and the internet answered: the "
                                                "connection to the server was lost")
        elif lost:
            c.neutral("network_path", f"the game server stopped answering for good {_gone_at(lost[0])}, but "
                                      "pings to the internet were lost too: the PC's own connection dropped")
        if unsure:
            c.neutral("network_path", f"{len(unsure)} gap{'s' if len(unsure) != 1 else ''} in the server's packets "
                                      "could not be told apart: late packets hid whether the game or the network "
                                      "paused")
        if not (gaps or lost or unsure):
            _server_kept_arriving(c, flow, len(local))
        if local:
            c.neutral("network_path", f"{len(local)} gap{'s' if len(local) != 1 else ''} came from the game itself "
                                      "pausing its own sending, not the network")
        if _dict(e.flows()).get("layout") == "unverified":
            c.neutral("network_path", "which address is the server is not verified on this PC yet")   # NE 4.4
    if server:
        m = st.median(server)
        if m > INET_BAD_MS and (inet_med is None or inet_med < INET_NOTICEABLE_MS):
            c.support("network_path", W_STEADY, f"ping to the game server was {m:.0f} ms (median)"
                      + (f" against {inet_med:.0f} ms to the internet" if inet_med is not None else ""),
                      m, "ms", INET_BAD_MS)
        elif m <= INET_NOTICEABLE_MS:
            c.against("network_path", W_STEADY, f"ping to the game server was {m:.0f} ms (median)", m, "ms",
                      INET_NOTICEABLE_MS)
        else:
            c.neutral("network_path", f"ping to the game server was {m:.0f} ms (median)"
                      + (f" against {inet_med:.0f} ms to the internet" if inet_med is not None else ""),
                      m, "ms", INET_BAD_MS)
    fixes = [_advice("Pick a closer server or region in the game", "Nothing on this PC can fix the server's own lag."),
             _advice("Check the game's server status page")]
    return c.conclude("The game server or its route lags", "Your own connection answered normally while the game "
                                                           "server's packets were late or missing.", fixes, ids)


def _server_kept_arriving(c: _Case, flow: dict, local: int) -> None:
    """CC-1: "the server's packets kept arriving" only over the span they were seen: from the flow's first to
    its last packet, never past the moment the ETW consumer stopped by itself, and only when that is most of the
    capture. `local`: the gaps of GAP_MIN_MS or more in which the game's own sending paused too (NE 4.6), which
    the line then names as the only ones."""
    e = c.env
    first, last = fa._bounded(flow.get("first_rx_t")), fa._bounded(flow.get("last_rx_t"))
    stopped = fa._bounded(_dict(e.flows().get("health")).get("consumer_stopped_t"))
    if first is None or last is None or e.duration is None:
        c.neutral("network_path", "when the game server's packets arrived was not recorded, so no gap can be ruled out")
        return
    end = min(last, stopped) if stopped is not None else last
    share = max(0.0, min(1.0, (end - first) / e.duration))
    until = ", when the ETW consumer stopped" if stopped is not None and stopped <= last else ""
    gaps = (f"the only gap{'s' if local != 1 else ''} of {ev_mod.GAP_MIN_MS:.0f} ms or more came from the game "
            "pausing its own sending" if local else f"no gap of {ev_mod.GAP_MIN_MS:.0f} ms or more")
    if share >= SERVER_COVER:
        c.against("network_path", W_STEADY, f"the game server's packets kept arriving from {first:.0f} s to "
                                            f"{end:.0f} s{until} ({100 * share:.0f}% of {e.part}; {gaps})",
                  100 * share, "%", 100 * SERVER_COVER)
    else:
        c.neutral("network_path", f"the game server's packets were seen only from {first:.0f} s to {end:.0f} s{until} "
                                  f"({100 * share:.0f}% of {e.part}), so gaps outside that were not measured",
                  100 * share, "%", 100 * SERVER_COVER)


def _packet_loss(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "packet_loss")
    e = c.env
    losses = [ev for ev in e.events if ev.kind == "net_loss"]
    far = [ev for ev in losses if _dict(ev.detail).get("target") in ("internet", "server")]
    near = [ev for ev in losses if _dict(ev.detail).get("target") == "gateway"]
    if far:
        worst = max(far, key=lambda ev: ev.severity)
        d = _dict(worst.detail)
        c.support("network_path", W_STEADY, f"{d.get('lost_15s', 0)} of {d.get('sent_15s', 0)} pings to the "
                                            f"{d.get('target')} were lost within 15 s ({worst.severity:.1f}%; "
                                            f"{ev_mod.LOSS_PCT:.0f}% or more is bad)" + (", in a burst" if d.get("burst")
                                                                                        else ""),
                  worst.severity, "%", ev_mod.LOSS_PCT)
    else:
        inet = [v for _, v in e.net(N.INET_RTT_MS)]
        if len(inet) < 10 and not near:
            c.lack("network_path", W_STEADY, "too few pings to the internet were sent")
            return c.conclude()
        _steady_loss(c, against=not near)
    if near and not far:
        c.neutral("network_path", "pings to your router were lost while the internet answered: routers often drop "
                                  "pings to themselves")   # NE 7 row 9
    wifi = e.on_wifi()
    fixes = ([_advice("On Wi-Fi: move closer to the router or use a cable")] if wifi else []) + \
        [_advice("Check the network cable and the router", "Restart the router; contact the provider if it keeps "
                                                           "happening.")]
    return c.conclude("Packet loss", "Some packets never arrived, so the game had to guess or wait, which shows as "
                                     "rubber-banding.", fixes, [ev.id for ev in far])


def _steady_loss(c: _Case, against: bool) -> None:
    """The internet probes lost over the whole capture (events.probe_loss, the loss_pct figure), where no 15 s
    window held a loss event: NE 2.2 rates >= 1 % of a stream bad, so steady low-rate loss is support, from at
    least LOSS_MIN_PROBES lost probes (one unanswered ping is no outage, NE 2.4). `against`: whether no or little
    loss may speak against the cause (not while the router's own pings were lost)."""
    counts = ev_mod.probe_loss(c.env.cap, "internet")
    rows = c.env.net(N.INET_RTT_MS)
    if counts is None and rows and all(v is not None for _, v in rows):
        counts = (0.0, float(len(rows)))       # no probe table, but every round was answered
    if counts is None:
        if against:
            c.lack("network_path", W_STEADY, "how many pings to the internet were lost was not recorded")
        return
    lost, sent = counts
    pct = 100.0 * lost / sent
    if lost >= ev_mod.LOSS_MIN_PROBES and pct >= ev_mod.LOSS_PCT:
        c.support("network_path", W_STEADY, f"{pct:.1f}% of pings to the internet were lost over {c.env.part} "
                                            f"({lost:.0f} of {sent:.0f}; {ev_mod.LOSS_PCT:.0f}% or more is bad)",
                  pct, "%", ev_mod.LOSS_PCT)
    elif not against:
        return
    elif lost == 0:
        c.against("network_path", W_STEADY, f"no ping to the internet was lost (0 of {sent:.0f})", 0.0, "%",
                  ev_mod.LOSS_PCT)
    elif pct < ev_mod.LOSS_PCT:
        c.against("network_path", W_STEADY, f"only {lost:.0f} of {sent:.0f} pings to the internet "
                                            f"{'was' if lost == 1 else 'were'} lost ({pct:.3g}% over {c.env.part}; "
                                            f"under {ev_mod.LOSS_PCT:.0f}%)", pct, "%", ev_mod.LOSS_PCT)
    else:                      # too few lost probes to count, however large a share of a short capture
        c.neutral("network_path", f"{lost:.0f} of {sent:.0f} pings to the internet {'was' if lost == 1 else 'were'} "
                                  f"lost ({pct:.1f}%), too few to be an outage", pct, "%", ev_mod.LOSS_PCT)   # NE 2.4


def _vpn_route(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "vpn_route")
    e = c.env
    route = e.flows().get("route")
    if not isinstance(route, dict) or route.get("vpn") not in (True, False):
        c.lack("static", W_DIRECT, "the network route was not read")
        return c.conclude()
    desc = _text(route.get("description"), 80) or "the network adapter"
    if route["vpn"] is False:
        c.against("static", W_DIRECT, f"internet traffic leaves through \"{desc}\" directly, not a VPN")
        return c.conclude()
    c.support("static", W_DIRECT, f"internet traffic leaves through a VPN or tunnel (\"{desc}\")")
    inet = e.net_values(N.INET_RTT_MS)
    if len(inet) >= 10 and st.median(inet) >= INET_NOTICEABLE_MS:
        c.support("network_path", W_STEADY, f"and ping to the internet was {st.median(inet):.0f} ms (median)",
                  st.median(inet), "ms", INET_NOTICEABLE_MS)
    fixes = [_advice("Leave the game out of the VPN (split tunnelling), or disconnect the VPN while playing")]
    return c.conclude("Traffic goes through a VPN", "A VPN adds a detour and a hop to every packet the game sends.",
                      fixes)


def _bandwidth_hog(cap: Capture, ctx: dict) -> Any:
    c = _Case(cap, ctx, "bandwidth_hog")
    e = c.env
    flows = e.flows()
    downloads = flows.get("downloads")          # None: no download log was read (DESIGN network)
    talkers = flows.get("talkers")              # None: the ETW session never ran
    dl = []
    for d in downloads if isinstance(downloads, list) else []:
        mbps, t = (fa._bounded(d.get("mbps")), fa._bounded(d.get("t"))) if isinstance(d, dict) else (None, None)
        if mbps is not None and mbps > 0 and t is not None:
            dl.append((float(t), _text(d.get("source"), 40) or "a download", float(mbps)))
    if dl:
        _, src, rate = max(dl, key=lambda x: x[2])
        c.support("background", W_STEADY, f"{src} was downloading at up to {rate:.0f} Mbit/s during {e.part}")
        inet = e.net(N.INET_RTT_MS)
        times = [t for t, _, _ in dl]
        during = [v for t, v in inet if v is not None and any(abs(t - x) <= DOWNLOAD_NEAR_S for x in times)]
        other = [v for t, v in inet if v is not None and not any(abs(t - x) <= DOWNLOAD_NEAR_S for x in times)]
        if len(during) >= BLOAT_MIN_ROWS and len(other) >= BLOAT_MIN_ROWS and \
                st.median(during) - st.median(other) >= BLOAT_RISE_MS:
            c.support("network_path", W_STEADY, f"and ping to the internet rose to {st.median(during):.0f} ms while it "
                                                f"ran, from {st.median(other):.0f} ms")
    game = {p for p in e.target.get("pids") or [] if isinstance(p, int)}
    heavy = []
    for tk in talkers if isinstance(talkers, list) else []:
        if not isinstance(tk, dict) or tk.get("pid") in game or tk.get("pid") == e.target.get("pid"):
            continue
        moved = (_fin(tk.get("rx_bytes")) or 0.0) + (_fin(tk.get("tx_bytes")) or 0.0)
        if e.duration and moved / e.duration >= TALKER_MIN_BPS:
            heavy.append((moved, _text(tk.get("name"), 60) or f"process {tk.get('pid')}"))
    for moved, name in sorted(heavy, reverse=True)[:2]:
        c.support("background", W_STEADY, f"{name} moved {moved / 1e6:,.0f} MB ({8 * moved / e.duration / 1e6:.0f} "
                                          "Mbit/s on average)")
    if not dl and not heavy:
        # Only a source that sees every program's traffic can rule a hog out; a download log sees one launcher
        clear = _all_traffic_quiet(e, talkers)
        if isinstance(clear, Unchecked):
            return clear
        c.against("background", W_STEADY, clear)
    fixes = [_advice("Pause the download while you play", "Steam: Settings > Downloads > \"Allow downloads during "
                                                          "gameplay\" off."),
             _advice("Limit Windows Update's background bandwidth", "Settings > Windows Update > Advanced options > "
                                                                    "Delivery Optimization.")]
    return c.conclude("A download is using your bandwidth", "Another program's download or upload filled the "
                                                            "connection while you played.", fixes)


def _all_traffic_quiet(e: _Env, talkers: Any) -> str | Unchecked:
    """unmeasured-downloads-cleared: what rules a bandwidth hog out, saying which source saw it: the ETW per-program
    traffic, when its session ran for the whole capture and saw every program, else the network adapter's own byte
    counters (every program together) under TALKER_MIN_BPS. Unchecked when neither measured it. Through the relay the
    per-program traffic covers only the player's Windows session (`talkers_scope` "session", DECISIONS 2026-11-08),
    and services run outside it, so only the adapter can rule them out: what is left of its total once the game's own
    traffic over the network (`game_wire_bytes`, measured from the game's whole events) is taken off."""
    flows = e.flows()
    src = flows.get("download_sources")       # the download logs the network collector read
    logs = [s.capitalize() for s in (_text(x, 20) for x in src) if s] if isinstance(src, list) else []
    seen = f"; {' and '.join(logs)}'s download log showed no download" if logs else ""
    stopped = fa._bounded(_dict(flows.get("health")).get("consumer_stopped_t"))
    measured = isinstance(talkers, list) and e.measured("net_flows") and stopped is None
    session_only = flows.get("talkers_scope") == "session"      # older captures have no scope: they saw every program
    if measured and not session_only:
        return (f"no other program moved {TALKER_MIN_BPS / 1e6:.0f} MB/s or more on average (each program's traffic, "
                f"from ETW){seen}")
    t = fa._col(e.cap.network, N.T)
    rx, tx = fa._col(e.cap.network, N.NIC_RX_BPS), fa._col(e.cap.network, N.NIC_TX_BPS)
    nic = [a + b for a, b in ((attribute.read(N.NIC_RX_BPS, fa._at(rx, i)), attribute.read(N.NIC_TX_BPS, fa._at(tx, i)))
                              for i, ti in enumerate(t) if fa._bounded(ti) is not None)
           if a is not None and b is not None and a >= 0 and b >= 0]
    wire = flows.get("game_wire_bytes")
    game = 0.0
    if measured and e.duration and isinstance(wire, list) and len(wire) == 2:    # session only: else returned
        game = sum(max(0.0, _fin(x) or 0.0) for x in wire) / e.duration
    nic_mean = st.mean(nic) if nic else 0.0
    rest = max(0.0, nic_mean - game)
    if len(nic) >= NIC_MIN_ROWS and rest < TALKER_MIN_BPS:
        mine = (f"no program in your Windows session moved {TALKER_MIN_BPS / 1e6:.0f} MB/s or more on average (each "
                "one's traffic, from ETW), and " if measured else "")
        if game > 0 and nic_mean >= TALKER_MIN_BPS:
            return (f"{mine}the network adapter moved {nic_mean / 1e6:.2f} MB/s on average, every program together, "
                    f"{game / 1e6:.2f} MB/s of it the game's own: {rest / 1e6:.2f} MB/s for everything else (under "
                    f"{TALKER_MIN_BPS / 1e6:.0f} MB/s){seen}")
        return (f"{mine}the network adapter moved only {nic_mean / 1e6:.2f} MB/s on average, every program "
                f"together (under {TALKER_MIN_BPS / 1e6:.0f} MB/s){seen}")
    if measured:
        why = "programs outside your Windows session, Windows' own services among them, were not measured one by one"
    elif e.cropped and e.measured("net_flows"):         # crop drops totals it cannot split by time (analysis/crop.py)
        counted = (f"only until the ETW consumer stopped at {stopped:.0f} s" if stopped is not None
                   else "over the whole recording")
        why = f"each program's traffic was counted {counted}, so it is not known for the measured part"
    else:
        why = ("each program's traffic was not measured (" + (f"the ETW consumer stopped at {stopped:.0f} s"
                                                               if stopped is not None and isinstance(talkers, list)
                                                               else e.why("net_flows")) + ")")
    if len(nic) >= NIC_MIN_ROWS and game > 0:
        why += (f", and the network adapter moved {nic_mean / 1e6:.1f} MB/s on average, {game / 1e6:.1f} MB/s of it "
                "the game's own, so something else used the connection")
    elif len(nic) >= NIC_MIN_ROWS:
        why += (f", and the network adapter moved {nic_mean / 1e6:.1f} MB/s on average, so something used the "
                "connection")
    else:
        why += ", and the network adapter's byte counters were not read"
    return Unchecked("bandwidth_hog", why + seen)


# ----------------------------------------------------------------------------- the rule list ---

RULES: list[Rule] = [
    Rule("wrong_gpu", "gpu_engine", (), None, _wrong_gpu, "fps"),
    Rule("hybrid_copy", "static", (), "gpu", _hybrid_copy, "fps"),
    Rule("gpu_limit", "frame_timing", ("frames|system",), "gpu", _gpu_limit, "fps", alt=("gpu_engine",)),
    Rule("cpu_limit", "cpu_threads", ("frames", "system"), "cpu", _cpu_limit, "fps"),
    Rule("gpu_contention", "gpu_engine", ("system",), None, _gpu_contention, "fps"),
    Rule("gpu_throttle", "gpu_telemetry", ("gpu",), "gpu", _gpu_throttle, "fps"),
    Rule("cpu_throttle", "cpu_limits", ("system",), "cpu", _cpu_throttle, "fps"),
    Rule("vram_overflow", "gpu_engine", ("system",), "gpu", _vram_overflow, "stutter"),
    Rule("ram_pressure", "memory", ("system",), None, _ram_pressure, "stutter"),
    Rule("power_plan", "static", (), None, _power_plan, "setup"),
    Rule("refresh_rate", "static", (), None, _refresh_rate, "setup"),
    Rule("vsync_judder", "frame_timing", ("frames",), None, _vsync_judder, "pacing"),
    Rule("dropped_frames", "frame_timing", ("frames",), None, _dropped_frames, "pacing"),
    Rule("uneven_pacing", "frame_timing", ("frames",), None, _uneven_pacing, "pacing"),
    Rule("frame_cap", "frame_timing", ("frames",), None, _frame_cap, "setup"),
    Rule("windowed_composition", "frame_timing", (), None, _windowed_composition, "latency"),
    Rule("game_dvr", "static", (), None, _game_dvr, "setup"),
    Rule("game_mode_off", "static", (), None, _game_mode_off, "setup"),
    Rule("not_focused", "foreground", ("system",), None, _not_focused, "fps"),
    Rule("background_hogs", "background", ("frames", "system"), None, _background_hogs, "stutter"),
    Rule("hdd_streaming", "static", (), None, _hdd_streaming, "stutter", alt=("disk",)),
    Rule("shader_compile", "frame_timing", ("frames",), None, _shader_compile, "stutter"),
    Rule("game_cpu_spike", "cpu_threads", (), None, _stutter_rule("game_cpu_spike"), "stutter"),
    Rule("asset_streaming", "disk", (), None, _stutter_rule("asset_streaming"), "stutter"),
    Rule("driver_dpc", "interrupts", (), None, _stutter_rule("driver_dpc"), "stutter"),
    Rule("gpu_spike", "frame_timing", (), "gpu_event", _stutter_rule("gpu_spike"), "stutter"),
    Rule("game_stall", "frame_timing", (), None, _stutter_rule("game_stall"), "stutter"),
    Rule("wifi_weak", "wifi", ("network",), None, _wifi_weak, "network"),
    Rule("wifi_roaming", "wifi", ("network",), None, _wifi_roaming, "network"),
    Rule("wifi_scan_spikes", "network_path", ("network",), None, _wifi_scan_spikes, "network"),
    Rule("bufferbloat", "network_path", ("network",), None, _bufferbloat, "network"),
    Rule("isp_latency", "network_path", ("network",), None, _isp_latency, "network"),
    Rule("server_lag", "network_path", ("network|net_flows",), None, _server_lag, "network"),
    Rule("packet_loss", "network_path", ("network",), None, _packet_loss, "network"),
    Rule("vpn_route", "static", ("network",), None, _vpn_route, "network", alt=("network_path",)),
    Rule("bandwidth_hog", "background", ("network",), None, _bandwidth_hog, "network"),
]
RULE_BY_CAUSE: dict[str, Rule] = {r.cause: r for r in RULES}
