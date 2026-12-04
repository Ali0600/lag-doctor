"""Per-event causes: which measured signal moved when the game lagged (DESIGN "Attribution", LC 5.2).

For each stutter / FPS-drop event:
1. The worst frame's split says which side was slow: GPU busy for most of it -> the GPU side, else the
   CPU side (which includes waiting); between the two r thresholds of LC 3.1 -> either.
2. Each signal is "active" in the event window [t_start - 0.5 s, t_end + 0.25 s] when its level over the
   busiest second of that window clears BOTH a robust z-score (median / MAD of 1 s windows with no event
   nearby) AND an absolute floor in the signal's own units.
3. The lift test over all events (n >= 5) says which causes are linked to the lag at all.
4. Explaining away: each event's first cause is its single best one, weighted by LC 5.2's points.

Constants name their research section: LC = docs/research/lag-causes.md, WT = windows-telemetry.md.
"""
from __future__ import annotations

import bisect
import math
import ntpath
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from lagdoctor.analysis import events as ev_mod
from lagdoctor.analysis import frames as fa
from lagdoctor.analysis import stats as st
from lagdoctor.model import C, F, G, S, Capture, LagEvent
from lagdoctor.report import labels

# ---- windows and baselines (LC 5.2) --------------------------------------------------------------
WINDOW_BEFORE_S = 0.5        # LC 5.2: look at [t_start - 0.5 s, t_end + 0.25 s]
WINDOW_AFTER_S = 0.25
QUIET_GUARD_S = 2.0          # LC 5.2: baseline windows have no event within 2 s ...
QUIET_GUARD_MIN_S = 0.5      # ... halved down to this when events are too dense for that (see attribute())
BASE_WINDOW_S = 1.0          # LC 0.5, WT 3.5: thread time is only good over >= 1 s; every level is a 1 s mean
BASE_STRIDE_S = 0.25         # one 4 Hz sampler tick
MAX_SLIDES = 14_400          # [inferred] an hour of ticks: a longer event window slides in coarser steps
MAX_QUIET_WINDOWS = 345_600  # [inferred] a day of ticks: a longer span (junk times) is scanned coarser
MIN_BASE_WINDOWS = 8         # [inferred] fewer quiet windows than this give no usable median / MAD
Z_MIN = 3.5                  # [inferred] robust z a signal must reach (the usual modified-z outlier cut)
Z_CAP = 10.0                 # [inferred] beyond this, a stronger z adds no more evidence
MEAN_AD_TO_SD = math.sqrt(math.pi / 2.0)   # the mean absolute deviation of normal data is sqrt(2 / pi) = 0.798 of a
                             # standard deviation: the spread a MAD of 0 cannot give (_Baseline)
# ---- lift test (LC 2.6, 5.2) ---------------------------------------------------------------------
LIFT_MIN_EVENTS = 5          # LC 2.6, 5.2: a stutter cause needs n >= 5 events ...
LIFT_MIN_A = 3               # LC 5.2: ... a >= 3 of them with the signal active ...
LIFT_MIN_SHARE = 0.30        # LC 5.2: ... a / n >= 0.30 ...
LIFT_MIN = 2.0               # LC 5.2: ... and lift >= 2 (weight 2)
LIFT_STRONG = 4.0            # LC 5.2: lift >= 4 is worth 3 points
LIFT_B_FLOOR = 0.02          # LC 5.2: lift = (a / n) / max(b, 0.02)
CONTRA_MIN_EVENTS = 10       # LC 5.2: contradicts when measured, n >= 10 ...
CONTRA_MAX_SHARE = 0.10      # LC 5.2: ... and a / n <= 0.10
# ---- absolute floors, per 1 s window -------------------------------------------------------------
THREAD_EXTRA_MS = 31.25      # WT 3.5, LC 0.5: two 15.625 ms accounting ticks of extra thread time
THREAD_BUSY = 0.85           # LC 3.2: a thread at >= 0.85 of a CPU is busy, not waiting
IO_EXTRA_BPS = 1 << 20       # [inferred] >= 1 MiB more game reads than normal in that second
FAULTS_RISE_PS = 1000.0      # LC 4.7 (PAL, S30): Pages Input/sec > 1000 is a warning
GAME_FAULTS_RISE_PS = 5000.0     # [inferred] a stall's memory: 5,000 more of the game's page faults a second (about
                                 # 20 MB of 4 KiB pages), past the near-zero quiet level a 2D game can have
GAME_GROWTH_MB = 32.0            # [inferred] ... or the game's private memory up 32 MB within a second
GROWTH_LOOKBACK_S = 1.0
RAM_LOW_FRAC = 0.10          # LC 4.7 (PAL, S30): available < 10 % of RAM is a warning ...
RAM_LOW_MB = 64.0            # LC 4.7 (PAL, S30): ... < 64 MB critical (used when the RAM size is unknown)
OTHERS_ONE_PCT = 100.0       # LC 4.6: one non-game process using >= 1 logical CPU more ...
OTHERS_ALL_PCT = 200.0       # LC 4.6: ... or all of them >= 2 logical CPUs more
OTHERS_DISK_BPS = 20e6       # LC 4.6: a non-game process doing >= 20 MB/s
OTHERS_GPU_PCT = 10.0        # LC 4.6: another process using the game adapter's 3D engine >= 10 %
DPC_RISE_PCT = 10.0          # LC 4.10 (PAL, S30): % DPC Time > 10 % on a CPU
IRQ_RISE_PCT = 5.0           # LC 4.10 (PAL, S30): % Interrupt Time > 5 % (Processor Information)
PERF_DROP_FRAC = 0.20        # LC 4.5: % Processor Performance >= 20 % below normal
LIMIT_SHARE = 0.25           # LC 4.5: % Performance Limit < 100 on >= 25 % of samples
NV_THROTTLE_PCT = 30.0       # LC 10 (4.2): held down by heat or power >= 30 % of the time
HEAT_REASONS = ("sw_thermal_slowdown", "hw_thermal_slowdown", "hw_power_brake_slowdown", "hw_slowdown")
                             # LC 4.2: the nv_reasons names of heat and the HW power brake (capture/gpumon's
                             # THROTTLE_REASONS, plus hw_slowdown, which has no counter)
IDLE_REASON = "gpu_idle"     # LC 4.2's confounder: idle clocks are low by design. NVML's throttle counters kept growing
                             # through the first real capture's 5 idle readings (99-100 % each, no heat reason named)
POWER_CAP_REASON = "sw_power_cap"    # capture/gpumon's POWER_CAP_REASONS: the counter behind nv_power_cap_pct
VRAM_FULL_FRAC = 0.90        # LC 4.3, 10: dedicated VRAM >= 90 % full ...
SHARED_RISE_MB_PER_S = 256.0 / 60.0   # LC 4.3, 10: ... and the game's shared usage +256 MiB/min
SPILL_LOOKBACK_S = 5.0       # [inferred] item 4: the spill must rise within this long (at that rate: 21 MB), not stand
                             # above the capture's median; the first real capture sat flat at 245 MB through all three
                             # marks against a 210 MB median, and each read "rose"
DISK_BUSY_PCT = 90.0         # LC 4.8 (PAL, S30): disk idle < 10 %
DISK_READ_MS = 15.0          # LC 4.8 (PAL, S30): Avg. Disk sec/Read > 15 ms
UNFOCUSED_SHARE = 0.5        # [inferred] the game was not in front for at least half of that second
STALL_COVER = ev_mod.STALL_COVER   # a frame holding less than half of the lost time did not cause it
CPU_BASE_PCT = 100.0         # LC 4.5: % Processor Performance is a share of the base clock, so at or above 100 the CPU
                             # runs its rated speed or a turbo step
TURBO_LEFT_OUT = "there the CPU's clock fell only as the PC's CPU use rose, which turbo does by design"
WORKED_LINE = "nothing else moved, and in a frame held"      # how _residual's "worked through it" line, and no
                                                             # other of its lines, starts
NOTHING_MOVED = "nothing else moved"         # how _residual's lines that name what the game did start ...
RULED_OUT = "nothing else that moved explains it"   # ... and how they start instead where a cause's move was ruled out
                                             # there (_evaluate's veto): something did move
WAIT_LEFT_OUT = "there the game's busiest thread worked through the frozen frame, so the game was not waiting on {}"
# ---- the residual: working, waiting or the screen (the owner's end-to-end run, 2026-11-11) ----------
BUSY_Z = 2.0                 # [inferred] a stall is judged between two named answers, the game's thread working
                             # through it or waiting, at their midpoint, so a misreading needs the noise to cover half
                             # their distance: at 2 spreads about 2 % each way for normal noise. On that run a 150 ms
                             # busy wait read +85 to +101 ms of extra thread time and a 150 ms sleep -42 to +5 ms,
                             # against a 52 ms midpoint and a 26 ms spread. Working through it also needs a rise of 2
                             # spreads: a busy thread's usual share past half puts the midpoint below nothing
SCREEN_KEPT = 0.5            # [inferred] the game presented at least half the frames its usual rate gives over the
                             # stutter (the e2e runs' held screens: smooth's 0.83 on 2026-11-11 and 0.91 on 2026-11-09,
                             # pace's 1.16 on 2026-11-11, hog's 1.09 on 2026-11-09). The game's own stalls kept 0.05 to
                             # 0.18 in its 100-160 ms hitches, but more where the stutter outlasts the hitch (0.76, a
                             # 104 ms one in a 371 ms stutter) or the stall is short or spread out (pace's 0.99-1.16,
                             # hitch-io's 34 ms one 0.73), so the frames left off the screen decide ...
SCREEN_UNSHOWN = 0.25        # [inferred] ... Windows showed this share fewer of them than it usually does (the held
                             # screens: 33 % to 80 % unshown, against at most 8 % over the rest of each capture) ...
SCREEN_MIN_UNSHOWN = 2       # [inferred] ... at least two never reached the screen ...
SCREEN_MIN_PASSED = 1        # [inferred] ... and at least one of those Windows had a whole refresh to show before the
                             # game's next present. A frame replaced sooner is dropped by design (composition shows
                             # the newest), so a stall of the game's own and the burst it catches up with never pass
# ---- naming the program that rose (A5) -------------------------------------------------------------
BLAME_CPU_RISE_PCT = 25.0    # [inferred, DESIGN background_hogs' 25 % of one CPU] a process is named only when it
                             # rose this much; a steady job's 1 % wobble never is. Disk: OTHERS_DISK_BPS, GPU:
                             # OTHERS_GPU_PCT (LC 4.6), the same floors the causes use for one process
BLAME_MAX_PIDS = 8           # the others table lists the top 8 per tick (DESIGN, system)
# ---- value checks (A15) ----------------------------------------------------------------------------
MAX_COUNT = 1e15             # [inferred] a size, rate or count past 1e15 (a petabyte, or one a second) is corrupt;
                             # times, ms and % are bounded by frames.MAX_ABS_VALUE
NV_MAX_MHZ = 10_000.0        # [inferred] a GPU clock past 10 GHz is corrupt (an RTX 3070 Laptop tops out at 2.1 GHz)
NV_MAX_W = 2_000.0           # [inferred] a GPU drawing past 2 kW, or limited there, is corrupt
# G-Helper refuses a fan reading past 120 hundred RPM as corrupt (its AsusACPI.cs GetFan; docs/research/asus-fans.md);
# the reader refuses one at the source too (atkacpi.MAX_RPM, held equal by tests/test_fans.py), so only a damaged
# capture holds one
FAN_MAX_RPM = 12_000.0
FAN_NEAR_S = 1.0             # an NVIDIA reading's fan speed: the nearest fan reading within one fan period (1 s)
FANS = ((C.CPU_FAN_RPM, "CPU fan"), (C.GPU_FAN_RPM, "GPU fan"), (C.MID_FAN_RPM, "middle fan"))
FAN_STRAY_READINGS = 2       # a fan's fastest leaves out its fastest this many readings (fan_fastest)
# What the fans' speeds say while heat held the GPU down (fan_verdict). No read-only firmware call gives a fan's
# top speed or the fan mode in force (docs/research/asus-fans.md, section 10), so a recording is judged by itself
# and by where ASUS laptop fans top out: 5,500 to 7,800 RPM for the CPU and GPU fans in G-Helper's per-model
# table, 5,800 to 9,200 for a middle fan.
FAN_TOP_MIN_RPM = 5_500.0    # the slowest top speed known for an ASUS laptop's CPU or GPU fan
FAN_SLOW_RPM = 4_000.0       # held back under this while hot: under 3/4 of the slowest top of any of the three
FAN_STEADY_SHARE = 0.9       # near its fastest: a median while hot of at least this share of it
FAN_SLOWED_SHARE = 0.75      # held back: a median while hot under this share of it
FANS_TOPPED = (C.CPU_FAN_RPM, C.GPU_FAN_RPM)   # the fans FAN_TOP_MIN_RPM holds for: a middle fan tops out higher
CPU_MAX_W = 1000.0           # [inferred] a processor package drawing 1 kW or more is corrupt (sysmon.CPU_MAX_W)
# The watts given off while heat held the NVIDIA GPU with the CPU and GPU fans at full speed (heat_watts). In real
# recordings of a laptop GPU held by heat (read 2026-12-03) its watts fell over the first 4 to 6 minutes of the hold,
# the first minutes 5 to 10 W high, so a short recording would look like a better cooler: the figure counts readings
# from HEAT_SOAK_S after the first one that named heat, and needs HEAT_MIN_READINGS of them.
HEAT_SOAK_S = 240.0
HEAT_MIN_READINGS = 60       # a minute of NVML's readings, one a second
CPU_JOIN_S = 1.0             # a reading's processor watts: the mean of the system rows in (t - 1 s, t], NVML's period

CPU_SIDE = ("game_cpu_spike", "asset_streaming", "memory_paging", "background_cpu", "cpu_throttle")
GPU_SIDE = ("gpu_throttle", "vram_overflow")
ANY_SIDE = ("background_disk", "background_gpu", "driver_dpc", "not_focused")
RESIDUAL = ("gpu_spike", "game_stall")
# Ties in evidence go to the more specific mechanism: reading assets explains the game's own CPU work,
# a background hog explains a slow game thread, and a driver can never be named (DESIGN: "possible").
CAUSE_ORDER = ("not_focused", "memory_paging", "asset_streaming", "vram_overflow", "gpu_throttle", "cpu_throttle",
               "background_disk", "background_gpu", "background_cpu", "game_cpu_spike", "driver_dpc",
               "gpu_spike", "game_stall")
CAPPED_AT_POSSIBLE = ("driver_dpc",)      # DESIGN: PDH cannot name the driver
ATTRIBUTED_KINDS = ("stutter", "fps_drop")
BLAME_COLUMNS = {"background_cpu": "cpu", "background_disk": "io", "background_gpu": "gpu"}
VERDICT_SIDE = {"gpu": "gpu", "cpu_main": "cpu", "cpu_all": "cpu", "waiting": "cpu"}
_num = fa._num


def read(column: str, v: Any) -> float | None:
    """One value of an S/G/N column (A15): times, ms and % through frames' bounded reader, any other column
    (bytes, MB, counts, degrees) up to MAX_COUNT. A corrupt 1e308 is missing, never infinite evidence."""
    n = fa._num_col(column, v)
    return float(n) if n is not None and abs(n) <= MAX_COUNT else None


def _is_pid(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 < v <= 0xFFFFFFFF


def game_pids(cap: Capture) -> set[int]:
    """The game's own processes: the target and the child processes the sampler saw (target "pids")."""
    target = cap.target if isinstance(cap.target, dict) else {}
    pids = target.get("pids")
    out = {p for p in pids if _is_pid(p)} if isinstance(pids, list) else set()
    if _is_pid(target.get("pid")):
        out.add(target["pid"])
    return out


def game_gpu_pct(p: Any) -> tuple[float, bool]:
    """One `others` entry's GPU use as (%, measured on any adapter?), A10. Field 7 (gpu_game_pct: its busiest engine
    on the game's adapter) where the entry has it, a missing value counting as 0: no engine there, or no game adapter
    known at that tick. Else field 5 (older captures): its busiest engine on any adapter, which may be another GPU.
    On rows of 13 fields (since 2026-11-30) field 7 leaves out the engines able to encode (sysmon.gpu_sample), which
    the game never shares, so a recorder the table lists for its encoding is never the game's GPU competitor for it."""
    if isinstance(p, (list, tuple)) and len(p) >= 7:
        x, anywhere = fa._bounded(p[6]), False
    else:
        x, anywhere = (fa._bounded(p[4]) if isinstance(p, (list, tuple)) and len(p) >= 5 else None), True
    return (float(x) if x is not None and x > 0 else 0.0), anywhere


def tool_processes(cap: Capture) -> tuple[frozenset[int], frozenset[str]]:
    """lag-doctor's own processes, never a background program to blame (A10): (the PIDs the session recorded
    as its own in target "tool_pids", the lower-case image names of the children it ran: PresentMon by the exe
    it recorded, nvidia-smi when the gpu source says it ran)."""
    target = cap.target if isinstance(cap.target, dict) else {}
    tool = target.get("tool_pids")
    pids = frozenset(p for p in tool if _is_pid(p)) if isinstance(tool, list) else frozenset()
    names = set()
    pm = target.get("presentmon")
    exe = pm.get("exe") if isinstance(pm, dict) else None
    if isinstance(exe, str) and exe.strip():
        names.add(ntpath.basename(exe.strip()).lower())
    gpu = cap.sources.get("gpu") if isinstance(cap.sources, dict) else None
    if getattr(gpu, "tool", None) == "nvidia-smi":
        names.add("nvidia-smi.exe")
    return pids, frozenset(n for n in names if n)


# ------------------------------------------------------------------- sampled signals ---

class _Series:
    """One sampled signal (None = missing), with its 1 s window means."""

    def __init__(self, t: list[float], v: list[float | None]) -> None:
        order = sorted(range(len(t)), key=lambda i: t[i])
        self.t = [t[i] for i in order]
        self.v = [v[i] for i in order]
        steps = [b - a for a, b in zip(self.t, self.t[1:]) if b > a]
        dt = st.median(steps) if steps else BASE_STRIDE_S
        self.pad = max(0.0, (dt - BASE_STRIDE_S) / 2.0)    # a 1 Hz series needs a wider look
        self.measured = any(x is not None for x in self.v)

    def mean(self, a: float, b: float) -> float | None:
        lo, hi = bisect.bisect_left(self.t, a - self.pad), bisect.bisect_right(self.t, b + self.pad)
        xs = [x for x in self.v[lo:hi] if x is not None]
        return math.fsum(xs) / len(xs) if xs else None

    def peak(self, a: float, b: float, direction: int) -> float | None:
        """The level over the busiest 1 s (lowest, for a falling signal) of [a, b].

        The 1 s window slides one tick at a time, at most MAX_SLIDES times: a longer window (only junk
        timestamps make one) slides in coarser steps.
        """
        if b - a <= BASE_WINDOW_S:
            return self.mean(a, b)
        span = b - a - BASE_WINDOW_S
        stride = max(BASE_STRIDE_S, span / (MAX_SLIDES - 1))
        vals = [x for x in (self.mean(a + k * stride, a + k * stride + BASE_WINDOW_S)
                            for k in range(int(math.floor(span / stride + 1e-9)) + 1)) if x is not None]
        if not vals:
            return None
        return max(vals) if direction > 0 else min(vals)


class _Sparse(_Series):
    """One process's readings from the top-8 `others` table: only the ticks it was listed on are stored, and
    a tick it was not listed on counts as 0 (it was below the 8th), so memory grows with the table, never
    with processes x ticks."""

    def __init__(self, ticks: list[float], pad: float, t: list[float], v: list[float]) -> None:
        self.ticks, self.pad, self.t, self.v = ticks, pad, t, v
        self.measured = bool(t)

    def mean(self, a: float, b: float) -> float | None:
        n = bisect.bisect_right(self.ticks, b + self.pad) - bisect.bisect_left(self.ticks, a - self.pad)
        if n <= 0:
            return None
        lo, hi = bisect.bisect_left(self.t, a - self.pad), bisect.bisect_right(self.t, b + self.pad)
        return math.fsum(self.v[lo:hi]) / n

    def listed_max(self, a: float, b: float) -> float | None:
        """The highest reading on a tick it was listed in [a, b]; None when it was never listed there. With
        more busy processes than table rows, a process drops in and out of the top 8, so a mean that counts
        those ticks as 0 would hide how hard it worked (A5)."""
        lo, hi = bisect.bisect_left(self.t, a - self.pad), bisect.bisect_right(self.t, b + self.pad)
        return max(self.v[lo:hi]) if hi > lo else None


def _system(cap: Capture, column: str, f: Callable[[float], float] | None = None) -> _Series:
    t, v = fa._col(cap.system, S.T), fa._col(cap.system, column)
    ts, vs = [], []
    for i, ti in enumerate(t):
        ti = fa._bounded(ti)
        if ti is None:
            continue
        x = read(column, fa._at(v, i))
        ts.append(float(ti))
        vs.append(None if x is None else (f(x) if f else x))
    return _Series(ts, vs)


def _disk_reads(cap: Capture) -> _Series:
    """The game's reads the disks can have served, tick by tick. The game's own read counter also counts what the file
    cache served from memory (a buffered 64 MiB read of a cached file grew it 64 MiB while the disks read 0.00 MiB,
    measured 2026-11-09), so each tick is capped at what the physical disks read in it (disk_read_bps, all disks). A
    tick without that counter has no value: the game's counter alone cannot say the disk was read."""
    game, disk = _system(cap, S.GAME_IO_READ_BPS), _system(cap, S.DISK_READ_BPS)
    on_disk = _align(disk, game.t)
    return _Series(game.t, [None if g is None or d is None else min(g, d) for g, d in zip(game.v, on_disk)])


def _rise(series: _Series, lookback: float) -> _Series:
    """How far each reading stands above the lowest reading of the `lookback` seconds up to it: 0 on a plateau
    however high, the climb while a level rises (item 4). Missing readings stay missing."""
    out: list[float | None] = []
    low: deque[int] = deque()            # indices of the readings in the window, their values increasing
    for i, (ti, vi) in enumerate(zip(series.t, series.v)):
        while low and series.t[low[0]] < ti - lookback:
            low.popleft()
        if vi is None:
            out.append(None)
            continue
        while low and series.v[low[-1]] >= vi:
            low.pop()
        low.append(i)
        out.append(vi - series.v[low[0]])
    return _Series(list(series.t), out)


def _gpu(cap: Capture, column: str) -> _Series:
    t, v = fa._col(cap.gpu, G.T), fa._col(cap.gpu, column)
    ts, vs = [], []
    for i, ti in enumerate(t):
        ti = fa._bounded(ti)
        if ti is not None:
            ts.append(float(ti))
            vs.append(read(column, fa._at(v, i)))
    return _Series(ts, vs)


def cap_in_throttle(cap: Capture) -> bool:
    """A capture an earlier build saved before the power-cap split (DECISIONS 2026-11-04): its gpu table has rows but
    no nv_power_cap_pct column, and its nv_throttle_pct counted the GPU's software power cap too, which during
    GPU-bound play is the design limit, not throttling (LC 4.1)."""
    gpu = cap.gpu if isinstance(cap.gpu, dict) else {}
    return bool(fa._col(gpu, G.T)) and G.POWER_CAP_PCT not in gpu


def _reasons(cell: Any) -> set[str]:
    """The reason names of one nv_reasons cell, lower case."""
    return {r.strip().lower() for r in cell.split(",")} if isinstance(cell, str) else set()


def heat_named(reasons: Any) -> bool:
    """Whether an nv_reasons cell names heat or the HW power brake (HEAT_REASONS)."""
    return bool(_reasons(reasons) & set(HEAT_REASONS))


def idle_named(reasons: Any) -> bool:
    """Whether an nv_reasons cell names gpu_idle (IDLE_REASON)."""
    return IDLE_REASON in _reasons(reasons)


THERMAL_ONLY = ("sw_thermal_slowdown", "hw_thermal_slowdown")
BRAKE_OR_EITHER = ("hw_power_brake_slowdown", "hw_slowdown")     # NVML's HW slowdown may be heat or the brake


def held_by(cap: Capture) -> str:
    """What held the NVIDIA GPU down, in the words of its own reasons: "heat" when the readings named heat and never
    the power brake (nor HW slowdown, which may be either), else "heat or its power brake". nv_throttle_pct adds
    the two up, so only the reasons can tell them apart; a GPU slowed only by heat once read as maybe braked."""
    gpu = cap.gpu if isinstance(cap.gpu, dict) else {}
    named = {r.strip().lower() for cell in fa._col(gpu, G.REASONS) if isinstance(cell, str) for r in cell.split(",")}
    if named & set(THERMAL_ONLY) and not named & set(BRAKE_OR_EITHER):
        return "heat"
    return "heat or its power brake"


def throttle_readings(cap: Capture) -> list[tuple[float, float | None, bool]]:
    """(t, nv_throttle_pct or None, heat_named(nv_reasons)) of every gpu row with a time. A reading that names
    gpu_idle has no share (None): NVML's throttle counters keep growing while the GPU idles, and an idle GPU is held
    down by nothing but having no work (LC 4.2's confounder). The rules' share and the per-event signal both read
    this, so neither counts an idle second as throttling."""
    t, v, why = fa._col(cap.gpu, G.T), fa._col(cap.gpu, G.THROTTLE_PCT), fa._col(cap.gpu, G.REASONS)
    return [(float(ti), None if idle_named(fa._at(why, i)) else read(G.THROTTLE_PCT, fa._at(v, i)),
             heat_named(fa._at(why, i)))
            for i, ti in ((i, fa._bounded(x)) for i, x in enumerate(t)) if ti is not None]


def heat_share(cap: Capture) -> tuple[float, float, int, int] | None:
    """(the mean nv_throttle_pct, the share of the time heat or the HW power brake held the NVIDIA GPU down, the
    readings naming heat or the brake, the readings); None without readings. A capture saved before the power-cap
    split (cap_in_throttle) counted the power cap in nv_throttle_pct too: there a reading counts toward the second
    share only when its reasons named heat or the brake, any other as 0 (LC 4.1, 4.2). Elsewhere the two shares are
    the same number. gpu_throttle judges on the second, and Diagnosis.stats keeps it as gpu_heat_pct."""
    rows = [(x, named) for _, x, named in throttle_readings(cap) if x is not None]
    if not rows:
        return None
    full = st.mean([x for x, _ in rows])
    share = st.mean([x if named else 0.0 for x, named in rows]) if cap_in_throttle(cap) else full
    return full, share, sum(1 for _, named in rows if named), len(rows)


def idle_readings(cap: Capture) -> int:
    """How many gpu rows with a time name gpu_idle."""
    t, why = fa._col(cap.gpu, G.T), fa._col(cap.gpu, G.REASONS)
    return sum(1 for i, x in enumerate(t) if fa._bounded(x) is not None and idle_named(fa._at(why, i)))


def power_cap_readings(cap: Capture) -> list[tuple[float, float, float, bool]]:
    """(t, the share at the SW power cap that counts, the counter's own share, whether the reasons named the cap) of
    every gpu row with a time and a nv_power_cap_pct, idle readings left out. The share counts only where the
    reading's reasons named sw_power_cap, else 0: on driver 591.86 the counter (NVML field 74) read 42 % on average
    over 169 readings that never named the cap, then about 98 % once a lowered limit named it in 670 of 675 (the
    first real capture, 2026-11-05)."""
    t, v, why = fa._col(cap.gpu, G.T), fa._col(cap.gpu, G.POWER_CAP_PCT), fa._col(cap.gpu, G.REASONS)
    out = []
    for i, ti in ((i, fa._bounded(x)) for i, x in enumerate(t)):
        x, cell = read(G.POWER_CAP_PCT, fa._at(v, i)), fa._at(why, i)
        if ti is None or x is None or idle_named(cell):
            continue
        named = POWER_CAP_REASON in _reasons(cell)
        out.append((float(ti), x if named else 0.0, x, named))
    return out


def power_cap_named(reasons: Any) -> bool:
    """Whether an nv_reasons cell names the software power cap (POWER_CAP_REASON)."""
    return POWER_CAP_REASON in _reasons(reasons)


def _nv_value(v: Any, top: float) -> float | None:
    x = fa._num(v)
    return float(x) if x is not None and 0 < x <= top else None


def nvidia_depth(cap: Capture, keep: Callable[[Any], bool] | None = None) -> dict[str, Any] | None:
    """How far below its top the NVIDIA GPU ran (DESIGN, Headroom): the medians of
    nv_clock_mhz, nv_power_w and nv_power_limit_w over the readings that do not name gpu_idle (an idle GPU clocks
    down by design, LC 4.2's confounder) and that `keep` accepts, given the reading's nv_reasons cell; and its top
    clock, the median nv_clock_max_mhz, else the inventory's nvidia clock_max_mhz. A clock past NV_MAX_MHZ or a power
    past NV_MAX_W is corrupt, so missing. None when no such reading has a clock."""
    gpu = cap.gpu if isinstance(cap.gpu, dict) else {}
    t, why = fa._col(gpu, G.T), fa._col(gpu, G.REASONS)
    cols = {c: fa._col(gpu, c) for c in (G.CLOCK_MHZ, G.CLOCK_MAX_MHZ, G.POWER_W, G.POWER_LIMIT_W)}
    vals: dict[str, list[float]] = {c: [] for c in cols}
    for i, ti in enumerate(t):
        cell = fa._at(why, i)
        if fa._bounded(ti) is None or idle_named(cell) or (keep is not None and not keep(cell)):
            continue
        clock = _nv_value(fa._at(cols[G.CLOCK_MHZ], i), NV_MAX_MHZ)
        if clock is None:
            continue
        vals[G.CLOCK_MHZ].append(clock)
        for c, top in ((G.CLOCK_MAX_MHZ, NV_MAX_MHZ), (G.POWER_W, NV_MAX_W), (G.POWER_LIMIT_W, NV_MAX_W)):
            x = _nv_value(fa._at(cols[c], i), top)
            if x is not None:
                vals[c].append(x)
    if not vals[G.CLOCK_MHZ]:
        return None
    inv = cap.inventory if isinstance(cap.inventory, dict) else {}
    nvidia = inv.get("nvidia") if isinstance(inv.get("nvidia"), dict) else {}
    listed = _nv_value(nvidia.get("clock_max_mhz"), NV_MAX_MHZ)

    def med(c: str) -> float | None:
        return st.median(vals[c]) if vals[c] else None

    return {"readings": len(vals[G.CLOCK_MHZ]), "clock_mhz": med(G.CLOCK_MHZ),
            "clock_max_mhz": med(G.CLOCK_MAX_MHZ) if vals[G.CLOCK_MAX_MHZ] else listed,
            "power_w": med(G.POWER_W), "power_limit_w": med(G.POWER_LIMIT_W)}


NVIDIA_STATS = {"gpu_clock_mhz": "clock_mhz", "gpu_clock_max_mhz": "clock_max_mhz", "gpu_power_w": "power_w",
                "gpu_power_limit_w": "power_limit_w"}
HEAT_STATS = {"heat_gpu_w": "gpu_w", "heat_cpu_w": "cpu_w", "heat_temp_c": "temp_c"}     # heat_watts' figures


def nvidia_stats(cap: Capture) -> dict[str, float | None]:
    """Diagnosis.stats' NVIDIA keys (DESIGN): nvidia_depth over every reading that is not idle; gpu_heat_pct, the
    share of the time heat or the HW power brake held the GPU down (heat_share, gpu_throttle's own figure), and
    gpu_held_by, which of them its reasons named (held_by); and the watts given off at the heat limit with the fans
    at full speed (heat_watts); each None without its readings."""
    d = nvidia_depth(cap) or {}
    heat = heat_share(cap)
    hot = heat_watts(cap) or {}
    return {**{key: d.get(part) for key, part in NVIDIA_STATS.items()}, "gpu_heat_pct": heat[1] if heat else None,
            "gpu_held_by": held_by(cap) if heat else None, **{key: hot.get(part) for key, part in HEAT_STATS.items()}}


def fan_readings(cap: Capture) -> dict[str, list[tuple[float, float]]]:
    """Each fan column's (t, rpm) readings in time order, those with a real time and a speed from 0 to FAN_MAX_RPM
    (0 is a fan standing still; past the bound is corrupt, so left out); a fan with no reading is left out."""
    fans = cap.fans if isinstance(cap.fans, dict) else {}
    t = fa._col(fans, C.T)
    out: dict[str, list[tuple[float, float]]] = {}
    for col, _ in FANS:
        vals = fa._col(fans, col)
        pairs = []
        for i, ti in enumerate(t):
            x, when = fa._num(fa._at(vals, i)), fa._bounded(ti)
            if when is not None and x is not None and 0 <= x <= FAN_MAX_RPM:
                pairs.append((float(when), float(x)))
        if pairs:
            out[col] = sorted(pairs)
    return out


def fans_while(cap: Capture, keep: Callable[[Any], bool]) -> list[tuple[str, float, float]]:
    """[(fan in words, median rpm, fastest rpm)] for each fan with readings: its median over the NVIDIA readings that
    do not name gpu_idle and that `keep` accepts (given the reading's nv_reasons cell), each matched to the fan's
    nearest reading within FAN_NEAR_S; its fastest over the capture (or part), fan_fastest, and never under that
    median. A fan with no reading near any such NVIDIA reading is left out."""
    gpu = cap.gpu if isinstance(cap.gpu, dict) else {}
    t, why = fa._col(gpu, G.T), fa._col(gpu, G.REASONS)
    when = [w for i, ti in enumerate(t) if (w := fa._bounded(ti)) is not None
            and not idle_named(fa._at(why, i)) and keep(fa._at(why, i))]
    out = []
    readings = fan_readings(cap)
    for col, words in FANS:
        pairs = readings.get(col)
        if not pairs or not when:
            continue
        times = [p[0] for p in pairs]
        near = [x for w in when if (x := _fan_near(times, pairs, w)) is not None]
        if near:
            med = st.median(near)
            out.append((words, med, max(med, fan_fastest([p[1] for p in pairs]))))
    return out


def _fan_near(times: list[float], pairs: list[tuple[float, float]], w: float) -> float | None:
    """The speed of a fan's reading nearest to time `w` (`times` its readings' times, in order), when it is within
    FAN_NEAR_S of it; else None."""
    k = bisect.bisect_left(times, w)
    best = min((j for j in (k - 1, k) if 0 <= j < len(pairs)), key=lambda j: abs(times[j] - w))
    return pairs[best][1] if abs(times[best] - w) <= FAN_NEAR_S else None


def fan_fastest(speeds: list[float]) -> float:
    """The fastest a fan ran: its fastest reading once its FAN_STRAY_READINGS fastest are left out, so a stray reading
    or two inside the bound sets nothing; with no more readings than that, its fastest."""
    ordered = sorted(speeds)
    return ordered[-1 - FAN_STRAY_READINGS] if len(ordered) > FAN_STRAY_READINGS else ordered[-1]


@dataclass(frozen=True)
class FanVerdict:
    """What the fans' speeds say while heat alone held the GPU down: "full" (the CPU and GPU fans likely at full
    speed), "held" (something held one back) or "unknown"."""
    kind: str
    fans: tuple[str, ...]              # every fan judged, in words, in FANS order
    topped: tuple[str, ...] = ()       # of those, the ones FAN_TOP_MIN_RPM holds for (FANS_TOPPED)
    stopped: tuple[str, ...] = ()      # held: a median of 0 RPM while hot
    slow: tuple[str, ...] = ()         # held: the others under FAN_SLOW_RPM
    slowed: tuple[str, ...] = ()       # held: the others under FAN_SLOWED_SHARE of their fastest


def fan_verdict(cap: Capture) -> FanVerdict | None:
    """Judge each fan by its median while heat held the GPU down against its fastest in the capture or part (both
    from fans_while, as the fan line prints them), and the CPU and GPU fans also against FAN_TOP_MIN_RPM. Only where
    heat alone held the GPU (held_by): where the power brake was named, or NVIDIA's HW slowdown, which may be either,
    more cooling may not lift it, so None, as without a fan read near those readings. "held" when one stood still,
    ran under FAN_SLOW_RPM, or ran under FAN_SLOWED_SHARE of its fastest; "full" when each held FAN_STEADY_SHARE of
    its fastest and the CPU and GPU fans (one of them at least) read FAN_TOP_MIN_RPM or more; else "unknown"."""
    if held_by(cap) != "heat":
        return None
    cols = {words: col for col, words in FANS}
    fans = fans_while(cap, heat_named)
    if not fans:
        return None
    names = tuple(words for words, _, _ in fans)
    topped = tuple(words for words in names if cols[words] in FANS_TOPPED)
    stopped = tuple(words for words, med, _ in fans if med <= 0)
    slow = tuple(words for words, med, _ in fans if 0 < med < FAN_SLOW_RPM)
    slowed = tuple(words for words, med, fast in fans if FAN_SLOW_RPM <= med < FAN_SLOWED_SHARE * fast)
    if stopped or slow or slowed:
        return FanVerdict("held", names, topped, stopped, slow, slowed)
    steady = all(med >= FAN_STEADY_SHARE * fast for _, med, fast in fans)
    over = topped and all(med >= FAN_TOP_MIN_RPM for words, med, _ in fans if words in topped)
    return FanVerdict("full" if steady and over else "unknown", names, topped)


FAN_STATS = {"fan_cpu_rpm": C.CPU_FAN_RPM, "fan_gpu_rpm": C.GPU_FAN_RPM}


def fan_stats(cap: Capture) -> dict[str, float | None]:
    """Diagnosis.stats' fan keys (DESIGN): each fan's median speed over the capture (or part), None without it."""
    readings = fan_readings(cap)
    return {key: (st.median([x for _, x in readings[col]]) if col in readings else None)
            for key, col in FAN_STATS.items()}


def cpu_power_readings(cap: Capture) -> list[tuple[float, float]]:
    """(t, watts) of every system row with a real time and a processor power over 0 and under CPU_MAX_W, in time
    order: one past the bound is corrupt, and 0 is a meter that was not read, so both are missing."""
    system = cap.system if isinstance(cap.system, dict) else {}
    t, v = fa._col(system, S.T), fa._col(system, S.CPU_POWER_W)
    out = []
    for i, ti in enumerate(t):
        when, x = fa._bounded(ti), fa._num(fa._at(v, i))
        if when is not None and x is not None and 0 < x < CPU_MAX_W:
            out.append((float(when), float(x)))
    return sorted(out)


def cpu_power_stats(cap: Capture) -> dict[str, float | None]:
    """Diagnosis.stats' processor key (DESIGN): cpu_power_w, the median processor package power over the capture (or
    part); None without readings, as in a capture from before the column."""
    watts = [x for _, x in cpu_power_readings(cap)]
    return {"cpu_power_w": st.median(watts) if watts else None}


def heat_watts(cap: Capture) -> dict[str, Any] | None:
    """The watts given off while heat held the NVIDIA GPU down with the CPU and GPU fans at full speed, over the NVIDIA
    readings that named heat (heat_named) and not gpu_idle, came HEAT_SOAK_S or more after the first such reading of
    the capture (or part), drew a power, and whose CPU and GPU fans each read, at their nearest reading within
    FAN_NEAR_S, at full speed by fan_verdict's own measure: FAN_STEADY_SHARE of the fan's fastest (fan_fastest) and
    FAN_TOP_MIN_RPM or more. With HEAT_MIN_READINGS of them or more: {"gpu_w": their median nv_power_w, "temp_c": their
    median nv_temp_c (None without one), "cpu_w": the median over them of each one's mean processor power in
    (t - CPU_JOIN_S, t] (None without the column's readings there), "readings": how many}; else None. Only where
    fan_verdict judged the fans "full", which it does only where heat alone held the GPU: where the power brake or
    NVIDIA's HW slowdown was named, or the fans were held back or cannot be told, the watts would not measure the
    cooler at its limit, so None."""
    judged = fan_verdict(cap)
    if judged is None or judged.kind != "full":
        return None
    gpu = cap.gpu if isinstance(cap.gpu, dict) else {}
    t, why = fa._col(gpu, G.T), fa._col(gpu, G.REASONS)
    hot = [(when, i) for i, ti in enumerate(t) if (when := fa._bounded(ti)) is not None
           and not idle_named(fa._at(why, i)) and heat_named(fa._at(why, i))]
    readings = fan_readings(cap)
    if not hot or any(col not in readings for col in FANS_TOPPED):
        return None
    fans = []
    for col in FANS_TOPPED:
        pairs = readings[col]
        floor = max(FAN_STEADY_SHARE * fan_fastest([x for _, x in pairs]), FAN_TOP_MIN_RPM)
        fans.append(([p[0] for p in pairs], pairs, floor))
    soaked = min(when for when, _ in hot) + HEAT_SOAK_S
    watts, temps = fa._col(gpu, G.POWER_W), fa._col(gpu, G.TEMP_C)
    kept = []
    for when, i in hot:
        power = _nv_value(fa._at(watts, i), NV_MAX_W)
        if when < soaked or power is None:
            continue
        if all((x := _fan_near(times, pairs, when)) is not None and x >= floor for times, pairs, floor in fans):
            kept.append((when, power, read(G.TEMP_C, fa._at(temps, i))))
    if len(kept) < HEAT_MIN_READINGS:
        return None
    cpu = cpu_power_readings(cap)
    cpu_t = [when for when, _ in cpu]
    means = []
    for when, _, _ in kept:
        lo, hi = bisect.bisect_right(cpu_t, when - CPU_JOIN_S), bisect.bisect_right(cpu_t, when)
        if hi > lo:
            means.append(math.fsum(x for _, x in cpu[lo:hi]) / (hi - lo))
    temp = [c for _, _, c in kept if c is not None]
    return {"gpu_w": st.median([p for _, p, _ in kept]), "temp_c": st.median(temp) if temp else None,
            "cpu_w": st.median(means) if means else None, "readings": len(kept)}


def _gpu_heat(cap: Capture) -> _Series:
    """nv_throttle_pct as the share heat and the HW power brake held the GPU down (LC 4.2). In a capture that counted
    the power cap in it (cap_in_throttle), a row says so only when its reasons named heat or the brake, or its share
    was 0; any other row's share may be the power cap alone, so it is unknown (None)."""
    old = cap_in_throttle(cap)
    rows = throttle_readings(cap)
    return _Series([t for t, _, _ in rows], [x if not old or named or x == 0 else None for _, x, named in rows])


MEMORY_FIELDS = (("ram", 9), ("commit", 10), ("vram", 11))   # an others entry's MiB held, since 2026-11-16 (12 fields)


@dataclass
class _Others:
    """The `others` table: top non-game processes per tick ([pid, name, cpu_pct, io_bps, gpu_pct, create_time,
    gpu_game_pct, session, system_folder, ram_mb, commit_mb, vram_mb]; older captures stop after field 5, 6 or 9)."""

    total: _Series        # sum of the listed processes' CPU, lag-doctor's own left out
    top: _Series          # the busiest one's CPU, lag-doctor's own left out
    io_top: _Series       # the biggest I/O user's bytes/s, lag-doctor's own left out
    per: dict[tuple[int, str], dict[str, _Sparse]]     # (pid, name) -> {"cpu", "io", "gpu"}; 0 when not listed
    by_name: dict[str, dict[str, _Sparse]]             # summed over every background process of one exe name
    helpers: dict[str, dict[str, _Sparse]]             # the same over the game's own child processes (A10)
    roles: dict[tuple[int, str], str]                  # (pid, name) -> "background" | "game_helper" | "tool"
    gpu_any_adapter: bool = False                      # some "gpu" reading is field 5 (any adapter): game_gpu_pct
    tool: _Series | None = None                        # lag-doctor's own listed CPU per tick (0 when none listed)
    held_top: dict[str, _Series] = field(default_factory=dict)   # "ram", "commit", "vram": the most any listed
                                                                 # process held (MiB) per tick, None when none was read


def _others(cap: Capture) -> _Others:
    rows = []
    for row in cap.others if isinstance(cap.others, list) else []:
        if isinstance(row, (list, tuple)) and len(row) == 2 and fa._bounded(row[0]) is not None \
                and isinstance(row[1], (list, tuple)):
            rows.append((float(row[0]), row[1]))
    rows.sort(key=lambda r: r[0])
    t = [r[0] for r in rows]
    # Who each process is: lag-doctor's own (never named, and kept out of the background signals: item 10), the
    # game's own child (named as such), or another program. The cause series keep the game's children: they still
    # compete with the game (DESIGN).
    game = game_pids(cap)
    tool_pids, tool_names = tool_processes(cap)

    def is_tool(pid: int, name: str) -> bool:
        return pid in tool_pids or name.lower() in tool_names

    total, top, io_top, tool = [], [], [], []
    held_top: dict[str, list[float | None]] = {c: [] for c, _ in MEMORY_FIELDS}
    seen: dict[tuple[int, str], dict[str, dict[int, float]]] = {}       # tick index -> value, listed ticks only
    any_adapter = False
    for k, (_ti, entries) in enumerate(rows):
        cpus, ios, own = [], [], []
        held: dict[str, list[float]] = {c: [] for c, _ in MEMORY_FIELDS}   # lag-doctor's own included, as cpu_read
        cpu_read = io_read = False                              # a reading at all this tick, lag-doctor's included
        for e in entries:
            if not (isinstance(e, (list, tuple)) and len(e) >= 5):
                continue
            pid, name = e[0], e[1]
            if not isinstance(pid, int) or isinstance(pid, bool) or not isinstance(name, str):
                continue
            gpu, anywhere = game_gpu_pct(e)                     # A10: the game's adapter where the row says it
            any_adapter = any_adapter or anywhere
            cpu, io = fa._bounded(e[2]), read("io_bps", e[3])  # %, bytes/s
            cols = seen.setdefault((pid, name), {"cpu": {}, "io": {}, "gpu": {}, **{c: {} for c, _ in MEMORY_FIELDS}})
            for key, x in (("cpu", cpu), ("io", io), ("gpu", gpu)):
                cols[key][k] = float(x) if x is not None and x >= 0 else 0.0
            if len(e) >= 12:                                    # a reading that failed stays out: a lower bound
                for c, i in MEMORY_FIELDS:
                    x = None if isinstance(e[i], bool) else read(c + "_mb", e[i])    # a bool is no reading
                    if x is not None and x >= 0:
                        cols[c][k] = x
                        held[c].append(x)
            ok_cpu, ok_io = cpu is not None and cpu >= 0, io is not None and io >= 0
            cpu_read, io_read = cpu_read or ok_cpu, io_read or ok_io
            if is_tool(pid, name):                              # its sampling is the measurement's cost
                own.append(float(cpu) if ok_cpu else 0.0)
                continue
            if ok_cpu:
                cpus.append(float(cpu))
            if ok_io:
                ios.append(float(io))
        total.append(math.fsum(cpus) if cpu_read else None)
        top.append(max(cpus) if cpus else (0.0 if cpu_read else None))
        io_top.append(max(ios) if ios else (0.0 if io_read else None))
        tool.append(math.fsum(own))
        for c, vals in held.items():
            held_top[c].append(max(vals) if vals else None)
    total_s = _Series(t, total)

    roles = {key: ("tool" if is_tool(*key) else "game_helper" if key[0] in game else "background") for key in seen}
    sums: dict[str, dict[str, dict[str, dict[int, float]]]] = {"background": {}, "game_helper": {}}
    for key, cols in seen.items():
        if roles[key] == "tool":
            continue
        acc = sums[roles[key]].setdefault(key[1], {c: {} for c in cols})
        for c, vals in cols.items():
            for k, x in vals.items():
                acc[c][k] = acc[c].get(k, 0.0) + x

    def sparse(vals: dict[int, float]) -> _Sparse:
        ks = sorted(vals)
        return _Sparse(t, total_s.pad, [t[k] for k in ks], [vals[k] for k in ks])

    per = {key: {c: sparse(vals) for c, vals in cols.items()} for key, cols in seen.items()}
    grouped = {role: {name: {c: sparse(vals) for c, vals in cols.items()} for name, cols in names.items()}
               for role, names in sums.items()}
    return _Others(total_s, _Series(t, top), _Series(t, io_top), per, grouped["background"], grouped["game_helper"],
                   roles, any_adapter, _Series(t, tool), {c: _Series(t, v) for c, v in held_top.items()})


# --------------------------------------------------------------------------- checks ---

@dataclass
class _Part:
    """One way a cause can show: a series moving up (+1) or down (-1) by at least a floor."""

    series: _Series
    direction: int
    floor: Callable[[float], float]          # baseline median -> minimum change (signal units)
    label: str                               # plain English, "{v}" and "{n}" are filled in
    fmt: Callable[[float], str]
    level: Callable[[float], bool] | None = None   # an extra condition on the level itself
    turbo: bool = False                            # the CPU's clock: a load that rose explains a fall to base or above
    waits: str | None = None                       # what the game would wait on ("the disk"): a frozen frame its
                                                   # busiest thread worked through rules the part out (_wait_veto)


@dataclass
class _Hit:
    cause: str
    z: float
    value: float
    normal: float
    text: str


class _Baseline:
    """A signal's quiet level and spread. The spread is the MAD's; where more than half the quiet windows hold one
    value the MAD is 0, and the mean absolute deviation stands in (item 4: the game's disk reads were 0 in 54 % of
    the first real capture's quiet seconds, so any read of 1 MiB/s or more was "active", in 39 % of all of them).
    Only a baseline that never moves at all leaves the floor alone to decide."""

    def __init__(self, med: float, mad: float, mean_ad: float = 0.0) -> None:
        self.med = med
        self.scale = fa.MAD_TO_SD * mad if mad > 0 else MEAN_AD_TO_SD * mean_ad


def _tick_spread(series: _Series, windows: list[tuple[float, float]], base: _Baseline | None) -> float | None:
    """The spread of one reading of `series` (not of a 1 s mean) in the quiet windows: their mean absolute deviation
    from the quiet level, as a normal spread. None with fewer than MIN_BASE_WINDOWS readings there."""
    if base is None:
        return None
    merged: list[list[float]] = []
    for a, b in sorted(windows):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    xs: list[float] = []
    for a, b in merged:
        lo, hi = bisect.bisect_left(series.t, a), bisect.bisect_right(series.t, b)
        xs += [x for x in series.v[lo:hi] if x is not None]
    if len(xs) < MIN_BASE_WINDOWS:
        return None
    return MEAN_AD_TO_SD * math.fsum(abs(x - base.med) for x in xs) / len(xs)


def _baseline(series: _Series, windows: list[tuple[float, float]]) -> _Baseline | None:
    xs = [x for x in (series.mean(a, b) for a, b in windows) if x is not None]
    if len(xs) < MIN_BASE_WINDOWS:
        return None
    med = st.median(xs)
    return _Baseline(med, st.mad(xs), math.fsum(abs(x - med) for x in xs) / len(xs))


def _judge(part: _Part, base: _Baseline, x: float) -> tuple[bool, float]:
    change = (x - base.med) * part.direction
    if base.scale > 0:
        z = change / base.scale
    else:
        z = math.inf if change > 0 else 0.0
    ok = z >= Z_MIN and change >= part.floor(base.med) and (part.level is None or part.level(x))
    return ok, z


@dataclass
class _Cause:
    name: str
    parts: list[_Part]
    condition: Callable[[float, float], bool | None] | None = None   # (a, b) -> True / False / None unknown
    why_missing: str = ""


def _pct(v: float) -> str:
    return f"{v:.0f}%"


def _mbps(v: float) -> str:
    return f"{v / 1e6:.1f} MB/s"


def _causes(cap: Capture, others: _Others) -> list[_Cause]:
    inv = cap.inventory if isinstance(cap.inventory, dict) else {}
    thread = _system(cap, S.GAME_TOP_THREAD_PCT)
    io = _disk_reads(cap)
    disk_busy = _system(cap, S.DISK_BUSY_PCT)
    disk_ms = _system(cap, S.DISK_READ_MS)
    faults = _system(cap, S.HARD_FAULTS_PS)
    ram = _system(cap, S.RAM_AVAIL_MB)
    nlp = fa._logical_cpus(cap)
    total = _system(cap, S.CPU_TOTAL_PCT)
    game = _system(cap, S.GAME_CPU_PCT)
    own = _align(others.tool, total.t) if others.tool is not None else [None] * len(total.t)   # item 10
    machine_others = _Series(total.t, [None if x is None or g is None or not nlp else max(0.0, x * nlp - g - (o or 0.0))
                                       for x, g, o in zip(total.v, _align(game, total.t), own)])
    gpu_other = _system(cap, S.GPU_OTHER_PCT)
    dpc, irq = _system(cap, S.DPC_PCT), _system(cap, S.INTERRUPT_PCT)
    perf = _system(cap, S.CPU_PERF_PCT)
    limited = _system(cap, S.CPU_PERF_LIMIT_PCT, lambda x: 1.0 if x < 100.0 else 0.0)
    throttle = _gpu_heat(cap)
    shared, vram = _system(cap, S.GAME_SHARED_MB), _system(cap, S.VRAM_USED_MB)
    unfocused = _system(cap, S.GAME_FOCUSED, lambda x: 1.0 if x == 0 else 0.0)

    ram_gb = read("ram_gb", inv.get("ram_gb"))
    ram_floor = RAM_LOW_FRAC * ram_gb * 1024.0 if ram_gb is not None and ram_gb > 0 else RAM_LOW_MB
    vram_mb = None
    luid = (cap.target or {}).get("adapter_luid") if isinstance(cap.target, dict) else None
    for a in inv.get("adapters") or []:
        if isinstance(a, dict) and luid and a.get("luid") == luid and read("vram_mb", a.get("vram_mb")):
            vram_mb = read("vram_mb", a["vram_mb"])

    def ram_low(a: float, b: float) -> bool | None:
        lo, hi = bisect.bisect_left(ram.t, a), bisect.bisect_right(ram.t, b)
        xs = [x for x in ram.v[lo:hi] if x is not None]
        return min(xs) < ram_floor if xs else None

    def vram_full(a: float, b: float) -> bool | None:
        lo, hi = bisect.bisect_left(vram.t, a), bisect.bisect_right(vram.t, b)
        xs = [x for x in vram.v[lo:hi] if x is not None]
        return max(xs) >= VRAM_FULL_FRAC * vram_mb if xs and vram_mb else None

    thread_floor = 100.0 * THREAD_EXTRA_MS / (1000.0 * BASE_WINDOW_S)
    return [
        _Cause("game_cpu_spike", [_Part(thread, +1, lambda m: thread_floor,
                                        "the game's busiest thread ran {v} of a CPU (normally {n})", _pct)],
               why_missing="no per-thread CPU for the game"),
        _Cause("asset_streaming", [
            _Part(io, +1, lambda m: IO_EXTRA_BPS, "up to {v} of the game's reads came from disk (normally {n})", _mbps),
            _Part(disk_busy, +1, lambda m: 0.0, "the disk was {v} busy (normally {n})", _pct,
                  level=lambda x: x >= DISK_BUSY_PCT),
            _Part(disk_ms, +1, lambda m: 0.0, "disk reads took {v} (normally {n})", lambda v: f"{v:.1f} ms",
                  level=lambda x: x >= DISK_READ_MS)],
               why_missing="no game I/O or disk counters"),
        _Cause("memory_paging", [_Part(faults, +1, lambda m: FAULTS_RISE_PS,
                                       "{v} hard page faults (normally {n}) with RAM nearly full",
                                       lambda v: f"{v:,.0f}/s")],
               condition=ram_low, why_missing="no page-fault or free-RAM counters"),
        _Cause("background_cpu", [
            _Part(machine_others, +1, lambda m: OTHERS_ALL_PCT, "other programs used {v} of a CPU (normally {n})",
                  _pct),
            _Part(others.total, +1, lambda m: OTHERS_ALL_PCT,
                  "the busiest other programs used {v} of a CPU (normally {n})", _pct),
            _Part(others.top, +1, lambda m: OTHERS_ONE_PCT, "one other program used {v} of a CPU (normally {n})",
                  _pct)],
               why_missing="no CPU readings for other processes"),
        _Cause("background_disk", [_Part(others.io_top, +1, lambda m: OTHERS_DISK_BPS,
                                         "another program did {v} of I/O (normally {n})", _mbps, waits="the disk")],
               why_missing="no I/O readings for other processes"),
        _Cause("background_gpu", [_Part(gpu_other, +1, lambda m: OTHERS_GPU_PCT,
                                        "other programs kept the game's GPU {v} busy (normally {n})", _pct)],
               why_missing="no GPU engine counters for other processes"),
        _Cause("driver_dpc", [
            _Part(dpc, +1, lambda m: DPC_RISE_PCT, "driver DPC time reached {v} of the busiest CPU (normally {n})",
                  _pct),
            _Part(irq, +1, lambda m: IRQ_RISE_PCT, "interrupt time reached {v} of the busiest CPU (normally {n})",
                  _pct)],
               why_missing="no DPC or interrupt counters"),
        _Cause("cpu_throttle", [
            _Part(perf, -1, lambda m: PERF_DROP_FRAC * m, "the CPU ran at {v} of its base speed (normally {n})",
                  _pct, turbo=True),
            _Part(limited, +1, lambda m: LIMIT_SHARE,
                  "the CPU was held below full speed in {v} of samples (normally {n})",
                  lambda v: f"{100 * v:.0f}%")],
               why_missing="no CPU frequency or limit counters"),
        _Cause("gpu_throttle", [_Part(throttle, +1, lambda m: NV_THROTTLE_PCT,
                                      f"the NVIDIA GPU was held down by {held_by(cap)} {{v}} of the time "
                                      "(normally {n})", _pct)],
               why_missing="no NVIDIA throttle readings"),
        _Cause("vram_overflow", [_Part(_rise(shared, SPILL_LOOKBACK_S), +1,
                                       lambda m: SHARED_RISE_MB_PER_S * SPILL_LOOKBACK_S,
                                       "the game's spill into shared memory rose {v} within seconds (normally {n}) with "
                                       "VRAM full", lambda v: f"{v:.0f} MB")],
               condition=vram_full, why_missing="no GPU memory counters or VRAM size"),
        _Cause("not_focused", [_Part(unfocused, +1, lambda m: UNFOCUSED_SHARE,
                                     "the game was not the foreground window for {v} of the moment (normally {n})",
                                     lambda v: f"{100 * v:.0f}%")],
               why_missing="foreground window not recorded"),
    ]


MEMORY_TAIL = "as when a game loads data"
MEMORY_SIGNAL = "game_memory"   # no cause: never in ev.causes nor a summary key, so labels.CAUSES has none for it
                                # (tests/test_report.py's scan of the causes built here leaves it out by this name)


def _memory(cap: Capture) -> _Cause:
    """What the game's own memory did at a stall it waited through on itself (DESIGN "Attribution", a stall's memory):
    its page faults, soft and hard together, and its private memory's climb within a second. No cause of its own: on
    the owner's recordings both moved at 56 % of the stutters another cause explained, the ones the game read from disk
    among them, so a cause would take moments from the causes that made the game take in memory. At a stall nothing
    else explains, it says what the game was doing, and only where that comes more often than in quiet time (the lift
    test), since the game's page faults burst in about 15 % of quiet seconds there too."""
    return _Cause(MEMORY_SIGNAL, [
        _Part(_system(cap, S.GAME_PAGE_FAULTS_PS), +1, lambda m: GAME_FAULTS_RISE_PS,
              "it took in memory at {v} page faults a second (normally {n})", lambda v: f"{v:,.0f}"),
        _Part(_rise(_system(cap, S.GAME_PRIVATE_MB), GROWTH_LOOKBACK_S), +1, lambda m: GAME_GROWTH_MB,
              "its memory grew {v} within a second (normally {n})", lambda v: f"{v:.0f} MB")],
        why_missing="no page-fault or memory readings for the game")


def _memory_test(memory: _Cause, bases: dict[int, _Baseline | None], windows: list[tuple[float, float]],
                 index: list[int], stalls: list[tuple[_Hit | None, int]]) -> tuple[dict[str, Any], list[bool]]:
    """The lift test of the game's memory over the stalls (each its hit, or None, and its window's slides), against
    the quiet windows, as the causes take it but with each stall's chance taken at its own window length: one longer
    than MIN_BASE_WINDOWS quiet stretches reach is left out (`left_out`), never judged at a shorter length as
    _expected does, since the game's page faults burst often enough in quiet time that a shorter one understates the
    chance. ({a, n, b, lift, label, left_out}, whether each stall was judged)."""
    measured = any(v is not None for v in bases.values())
    active = [_evaluate(memory, bases, wa, wb)[0] is not None for wa, wb in windows] if measured else []
    chance: dict[int, float | None] = {}
    for _, s in stalls:
        if s not in chance:
            chance[s] = _chance(active, index, s) if active else None
    judged = [chance[s] is not None for _, s in stalls]
    kept = [(hit, chance[s]) for (hit, s), ok in zip(stalls, judged) if ok]
    a_cnt, n = sum(1 for hit, _ in kept if hit is not None), len(kept)
    b = math.fsum(c for _, c in kept) / n if kept else None
    lift = (a_cnt / n) / max(b, LIFT_B_FLOOR) if b is not None else None
    return ({"a": a_cnt, "n": n, "b": b, "lift": lift, "label": _label(a_cnt, n, lift, measured=measured),
             "left_out": len(stalls) - n}, judged)


def _load_part(cap: Capture) -> _Part:
    """The whole machine's CPU use, the game's included, in CPUs (100 = one logical CPU): what turbo answers to. A
    rise counts at background_cpu's floor for all programs together, two logical CPUs (LC 4.6)."""
    total, nlp = _system(cap, S.CPU_TOTAL_PCT), fa._logical_cpus(cap)
    load = _Series(total.t, [x * nlp if x is not None and nlp else None for x in total.v])
    return _Part(load, +1, lambda m: OTHERS_ALL_PCT, "", _pct)


def _turbo_veto(load: _Part, base: _Baseline | None) -> Callable[[_Part, float, float, float, float], str | None]:
    """LC 4.5 compares the CPU's speed "at a similar load", and turbo runs slower as more cores work: on the owner's
    end-to-end run (2026-11-11) this laptop ran at about 137-156 % of its base clock with its CPUs nearly idle and at
    100-105 % with all of them busy, with Windows' % Performance Limit at 100 throughout. So a fall of the clock that
    stays at or above base speed while the machine's load rose is the load's doing: the reason, else None. A fall
    below base speed still counts, load or not."""
    def veto(part: _Part, x: float, normal: float, a: float, b: float) -> str | None:
        if not part.turbo or x < CPU_BASE_PCT or base is None:
            return None
        y = load.series.peak(a, b, +1)
        if y is None or not _judge(load, base, y)[0]:
            return None
        return (f"the CPU's clock came down to {_pct(x)} of its base speed (normally {_pct(normal)}) as the PC's CPU use "
                f"rose to {_pct(y)} of a CPU (normally {_pct(base.med)}): turbo runs slower when more cores are busy, "
                "so that is not throttling")
    return veto


def _wait_veto(veto: Callable[[_Part, float, float, float, float], str | None], reading: _Hold | None
               ) -> Callable[[_Part, float, float, float, float], str | None]:
    """`veto` (_turbo_veto), and the reason a part that acts only by making the game wait (_Part.waits) does not count
    at a stutter whose longest frozen frame the game's busiest thread worked through (`reading`, _hold_reading): a
    thread that ran through it was not waiting. On the owner's second end-to-end run of 2026-11-11 another program read
    32 to 521 MB/s over three of hitch's 150 ms busy waits, and "another program did 48.8 MB/s of I/O" came first: its z
    stood past the cap off a near-zero normal, the busy wait's at 5 to 9. A frame too short or noisy to tell, one read
    as waiting or in between, and an FPS drop keep the part as it was."""
    def both(part: _Part, x: float, normal: float, a: float, b: float) -> str | None:
        why = veto(part, x, normal, a, b)
        if why or not part.waits or reading is None or reading.outcome != "worked":
            return why
        return (f"{part.label.format(v=part.fmt(x), n=part.fmt(normal))}, but {reading.ran}, nearer {reading.work} "
                f"than {reading.wait}: the game was busy, not waiting on {part.waits}")
    return both


def _lone_frame(ev: LagEvent) -> bool:
    """A stutter of one frozen frame and no stall (events._stutters merges those under 250 ms apart into one episode
    and keeps only the longest as its worst hold): what _hold_reading judges is then the whole stutter."""
    return ev.kind == "stutter" and ev.detail.get("frames") == 1 and ev.detail.get("stall") is False


def _left_out_why(cause: _Cause) -> str:
    """Why rules says a cause's moments a veto explained are left out of its lift test: the veto its parts answer
    to (no cause has parts that answer to both)."""
    waits = next((p.waits for p in cause.parts if p.waits), None)
    return WAIT_LEFT_OUT.format(waits) if waits and not any(p.turbo for p in cause.parts) else TURBO_LEFT_OUT


def _align(series: _Series, times: list[float]) -> list[float | None]:
    """series values at exactly these times (same sampler ticks), else None."""
    pos = {t: v for t, v in zip(series.t, series.v)}
    return [pos.get(t) for t in times]


# ----------------------------------------------------------------------------- side ---

def _frame_ratio(fr: dict[str, list], rows: list[int], margin: float) -> float | None:
    fm, gb = fr.get(F.FRAME_MS) or [], fr.get(F.GPU_BUSY_MS) or []
    rs = []
    for i in rows:
        f, g = _num(fa._at(fm, i)), _num(fa._at(gb, i))
        if f is not None and f > 0 and g is not None and g > 0:
            rs.append(max(0.0, g - margin) / f)
    return st.median(rs) if rs else None


def _side(fr: dict[str, list], ev: LagEvent, verdict: str | None,
          margin: float) -> tuple[str | None, str, str | None]:
    """(the slow side of an event: 'gpu' | 'cpu' | 'mixed' | None, a why-line, where the side came from:
    'frames' | 'verdict' | None). LC 3.1 thresholds on the event's own frames."""
    t = fr.get(F.T) or []
    fm = fr.get(F.FRAME_MS) or []
    rows: list[int] = []
    if ev.kind == "stutter":
        # The slowest frame PRESENTED in the event, not the displayed one: composition drops a late frame
        # when the next one arrives before the same refresh, and that next frame is itself quick.
        lo, hi = bisect.bisect_left(t, ev.t_start), bisect.bisect_right(t, ev.t_end)
        cand = [i for i in range(lo, hi) if fa._pos(fa._at(fm, i)) and fa._is_app(fr, i)]
        if cand:
            slow = max(cand, key=lambda i: fm[i])
            # when no frame holds most of the lost time (a stall, or the screen stopped updating while the
            # game kept presenting), neither side of the game was slow: leave it unknown
            if fm[slow] >= STALL_COVER * float(ev.severity):
                rows = [slow]
    elif ev.kind == "fps_drop":
        lo, hi = bisect.bisect_left(t, ev.t_start), bisect.bisect_right(t, ev.t_end)
        rows = [i for i in range(lo, hi) if fa._is_app(fr, i)]
    r = _frame_ratio(fr, rows, margin)
    if r is None:
        # A3: only slow frames that are there but carry no GPU timing let the overall verdict stand in, and the
        # side says so (rules never count it as frame-timing evidence). With no such frame the verdict says
        # nothing about this moment.
        fallback = VERDICT_SIDE.get(verdict or "") if rows else None
        if fallback is None:
            why = ("its frames had no GPU timing" if rows else
                   "no presented frame held the lost time (a stall, or the screen stopped updating)"
                   if ev.kind == "stutter" else "none of the game's own frames fell in it")
            return None, f"{why}, so which side was slow is unknown", None
        return (fallback, f"its frames had no GPU timing; overall the frame rate is limited by "
                          f"{labels.BOUND.get(verdict or '', verdict)}", "verdict")
    what = f"its slowest frame ({float(fm[rows[0]]):.0f} ms)" if ev.kind == "stutter" else "its frames"
    if r >= fa.R_GPU:
        return "gpu", f"the GPU was busy for {100 * r:.0f}% of {what}, so the GPU side was slow", "frames"
    if r <= fa.R_CPU:
        return ("cpu", f"the GPU was busy for only {100 * r:.0f}% of {what}, so the CPU side was slow (or waited)",
                "frames")
    return "mixed", f"the GPU was busy for {100 * r:.0f}% of {what}: either side could be slow", "frames"


def _allowed(side: str | None) -> set[str]:
    if side == "gpu":
        return set(GPU_SIDE) | set(ANY_SIDE)
    if side == "cpu":
        return set(CPU_SIDE) | set(ANY_SIDE)
    return set(CPU_SIDE) | set(GPU_SIDE) | set(ANY_SIDE)


# --------------------------------------------------------------------------- driver ---

def _grid_stride(start: float, end: float) -> float:
    """The step between the quiet windows' starts: one tick, coarser only past MAX_QUIET_WINDOWS of them."""
    return max(BASE_STRIDE_S, (end - start) / MAX_QUIET_WINDOWS)


def _quiet_grid(start: float, end: float, spans: list[tuple[float, float]], guard: float,
                away: list[tuple[float, float]] = ()) -> list[tuple[int, tuple[float, float]]]:
    """(step number, window) of the 1 s windows from start to end, one per step of _grid_stride, that keep `guard`
    seconds away from every span and overlap none of `away` (time behind another window: no event can be found
    there, so it is never quiet either). Consecutive step numbers are windows one step apart, so a run of them never
    crosses time left out."""
    merged: list[tuple[float, float]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    gone = fa._merge(list(away))
    gone_starts = [a for a, _ in gone]
    starts = [a for a, _ in merged]
    stride = _grid_stride(start, end)
    out = []
    k = 0
    while True:
        w = start + k * stride
        if w + BASE_WINDOW_S > end + 1e-9:
            break
        a, b = w - guard, w + BASE_WINDOW_S + guard
        j = bisect.bisect_right(starts, b) - 1
        g = bisect.bisect_left(gone_starts, w + BASE_WINDOW_S) - 1        # the last left-out span starting before its end
        if (j < 0 or merged[j][1] < a) and (g < 0 or gone[g][1] <= w):
            out.append((k, (w, w + BASE_WINDOW_S)))
        k += 1
    return out


def _quiet_windows(start: float, end: float, spans: list[tuple[float, float]], guard: float,
                   away: list[tuple[float, float]] = ()) -> list[tuple[float, float]]:
    """1 s windows from start to end, one per tick (at most MAX_QUIET_WINDOWS), that keep `guard` seconds
    away from every span and overlap none of `away`."""
    return [w for _, w in _quiet_grid(start, end, spans, guard, away)]


def _slides(a: float, b: float, stride: float) -> int:
    """How many 1 s windows, one step apart, an event window [a, b] holds: _Series.peak judges its busiest one."""
    if b - a <= BASE_WINDOW_S:
        return 1
    return int(math.floor((b - a - BASE_WINDOW_S) / stride + 1e-9)) + 1


def _chance(active: list[bool], index: list[int], slides: int) -> float | None:
    """Item 5: the share of quiet stretches `slides` windows long (runs of that many consecutive quiet 1 s windows)
    in which some 1 s window is active: the chance that an event window of that length, judged on its busiest
    second, catches the signal by coincidence. A plain 1 s share understates it for a longer window. None with fewer
    than MIN_BASE_WINDOWS such stretches."""
    if slides <= 1:
        return sum(active) / len(active) if active else None
    seen = hits = run = 0
    prefix = [0]
    for x in active:
        prefix.append(prefix[-1] + (1 if x else 0))
    for i in range(len(index)):
        run = run + 1 if i and index[i] == index[i - 1] + 1 else 1
        if run >= slides:
            seen += 1
            hits += 1 if prefix[i + 1] - prefix[i + 1 - slides] > 0 else 0
    return hits / seen if seen >= MIN_BASE_WINDOWS else None


def _expected(active: list[bool], index: list[int], slides: list[int]) -> float | None:
    """The lift test's baseline share: the mean over the events of _chance at each one's own window length, a
    length that too few quiet stretches reach taken at the longest that enough do (item 5)."""
    if not active:
        return None
    runs, run = [], 0
    for i in range(len(index)):
        if i and index[i] == index[i - 1] + 1:
            run += 1
        else:
            if run:
                runs.append(run)
            run = 1
    runs.append(run)
    longest, hi = 1, max(runs)
    while longest < hi:                   # the longest length with MIN_BASE_WINDOWS stretches; 1 always counts
        mid = (longest + hi + 1) // 2
        if sum(max(0, r - mid + 1) for r in runs) >= MIN_BASE_WINDOWS:
            longest = mid
        else:
            hi = mid - 1
    memo: dict[int, float | None] = {}
    vals = []
    for s in slides:
        s = max(1, min(s, longest))
        if s not in memo:
            memo[s] = _chance(active, index, s)
        if memo[s] is not None:
            vals.append(memo[s])
    return math.fsum(vals) / len(vals) if vals else None


def _evaluate(cause: _Cause, bases: dict[int, _Baseline | None], a: float, b: float,
              veto: Callable[[_Part, float, float, float, float], str | None] | None = None
              ) -> tuple[_Hit | None, bool, str | None]:
    """(the strongest active part, measured?, why a part that moved does not count) of a cause over [a, b]. `veto`
    gives that reason for a part's move that something else explains (_turbo_veto); the reason is returned only
    when no other part counts."""
    best: _Hit | None = None
    measured = False
    vetoed = None
    for k, part in enumerate(cause.parts):
        base = bases.get(k)
        if base is None:
            continue
        x = part.series.peak(a, b, part.direction)
        if x is None:
            continue
        measured = True
        ok, z = _judge(part, base, x)
        if ok and veto is not None:
            why = veto(part, x, base.med, a, b)
            if why:
                vetoed = vetoed or why
                continue
        if ok and (best is None or z > best.z):
            best = _Hit(cause.name, z, x, base.med, part.label.format(v=part.fmt(x), n=part.fmt(base.med)))
    if best is not None and cause.condition is not None and cause.condition(a, b) is not True:
        best = None
    return best, measured, (vetoed if best is None else None)


def attribute(cap: Capture, fr: dict[str, list], events: Iterable[LagEvent], bound: dict | None) -> dict[str, dict]:
    """Fill ev.causes (best first) and ev.detail["why"] for every stutter and FPS-drop event; return the
    per-cause summary {cause: {a, n, share, lift, label, b, weight, time_share, baseline_guard_s, why}}.

    label is LC 5.2's verdict: "supports", "contradicts", "neutral", "too_few_events" (n < 5) or
    "not_measured". share is the explained share: events whose FIRST cause this is, over n.
    When frames were not measured, the user's marks are attributed instead (LC 5.2), at half weight.
    """
    events = list(events)
    targets = [e for e in events if e.kind in ATTRIBUTED_KINDS]
    half = False
    if not targets and not (fr.get(F.T) or []):
        targets, half = [e for e in events if e.kind == "mark"], True
    if not targets:
        return {}
    verdict = (bound or {}).get("verdict") if isinstance(bound, dict) else None
    margin = fa.HAGS_MARGIN_MS if fa.hags_on(cap) else 0.0
    others = _others(cap)
    causes = _causes(cap, others)
    thread = _system(cap, S.GAME_TOP_THREAD_PCT)

    # quiet 1 s windows: no attributed event (or mark) within the guard distance, and none in time behind another
    # window (frames.hidden_spans, a tick padded as the bound's steady windows are): no event can be found there, so
    # a baseline read there would set the usual level by readings no moment is ever judged against
    spans = sorted((e.t_start, e.t_end) for e in events if e.kind in ATTRIBUTED_KINDS + ("mark",))
    away = fa.not_steady_spans([], fr, pad=fa.TICK_PAD_S)
    times = [x for c in causes for p in c.parts for x in p.series.t]
    start, end = (min(times), max(times)) if times else (0.0, 0.0)
    guard, quiet = QUIET_GUARD_S, []
    while True:
        quiet = _quiet_grid(start, end, spans, guard, away)
        if len(quiet) >= MIN_BASE_WINDOWS or guard <= QUIET_GUARD_MIN_S:
            break
        guard = max(QUIET_GUARD_MIN_S, guard / 2.0)
    windows, index = [w for _, w in quiet], [k for k, _ in quiet]
    # how many 1 s windows each event window holds: its chance of catching a signal by coincidence grows with it
    slides = [_slides(e.t_start - WINDOW_BEFORE_S, e.t_end + WINDOW_AFTER_S, _grid_stride(start, end)) for e in targets]

    bases = {c.name: {k: _baseline(p.series, windows) for k, p in enumerate(c.parts)} for c in causes}
    memory = _memory(cap)
    memory_bases = {k: _baseline(p.series, windows) for k, p in enumerate(memory.parts)}
    thread_base = _baseline(thread, windows)
    thread_tick = _tick_spread(thread, windows, thread_base)
    load = _load_part(cap)
    veto = _turbo_veto(load, _baseline(load.series, windows))
    usual = _usual_presents(fr)
    # signals read, yet none with a usual level: no moment can say whether anything moved, its side's either
    unjudged = (_few_quiet(bool(away)) if any(p.series.measured for c in causes for p in c.parts)
                and all(b is None for c in causes for b in bases[c.name].values()) else None)
    hz = fa.refresh_hz(cap)
    period = 1000.0 / hz if hz else None

    # 1 + 2: per-event activity
    acts: list[tuple[LagEvent, tuple[str | None, str, str | None], dict[str, _Hit], set[str], dict[str, str]]] = []
    for ev in targets:
        side = _side(fr, ev, verdict, margin) if not half else (None, "a moment you marked", None)
        a, b = ev.t_start - WINDOW_BEFORE_S, ev.t_end + WINDOW_AFTER_S
        allowed = _allowed(side[0])
        hits: dict[str, _Hit] = {}
        measured: set[str] = set()
        explained: dict[str, str] = {}      # cause -> why its move does not count here (_turbo_veto, _wait_veto)
        # a merged episode's reading judges its longest frozen frame alone, so only a lone frame can rule a wait out
        reading = _hold_reading(thread, thread_base, ev, thread_tick) if _lone_frame(ev) else None
        ev_veto = _wait_veto(veto, reading)
        for c in causes:
            hit, was, why_not = _evaluate(c, bases[c.name], a, b, ev_veto)
            if was:
                measured.add(c.name)
            if hit is not None and c.name in allowed:
                hits[c.name] = hit
            elif why_not and c.name in allowed:
                explained[c.name] = why_not
        acts.append((ev, side, hits, measured, explained))

    # 3: lift test
    n = len(targets)
    summary: dict[str, dict] = {}
    weight: dict[str, float] = {}
    for c in causes:
        a_cnt = sum(1 for _, _, hits, _, _ in acts if c.name in hits)
        # an event where the cause's move had another explanation could not show the cause either way: it leaves the
        # count, as a rubric drops what had no chance to show (it is neither "coincided" nor "did not")
        left = sum(1 for *_, explained in acts if c.name in explained)
        m = n - left
        # so does a quiet window where it moved only that way: counted as quiet, it would lower the baseline share
        judged = [(k, _evaluate(c, bases[c.name], wa, wb, veto)) for k, (wa, wb) in zip(index, windows)]
        judged = [(k, hit is not None) for k, (hit, _, why_not) in judged if hit is not None or not why_not]
        active_b, index_b = [x for _, x in judged], [k for k, _ in judged]
        b = (_expected(active_b, index_b, slides) if active_b and any(v is not None for v in bases[c.name].values())
             else None)
        lift = (a_cnt / m) / max(b, LIFT_B_FLOOR) if b is not None and m else None
        ever = any(c.name in measured for _, _, _, measured, _ in acts)
        label = _label(a_cnt, m, lift, measured=ever)
        blind = _blind(c, bases[c.name], away)
        if blind and label == "contradicts":      # no moment could rise: "only 0 of n" would be false, not evidence
            label = "neutral"
        if c.name == "not_focused" and away and label == "contradicts":   # no moment behind a covered window is ever
            label = "neutral"         # found, so "0 of n came behind another window" cannot show it (rules' cost does)
        w = (3.0 if lift is not None and lift >= LIFT_STRONG else 2.0) if label == "supports" else 1.0
        if c.name in CAPPED_AT_POSSIBLE:
            w = min(w, 1.0)
        weight[c.name] = w / 2.0 if half else w
        summary[c.name] = {"a": a_cnt, "n": m, "share": 0.0, "lift": lift, "label": label, "b": b,
                           "weight": weight[c.name], "time_share": 0.0, "baseline_guard_s": guard,
                           "why": "" if ever else _unjudged_why(c, bases[c.name], bool(away))}
        if left:
            summary[c.name]["left_out"] = left
            summary[c.name]["left_out_why"] = _left_out_why(c)
        if blind:
            summary[c.name]["blind"] = True
        if c.name in CAPPED_AT_POSSIBLE:
            summary[c.name]["cap"] = "possible"

    # 4: explaining away, then the residual when nothing moved
    first_counts: dict[str, int] = {}
    first_time: dict[str, float] = {}
    residual_counts = {"gpu_spike": 0, "game_stall": 0, "game_cpu_spike": 0}
    worked = 0                            # of game_cpu_spike's, the frozen frames the ticks showed worked through
    blame_cache: dict = {}
    stalls: list[tuple[LagEvent, list[str], int, _Hit | None, int]] = []   # game_stall's: its why, line, memory, slides
    for k, (ev, (side, side_line, side_source), hits, measured, explained) in enumerate(acts):
        ranked = sorted(hits.values(), key=lambda h: (-weight[h.cause] * min(h.z, Z_CAP) / Z_MIN,
                                                      CAUSE_ORDER.index(h.cause)))
        why = [side_line] + [h.text for h in ranked]
        signals = {h.cause: {"value": h.value, "normal": h.normal, "z": None if math.isinf(h.z) else h.z}
                   for h in ranked}
        names = [h.cause for h in ranked]
        if not names and half:
            why.append("nothing measured moved at this moment")
        elif not names:
            screen = _screen_hold(fr, ev, usual, period) if side in ("cpu", None) else None
            res, line = _residual(side, side_source, thread, thread_base, ev, measured, screen and screen[1],
                                  thread_tick, covered=bool(away), unjudged=unjudged)
            if screen and line == screen[1]:
                why[0] = screen[0]            # its slowest frame, never "the CPU side was slow" beside a held screen
            if res:
                names = [res]
                residual_counts[res] += 1
                worked += 1 if res == "game_cpu_spike" and line.startswith(WORKED_LINE) else 0
            if explained and line.startswith(NOTHING_MOVED):    # a move ruled out here still moved: never "nothing"
                line = RULED_OUT + line[len(NOTHING_MOVED):]
            why.append(line)
            if res == "game_stall":
                took = _evaluate(memory, memory_bases, ev.t_start - WINDOW_BEFORE_S, ev.t_end + WINDOW_AFTER_S)[0]
                stalls.append((ev, why, len(why) - 1, took, slides[k]))
        for h in ranked:
            blame = _blame_process(h.cause, others, windows, ev, blame_cache)
            if blame:
                ev.detail["process"] = blame.name
                ev.detail["process_role"] = blame.role
                ev.detail["process_pids"] = [pid for pid, _ in blame.rises]
                ev.detail["process_rises"] = [[pid, round(rise, 2)] for pid, rise in blame.rises]
                why.append(blame.line)
                break
        why += [explained[k] for k in sorted(explained)]     # last: rules quote why[1] as a cause's example
        ev.causes = names
        ev.detail["why"] = why
        ev.detail["side"] = side
        ev.detail["side_source"] = side_source
        ev.detail["signals"] = signals
        if names:
            first_counts[names[0]] = first_counts.get(names[0], 0) + 1
            first_time[names[0]] = first_time.get(names[0], 0.0) + max(0.0, ev.t_end - ev.t_start)

    # 5: what the game's memory did at the stalls, said only where it beat chance over them all
    memory_summary, judged = _memory_test(memory, memory_bases, windows, index, [(hit, s) for *_, hit, s in stalls])
    if memory_summary["label"] == "supports":
        for (ev, why, line_at, hit, _), ok in zip(stalls, judged):
            if hit is not None and ok:
                why[line_at] += f"; meanwhile {hit.text}, {MEMORY_TAIL}"
                ev.detail["memory"] = {"value": hit.value, "normal": hit.normal,
                                       "z": None if math.isinf(hit.z) else hit.z}

    total_time = math.fsum(max(0.0, e.t_end - e.t_start) for e in targets) or 1.0
    for name, cnt in residual_counts.items():
        if name == "game_cpu_spike":          # `a` stays the signal's count; these are the residual's own: a thread
            summary[name]["residual"] = cnt   # saturated over 1 s, or working through a long frozen frame
            summary[name]["worked"] = worked
            entry = summary[name]             # the 1 s means could not show the frames worked through: where counting
            if entry["label"] == "contradicts" and _label(entry["a"] + worked, entry["n"], None, True) != "contradicts":
                entry["label"] = "neutral"    # them stops "only 0 of 12", that line would deny what the ticks showed
            continue
        summary[name] = {"a": cnt, "n": n, "share": 0.0, "lift": None, "label": _label(cnt, n, None, True),
                         "b": None, "weight": 1.0, "time_share": 0.0, "baseline_guard_s": guard,
                         "why": "nothing else moved", "residual": cnt}
    summary["game_stall"]["memory"] = memory_summary
    for name, entry in summary.items():
        entry["share"] = first_counts.get(name, 0) / n
        entry["time_share"] = first_time.get(name, 0.0) / total_time
        if half:
            entry["half_weight"] = True
    return summary


def _blind(c: _Cause, bases: dict[int, _Baseline | None], away: list[tuple[float, float]] = ()) -> bool:
    """No moment could have counted although the cause was there: every measured part's quiet level is itself a rise
    from nothing (at its floor or past it), and that level plus the floor is past the most its signal ever read, `away`
    (time behind another window, left out of the baseline too) left out. A game behind another window in most quiet
    seconds has its "behind" signal at the top, 1.0, so a moment behind it cannot stand out. A signal that never moved
    off nothing is no such case: "0 of n coincided" is then true."""
    seen = False
    gone = fa._merge(list(away))
    starts = [a for a, _ in gone]
    for k, p in enumerate(c.parts):
        base = bases.get(k)
        vals = [x for t, x in zip(p.series.t, p.series.v) if x is not None and not fa._in_spans(t, gone, starts)]
        if base is None or not vals:
            continue
        if p.direction < 0 or base.med < p.floor(base.med) or base.med + p.floor(base.med) <= max(vals):
            return False
        seen = True
    return seen


FEW_QUIET = "there was too little quiet time"   # the start of _few_quiet's reason, which rules.py tells apart


def few_quiet(why: Any) -> bool:
    """Whether a summary entry's `why` is _few_quiet's: the signal was read, but had no usual level."""
    return isinstance(why, str) and why.startswith(FEW_QUIET)


def _few_quiet(covered: bool) -> str:
    """Why a signal that was read has no usual level: too little quiet time, the time behind another window left out."""
    return ("there was too little quiet time with the game's window in front to tell its usual level" if covered else
            "there was too little quiet time to tell its usual level")


def _unjudged_why(c: _Cause, bases: dict[int, _Baseline | None], covered: bool) -> str:
    """Why a cause was judged at no moment: too little quiet time when it was read yet no part has a usual level
    (_few_quiet), else what was not measured (why_missing)."""
    if any(p.series.measured for p in c.parts) and all(bases.get(k) is None for k in range(len(c.parts))):
        return _few_quiet(covered)
    return c.why_missing


def _label(a: int, n: int, lift: float | None, measured: bool) -> str:
    if not measured:
        return "not_measured"
    if n < LIFT_MIN_EVENTS:
        return "too_few_events"
    if a >= LIFT_MIN_A and a / n >= LIFT_MIN_SHARE and (lift is None or lift >= LIFT_MIN):
        return "supports"
    if n >= CONTRA_MIN_EVENTS and a / n <= CONTRA_MAX_SHARE:
        return "contradicts"
    return "neutral"


def _usual_presents(fr: dict[str, list]) -> tuple[float, float] | None:
    """(the median ms between the game's own presents, the share of them Windows never showed) over the chain, or
    None without frame times. Time behind another window (frames.HIDDEN) is left out: Windows shows almost none of a
    covered window's frames, which says nothing about how it shows them in front."""
    fm, shown, hid = fr.get(F.FRAME_MS) or [], fr.get(F.DISPLAYED) or [], fr.get(fa.HIDDEN) or []
    rows = [i for i in range(len(fr.get(F.T) or [])) if fa._is_app(fr, i) and fa._at(hid, i) is not True]
    ms = [float(fm[i]) for i in rows if fa._pos(fa._at(fm, i))]
    if not ms:
        return None
    known = [fa._at(shown, i) for i in rows if fa._at(shown, i) in (0, 1)]
    return st.median(ms), (sum(1 for x in known if x == 0) / len(known) if known else 0.0)


def _screen_hold(fr: dict[str, list], ev: LagEvent, usual: tuple[float, float] | None,
                 period_ms: float | None = None) -> tuple[str, str] | None:
    """(a side line, why the screen, not the game, held still at a stutter), else None: the game kept presenting
    through it (at least
    SCREEN_KEPT of the frames its usual rate gives), and Windows left at least SCREEN_MIN_UNSHOWN of them, a share
    SCREEN_UNSHOWN over its usual one, off the screen, SCREEN_MIN_PASSED of them with a whole refresh (period_ms, else
    the usual frame time) before the game's next present. A frame replaced sooner is dropped by design, as the burst a
    game catches up with after a stall of its own is."""
    if ev.kind != "stutter" or usual is None or usual[0] <= 0:
        return None
    span_ms = (ev.t_end - ev.t_start) * 1000.0
    if not span_ms > 0:
        return None
    t, shown = fr.get(F.T) or [], fr.get(F.DISPLAYED) or []
    lo, hi = bisect.bisect_left(t, ev.t_start), bisect.bisect_right(t, ev.t_end)
    rows = [i for i in range(lo, hi) if fa._is_app(fr, i)]
    known = [i for i in rows if fa._at(shown, i) in (0, 1)]
    unshown = [i for i in known if fa._at(shown, i) == 0]
    expected = span_ms / usual[0]
    if (not known or len(rows) < SCREEN_KEPT * expected or len(unshown) < SCREEN_MIN_UNSHOWN
            or len(unshown) / len(known) < usual[1] + SCREEN_UNSHOWN):
        return None
    refresh = period_ms if period_ms and period_ms > 0 else usual[0]
    passed = 0
    for i in unshown:
        j = next((k for k in range(i + 1, min(len(t), i + 64)) if fa._is_app(fr, k)), None)   # the game's next frame
        ti, tj = fa._bounded(t[i]), (fa._bounded(t[j]) if j is not None else None)
        if ti is not None and tj is not None and (tj - ti) * 1000.0 >= 0.95 * refresh:   # 5 %: present jitter
            passed += 1
    if passed < SCREEN_MIN_PASSED:
        return None
    rate = min(100, round(100 * len(rows) / expected))
    fm = fr.get(F.FRAME_MS) or []
    slow = max((float(fm[i]) for i in rows if fa._pos(fa._at(fm, i))), default=None)
    worst = _worst_hold(ev)
    hold = worst[0] if worst else span_ms
    side = (f"the slowest frame the game presented in it took {slow:.0f} ms, where the screen held one for {hold:.0f} ms"
            if slow is not None else f"the screen held one frame for {hold:.0f} ms")
    shown_n = len(known) - len(unshown)
    return side, (f"nothing else moved: the game kept presenting through it ({len(rows)} frames in {span_ms:.0f} ms, "
                  f"about {rate}% of its usual rate), but Windows showed {f'only {shown_n}' if shown_n else 'none'} of "
                  "them: the screen held, not the game, so Windows or the display kept its frames back")


def _work_during(thread: _Series, med: float, a: float, b: float) -> tuple[float, float] | None:
    """(the ms of CPU the busiest game thread ran over its usual level in the ticks that overlap [a, b], the sum of
    those ticks' squared lengths in s^2), or None with no reading there. A reading is that thread's share of the tick
    before it (capture/sysmon: the delta since the previous tick), so a 150 ms hitch shows whole in the one or two
    ticks that hold it, where a 1 s mean dilutes it to a few points (WT 3.5)."""
    extra = sq = covered = 0.0
    prev = None
    for t, v in zip(thread.t, thread.v):
        lo = prev if prev is not None else t - BASE_STRIDE_S
        prev = t
        if v is None or t <= a or lo >= b or t <= lo:
            continue
        extra += (v - med) / 100.0 * (t - lo) * 1000.0
        sq += (t - lo) ** 2
        covered += min(t, b) - max(lo, a)
    # a missing tick inside the frame would hide its work, and the ticks around it would read as waiting
    return (extra, sq) if sq > 0 and covered >= 0.99 * (b - a) else None


def _worst_hold(ev: LagEvent) -> tuple[float, float] | None:
    """(ms, the time it ended) of a stutter's longest frozen frame (events._stutters' worst), else None: an FPS drop
    holds no frame, and a stutter built without that detail says nothing of one."""
    ms, t = ev.detail.get("worst_ms"), ev.detail.get("worst_t")
    if ev.kind != "stutter" or isinstance(ms, bool) or isinstance(t, bool):
        return None
    if isinstance(ms, (int, float)) and isinstance(t, (int, float)) and math.isfinite(ms) and math.isfinite(t) and ms > 0:
        return float(ms), float(t)
    return None


def _more_or_less(ms: float) -> str:
    if round(abs(ms)) == 0:
        return "no more than usual"
    return f"{abs(ms):.0f} ms {'more' if ms > 0 else 'less'} than usual"


@dataclass(frozen=True)
class _Hold:
    """What the busiest game thread's ticks say of a stutter's longest frozen frame (_hold_reading)."""

    outcome: str          # "worked" (through it), "waited", or "unknown": in between, by less than readings vary
    hold: float           # the frame's ms
    extra: float          # the thread's ms over its usual level in the ticks that hold it
    busy: float           # what working through it would add, in ms
    idle: float           # what waiting would take away, in ms

    @property
    def ran(self) -> str:
        return f"in a frame held {self.hold:.0f} ms the game's busiest thread ran {_more_or_less(self.extra)}"

    @property
    def work(self) -> str:
        return f"working through it ({self.busy:.0f} ms more)"

    @property
    def wait(self) -> str:
        return f"waiting ({self.idle:.0f} ms less)" if round(self.idle) else "waiting (no change)"


def _hold_reading(thread: _Series, base: _Baseline | None, ev: LagEvent, tick: float | None) -> _Hold | None:
    """A stutter's longest frozen frame judged between the busiest thread working through it, about (1 - its usual
    share) of the frame in extra CPU time, and waiting, about minus its usual share: at their midpoint, where the noise
    of those ticks' readings cannot carry one answer past it. None where it cannot be judged: no frozen frame (an FPS
    drop), no usual level, a tick missing inside it, or a frame too short for that noise. `tick` is one reading's quiet
    spread (_tick_spread). One tick's spread is the larger of two guesses, since on the owner's end-to-end captures
    (2026-11-09 and -11) each fell short of the real spread of 160 ms sums on some: twice the 1 s means' (independent
    ticks, four to a second; 6.3 against 9.6 ms on one) and the quiet ticks' own (31 against 43 ms on another); the
    larger came within 15 % on all ten. 1 % of a CPU for 1 s is 10 ms."""
    worst = _worst_hold(ev)
    if base is None:
        return None
    work = _work_during(thread, base.med, worst[1] - worst[0] / 1000.0, worst[1]) if worst else None
    if worst and work is not None:
        hold, (extra, sq) = worst[0], work
        noise = 10.0 * max(2.0 * base.scale, tick or 0.0) * math.sqrt(sq)
        share = base.med / 100.0
        bar = max(BUSY_Z * noise, THREAD_EXTRA_MS)
        busy, idle = hold * (1.0 - share), hold * share       # what working through it and waiting would add
        if 0.5 * hold >= bar:
            if extra >= hold * (0.5 - share) and extra >= bar:
                return _Hold("worked", hold, extra, busy, idle)
            if extra < hold * (0.5 - share):
                return _Hold("waited", hold, extra, busy, idle)
            # nearer working through it, but not by more than its readings vary: neither answer was measured
            return _Hold("unknown", hold, extra, busy, idle)
    return None


def _residual(side: str | None, source: str | None, thread: _Series, base: _Baseline | None, ev: LagEvent,
              measured: set[str], screen: str | None = None, tick: float | None = None,
              covered: bool = False, unjudged: str | None = None) -> tuple[str | None, str]:
    """When no signal moved: the GPU's own work (GPU side), no cause of the game's when the screen held while the game
    kept presenting (`screen`, _screen_hold's reason), the game's own work (its busiest thread saturated, or working
    through a long frozen frame) or the game waiting on itself. Never a guess when the system was not measured, and the
    GPU is called idle only when the event's own frames showed it (A3). `tick` is one reading's quiet spread
    (_tick_spread)."""
    if (side == "gpu" or side == "mixed") and unjudged:    # no signal had a usual level: "nothing else moved" unknown
        return None, f"the GPU side was slow, but {unjudged}, so the cause is unknown"
    if side == "gpu" or side == "mixed":
        return "gpu_spike", "nothing else moved: the GPU's own work took long"
    if screen:
        return None, screen
    if base is None and thread.measured:            # read, but never in enough quiet time (`covered`: the time behind
        return None, f"the game's CPU use was read, but {_few_quiet(covered)}, so the cause is unknown"   # left out)
    if "game_cpu_spike" not in measured or base is None:
        return None, "the game's CPU use was not measured at this moment, so the cause is unknown"
    a, b = ev.t_start - WINDOW_BEFORE_S, ev.t_end + WINDOW_AFTER_S
    level = thread.peak(a, b, +1)
    if level is not None and level >= 100.0 * THREAD_BUSY:
        return "game_cpu_spike", (f"nothing else moved, and the game's busiest thread was saturated "
                                  f"({level:.0f}% of a CPU): the game's own work")
    gpu_idle = side == "cpu" and source == "frames"          # only the event's own frames can show it (A3)
    gpu = " and the GPU was idle" if gpu_idle else "; the GPU's share of it is unknown"
    h = _hold_reading(thread, base, ev, tick)       # a long frozen frame: working through it, waiting, or in between
    if h is not None:
        ran, work, wait = h.ran, h.work, h.wait
        if h.outcome == "worked":
            return "game_cpu_spike", f"nothing else moved, and {ran}, nearer {work} than {wait}: the game's own work"
        if h.outcome == "waited":
            where = "the GPU was idle" if gpu_idle else "the GPU's share of it is unknown"
            return "game_stall", (f"nothing else moved: {ran}, nearer {wait} than {work}; {where}, so the game "
                                  "waited on itself")
        return None, f"nothing else moved: {ran}, nearer {work} than {wait} but within what its readings vary " \
                     "by, so whether the game worked or waited is unknown"
    shown = f"{level:.0f}%" if level is not None else "unknown"
    return "game_stall", (f"nothing else moved: the busiest game thread was not busy ({shown} of a CPU, "
                          f"normally {base.med:.0f}%){gpu}, so the game waited on itself")


@dataclass
class _Blame:
    """The program that rose most at one event (A5, A10)."""

    name: str
    role: str                         # "background", or "game_helper": a child process of the game
    rises: list[tuple[int, float]]    # (pid, rise) of its processes that rose past the floor, biggest first
    line: str                         # the why-line, with numbers


def _blame_process(cause: str, others: _Others, windows: list[tuple[float, float]], ev: LagEvent,
                   cache: dict) -> _Blame | None:
    """For the background_* causes, the program (its processes of one exe name together) whose CPU / I/O / GPU
    rose most during the event, and the processes that rose. A rise under the cause's own floor names nobody
    (A5), lag-doctor's own processes are never named, and the game's own child processes are named as such,
    apart from other programs of the same name (A10)."""
    col = BLAME_COLUMNS.get(cause)
    if col is None:
        return None
    floor = {"cpu": BLAME_CPU_RISE_PCT, "io": OTHERS_DISK_BPS, "gpu": OTHERS_GPU_PCT}[col]

    def normal_of(key: Any, series: _Series) -> float:
        if key not in cache:
            base = _baseline(series, windows)
            cache[key] = base.med if base is not None else 0.0
        return cache[key]

    a, b = ev.t_start - WINDOW_BEFORE_S, ev.t_end + WINDOW_AFTER_S
    best = None
    for role, groups in (("background", others.by_name), ("game_helper", others.helpers)):
        for name, series in groups.items():
            x = series[col].peak(a, b, +1)
            if x is None:
                continue
            normal = normal_of(("name", role, name, col), series[col])
            if x - normal >= floor and (best is None or x - normal > best[0]):
                best = (x - normal, role, name, x, normal)
    if best is None:
        return None
    _, role, name, x, normal = best
    rises = []
    for key, series in others.per.items():
        if key[1] != name or others.roles.get(key) != role:
            continue
        top = series[col].listed_max(a, b)
        rise = top - normal_of(("pid",) + key + (col,), series[col]) if top is not None else None
        if rise is not None and rise >= floor:
            rises.append((key[0], rise))
    rises.sort(key=lambda r: (-r[1], r[0]))
    fmt = _mbps if col == "io" else _pct
    unit = "" if col == "io" else (" of a CPU" if col == "cpu" else " of a GPU engine")
    many = f" ({len(rises)} processes)" if len(rises) > 1 else ""
    where = " (its busiest engine on any adapter)" if col == "gpu" and others.gpu_any_adapter else ""
    who = "the program that rose the most" if role == "background" else "a helper process of the game rose the most"
    return _Blame(name, role, rises[:BLAME_MAX_PIDS],
                  f"{who}: {name}{many} reached {fmt(x)}{unit}{where}, against {fmt(normal)} normally")
