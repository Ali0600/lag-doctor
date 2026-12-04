"""capture/sysmon.py: the 4 Hz system sampler.

Pure per-tick math on literal sample points; the real collector loop on fake sources (failures, focus,
children); and one live run against a spinning child process with a spinning grandchild.
"""
from __future__ import annotations

import os
import statistics
import subprocess
import sys
import time

import psutil
import pytest

from lagdoctor import clock
from lagdoctor.analysis import attribute
from lagdoctor.capture import sysmon
from lagdoctor.capture import target as tgt
from lagdoctor.capture.sysmon import GpuSample, ProcessRates, SystemSampler
from lagdoctor.model import S
from lagdoctor.winapi import folders as winfolders
from lagdoctor.winapi import ntquery, pdh
from lagdoctor.winapi.ntquery import ProcInfo, ThreadInfo
from lagdoctor.winapi.pdh import PdhError, PdhQuery
from tests import capabilities

NV, INTEL = "0x00000000_0x00010f83", "0x00000000_0x00010c49"
MIB = 1 << 20
BASE_PYTHON = getattr(sys, "_base_executable", sys.executable)


def eng(pid, luid_low, eng_no, typ):
    return f"pid_{pid}_luid_0x00000000_0x{luid_low:08X}_phys_0_eng_{eng_no}_engtype_{typ}"


# ---------------------------------------------------------------- CPU ---

def test_cpu_busy_is_user_plus_privileged_per_logical_cpu_only():
    user = {"0,0": 60.0, "0,1": 5.0, "0,2": None, "_Total": 0.0, "0,_Total": 0.0}
    priv = {"0,0": 30.0, "0,1": 5.0, "0,2": 3.0, "_Total": 0.0, "0,_Total": 0.0}
    busy = sysmon.cpu_busy(user, priv)
    assert busy == {"0,0": 90.0, "0,1": 10.0}
    assert sysmon.cpu_load_columns([busy]) == {S.CPU_TOTAL_PCT: 50.0, S.CPU_MAX_CORE_PCT: 90.0}
    assert sysmon.cpu_busy({}, {}) is None


def test_cpu_load_is_the_1s_mean_per_cpu_then_across_cpus():
    window = [{"0,0": 100.0, "0,1": 0.0}, {"0,0": 50.0, "0,1": 50.0}, None,
              {"0,0": 100.0, "0,1": 10.0}, {"0,0": 90.0, "0,1": 20.0}]
    got = sysmon.cpu_load_columns(window)
    assert got[S.CPU_MAX_CORE_PCT] == pytest.approx(85.0)
    assert got[S.CPU_TOTAL_PCT] == pytest.approx((85.0 + 20.0) / 2)
    assert sysmon.cpu_load_columns([{"0,0": 106.25}])[S.CPU_MAX_CORE_PCT] == 100.0     # one tick of overshoot
    assert sysmon.cpu_load_columns([None, None]) == {S.CPU_TOTAL_PCT: None, S.CPU_MAX_CORE_PCT: None}


def test_cpu_state_columns_take_the_total_the_lowest_zone_and_the_busiest_cpu():
    got = sysmon.cpu_state_columns(
        perf={"0,0": 40.0, "_Total": 64.9}, limit={"_Total": 100.0},
        passive={"\\_TZ.THRM": 100.0, "\\_TZ.CPUZ": 85.0, "\\_TZ.X": None},
        dpc={"0,0": 24.5, "0,1": 1.0, "_Total": 30.0}, isr={"0,0": 6.1, "0,3": 7.0, "_Total": 0.8})
    assert got == {S.CPU_PERF_PCT: 64.9, S.CPU_PERF_LIMIT_PCT: 100.0, S.THERMAL_LIMIT_PCT: 85.0,
                   S.DPC_PCT: 24.5, S.INTERRUPT_PCT: 7.0}
    empty = sysmon.cpu_state_columns({}, {}, {}, {}, {})
    assert all(v is None for v in empty.values())


# ---------------------------------------------------------------- the processor's power ---

def power(read):
    return sysmon.cpu_power_columns(read)[S.CPU_POWER_W]


def test_the_processors_power_is_each_packages_meter_in_watts_and_no_other_meter():
    # This laptop's instances (2026-12-03), in mW: the package holds the cores (PP0) and the graphics (PP1), and _Total
    # adds every meter up, so any of them besides the package would count twice. _Total is given a value here although
    # it read 0 on this laptop: a sum that took it in would show.
    laptop = {"RAPL_Package0_PKG": 27_100.0, "RAPL_Package0_PP0": 17_700.0, "RAPL_Package0_PP1": 95.6,
              "RAPL_Package0_DRAM": 4_000.0, "_Total": 48_895.6}
    assert power(laptop) == pytest.approx(27.1)
    # two sockets add up, whatever their number and case
    assert power({"RAPL_Package0_PKG": 40_000.0, "rapl_package1_pkg": 35_500.0, "RAPL_Package1_PP0": 20_000.0}) == (
        pytest.approx(75.5))
    assert power({"RAPL_Package12_Pkg": 9_000.0}) == pytest.approx(9.0)
    # a name that only looks like one is no package
    for other in ("RAPL_Package_PKG", "RAPL_Package0_PKG_old", "x_RAPL_Package0_PKG", "RAPL_PackageA_PKG"):
        assert power({other: 9_000.0, "RAPL_Package0_PKG": 1_000.0}) == pytest.approx(1.0), other


@pytest.mark.parametrize("read", [
    {}, {"": 1.0}, {"_Total": 30_000.0}, {"RAPL_Package0_PP0": 20_000.0, "RAPL_Package0_DRAM": 1.0},  # no package
    {"RAPL_Package0_PKG": 0.0},                       # a meter that was not read (as DRAM reads here)
    {"RAPL_Package0_PKG": -500.0},
    {"RAPL_Package0_PKG": None},                      # the item failed
    {"RAPL_Package0_PKG": 30_000.0, "RAPL_Package1_PKG": None},     # one of two failed: never half the chip's
    {"RAPL_Package0_PKG": 1_000_000.0},              # 1 kW: corrupt
    {"RAPL_Package0_PKG": float("nan")}, {"RAPL_Package0_PKG": float("inf")},
], ids=["empty", "no-instance", "total-only", "parts-only", "zero", "negative", "failed", "one-failed", "1kW", "nan",
        "inf"])
def test_a_processor_power_that_was_not_read_is_none_never_0(read):
    assert power(read) is None


def test_the_processors_power_bound_is_just_under_1_kw():
    assert power({"RAPL_Package0_PKG": 999_999.0}) == pytest.approx(999.999)
    assert power({"RAPL_Package0_PKG": 0.001}) == pytest.approx(0.000001)
    assert sysmon.CPU_MAX_W == attribute.CPU_MAX_W           # the analysis bounds the column the same


# ---------------------------------------------------------------- memory and disk ---

def test_memory_columns():
    got = sysmon.memory_columns({"": 14000.0}, {"": 34.5e9}, {"": 40.0e9}, {"": 20.8})
    assert got == {S.RAM_AVAIL_MB: 14000.0, S.COMMIT_PCT: pytest.approx(86.25), S.HARD_FAULTS_PS: 20.8}
    assert sysmon.memory_columns({}, {"": 1.0}, {"": 0.0}, {})[S.COMMIT_PCT] is None
    assert all(v is None for v in sysmon.memory_columns({}, {}, {}, {}).values())


def test_disk_columns_follow_the_busiest_physical_disk():
    got = sysmon.disk_columns(
        idle={"0 C:": 92.4, "1 E:": 99.0, "_Total": 10.0},
        sec_read={"0 C:": 0.002, "1 E:": 0.050, "_Total": 0.026},
        read_bps={"0 C:": 1e6, "1 E:": 0.0, "_Total": 1e6},
        queue={"0 C:": 2.0, "1 E:": 0.0, "_Total": 2.0})
    assert got[S.DISK_BUSY_PCT] == pytest.approx(7.6)
    assert got[S.DISK_READ_MS] == pytest.approx(2.0)          # the busiest disk's latency, not the slowest's
    assert got[S.DISK_QUEUE] == 2.0 and got[S.DISK_READ_BPS] == 1e6


def test_disk_reads_are_every_disk_together_and_named_so():
    # disk_read_bps is _Total, every physical disk together (the busy and latency columns follow the busiest disk),
    # and its label said "busiest disk"
    from lagdoctor.report import labels
    got = sysmon.disk_columns(idle={"0 C:": 40.0, "1 E:": 95.0, "_Total": 67.5}, sec_read={"0 C:": 0.004},
                              read_bps={"0 C:": 3e6, "1 E:": 1e6, "_Total": 4e6}, queue={"0 C:": 1.0})
    assert got[S.DISK_BUSY_PCT] == pytest.approx(60.0) and got[S.DISK_READ_MS] == pytest.approx(4.0)
    assert got[S.DISK_READ_BPS] == 4e6                                       # C: alone read 3e6
    assert labels.column_text(S.DISK_BUSY_PCT) == "busiest disk (%)"
    assert labels.column_text(S.DISK_READ_BPS) == "disk reads, all disks (B/s)"


def test_an_idle_disk_reading_above_100_is_0_busy():
    assert sysmon.disk_columns({"1 E:": 100.3}, {}, {}, {})[S.DISK_BUSY_PCT] == 0.0
    assert sysmon.disk_columns({}, {}, {"_Total": 5.0}, {}) == {
        S.DISK_BUSY_PCT: None, S.DISK_READ_BPS: 5.0, S.DISK_READ_MS: None, S.DISK_QUEUE: None}


# ---------------------------------------------------------------- GPU ---

def test_gpu_sample_sums_an_engine_over_processes_and_takes_the_busiest_engine():
    s = sysmon.gpu_sample({
        eng(10, 0x10F83, 0, "3D"): 60.0, eng(20, 0x10F83, 0, "3D"): 50.0,     # one engine, two processes
        eng(10, 0x10F83, 3, "Copy"): 5.0, eng(10, 0x10F83, 4, "Copy"): 7.0,  # the game's two Copy engines
        eng(20, 0x10F83, 3, "Copy"): 1.0,
        eng(30, 0x10C49, 0, "3D"): 11.0, eng(40, 0x10C49, 0, "3D"): None, "not an engine": 99.0,
    }, game_pid=10)
    assert s.game == {(NV, "3D"): 60.0, (NV, "Copy"): 7.0}
    assert s.total == {(NV, "3D"): 110.0, (NV, "Copy"): 7.0, (INTEL, "3D"): 11.0}
    assert s.other == {(NV, "3D"): 50.0, (NV, "Copy"): 1.0, (INTEL, "3D"): 11.0}
    assert s.per_pid == {10: 60.0, 20: 50.0, 30: 11.0}
    assert s.per_pid_adapter == {(10, NV): 60.0, (20, NV): 50.0, (30, INTEL): 11.0}
    assert sysmon.gpu_sample({}, 10) is None


def _on(pid_values: dict[tuple[int, str], float]) -> GpuSample:
    return GpuSample({}, {}, {}, {}, pid_values)


@pytest.mark.parametrize("samples, expected", [
    ([400.0, 0.0, 0.0, 0.0], 100.0),         # unclamped samples, then the mean (one clamped sample would give 25)
    ([3652.0, 0.0, 0.0, 0.0], 100.0),        # only the mean is clamped (WT verify log 13)
    ([40.0, 20.0, None], 30.0),              # a failed read is left out, not counted as 0
    ([99.6, 100.4], 100.0),
    ([0.0, 0.0], 0.0),                       # an engine there that idled: 0, which is measured
])
def test_gpu_on_the_games_adapter_is_averaged_like_game_gpu_pct(samples, expected):
    window = [None if v is None else _on({(7, NV): v}) for v in samples]
    assert sysmon.pid_gpu_pct_on(window, 7, NV) == pytest.approx(expected)


def test_gpu_on_the_games_adapter_is_none_when_nothing_there_was_measured():
    window = [_on({(7, INTEL): 80.0}), _on({(7, INTEL): 60.0})]
    assert sysmon.pid_gpu_pct_on(window, 7, NV) is None           # it only uses the other GPU
    assert sysmon.pid_gpu_pct_on(window, 7, INTEL) == pytest.approx(70.0)
    assert sysmon.pid_gpu_pct_on(window, 7, None) is None         # the game's adapter is not known
    assert sysmon.pid_gpu_pct_on([None, None], 7, NV) is None
    # an engine there in part of the window: the absent samples count as idle, as game_gpu_pct counts them
    assert sysmon.pid_gpu_pct_on([_on({(7, NV): 40.0}), _on({})], 7, NV) == pytest.approx(20.0)


def _gs(game=0.0, total=None, other=0.0, typ="3D", luid=NV):
    return GpuSample({(luid, typ): game}, {(luid, typ): game if total is None else total},
                     {(luid, typ): other}, {})


def test_gpu_columns_average_unclamped_samples_then_clamp():
    burst = [_gs(300.0), _gs(0.0), _gs(0.0), _gs(0.0)]
    assert sysmon.gpu_engine_columns(burst, NV) == {S.GAME_GPU_PCT: 75.0, S.GPU_PCT: 75.0, S.GPU_OTHER_PCT: 0.0}
    huge = [_gs(3652.0, other=500.0), _gs(0.0), _gs(0.0), _gs(0.0)]
    assert sysmon.gpu_engine_columns(huge, NV) == {S.GAME_GPU_PCT: 100.0, S.GPU_PCT: 100.0, S.GPU_OTHER_PCT: 100.0}


def test_gpu_columns_skip_failed_samples_and_need_an_adapter():
    got = sysmon.gpu_engine_columns([None, _gs(40.0), _gs(20.0), None], NV)
    assert got[S.GAME_GPU_PCT] == pytest.approx(30.0)
    assert all(v is None for v in sysmon.gpu_engine_columns([_gs(40.0)], None).values())
    assert all(v is None for v in sysmon.gpu_engine_columns([None, None], NV).values())
    assert all(v is None for v in sysmon.gpu_engine_columns([_gs(40.0, luid=INTEL)], NV).values())


def test_gpu_columns_use_the_games_busiest_engine_type():
    s = GpuSample({(NV, "3D"): 20.0, (NV, "VideoDecode"): 60.0},
                  {(NV, "3D"): 95.0, (NV, "VideoDecode"): 70.0},
                  {(NV, "3D"): 75.0, (NV, "VideoDecode"): 10.0}, {})
    assert sysmon.gpu_engine_columns([s], NV) == {S.GAME_GPU_PCT: 60.0, S.GPU_PCT: 70.0, S.GPU_OTHER_PCT: 10.0}


def test_choose_adapter():
    assert sysmon.choose_adapter({NV: 10.0, INTEL: 3.0}, INTEL, []) == NV
    assert sysmon.choose_adapter({NV: 0.0}, INTEL, []) == INTEL
    assert sysmon.choose_adapter({}, None, [_gs(0.0, luid=INTEL), None]) == INTEL
    two = GpuSample({(NV, "3D"): 0.0, (INTEL, "3D"): 0.0}, {}, {}, {})
    assert sysmon.choose_adapter({}, None, [two]) is None


def test_gpu_memory_columns():
    ded = {"luid_0x00000000_0x00010F83_phys_0": 4096.0 * MIB, "luid_0x00000000_0x00010C49_phys_0": 1.0 * MIB}
    pded = {"pid_10_luid_0x00000000_0x00010F83_phys_0": 3072.0 * MIB,
            "pid_20_luid_0x00000000_0x00010F83_phys_0": 100.0 * MIB,
            "pid_10_luid_0x00000000_0x00010C49_phys_0": 9.0 * MIB}
    pshared = {"pid_10_luid_0x00000000_0x00010F83_phys_0": 200.0 * MIB}
    assert sysmon.gpu_memory_columns(ded, pded, pshared, 10, NV) == {
        S.VRAM_USED_MB: 4096.0, S.GAME_VRAM_MB: 3072.0, S.GAME_SHARED_MB: 200.0}
    absent = sysmon.gpu_memory_columns(ded, {"pid_20_luid_0x00000000_0x00010F83_phys_0": 1.0}, {}, 10, NV)
    assert absent == {S.VRAM_USED_MB: 4096.0, S.GAME_VRAM_MB: 0.0, S.GAME_SHARED_MB: None}
    failed_item = sysmon.gpu_memory_columns(ded, {"pid_10_luid_0x00000000_0x00010F83_phys_0": None}, {}, 10, NV)
    assert failed_item[S.GAME_VRAM_MB] is None
    assert all(v is None for v in sysmon.gpu_memory_columns(ded, pded, pshared, 10, None).values())


# ---------------------------------------------------------------- processes ---

DT_NS = 250_000_000            # one 250 ms tick
TICK_100NS = 2_500_000


def p(pid, total=0, ppid=4, create=None, threads=None, faults=0, rb=0, wb=0, rops=0, wops=0, ws=0, priv=0,
      name="x.exe", session=1, wsp=None):
    return ProcInfo(pid, ppid, 1000 + pid if create is None else create, name, session, total, 0, ws, priv, faults,
                    rb, wb, 0, rops, wops, 0, len(threads or []), threads, wsp)


def th(tid, create, total):
    return ThreadInfo(tid, create, total, 0, 8, 2)


def test_game_rates_threads_clamped_new_threads_counted_whole():
    r = ProcessRates(100, 1100)
    before = {0: p(0, 0, ppid=0), 100: p(100, 0, threads=[th(1, 5, 0), th(2, 6, 1_000_000)]),
              104: p(104, 0, ppid=100), 200: p(200, 10_000_000, create=1)}
    cols, others = r.update(before, 10 * DT_NS)
    assert others is None and cols[S.GAME_CPU_PCT] is None          # first snapshot: only a baseline
    assert cols[S.GAME_THREADS] == 2
    after = {0: p(0, 40_000_000, ppid=0),
             100: p(100, TICK_100NS, threads=[th(1, 5, 3_125_000), th(3, 8, 1_000_000)],
                    faults=500, rb=1_000_000, wb=250_000, rops=10, wops=15, ws=512 * MIB, priv=256 * MIB),
             104: p(104, TICK_100NS, ppid=100),
             200: p(200, 1_000_000, create=2)}                          # PID 200 reused by a new process
    cols, others = r.update(after, 11 * DT_NS)
    assert cols[S.GAME_CPU_PCT] == pytest.approx(100.0)                # the target only: not +100 for its child
    assert cols[S.GAME_TOP_THREAD_ID] == 1 and cols[S.GAME_TOP_THREAD_PCT] == 100.0   # 125 % clamped
    assert cols[S.GAME_PAGE_FAULTS_PS] == pytest.approx(2000.0)
    assert cols[S.GAME_IO_READ_BPS] == pytest.approx(4e6) and cols[S.GAME_IO_WRITE_BPS] == pytest.approx(1e6)
    assert cols[S.GAME_IO_OPS_PS] == pytest.approx(100.0)
    assert (cols[S.GAME_WS_MB], cols[S.GAME_PRIVATE_MB], cols[S.GAME_THREADS]) == (512.0, 256.0, 2)
    by_pid = {o[0]: o for o in others}
    assert 100 not in by_pid and 0 not in by_pid                       # the game itself, and idle time
    assert by_pid[104][2] == pytest.approx(100.0)                      # the child counts as another process
    assert by_pid[200][2] == pytest.approx(40.0)                       # the new PID-200 process, from zero


def test_a_reused_thread_id_is_a_new_thread():
    r = ProcessRates(100, 1100)
    r.update({100: p(100, 0, threads=[th(1, 5, 0), th(2, 6, 4_000_000)])}, 0)
    cols, _ = r.update({100: p(100, 0, threads=[th(1, 5, 250_000), th(2, 7, 1_500_000)])}, DT_NS)
    assert cols[S.GAME_TOP_THREAD_ID] == 2 and cols[S.GAME_TOP_THREAD_PCT] == pytest.approx(60.0)


def test_the_lead_thread_is_read_at_its_own_share_when_several_threads_are_as_busy():
    # Four threads each charged 12 of the 16 clock ticks of every 250 ms (75 %), in turns: the one whose turn it is 15,
    # the other three 11. Each tick's busiest thread then reads 93.75 %, though no thread runs over 75 %, and the
    # bound took that for one thread maxing out a CPU; the lead thread, picked on the ticks before, reads 75 %.
    tick = 156_250                                       # 15.625 ms in 100 ns units
    r = ProcessRates(100, 1100)
    totals = [0, 0, 0, 0]
    top, lead = [], []
    for k in range(13):
        if k:
            for i in range(4):
                totals[i] += (15 if k % 4 == i else 11) * tick
        cols, _ = r.update({100: p(100, sum(totals), threads=[th(1 + i, 5 + i, totals[i]) for i in range(4)])},
                           k * DT_NS)
        if k:
            top.append(cols[S.GAME_TOP_THREAD_PCT])
            lead.append(cols[S.GAME_LEAD_THREAD_PCT])
    assert top == [93.75] * 12                           # the per-tick column stays as it was, for lag events
    assert lead[0] is None                               # nothing to pick on yet
    assert statistics.mean(lead[4:12]) == 75.0           # two whole turns once 1 s of history is in
    # a failed snapshot starts the history over
    r.update(None, 13 * DT_NS)
    r.update({100: p(100, sum(totals), threads=[th(1 + i, 5 + i, totals[i]) for i in range(4)])}, 14 * DT_NS)
    totals = [t + 12 * tick for t in totals]
    cols, _ = r.update({100: p(100, sum(totals), threads=[th(1 + i, 5 + i, totals[i]) for i in range(4)])}, 15 * DT_NS)
    assert cols[S.GAME_LEAD_THREAD_PCT] is None and cols[S.GAME_TOP_THREAD_PCT] == 75.0


def test_the_lead_is_the_thread_busiest_over_the_second_before_and_moves_on_when_it_ends():
    # The busy thread (87.5 %) has the higher id, and the other one spikes to 100 % for one tick: the lead stays on the
    # busy thread through the spike (each tick's busiest does not), and moves to the one left, never a KeyError, when
    # the busy thread ends. Unreadable threads start the history over.
    tick = 156_250

    def snap(threads):
        return {100: p(100, sum(t[2] for t in threads), threads=[th(tid, ct, tot) for tid, ct, tot in threads])}

    r = ProcessRates(100, 1100)
    busy = other = 0
    lead, top = [], []
    for k in range(10):
        if k:
            busy += 14 * tick                          # 87.5 %
            other += (16 if k == 7 else 2) * tick      # 12.5 %, one tick at 100 %
        cols, _ = r.update(snap([(9, 50, busy), (2, 60, other)]), k * DT_NS)
        if k:
            lead.append(cols[S.GAME_LEAD_THREAD_PCT])
            top.append(cols[S.GAME_TOP_THREAD_PCT])
    assert lead == [None] + [87.5] * 8                 # the busy thread at every tick once one tick of history is in
    assert top[6] == 100.0                             # the spike is that tick's busiest
    other += 2 * tick
    cols, _ = r.update(snap([(2, 60, other)]), 10 * DT_NS)      # the busy thread has ended
    assert cols[S.GAME_LEAD_THREAD_PCT] == 12.5
    r.update({100: p(100, other, threads=None)}, 11 * DT_NS)     # its threads could not be read this tick
    r.update(snap([(2, 60, other + 2 * tick)]), 12 * DT_NS)      # a baseline for the threads again
    cols, _ = r.update(snap([(2, 60, other + 4 * tick)]), 13 * DT_NS)
    assert cols[S.GAME_TOP_THREAD_PCT] == 12.5 and cols[S.GAME_LEAD_THREAD_PCT] is None   # no history yet


def test_a_gone_or_replaced_game_has_no_game_columns():
    r = ProcessRates(100, 1100)
    r.update({100: p(100, 0, threads=[th(1, 5, 0)])}, 0)
    cols, others = r.update({100: p(100, 9, create=5000, threads=[])}, DT_NS)   # same PID, other process
    assert all(cols[c] is None for c in sysmon.GAME_COLUMNS)
    assert [o[0] for o in others] == [100]                              # ... which is just another process
    cols, _ = r.update(None, 2 * DT_NS)
    assert all(cols[c] is None for c in sysmon.GAME_COLUMNS)
    cols, others = r.update({100: p(100, 0, threads=[th(1, 5, 0)])}, 3 * DT_NS)
    assert others is None and cols[S.GAME_CPU_PCT] is None              # no baseline after a failed snapshot


def test_top_others_keeps_the_8_busiest_that_did_anything():
    rates = [(pid, f"p{pid}.exe", float(pid), 0.0, 1000 + pid, 1, None, None) for pid in range(1, 13)]
    rows = sysmon.top_others(rates, [], NV)
    assert [r[0] for r in rows] == [12, 11, 10, 9, 8, 7, 6, 5]        # none used the disk: no more than the 8
    # the create time and session ride along; memory not read, video memory not read (no `vram`)
    assert rows[0] == [12, "p12.exe", 12.0, 0.0, None, 1012, None, 1, None, None, None, None, None]
    gpu = [GpuSample({}, {}, {}, {31: 5.0, 34: 9.0}, {(31, INTEL): 5.0, (34, NV): 9.0})]
    rows = sysmon.top_others([(30, "idle.exe", 0.0, 0.0, 7, 1, None, None), (31, "enc.exe", 0.0, 0.0, 8, 1, None, None),
                              (32, "io.exe", 0.0, 9e5, 9, 1, None, None), (33, "busy.exe", 50.0, 0.0, 10, 1, None, None),
                              (34, "gpu.exe", 0.0, 0.0, 11, 1, None, None)], gpu, NV)
    assert [r[0] for r in rows] == [33, 32, 34, 31]                   # fields 0-5 and the ranking as before
    assert rows[2] == [34, "gpu.exe", 0.0, 0.0, 9.0, 11, 9.0, 1, None, None, None, None, None]     # busy on the game's GPU
    assert rows[3] == [31, "enc.exe", 0.0, 0.0, 5.0, 8, None, 1, None, None, None, None, None]     # only on the other GPU


def test_top_others_adds_the_4_busiest_of_the_rest_by_reads_and_writes():
    # A backup program reading 90 MB/s at 1 % of a CPU was never listed under 8 busier processes, so the disk advice
    # could not name it and the lift test never saw it: the 4 busiest by I/O of the rest come after the 8 by CPU
    cpu = [(pid, f"cpu{pid}.exe", 10.0 + pid, 1e3, 1000 + pid, 1, None, None) for pid in range(1, 11)]   # 10 CPU users
    disk = [(100 + k, f"disk{k}.exe", 1.0, bps, 2000 + k, 0, None, None)
            for k, bps in enumerate((9e7, 5e7, 5e7, 3e7, 2e7, 0.0))]
    rows = sysmon.top_others(cpu + disk, [], NV)
    assert [r[0] for r in rows[:8]] == [10, 9, 8, 7, 6, 5, 4, 3]       # the 8 by CPU first, as before
    # then by I/O among the rest, a tie going to the lower PID; the two CPU users left out read only 1 kB/s
    assert [r[0] for r in rows[8:]] == [100, 101, 102, 103]
    assert rows[8] == [100, "disk0.exe", 1.0, 9e7, None, 2000, None, 0, None, None, None, None, None]
    assert len(rows) == 12 and len({r[0] for r in rows}) == 12        # nobody twice
    # a process that read and wrote nothing is never an I/O pick, whatever else it did
    idle = sysmon.top_others(cpu[:8] + [(200, "gpu.exe", 0.0, 0.0, 3000, 1, None, None),
                                        (201, "io.exe", 0.0, 5.0, 3001, 1, None, None)],
                             [GpuSample({}, {}, {}, {200: 50.0}, {})], NV)
    assert [r[0] for r in idle] == [8, 7, 6, 5, 4, 3, 2, 1, 201]
    assert [r[0] for r in sysmon.top_others(cpu + disk, [], NV, n_io=0)] == [10, 9, 8, 7, 6, 5, 4, 3]


def test_top_others_asks_where_each_listed_process_runs_and_only_those():
    asked = []

    def in_system(pid, created, name):
        asked.append((pid, created, name))
        return pid == 3

    rates = [(pid, f"p{pid}.exe", float(pid), 0.0, 1000 + pid, pid % 2, None, None) for pid in range(1, 11)]
    rows = sysmon.top_others(rates, [], NV, in_system=in_system)
    assert sorted(asked) == sorted((r[0], r[5], r[1]) for r in rows) and len(asked) == 8   # never the unlisted 1, 2
    where = {r[0]: (r[7], r[8]) for r in rows}
    assert where[3] == (1, True) and where[4] == (0, False)


def test_top_others_adds_the_4_of_the_rest_holding_the_most_ram_committed_memory_and_video_memory():
    # A browser holding 3 GB of RAM while idle was never listed, so "close memory-heavy programs" could not name it:
    # of the rest, the 4 holding the most RAM, then committed memory, then video memory on the game's GPU follow
    cpu = [(pid, f"cpu{pid}.exe", 10.0 + pid, 0.0, 1000 + pid, 1, 10 * MIB, 20 * MIB) for pid in range(1, 9)]
    ram = [(100 + k, f"ram{k}.exe", 0.0, 0.0, 2000 + k, 1, mb * MIB, 1 * MIB)
           for k, mb in enumerate((3000, 900, 900, 500, 400))]
    commit = [(200 + k, f"commit{k}.exe", 0.0, 0.0, 3000 + k, 1, 1 * MIB, mb * MIB)
              for k, mb in enumerate((8000, 6000, 5000, 4000, 3500))]
    gpu = [(300 + k, f"vram{k}.exe", 0.0, 0.0, 4000 + k, 1, 0, 0) for k in range(5)]
    held = {300: 2048 * MIB, 301: 1024 * MIB, 302: 512 * MIB, 303: 256 * MIB, 304: 128 * MIB,
            3: 4096 * MIB, 100: 9999 * MIB}           # a CPU user and a RAM pick hold some too: listed once only
    disk = [(400 + k, f"disk{k}.exe", 0.0, 1e7 - k, 5000 + k, 1, 9000 * MIB, 9000 * MIB) for k in range(5)]
    rows = sysmon.top_others(cpu + ram + commit + gpu, [], NV, vram=held)
    assert [r[0] for r in rows[:8]] == [8, 7, 6, 5, 4, 3, 2, 1]        # the 8 by CPU first, as before
    assert [r[0] for r in rows[8:12]] == [100, 101, 102, 103]          # RAM, a tie to the lower PID
    assert [r[0] for r in rows[12:16]] == [200, 201, 202, 203]         # committed memory
    assert [r[0] for r in rows[16:]] == [300, 301, 302, 303]           # video memory on the game's GPU
    assert len({r[0] for r in rows}) == len(rows) == 20                # nobody twice
    # the disk users come before the memory picks, whatever they hold, and a full row is 24 entries
    full = sysmon.top_others(cpu + ram + commit + gpu + disk, [], NV, vram=held)
    assert [r[0] for r in full[8:12]] == [400, 401, 402, 403] and len(full) == 24
    assert [r[0] for r in full[12:16]] == [404, 100, 101, 102]         # disk4 holds the most RAM of the rest
    # a tick that reads no memory lists no memory picks, and says nothing of memory: not read, never 0
    bare = sysmon.top_others(cpu + ram + commit + gpu, [], NV, vram=held, memory=False)
    assert [r[0] for r in bare] == [8, 7, 6, 5, 4, 3, 2, 1] and all(r[9:12] == [None, None, None] for r in bare)
    by_pid = {r[0]: r for r in rows}
    assert by_pid[100] == [100, "ram0.exe", 0.0, 0.0, None, 2000, None, 1, None, 3000, 1, 9999, None]   # whole MiB
    assert by_pid[3][9:12] == [10, 20, 4096] and by_pid[1][9:12] == [10, 20, 0]   # a process the read did not list: 0
    assert by_pid[300][9:12] == [0, 0, 2048]
    # memory nobody read is no pick, nor is a process holding none; a reading that failed is said as None
    unread = [(400, "a.exe", 0.0, 0.0, 1, 1, None, None), (401, "b.exe", 0.0, 0.0, 2, 1, 0, 0)]
    assert sysmon.top_others(cpu + unread, [], NV, vram=None) == sysmon.top_others(cpu, [], NV, vram=None)
    assert sysmon.top_others(cpu + unread, [], NV, vram={400: None})[8:] == []
    assert sysmon.top_others(cpu, [], NV, vram={1: None})[7][11] is None
    assert len(sysmon.top_others(cpu + ram + commit + gpu, [], NV, vram=held, n_mem=0)) == 8


def test_pid_vram_sums_each_process_on_the_games_adapter_only():
    pded = {"pid_10_luid_0x00000000_0x00010F83_phys_0": 3072.0 * MIB,
            "pid_10_luid_0x00000000_0x00010F83_phys_1": 1.0 * MIB,
            "pid_10_luid_0x00000000_0x00010C49_phys_0": 9.0 * MIB,       # the other GPU
            "pid_20_luid_0x00000000_0x00010F83_phys_0": None,             # a reading that failed
            "pid_30_luid_0x00000000_0x00010C49_phys_0": 5.0 * MIB,
            "junk": 7.0}
    assert sysmon.pid_vram(pded, NV) == {10: 3073.0 * MIB, 20: None}
    assert sysmon.pid_vram(pded, INTEL) == {10: 9.0 * MIB, 30: 5.0 * MIB}
    assert sysmon.pid_vram(pded, None) is None and sysmon.pid_vram({}, NV) is None      # cannot say: not 0
    later = {**pded, "pid_20_luid_0x00000000_0x00010F83_phys_1": 4.0 * MIB}     # the failed one read first
    assert sysmon.pid_vram(later, NV)[20] is None                       # one failed reading of two: still None
    # a read that lists nobody on the game's adapter cannot say (a stale adapter after a driver reset): never 0
    assert sysmon.pid_vram(pded, "0x00000000_0x00099999") is None and sysmon.pid_vram({"junk": 1.0}, NV) is None


def test_pid_vram_on_this_pc_reads_the_desktop_window_managers_video_memory():
    # Live: every \GPU Process Memory instance name parses, and dwm.exe, which draws every window, has a reading on
    # some adapter (0 on a software adapter such as a runner's Basic Render, so a reading, not a size, is asked)
    from lagdoctor.winapi.pdh import PdhQuery
    with PdhQuery([sysmon.G_PROC_DED]) as q:
        q.collect()
        ded = q.read(sysmon.G_PROC_DED)
    assert ded and all(tgt.parse_process_memory(n) is not None for n in ded), sorted(ded)[:3]
    dwm = {q.pid for q in ntquery.Snapshotter().snapshot().values() if q.name.casefold() == "dwm.exe"}
    held = [sysmon.pid_vram(ded, luid) for luid in {tgt.parse_process_memory(n)[1] for n in ded}]
    assert any(h is not None and isinstance(h.get(pid), float) for h in held for pid in dwm), (dwm, held)


SYS32, WOW = r"C:\Windows\System32", r"C:\Windows\SysWOW64"


def test_system_folders_is_true_only_for_a_program_directly_in_system32_or_syswow64():
    paths = {1: r"C:\WINDOWS\system32\svchost.exe", 2: r"C:\Windows\SysWOW64\SearchProtocolHost.exe",
             3: r"C:\Windows\System32\spool\drivers\color\svchost.exe",      # a folder below it: not System32
             4: r"C:\Users\Jo Tester\AppData\Local\Temp\svchost.exe", 5: r"C:\Windows\svchost.exe",
             6: None, 7: "",
             9: "Registry", 10: "MemCompression",                   # no program file: image_path gives the name
             11: r"\Device\HarddiskVolume3\Windows\System32\csrss.exe",   # a volume Windows could not name
             12: r"System32\svchost.exe",                             # no drive
             13: rf"{SYS32}\cmd.exe"}

    def path_of(pid):
        if pid == 8:
            raise OSError(0, "NtQuerySystemInformation failed")
        return paths.get(pid)

    folders = sysmon.SystemFolders([SYS32, WOW], path_of=path_of)
    assert [folders(pid, 1000 + pid) for pid in range(1, 13)] == [True, True, False, False, False, None, None, None,
                                                                  None, None, None, None]
    # the snapshot's name must be the path's program: a PID reused since by a System32 program says nothing
    assert folders(13, 1013, "svchost.exe") is None
    assert folders(13, 1013, "cmd.exe") is True and folders(1, 2001, "SVCHOST.EXE") is True
    assert sysmon.SystemFolders([], path_of=path_of)(1, 1001) is None           # folders unknown: never False
    assert sysmon.SystemFolders([SYS32 + "\\"], path_of=path_of)(1, 1001) is True     # a trailing backslash


def test_system_folders_reads_each_process_once_and_forgets_it_once_it_is_no_longer_listed():
    reads = []
    folders = sysmon.SystemFolders([SYS32], path_of=lambda pid: reads.append(pid) or rf"{SYS32}\p{pid}.exe")
    for _ in range(3):
        assert folders(10, 1) is True and folders(11, 2) is True
    assert reads == [10, 11]
    folders.keep([[10, "p10.exe", 0.0, 0.0, None, 1, None, 1, True]])
    assert folders(11, 2) is True and reads == [10, 11, 11]            # 11 was forgotten, so it is read again
    assert folders(10, 1) is True and reads == [10, 11, 11]            # 10 was kept
    assert folders(10, 99) is True and reads[-1] == 10                 # a reused PID is another process: read anew
    folders.keep([])
    assert folders._seen == {}
    # a failed read is never kept: the next tick reads again
    tries = []
    flaky = sysmon.SystemFolders([SYS32], path_of=lambda pid: tries.append(pid) or (
        rf"{SYS32}\p.exe" if len(tries) > 1 else None))
    assert flaky(5, 1) is None and flaky(5, 1) is True and flaky(5, 1) is True and tries == [5, 5]


def test_a_system32_folder_that_cannot_be_read_is_said_and_checks_nothing(monkeypatch):
    def boom():
        raise OSError(0, "GetSystemDirectoryW failed")

    monkeypatch.setattr(sysmon.winfolders, "system_folders", boom)
    folders = sysmon.SystemFolders(path_of=lambda pid: rf"{SYS32}\svchost.exe")
    assert folders(1, 1) is None
    assert folders.problem.startswith("Windows' System32 folder could not be read (")
    s = SystemSampler({"pid": GAME, "create_time": 1100}, pdh_factory=lambda paths: FakePdh(paths),
                      snapshotter=FakeSnap(), layout_check=lambda snapshotter: None, system_folders=folders)
    s._final_status()                                   # the status says so, without calling the source degraded
    assert folders.problem in s.status().detail and s.status().state == "ok", s.status()


def test_system_folders_on_this_pc_reads_a_real_svchost_as_system32_and_this_python_as_not():
    # Live and handle-free: Windows runs its services' hosts from System32, and this interpreter is installed elsewhere
    procs = ntquery.Snapshotter().snapshot()
    hosts = [q for q in procs.values() if q.name.casefold() == "svchost.exe"]
    me = procs[os.getpid()]
    folders = sysmon.SystemFolders()
    read = [folders(q.pid, q.create_time, q.name) for q in hosts]       # one may end before its path is read
    assert True in read and set(read) <= {True, None}, read
    assert folders(me.pid, me.create_time) is False, ntquery.image_path(me.pid)
    assert os.path.join(os.environ["SystemRoot"], "System32").casefold() in {
        f.casefold() for f in winfolders.system_folders()}
    # the Windows folder itself, where Windows runs its shell, explorer.exe (a runner may run none)
    assert winfolders.windows_folder().casefold() == os.environ["SystemRoot"].casefold()
    assert folders.windows_folder is True and folders.problem == ""
    shells = [folders(q.pid, q.create_time, q.name) for q in procs.values() if q.name.casefold() == "explorer.exe"]
    assert not shells or True in shells and set(shells) <= {True, None}, shells


WINDIR = r"C:\Windows"


def test_system_folders_told_the_windows_folder_reads_a_program_directly_in_it_too():
    # explorer.exe, Windows' shell, runs from the Windows folder itself; the folders below it are not it (anyone may
    # write to C:\Windows\Temp)
    paths = {1: r"C:\WINDOWS\explorer.exe", 2: r"C:\Windows\Temp\explorer.exe", 3: rf"{SYS32}\svchost.exe",
             4: r"C:\Users\Jo Tester\explorer.exe",
             5: r"C:\Windows\svchost.exe", 6: r"C:\Windows\notepad.exe"}   # other programs there are not Windows' shell
    folders = sysmon.SystemFolders([SYS32, WOW], path_of=paths.get, windows=WINDIR)
    assert [folders(pid, 1000 + pid) for pid in range(1, 7)] == [True, False, True, False, False, False]
    assert folders.windows_folder is True
    plain = sysmon.SystemFolders([SYS32, WOW], path_of=paths.get)
    assert plain(1, 1001) is False and plain(3, 1003) is True and plain.windows_folder is False
    assert sysmon.SystemFolders([], path_of=paths.get, windows=WINDIR).windows_folder is False   # checks nothing


def test_a_windows_folder_that_cannot_be_read_is_said_and_system32_is_still_checked(monkeypatch):
    def boom():
        raise OSError(0, "GetSystemWindowsDirectoryW failed")

    paths = {1: rf"{SYS32}\svchost.exe", 2: r"C:\Windows\explorer.exe"}
    monkeypatch.setattr(sysmon.winfolders, "system_folders", lambda: (SYS32, WOW))
    monkeypatch.setattr(sysmon.winfolders, "windows_folder", boom)
    folders = sysmon.SystemFolders(path_of=paths.get)
    assert folders(1, 1) is True and folders(2, 2) is False and folders.windows_folder is False
    assert folders.problem.startswith("the Windows folder could not be read (")
    assert folders.problem.endswith("), so explorer.exe was judged by its name alone")
    monkeypatch.setattr(sysmon.winfolders, "windows_folder", lambda: WINDIR)
    folders = sysmon.SystemFolders(path_of=paths.get)
    assert folders(2, 2) is True and folders.windows_folder is True and folders.problem == ""
    # without System32 nothing is checked, and that is what the status says, not the Windows folder
    monkeypatch.setattr(sysmon.winfolders, "system_folders", lambda: boom())
    monkeypatch.setattr(sysmon.winfolders, "windows_folder", boom)
    folders = sysmon.SystemFolders(path_of=paths.get)
    assert folders(2, 2) is None and folders.windows_folder is False
    assert folders.problem.startswith("Windows' System32 folder could not be read ("), folders.problem


@pytest.mark.parametrize("n, value", [(0, ""), (261, "C:\\Windows")])
def test_a_windows_folder_call_that_fails_or_needs_a_bigger_buffer_raises(monkeypatch, n, value):
    # 0 is failure; a length past the buffer is the size it needs (Microsoft's page): never a path either way
    def fake(buf, size):
        assert size == len(buf) == 261
        buf.value = value
        return n

    monkeypatch.setattr(winfolders._kernel32, "GetSystemWindowsDirectoryW", fake)
    with pytest.raises(OSError):
        winfolders.windows_folder()


def test_a_windows_folder_call_returns_what_it_wrote(monkeypatch):
    def fake(buf, size):
        buf.value = "D:\\Win"
        return 6

    monkeypatch.setattr(winfolders._kernel32, "GetSystemWindowsDirectoryW", fake)
    assert winfolders.windows_folder() == "D:\\Win"


def test_the_sampler_says_whether_its_folder_check_covered_the_windows_folder():
    for windows, said in ((WINDIR, True), (None, False)):
        s = SystemSampler({"pid": GAME, "create_time": 1100}, pdh_factory=lambda paths: FakePdh(paths),
                          snapshotter=FakeSnap(), layout_check=lambda snapshotter: None,
                          system_folders=sysmon.SystemFolders([SYS32], path_of=lambda pid: None, windows=windows))
        assert s.result()["windows_folder"] is said


def test_cost_stats_median_from_the_histogram():
    c = sysmon.CostStats()
    assert c.median_ms() is None
    for ms in (10.0, 12.0, 14.0):
        c.add(ms)
    assert c.median_ms() == pytest.approx(12.125)
    assert c.summary()["ticks"] == 3 and c.summary()["max_ms"] == 14.0


WT_11_1 = {r"\Processor Information(*)\% Processor Utility", r"\Processor Information(*)\% Processor Performance",
           r"\Processor Information(_Total)\% Performance Limit",
           r"\Processor Information(_Total)\Performance Limit Flags", r"\Processor Information(*)\% DPC Time",
           r"\Processor Information(*)\% Interrupt Time", r"\Processor Information(*)\% User Time",
           r"\Processor Information(*)\% Privileged Time", r"\Memory\Available MBytes", r"\Memory\Committed Bytes",
           r"\Memory\Commit Limit", r"\Memory\Pages Input/sec", r"\PhysicalDisk(*)\% Idle Time",
           r"\PhysicalDisk(*)\Avg. Disk sec/Read", r"\PhysicalDisk(*)\Avg. Disk sec/Write",
           r"\PhysicalDisk(*)\Disk Read Bytes/sec", r"\PhysicalDisk(*)\Disk Write Bytes/sec",
           r"\GPU Engine(*)\Utilization Percentage", r"\GPU Adapter Memory(*)\Dedicated Usage",
           r"\GPU Adapter Memory(*)\Shared Usage", r"\GPU Process Memory(*)\Dedicated Usage",
           r"\Thermal Zone Information(*)\Temperature", r"\Thermal Zone Information(*)\% Passive Limit",
           r"\Energy Meter(*)\Power"}


def test_the_counter_list_is_wt_11_1_and_never_a_forbidden_counter():
    paths = set(sysmon.PDH_PATHS)
    assert WT_11_1 <= paths
    assert paths - WT_11_1 == {r"\GPU Process Memory(*)\Shared Usage", r"\PhysicalDisk(*)\Current Disk Queue Length"}
    for path in paths:                                                   # WT 11.3
        assert "% Processor Time" not in path
        assert not (path.startswith("\\Processor") and "% Idle Time" in path)
        for banned in ("\\Process(", "\\Process V2(", "\\Thread(", "\\System\\", "\\Network Interface("):
            assert not path.startswith(banned), path


# ---------------------------------------------------------------- the loop, on fake sources ---

GAME, CHILD = 100, 104


def energy_meter(k):
    """\\Energy Meter(*)\\Power on tick k as this laptop lists it, in mW: the package's 20 W + k, its parts, and DRAM and
    _Total at 0 as they read here."""
    return {"RAPL_Package0_PKG": 20_000.0 + 1_000.0 * k, "RAPL_Package0_PP0": 12_000.0, "RAPL_Package0_PP1": 100.0,
            "RAPL_Package0_DRAM": 0.0, "_Total": 0.0}


class FakePdh:
    """Counter values per tick; collect() on the ticks in `fail` raises. As PdhQuery's do, a read sets `last_status`:
    a path in `never` fails its whole read (PDH_CSTATUS_INVALID_DATA), one in `none` lists no instance (PDH_NO_DATA:
    a counter set Windows has with nothing in it), and `add_errors` (path -> status) failed when it was added. The
    energy meter answers as this laptop's does (energy_meter): never the default 1.0, which would read as 1 mW."""

    def __init__(self, paths, fail=(), never=(), none=(), add_errors=None):
        self.ticks, self.fail, self.never = 0, set(fail), set(never)
        self.none = set(none)
        self.add_errors = dict(add_errors or {})
        self.last_status = {}
        self.closed = False

    def collect(self):
        self.ticks += 1
        if self.ticks in self.fail:
            err = PdhError(0, "PdhCollectQueryData failed")
            err.winerror = 0x800007D5
            raise err

    def read(self, path):
        k = self.ticks
        if path in self.add_errors:
            return {}
        if path in self.never:
            self.last_status[path] = pdh.PDH_CSTATUS_INVALID_DATA
            return {}
        if path in self.none:
            self.last_status[path] = pdh.PDH_NO_DATA
            return {}
        self.last_status[path] = 0
        return {
            sysmon.P_USER: {"0,0": 40.0, "0,1": 10.0, "_Total": 25.0},
            sysmon.P_PRIV: {"0,0": 10.0, "0,1": 0.0, "_Total": 5.0},
            sysmon.P_PERF: {"_Total": 50.0 + k},
            sysmon.M_AVAIL: {"": 1000.0 + k},
            sysmon.G_ENGINE: {eng(GAME, 0x10C49, 0, "3D"): 30.0, eng(CHILD, 0x10C49, 0, "3D"): 10.0},
            sysmon.E_POWER: energy_meter(k),
        }.get(path, {"": 1.0})   # also answers after a failed collect: the sampler must not ask then

    def close(self):
        self.closed = True


class FakeSnap:
    """The game, its child and another process; CPU grows each call; calls in `fail` raise."""

    def __init__(self, fail=()):
        self.calls, self.fail = 0, set(fail)

    def snapshot(self, threads_for=()):
        self.calls += 1
        if self.calls in self.fail:
            err = OSError(0, "NtQuerySystemInformation failed")
            err.winerror = 87
            raise err
        k = self.calls
        return {GAME: p(GAME, k * 1_000_000, create=1100, threads=[th(1, 5, k * 1_000_000)], ws=100 * MIB),
                CHILD: p(CHILD, k * 500_000, ppid=GAME, create=1200),
                300: p(300, k * 100_000, create=1300, name="other.exe", session=0)}     # a service


def _run(sampler, ticks, period):
    sampler.start(clock.now())
    deadline = time.perf_counter() + 10
    while len(sampler.series) < ticks - 1 and time.perf_counter() < deadline:
        time.sleep(period / 4)
    sampler.stop()
    return sampler.result()


def test_failed_reads_become_none_and_the_first_tick_is_only_a_baseline():
    pdh = {}
    snap = FakeSnap(fail={5})
    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05,
                      pdh_factory=lambda paths: pdh.setdefault("q", FakePdh(paths, fail={3})),
                      snapshotter=snap, foreground=lambda: CHILD, layout_check=lambda snapshotter: None)
    r = _run(s, 9, 0.05)
    cols = r["columns"]
    n = len(cols[S.T])
    assert n >= 7 and set(cols) == set(S.ALL)
    assert pdh["q"].closed
    # Tick 1 is the baseline, so row j holds tick j + 2 (1-based): tick 3 lost PDH, tick 5 the snapshot.
    assert snap.calls == n + 1
    pdh_lost, snap_lost = 3 - 2, 5 - 2
    assert cols[S.CPU_PERF_PCT][pdh_lost] is None and cols[S.RAM_AVAIL_MB][pdh_lost] is None
    assert cols[S.GAME_THREADS][pdh_lost] == 1
    assert cols[S.RAM_AVAIL_MB][snap_lost] is not None
    assert cols[S.GAME_THREADS][snap_lost] is None and cols[S.GAME_CPU_PCT][snap_lost] is None
    assert cols[S.GAME_THREADS][snap_lost + 1] == 1 and cols[S.GAME_CPU_PCT][snap_lost + 1] is None
    good = [i for i in range(n) if i not in (pdh_lost, snap_lost, snap_lost + 1)]
    assert all(cols[S.GAME_CPU_PCT][i] is not None and cols[S.RAM_AVAIL_MB][i] is not None for i in good)
    assert all(cols[S.CPU_TOTAL_PCT][i] == pytest.approx(30.0) for i in good)
    assert cols[S.GAME_FOCUSED] == [0] * n             # the foreground is the game's child, not the game
    assert r["game_pids"] == [GAME, CHILD]
    assert r["game_adapter_luid"] == INTEL
    assert all(row[1] and {o[0] for o in row[1]} == {CHILD, 300} for row in r["others"])
    st = s.status()
    assert st.state == "ok" and "PDH collect failed in 1" in st.detail and "snapshot failed in 1" in st.detail


@pytest.mark.parametrize("front,want", [(GAME, 1), (CHILD, 0)])
def test_the_live_readout_says_whether_the_game_window_is_in_front(front, want):
    # The session's "frame timing is not working" line counts only the time the game is in front.
    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05, pdh_factory=lambda paths: FakePdh(paths),
                      snapshotter=FakeSnap(), foreground=lambda: front, layout_check=lambda snapshotter: None)
    cols = _run(s, 4, 0.05)["columns"]
    assert cols[S.GAME_FOCUSED][-1] == want and s.live()["game_focused"] == want


class TwoGpuPdh(FakePdh):
    """The game draws on the Intel GPU; other processes load either GPU (WT 2.2 instance names)."""

    def read(self, path):
        if path == sysmon.G_ENGINE:
            return {eng(GAME, 0x10C49, 0, "3D"): 30.0, eng(CHILD, 0x10C49, 0, "3D"): 10.0,
                    eng(300, 0x10F83, 0, "3D"): 80.0, eng(300, 0x10C49, 5, "VideoDecode"): 5.0,
                    eng(300, 0x10C49, 0, "3D"): 0.0,     # every engine of an adapter it has a context on
                    eng(301, 0x10F83, 0, "Compute_0"): 40.0}
        return super().read(path)


class ThreeOthersSnap(FakeSnap):
    def snapshot(self, threads_for=()):
        procs = super().snapshot(threads_for)
        procs[301] = p(301, self.calls * 50_000, create=1301, name="trainer.exe")
        return procs


def test_others_rows_say_how_busy_each_process_kept_the_games_own_gpu():
    # A10: field 4 is a process's busiest engine on any adapter, so a job on the other GPU looked like it was
    # competing with the game. Field 6 is the same on the game's adapter (the one game_gpu_pct uses).
    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05,
                      pdh_factory=lambda paths: TwoGpuPdh(paths), snapshotter=ThreeOthersSnap(),
                      foreground=lambda: GAME, layout_check=lambda snapshotter: None,
                      system_folders=sysmon.SystemFolders([SYS32], path_of=lambda pid: (
                          rf"{SYS32}\other.exe" if pid == 300 else rf"C:\Games\{'trainer' if pid == 301 else 'x'}.exe")),
                      service_names=sysmon.ServiceNames(lambda: {300: ("MadeUpSvc",)}))
    r = _run(s, 6, 0.05)
    assert r["game_adapter_luid"] == INTEL and r["columns"][S.GAME_GPU_PCT][-1] == pytest.approx(30.0)
    assert r["others"]
    for _t, row in r["others"]:
        by_pid = {o[0]: o for o in row}
        assert set(by_pid) == {CHILD, 300, 301} and all(len(o) == 13 for o in row)
        assert {pid: o[7] for pid, o in by_pid.items()} == {CHILD: 1, 300: 0, 301: 1}         # their session
        assert {pid: o[8] for pid, o in by_pid.items()} == {CHILD: False, 300: True, 301: False}   # System32?
        assert {pid: o[5] for pid, o in by_pid.items()} == {CHILD: 1200, 300: 1300, 301: 1301}   # create times
        assert [by_pid[pid][4] for pid in (CHILD, 300, 301)] == [10.0, 80.0, 40.0]     # any adapter, unchanged
        # the game's adapter only, its engines able to encode left out: other.exe's 5 % on the Intel GPU's codec
        # (its VideoDecode, since that GPU lists no VideoEncode) is field 12, not its share of the game's engines
        assert [by_pid[pid][6] for pid in (CHILD, 300, 301)] == [10.0, 0.0, None]
        # the Intel GPU here lists no VideoEncode engine, so its VideoDecode is the codec: other.exe's use of it is
        # field 12, with the service it runs; the others used none
        assert [by_pid[pid][12] for pid in (CHILD, 300, 301)] == [None, [5.0, "codec", ["MadeUpSvc"]], None]


class MemPdh(FakePdh):
    """Video memory per process: the idle browser holds some on the game's GPU (Intel), the child on the other, and a
    process that holds a little lives for one tick only."""

    def read(self, path):
        if path == sysmon.G_PROC_DED:
            return {f"pid_{GAME}_luid_0x00000000_0x00010C49_phys_0": 900.0 * MIB,
                    "pid_302_luid_0x00000000_0x00010C49_phys_0": 700.0 * MIB,
                    f"pid_{CHILD}_luid_0x00000000_0x00010F83_phys_0": 50.0 * MIB,
                    f"pid_{7000 + self.ticks}_luid_0x00000000_0x00010C49_phys_0": 1.0 * MIB}
        return super().read(path)


class MemSnap(FakeSnap):
    """FakeSnap plus an idle browser holding 3 GB of RAM: no CPU, no I/O, never listed before."""

    def snapshot(self, threads_for=()):
        procs = super().snapshot(threads_for)
        procs[302] = p(302, 0, create=1302, name="browser.exe", ws=3500 * MIB, wsp=3000 * MIB, priv=3200 * MIB)
        return procs


def test_others_rows_list_an_idle_program_holding_memory_with_its_ram_committed_and_video_memory():
    # memory is read once every `memory_every_s` (4 ticks here): those rows list the idle browser for its memory; the
    # rows between list only what did something, and say nothing of memory
    reads = []
    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05, memory_every_s=0.2,
                      pdh_factory=lambda paths: MemPdh(paths), snapshotter=MemSnap(), foreground=lambda: GAME,
                      layout_check=lambda snapshotter: None,
                      system_folders=sysmon.SystemFolders([SYS32], path_of=lambda pid: reads.append(pid) or (
                          rf"C:\Apps\{({300: 'other', 302: 'browser'}).get(pid, 'x')}.exe")))
    r = _run(s, 10, 0.05)
    assert r["game_adapter_luid"] == INTEL and len(r["others"]) >= 8
    for k, (_t, row) in enumerate(r["others"]):
        by_pid = {o[0]: o for o in row}
        if k % 4:
            assert set(by_pid) == {CHILD, 300} and all(o[9:12] == [None, None, None] for o in row), (k, row)
            continue
        assert set(by_pid) == {CHILD, 300, 302}, row          # the browser did nothing, and is listed for its memory
        assert by_pid[302][2:4] == [0.0, 0.0] and by_pid[302][9:12] == [3000, 3200, 700]
        assert by_pid[CHILD][11] == 0            # its video memory is on the other GPU: none on the game's
        assert by_pid[300][9] is None            # the snapshot gave no private working set: not read, never 0
    assert len(s._mem_names) == 4, s._mem_names  # only the names of the last read: the one-tick process is forgotten
    # where the browser runs is read once: its answer is kept from one memory tick to the next, not pruned between
    assert reads.count(302) == 1, reads


def test_others_rows_have_no_game_gpu_figure_while_the_games_adapter_is_unknown():
    class NoGameGpu(TwoGpuPdh):            # the game has no GPU engine at all, and nothing named its adapter
        def read(self, path):
            got = super().read(path)
            if path == sysmon.G_ENGINE:
                got = {k: v for k, v in got.items() if not k.startswith(f"pid_{GAME}_")}
            return got

    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05,
                      pdh_factory=lambda paths: NoGameGpu(paths), snapshotter=ThreeOthersSnap(),
                      foreground=lambda: GAME, layout_check=lambda snapshotter: None,
                      service_names=sysmon.ServiceNames(lambda: {}))
    r = _run(s, 5, 0.05)
    assert r["game_adapter_luid"] is None and r["others"]
    assert all(o[6] is None and o[4] is not None for _t, row in r["others"] for o in row)


def test_a_counter_that_never_reads_makes_the_source_partial():
    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05,
                      pdh_factory=lambda paths: FakePdh(paths, never={sysmon.G_ENGINE}),
                      snapshotter=FakeSnap(), foreground=lambda: GAME, layout_check=lambda snapshotter: None)
    r = _run(s, 6, 0.05)
    cols = r["columns"]
    assert cols[S.GAME_FOCUSED] == [1] * len(cols[S.T])
    assert all(v is None for v in cols[S.GAME_GPU_PCT])
    st = s.status()
    assert st.state == "partial" and r"\GPU Engine(*)\Utilization Percentage gave no reading" in st.detail


# ---------------------------------------------------------------- a PC with no thermal zone ---

THERMAL_SET = r"\Thermal Zone Information"


def _sampled(make_pdh, ticks=8):
    """The sampler on FakeSnap and the PDH `make_pdh` builds: (result, status, warm ticks, the fake PDH)."""
    made = {}
    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05,
                      pdh_factory=lambda paths: made.setdefault("q", make_pdh(paths)), snapshotter=FakeSnap(),
                      foreground=lambda: GAME, layout_check=lambda snapshotter: None,
                      system_folders=sysmon.SystemFolders([SYS32], path_of=lambda pid: None),
                      service_names=sysmon.ServiceNames(lambda: {}))
    r = _run(s, ticks, 0.05)
    assert made["q"].ticks == s.cost.n             # one collect a tick: the warm ticks are all but the first
    return r, s.status(), s.cost.n - 1, made["q"]


@pytest.mark.parametrize("fail", [(), {3}], ids=["every-collect-worked", "one-collect-failed"])
def test_a_pc_whose_windows_lists_no_thermal_zone_says_so_once_and_stays_ok(fail):
    # A desktop, or GitHub's runner: the set is there and lists no instance, on every tick. Every other column is
    # recorded, so this is hardware the PC lacks, never a failed sampler; a collect that failed is said on its own and
    # does not turn the zone's absence back into missed readings.
    r, st, warm, _q = _sampled(lambda paths: FakePdh(paths, fail=fail, none=sysmon.THERMAL_PATHS))
    cols = r["columns"]
    assert st.state == "ok", st
    assert st.detail.count(sysmon.NO_ZONE) == 1 and "gave no reading" not in st.detail, st.detail
    assert THERMAL_SET not in st.detail, st.detail
    assert ("PDH collect failed in 1 of" in st.detail) == bool(fail), st.detail
    assert len(cols[S.T]) == warm and all(v is None for v in cols[S.THERMAL_LIMIT_PCT])
    assert sum(v is not None for v in cols[S.RAM_AVAIL_MB]) == warm - len(fail)


def test_a_pc_without_the_thermal_counter_set_says_no_zone_and_stays_ok():
    # The set is not registered at all: both paths fail when added, with PDH_CSTATUS_NO_OBJECT
    no_set = dict.fromkeys(sysmon.THERMAL_PATHS, pdh.PDH_CSTATUS_NO_OBJECT)
    r, st, warm, _q = _sampled(lambda paths: FakePdh(paths, add_errors=no_set))
    assert st.state == "ok", st
    assert st.detail.count(sysmon.NO_ZONE) == 1, st.detail
    assert "unavailable" not in st.detail and THERMAL_SET not in st.detail, st.detail
    assert all(v is None for v in r["columns"][S.THERMAL_LIMIT_PCT])
    assert all(v is not None for v in r["columns"][S.RAM_AVAIL_MB])


@pytest.mark.parametrize("how", ["read-fails", "no-such-counter"])
def test_a_thermal_zone_that_fails_another_way_is_a_failed_reading(how):
    # Only "lists no instance" and "no such set" say the zone is not there: a read that fails whole, or a counter the
    # set does not have, is a reading lag-doctor missed
    fake = ({"never": sysmon.THERMAL_PATHS} if how == "read-fails"
            else {"add_errors": {sysmon.T_PASSIVE: pdh.PDH_CSTATUS_NO_COUNTER}})
    _r, st, warm, _q = _sampled(lambda paths: FakePdh(paths, **fake))
    assert st.state == "partial", st
    assert sysmon.NO_ZONE not in st.detail, st.detail
    if how == "read-fails":
        for path in sysmon.THERMAL_PATHS:
            assert f"{path} gave no reading in {warm} of {warm} ticks" in st.detail, st.detail
    else:
        assert f"counter {sysmon.T_PASSIVE} is unavailable (PDH_CSTATUS_NO_COUNTER)" in st.detail, st.detail


@pytest.mark.parametrize("how", ["lists-none", "no-such-set"])
def test_only_a_set_of_hardware_a_pc_may_lack_can_be_missing_without_a_failure(how):
    # A disk counter that lists no instance, or a GPU set that is not there, is a reading lag-doctor missed: the
    # absence that is fine belongs to the thermal zone and the energy meter alone
    fake = ({"none": {sysmon.D_IDLE}} if how == "lists-none"
            else {"add_errors": {sysmon.G_ADAPTER_DED: pdh.PDH_CSTATUS_NO_OBJECT}})
    _r, st, warm, _q = _sampled(lambda paths: FakePdh(paths, **fake))
    assert st.state == "partial", st
    assert sysmon.NO_ZONE not in st.detail and sysmon.NO_POWER_METER not in st.detail, st.detail
    assert set(sysmon.HARDWARE_NOTES) == {sysmon.T_TEMP, sysmon.T_PASSIVE, sysmon.E_POWER}
    if how == "lists-none":
        assert f"{sysmon.D_IDLE} gave no reading in {warm} of {warm} ticks" in st.detail, st.detail
    else:
        assert f"counter {sysmon.G_ADAPTER_DED} is unavailable (PDH_CSTATUS_NO_OBJECT)" in st.detail, st.detail


class ZoneGonePdh(FakePdh):
    """The thermal zone lists an instance on the first `gone_after` ticks, then none."""

    def __init__(self, paths, gone_after):
        super().__init__(paths)
        self.gone_after = gone_after

    def read(self, path):
        if path in sysmon.THERMAL_PATHS and self.ticks > self.gone_after:
            self.last_status[path] = pdh.PDH_NO_DATA
            return {}
        return super().read(path)


@pytest.mark.parametrize("gone_after", [1, 3])
def test_a_thermal_zone_that_read_and_then_listed_none_missed_those_readings(gone_after):
    # It was there (on the first tick alone, the baseline, or longer) and then was not: each tick after is a missed
    # reading, said as such, and the PC has a zone, so no note says it has none
    r, st, warm, _q = _sampled(lambda paths: ZoneGonePdh(paths, gone_after))
    missed = warm + 1 - gone_after
    assert sysmon.NO_ZONE not in st.detail, st.detail
    for path in sysmon.THERMAL_PATHS:
        assert f"{path} gave no reading in {missed} of {warm} ticks" in st.detail, st.detail
    assert st.state == ("partial" if missed == warm else "ok"), st
    limit = r["columns"][S.THERMAL_LIMIT_PCT]          # row j holds tick j + 2: the fake's 1.0 while the zone read
    assert limit == [1.0] * (gone_after - 1) + [None] * missed


def test_a_zone_that_no_tick_after_the_first_could_read_is_not_said_missing():
    # Every collect after the first failed: no warm tick read the zone, so nothing says whether it is there
    _r, st, warm, _q = _sampled(lambda paths: FakePdh(paths, fail=range(2, 10_000), none=sysmon.THERMAL_PATHS))
    assert f"PDH collect failed in {warm} of {warm + 1} ticks" in st.detail, st.detail
    assert sysmon.NO_ZONE not in st.detail and THERMAL_SET not in st.detail, st.detail


# ---------------------------------------------------------------- the energy meter ---

ENERGY_SET = r"\Energy Meter"


def test_the_sampler_records_each_ticks_own_processor_power():
    # Windows' meter already averages over the tick, so the row holds that tick's reading, never a mean over the
    # second before; a collect that failed is None in its row
    r, st, warm, _q = _sampled(lambda paths: FakePdh(paths, fail={4}))
    watts = r["columns"][S.CPU_POWER_W]           # row j holds tick j + 2: the fake's 20 W + 1 W per tick
    assert len(watts) == warm and watts[4 - 2] is None
    assert [w for j, w in enumerate(watts) if j != 2] == [pytest.approx(22.0 + j) for j in range(warm) if j != 2]
    assert st.state == "ok" and sysmon.NO_POWER_METER not in st.detail and ENERGY_SET not in st.detail, st.detail


class MetersOnlyPdh(FakePdh):
    """An energy meter that lists meters, none of them a processor package's (a PC whose RAPL has other domains)."""

    def read(self, path):
        if path == sysmon.E_POWER:
            self.last_status[path] = 0
            return {"RAPL_Package0_DRAM": 0.0, "_Total": 0.0}
        return super().read(path)


@pytest.mark.parametrize("how", ["no-such-set", "lists-none", "no-package"])
def test_a_pc_whose_energy_meter_has_no_processor_package_says_so_once_and_stays_ok(how):
    # Hardware the PC lacks, as a missing thermal zone is: the column stays None, every other column is recorded, and
    # the status says why in its own note instead of a failed reading
    make = {"no-such-set": lambda paths: FakePdh(paths, add_errors={sysmon.E_POWER: pdh.PDH_CSTATUS_NO_OBJECT}),
            "lists-none": lambda paths: FakePdh(paths, none={sysmon.E_POWER}),
            "no-package": lambda paths: MetersOnlyPdh(paths)}[how]
    r, st, warm, _q = _sampled(make)
    assert st.state == "ok", st
    assert st.detail.count(sysmon.NO_POWER_METER) == 1 and sysmon.NO_ZONE not in st.detail, st.detail
    assert ENERGY_SET not in st.detail and "unavailable" not in st.detail, st.detail
    assert len(r["columns"][S.T]) == warm and all(v is None for v in r["columns"][S.CPU_POWER_W])
    assert all(v is not None for v in r["columns"][S.RAM_AVAIL_MB])


def test_a_pc_lacking_both_says_each_once():
    no_set = dict.fromkeys((*sysmon.THERMAL_PATHS, sysmon.E_POWER), pdh.PDH_CSTATUS_NO_OBJECT)
    _r, st, _warm, _q = _sampled(lambda paths: FakePdh(paths, add_errors=no_set))
    assert st.state == "ok" and st.detail.count(sysmon.NO_ZONE) == 1, st.detail
    assert st.detail.count(sysmon.NO_POWER_METER) == 1, st.detail


@pytest.mark.parametrize("how", ["read-fails", "no-such-counter"])
def test_an_energy_meter_that_fails_another_way_is_a_failed_reading(how):
    fake = ({"never": {sysmon.E_POWER}} if how == "read-fails"
            else {"add_errors": {sysmon.E_POWER: pdh.PDH_CSTATUS_NO_COUNTER}})
    _r, st, warm, _q = _sampled(lambda paths: FakePdh(paths, **fake))
    assert st.state == "partial" and sysmon.NO_POWER_METER not in st.detail, st
    if how == "read-fails":
        assert f"{sysmon.E_POWER} gave no reading in {warm} of {warm} ticks" in st.detail, st.detail
    else:
        assert f"counter {sysmon.E_POWER} is unavailable (PDH_CSTATUS_NO_COUNTER)" in st.detail, st.detail


class PackageGonePdh(FakePdh):
    """The package's meter is listed on the first `gone_after` ticks, then only the other meters are."""

    def __init__(self, paths, gone_after):
        super().__init__(paths)
        self.gone_after = gone_after

    def read(self, path):
        got = super().read(path)
        if path == sysmon.E_POWER and self.ticks > self.gone_after:
            got = {k: v for k, v in got.items() if not k.endswith("_PKG")}
        return got


def test_a_package_meter_that_read_and_then_went_missed_those_readings():
    r, st, warm, _q = _sampled(lambda paths: PackageGonePdh(paths, 3))
    missed = warm + 1 - 3
    assert sysmon.NO_POWER_METER not in st.detail, st.detail
    assert f"{sysmon.E_POWER} gave no reading in {missed} of {warm} ticks" in st.detail, st.detail
    assert r["columns"][S.CPU_POWER_W] == [pytest.approx(22.0), pytest.approx(23.0)] + [None] * missed
    assert st.state == "ok", st                    # some ticks read it: missed readings, not a failed source


def test_a_layout_drift_keeps_the_counters_but_drops_the_process_data():
    def drift(snapshotter):
        raise RuntimeError("the NtQuerySystemInformation layout does not match")

    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05, pdh_factory=lambda paths: FakePdh(paths),
                      snapshotter=FakeSnap(), foreground=lambda: GAME, layout_check=drift)
    r = _run(s, 5, 0.05)
    cols = r["columns"]
    assert all(v is not None for v in cols[S.RAM_AVAIL_MB])
    assert all(v is None for v in cols[S.GAME_CPU_PCT]) and r["others"] == []
    st = s.status()
    assert st.state == "partial" and "process data is unavailable" in st.detail


def test_nothing_working_is_a_loud_failure():
    def no_pdh(paths):
        raise PdhError(0, "PdhOpenQueryW failed")

    def drift(snapshotter):
        raise RuntimeError("layout drifted")

    s = SystemSampler({"pid": GAME, "create_time": 1100}, pdh_factory=no_pdh, snapshotter=FakeSnap(),
                      layout_check=drift)
    s.start(clock.now())
    time.sleep(0.3)
    s.stop()
    st = s.status()
    assert st.state == "failed" and "PdhOpenQueryW" in st.detail and "layout drifted" in st.detail
    assert s.result()["columns"][S.T] == [] and s.result()["others"] == []


@pytest.mark.parametrize("bad", [{}, {"pid": 0, "create_time": 1}, {"pid": 8, "create_time": None},
                                 {"pid": "8", "create_time": 1}])
def test_a_target_without_an_identity_is_refused(bad):
    with pytest.raises(ValueError):
        SystemSampler(bad)


# ---------------------------------------------------------------- live ---

# Spins its main thread, then reports when, and how much CPU it really got (its own thread and process
# times): the independent readout the sampler is judged against, so a busy machine does not fail the test.
SPINNER = r"""
import os, subprocess, sys, time
delay, spin, depth = float(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3])
kid = None
if depth:
    kid = subprocess.Popen([sys.executable, "-I", "-c", sys.argv[4], sys.argv[1], sys.argv[2], "0", sys.argv[4]])
time.sleep(delay)
c0, p0, t0 = time.thread_time(), time.process_time(), time.perf_counter()
while time.perf_counter() < t0 + spin:
    pass
t1, c1, p1 = time.perf_counter(), time.thread_time(), time.process_time()
print("child" if depth else "grandchild", os.getpid(), repr(t0), repr(t1), repr(c1 - c0), repr(p1 - p0), flush=True)
if kid:
    kid.wait()
"""


def _windows_of_4(values):
    return [statistics.mean(values[i:i + 4]) for i in range(len(values) - 3)]


@pytest.mark.needs("thermal_zone")
def test_live_sampler_on_a_spinning_child_and_its_spinning_grandchild():
    child = subprocess.Popen([BASE_PYTHON, "-I", "-c", SPINNER, "1.0", "3.0", "1", SPINNER],
                             stdout=subprocess.PIPE, text=True)
    sampler = None
    try:
        target = tgt.find_target(pid=child.pid, sample_s=0)
        origin = clock.now()
        sampler = SystemSampler(target, service_names=sysmon.ServiceNames(lambda: {}))   # real PIDs, no services
        sampler.start(origin)
        spins = {}
        for _ in range(2):
            role, pid, t0, t1, thread_s, proc_s = child.stdout.readline().split()
            t0, t1 = float(t0) - origin, float(t1) - origin
            spins[role] = (int(pid), t0, t1, 100 * float(thread_s) / (t1 - t0), 100 * float(proc_s) / (t1 - t0))
        child.wait(timeout=10)
        time.sleep(0.6)
    finally:
        if sampler is not None:
            sampler.stop()
        if child.poll() is None:
            child.kill()
    r = sampler.result()
    cols = r["columns"]
    _pid, t0, t1, thread_share, proc_share = spins["child"]
    gpid, _g0, _g1, _gthread, g_share = spins["grandchild"]
    inside = [i for i, t in enumerate(cols[S.T]) if t0 + 0.3 <= t <= t1 - 0.05]
    assert len(inside) >= 8, (t0, t1, cols[S.T])
    top = [cols[S.GAME_TOP_THREAD_PCT][i] for i in inside]
    cpu = [cols[S.GAME_CPU_PCT][i] for i in inside]
    report = f"spinner's own share: thread {thread_share:.1f} %, process {proc_share:.1f} %; top {top}; cpu {cpu}"
    assert thread_share >= 60.0, f"the machine was too busy to judge: {report}"
    assert all(v <= 100.0 for v in top), report                          # each thread clamped
    assert abs(statistics.mean(top) - min(100.0, thread_share)) <= 8.0, report
    assert abs(statistics.mean(cpu) - proc_share) <= 10.0, report
    assert all(m >= 60.0 for m in _windows_of_4(top)), report             # near saturation in every 1 s window
    assert max(cpu) < 150.0, f"the grandchild's CPU was counted as the game's: {report}"
    rows = [row for row in r["others"] if t0 + 0.3 <= row[0] <= t1 - 0.05]
    gc = [next((o[2] for o in row[1] if o[0] == gpid), 0.0) for row in rows]
    assert abs(statistics.mean(gc) - g_share) <= 10.0, (gc, g_share)      # the grandchild is an "other"
    # ... in this session (ProcessIdToSessionId, read apart from the snapshot), its program outside System32
    listed = [o for row in rows for o in row[1] if o[0] == gpid]
    assert listed and all(o[7] == ntquery._own_session() and o[8] is False for o in listed), listed[:2]
    # ... with the RAM it alone holds and the memory committed to it, in whole MiB, once a second: a real reading,
    # never 0; the rows between say nothing of memory
    held = [o for o in listed if o[9:12] != [None, None, None]]
    assert held and all(type(o[9]) is int and o[9] > 0 and type(o[10]) is int and o[10] > 0 for o in held), held[:2]
    assert len(held) <= len(listed) // 2, listed[:6]
    assert {child.pid, gpid} <= set(r["game_pids"])
    assert cols[S.GAME_CPU_PCT][-1] is None and cols[S.GAME_THREADS][-1] is None
    assert all(cols[c][i] is not None for i in inside
               for c in (S.CPU_TOTAL_PCT, S.CPU_MAX_CORE_PCT, S.RAM_AVAIL_MB, S.COMMIT_PCT, S.DISK_BUSY_PCT))
    assert all(b > a for a, b in zip(cols[S.T], cols[S.T][1:]))
    ram = psutil.virtual_memory().available / MIB
    assert abs(cols[S.RAM_AVAIL_MB][-1] - ram) <= max(512, 0.05 * ram)
    st = sampler.status()
    assert st.state == "ok" and "exited" in st.detail, st
    cost = r["cost"]
    print(f"\nper-tick cost: median {cost['median_ms']} ms, mean {cost['mean_ms']} ms, max {cost['max_ms']} ms "
          f"over {cost['ticks']} ticks; status: {st.detail}")
    assert cost["median_ms"] < 50.0


def test_live_sampler_says_no_thermal_zone_exactly_where_none_is_declared():
    # No needs mark: on GitHub's runner, which declares thermal_zone absent, Windows lists no zone, and the note must
    # say so instead of a failed reading; on a PC with a zone (the owner's laptop) the note must not show, and the
    # zone's limit is read. The game is this test's own process; nothing reads the PC's services or program paths.
    absent = "thermal_zone" in capabilities.absent_capabilities(os.environ)
    me = ntquery.Snapshotter().snapshot()[os.getpid()]
    made = {}
    s = SystemSampler({"pid": me.pid, "create_time": me.create_time},
                      pdh_factory=lambda paths: made.setdefault("q", PdhQuery(paths)),
                      system_folders=sysmon.SystemFolders([SYS32], path_of=lambda pid: None),
                      service_names=sysmon.ServiceNames(lambda: {}))
    r = _run(s, 4, sysmon.PERIOD_S)
    st, q = s.status(), made["q"]
    # what PDH said of each thermal path, for the message: its add error, else its last read's status
    said = {path: pdh.status_name(q.add_errors[path]) if path in q.add_errors
            else pdh.status_name(q.last_status.get(path, 0)) for path in sysmon.THERMAL_PATHS}
    limit = r["columns"][S.THERMAL_LIMIT_PCT]
    assert len(limit) >= 3, (limit, st)
    if absent:
        assert sysmon.NO_ZONE in st.detail and THERMAL_SET not in st.detail, (st.detail, said)
        assert all(v is None for v in limit), (limit, said)
    else:
        assert sysmon.NO_ZONE not in st.detail, (st.detail, said)
        assert any(v is not None for v in limit), (limit, said)


ENERGY = r"\Energy Meter(*)\Energy"          # each meter's energy so far, in picowatt-hours (PDH's explain text)


def _package(name):
    """A processor package's meter, by this test's own reading of the name rather than the sampler's."""
    n = name.upper()
    return n.startswith("RAPL_PACKAGE") and n.endswith("_PKG") and n[12:-4].isdigit()


def test_live_sampler_reads_the_processors_power_exactly_where_windows_lists_a_package():
    # No needs mark: whether this PC's energy meter lists a processor package is asked of Windows apart from the
    # sampler, through a query of this test's own. Where it does (the owner's laptop), each row holds watts, and they
    # agree with the packages' own energy counter over the run, a reading of another counter in other units; where it
    # does not, the note says so and every row is None. The game is this test's own process.
    me = ntquery.Snapshotter().snapshot()[os.getpid()]
    made = {}
    s = SystemSampler({"pid": me.pid, "create_time": me.create_time},
                      pdh_factory=lambda paths: made.setdefault("q", PdhQuery(paths)),
                      system_folders=sysmon.SystemFolders([SYS32], path_of=lambda pid: None),
                      service_names=sysmon.ServiceNames(lambda: {}))
    probe = PdhQuery([ENERGY, r"\Memory\Available MBytes"])   # a second path, so a PC without the set still adds one
    try:
        probe.collect()
        e0, t0 = probe.read(ENERGY), time.perf_counter()
        r = _run(s, 9, sysmon.PERIOD_S)
        probe.collect()
        e1, t1 = probe.read(ENERGY), time.perf_counter()
    finally:
        probe.close()
    st, q = s.status(), made["q"]
    said = (pdh.status_name(q.add_errors[sysmon.E_POWER]) if sysmon.E_POWER in q.add_errors
            else pdh.status_name(q.last_status.get(sysmon.E_POWER, 0)))
    watts = r["columns"][S.CPU_POWER_W]
    assert len(watts) >= 6, (watts, st)
    packages = sorted(n for n in {*e0, *e1} if _package(n))
    if not packages:
        assert sysmon.NO_POWER_METER in st.detail and ENERGY_SET not in st.detail, (st.detail, said, sorted(e1))
        assert all(v is None for v in watts), (watts, said)
        return
    assert sysmon.NO_POWER_METER not in st.detail and ENERGY_SET not in st.detail, (st.detail, said)
    assert all(v is not None and 0 < v < 1000 for v in watts), (watts, said)
    # 1 pWh is 3.6e-9 J; the energy window holds the sampler's run with a little on either side
    assert all(e0.get(n) is not None and e1.get(n) is not None for n in packages), (e0, e1)
    from_energy = sum(e1[n] - e0[n] for n in packages) * 3.6e-9 / (t1 - t0)
    mean = statistics.mean(watts)
    assert abs(mean - from_energy) <= max(3.0, 0.25 * from_energy), (watts, from_energy, packages)
    print(f"\nprocessor power: rows {[round(w, 1) for w in watts]} W, mean {mean:.1f} W; "
          f"from the energy counter {from_energy:.1f} W")


class ChurnSnap(FakeSnap):
    """FakeSnap plus a new short-lived process every call: the others row lists a different one each tick."""

    def snapshot(self, threads_for=()):
        procs = super().snapshot(threads_for)
        procs[5000 + self.calls] = p(5000 + self.calls, 400_000, create=9000 + self.calls, name="churn.exe")
        return procs


def test_the_sampler_keeps_where_each_process_runs_only_while_it_is_listed():
    asked = []
    names = {CHILD: "x.exe", 300: "other.exe"}
    folders = sysmon.SystemFolders([SYS32], path_of=lambda pid: asked.append(pid) or (
        rf"{SYS32}\{names.get(pid, 'churn.exe')}"))
    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05,
                      pdh_factory=lambda paths: FakePdh(paths), snapshotter=ChurnSnap(), foreground=lambda: GAME,
                      layout_check=lambda snapshotter: None, system_folders=folders)
    r = _run(s, 10, 0.05)
    churned = {pid for pid in asked if pid >= 5000}
    assert len(churned) >= 6, asked                       # a new process listed at nearly every tick
    # CHILD, 300, this tick's and the last memory tick's (kept for the next memory tick): never every one seen
    assert len(folders._seen) <= 4, folders._seen
    assert all(len(o) == 13 for _t, row in r["others"] for o in row)


# ---------------------------------------------------------------- video encoding by other programs ---

# One read as this laptop's counters give it (measured 2026-11-30): every process with a context on an adapter has an
# instance for each of its engines. The NVIDIA GPU lists a VideoEncode engine; the Intel one lists VideoDecode and
# VideoProcessing and no VideoEncode, so its VideoDecode is the codec.
RECORDING = {
    eng(GAME, 0x10F83, 0, "3D"): 70.0, eng(GAME, 0x10F83, 6, "VideoEncode"): 30.0,    # the game's own: never counted
    eng(50, 0x10F83, 0, "3D"): 0.0, eng(50, 0x10F83, 6, "VideoEncode"): 12.0,         # Game Bar's service host
    eng(70, 0x10F83, 6, "VideoEncode"): 5.0,                                          # a second recorder, same engine
    eng(4, 0x10F83, 6, "VideoEncode"): 0.0, eng(4, 0x10F83, 2, "VideoDecode"): 0.0,
    eng(60, 0x10F83, 2, "VideoDecode"): 20.0,             # video playing on the NVIDIA GPU, which has an encoder
    eng(61, 0x10C49, 1, "VideoDecode"): 7.0,              # ... and on the Intel GPU, which has none: the codec
    eng(61, 0x10C49, 4, "VideoDecode"): 3.0,              # its second one: a process's busiest engine counts
    eng(62, 0x10C49, 3, "VideoProcessing"): 9.0,          # never an engine that encodes
}


def test_a_read_gives_each_other_programs_use_of_an_engine_able_to_encode():
    s = sysmon.gpu_sample(RECORDING, GAME)
    assert s.encode == {50: (12.0, "encode"), 70: (5.0, "encode"), 61: (7.0, "codec")}
    assert s.encode_other == 17.0          # both recorders share one engine: summed, as Task Manager does
    assert sysmon.gpu_sample({eng(GAME, 0x10F83, 6, "VideoEncode"): 30.0}, GAME).encode_other == 0.0
    assert sysmon.gpu_sample({}, GAME) is None
    # the kinds, one at a time: VideoEncode anywhere; VideoDecode and VideoCodec only where no VideoEncode is listed
    assert sysmon.encode_kind("VideoEncode", NV, {NV}) == "encode" and sysmon.encode_kind("VideoEncode", NV, set())
    assert sysmon.encode_kind("VideoDecode", NV, {NV}) is None and sysmon.encode_kind("VideoCodec", NV, {NV}) is None
    assert sysmon.encode_kind("VideoDecode", INTEL, {NV}) == "codec"
    assert sysmon.encode_kind("VideoCodec", INTEL, {NV}) == "codec"
    assert sysmon.encode_kind("VideoProcessing", INTEL, {NV}) is None and sysmon.encode_kind("3D", INTEL, set()) is None


def test_a_read_that_lists_no_engine_able_to_encode_is_no_reading_of_one():
    # "not measured is not fine": 0 says the engines were read and nobody used one
    assert sysmon.gpu_sample({eng(GAME, 0x10F83, 0, "3D"): 60.0, eng(50, 0x10F83, 3, "Copy"): 2.0},
                             GAME).encode_other is None
    assert sysmon.gpu_sample({eng(50, 0x10F83, 6, "VideoEncode"): None, eng(50, 0x10F83, 0, "3D"): None},
                             GAME).encode_other is None
    assert sysmon.encode_columns([sysmon.gpu_sample({eng(50, 0x10F83, 0, "3D"): 5.0}, GAME)]) == \
        {S.OTHER_ENCODE_PCT: None}
    # an encoder whose readings all failed still says the adapter has one: its decoder is no codec
    s = sysmon.gpu_sample({eng(50, 0x10F83, 6, "VideoEncode"): None, eng(60, 0x10F83, 2, "VideoDecode"): 20.0}, GAME)
    assert s.encode == {} and s.encode_other is None


def test_a_programs_figure_on_the_games_gpu_leaves_out_the_engines_able_to_encode():
    # the game shares its 3D engine, never an encoder: Game Bar's service host reads 0 there, and a recorder that
    # composes on the 3D engine while it encodes reads its 3D use, not its encoder's
    s = sysmon.gpu_sample(RECORDING | {eng(80, 0x10F83, 0, "3D"): 15.0, eng(80, 0x10F83, 6, "VideoEncode"): 22.0}, GAME)
    assert s.per_pid_adapter[(50, NV)] == 0.0 and s.per_pid_adapter[(80, NV)] == 15.0
    assert s.per_pid[80] == 22.0 and s.encode[80] == (22.0, "encode")     # its busiest engine anywhere: unchanged
    assert (61, INTEL) not in s.per_pid_adapter                            # its only engine there is the codec
    rows = sysmon.top_others([(80, "obs64.exe", 1.0, 0.0, 1080, 1, None, None),
                              (50, "svchost.exe", 0.0, 0.0, 1050, 1, None, None)], [s], NV)
    assert [(r[0], r[6], r[12][0]) for r in rows] == [(80, 15.0, 22.0), (50, 0.0, 12.0)]


def test_the_games_child_processes_never_count_in_the_encoding_column():
    read = {eng(GAME, 0x10F83, 6, "VideoEncode"): 30.0, eng(CHILD, 0x10F83, 6, "VideoEncode"): 9.0,
            eng(70, 0x10F83, 6, "VideoEncode"): 2.0}
    assert sysmon.gpu_sample(read, GAME).encode_other == 11.0
    s = sysmon.gpu_sample(read, GAME, game_pids={GAME, CHILD})
    assert s.encode_other == 2.0 and s.encode[CHILD] == (9.0, "encode")     # the table still lists the child


class ChildEncodesPdh(FakePdh):
    """The game draws on the NVIDIA GPU, and its own child process encodes there."""

    def read(self, path):
        if path == sysmon.G_ENGINE:
            return {eng(GAME, 0x10F83, 0, "3D"): 60.0, eng(CHILD, 0x10F83, 6, "VideoEncode"): 9.0}
        return super().read(path)


def test_the_sampler_leaves_the_games_child_processes_out_of_the_encoding_column():
    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05,
                      pdh_factory=lambda paths: ChildEncodesPdh(paths), snapshotter=FakeSnap(),
                      foreground=lambda: GAME, layout_check=lambda snapshotter: None, system_folders=NO_FOLDERS,
                      service_names=sysmon.ServiceNames(lambda: {}))
    r = _run(s, 8, 0.05)
    assert r["game_pids"] == [GAME, CHILD] and r["columns"][S.OTHER_ENCODE_PCT][-1] == 0.0


def test_a_programs_video_encode_reading_counts_before_its_codec_one():
    # an idle encoder is no use: every process with a context on the NVIDIA GPU has one at 0
    s = sysmon.gpu_sample({eng(70, 0x10C49, 1, "VideoDecode"): 9.0, eng(70, 0x10F83, 6, "VideoEncode"): 0.0}, GAME)
    assert s.encode == {70: (9.0, "codec")}
    # the same program decodes on the Intel GPU, which has no encoder, and encodes on the NVIDIA one
    s = sysmon.gpu_sample({eng(70, 0x10C49, 1, "VideoDecode"): 9.0, eng(70, 0x10F83, 6, "VideoEncode"): 3.0}, GAME)
    assert s.encode == {70: (3.0, "encode")}
    s = sysmon.gpu_sample({eng(70, 0x10F83, 6, "VideoEncode"): 3.0, eng(70, 0x10C49, 1, "VideoDecode"): 9.0}, GAME)
    assert s.encode == {70: (3.0, "encode")}


def test_the_encoding_figures_clamp_the_mean_never_a_sample():
    # single GPU Engine samples reached 3,652 % (WT verify log 13): clamped after the mean, like the other GPU columns
    big = GpuSample({}, {}, {}, {}, {}, {50: (3652.0, "encode")}, 3652.0)
    quiet = GpuSample({}, {}, {}, {}, {}, {}, 0.0)
    assert sysmon.encode_columns([big, quiet, quiet, quiet]) == {S.OTHER_ENCODE_PCT: 100.0}
    assert sysmon.pid_encode([big, quiet, quiet, quiet], 50) == (100.0, "encode")
    under = GpuSample({}, {}, {}, {}, {}, {50: (360.0, "encode")}, 360.0)
    assert sysmon.encode_columns([under, quiet, quiet, quiet]) == {S.OTHER_ENCODE_PCT: 90.0}
    assert sysmon.pid_encode([under, quiet, quiet, quiet], 50) == (90.0, "encode")


def test_the_encoding_column_and_a_programs_share_are_means_over_the_window():
    one = sysmon.gpu_sample(RECORDING, GAME)
    idle = sysmon.gpu_sample({eng(50, 0x10F83, 6, "VideoEncode"): 0.0}, GAME)
    window = [one, None, idle, one]
    assert sysmon.encode_columns(window) == {S.OTHER_ENCODE_PCT: pytest.approx(34.0 / 3)}   # a failed read is no 0
    assert sysmon.encode_columns([None, None]) == {S.OTHER_ENCODE_PCT: None}
    assert sysmon.encode_columns([GpuSample({}, {}, {}, {})]) == {S.OTHER_ENCODE_PCT: None}  # not reduced for it
    assert sysmon.pid_encode(window, 50) == (pytest.approx(8.0), "encode")      # the idle read counts as 0
    assert sysmon.pid_encode(window, 61) == (pytest.approx(14.0 / 3), "codec")
    assert sysmon.pid_encode(window, 60) is None and sysmon.pid_encode([None], 50) is None


def test_top_others_lists_every_program_that_encoded_with_the_services_it_runs():
    busy = [(pid, f"p{pid}.exe", float(pid), 0.0, 1000 + pid, 1, None, None) for pid in range(100, 112)]
    quiet = [(50, "svchost.exe", 0.0, 0.0, 1050, 1, None, None), (70, "obs64.exe", 0.0, 0.0, 1070, 1, None, None),
             (61, "msedge.exe", 0.0, 0.0, 1061, 1, None, None)]
    asked = []

    def services(pid, created, name):
        asked.append((pid, created, name))
        return ("BcastDVRUserService_1a2b3c",) if pid == 50 else ()

    window = [sysmon.gpu_sample(RECORDING, GAME)]
    rows = sysmon.top_others(busy + quiet, window, NV, services=services)
    by_pid = {r[0]: r for r in rows}
    # the 8 busiest by CPU, and then every program that encoded, though none of them used a CPU
    assert [r[0] for r in rows] == [111, 110, 109, 108, 107, 106, 105, 104, 50, 61, 70]
    assert by_pid[50][12] == [12.0, "encode", ["BcastDVRUserService_1a2b3c"]]
    assert by_pid[70][12] == [5.0, "encode", []] and by_pid[61][12] == [7.0, "codec", []]
    assert all(by_pid[pid][12] is None for pid in range(104, 112))
    assert sorted(asked) == [(50, 1050, "svchost.exe"), (61, 1061, "msedge.exe"), (70, 1070, "obs64.exe")]
    # at most n_encode of them, the busiest first; and one under ENCODE_LIST_PCT is no encoder
    assert [r[0] for r in sysmon.top_others(quiet, window, NV, n=0, n_encode=2, services=services)] == [50, 61]
    faint = [sysmon.gpu_sample({eng(50, 0x10F83, 6, "VideoEncode"): sysmon.ENCODE_LIST_PCT / 2}, GAME)]
    assert sysmon.top_others(quiet, faint, NV, n=0, services=services) == []


def test_the_list_floor_is_at_or_under_the_analysis_floor_so_each_encoder_it_counts_is_named():
    from lagdoctor.analysis import rules
    assert 0 < sysmon.ENCODE_LIST_PCT <= rules.ENCODE_PCT


def test_service_names_reads_the_list_once_per_process_keeps_it_while_listed_and_retries_a_refusal_later():
    calls, now = [], [100.0]
    answers = [OSError(5, "Access is denied"), {50: ("BcastDVRUserService_1a2b3c",), 9: ("Spooler",)}]

    def listing():
        calls.append(now[0])
        got = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(got, OSError):
            raise got
        return got

    names = sysmon.ServiceNames(listing, clock=lambda: now[0])
    assert names(50, 1050, "svchost.exe") is None and "could not be read" in names.problem      # refused: unread
    now[0] += sysmon.SERVICES_RETRY_S / 2
    assert names(50, 1050, "svchost.exe") is None and len(calls) == 1           # not asked again so soon
    now[0] += sysmon.SERVICES_RETRY_S / 2
    assert names(50, 1050, "svchost.exe") == ("BcastDVRUserService_1a2b3c",) and len(calls) == 2
    assert names(51, 1051, "obs64.exe") == () and len(calls) == 2         # the same row: the same list answers
    names.keep([[50, "svchost.exe", 0, 0, 0, 1050], [51, "obs64.exe", 0, 0, 0, 1051]])      # the row ends
    assert names(50, 1050) == ("BcastDVRUserService_1a2b3c",) and len(calls) == 2        # kept: no second list
    assert names(52, 1052, "obs64.exe") == () and len(calls) == 3         # a new one in the next row: a new list
    names.keep([[51, "obs64.exe", 0, 0, 0, 1051]])                                # 50 is no longer listed
    assert names(51, 1051) == () and len(calls) == 3                      # still listed: kept
    assert names(50, 1050) == ("BcastDVRUserService_1a2b3c",) and len(calls) == 4
    assert names(50, 2050) == ("BcastDVRUserService_1a2b3c",) and len(calls) == 4  # a new process, the same row


def test_a_list_read_for_one_row_never_answers_a_process_of_the_next():
    # Game Bar's service host may start after a list was read: only a list read after the snapshot that named a
    # process may answer it, so the list is forgotten when its row ends
    lists = [{100: ("Spooler",)}, {100: ("Spooler",), 200: ("BcastDVRUserService_1a2b3c",)}]
    names = sysmon.ServiceNames(lambda: lists.pop(0))
    assert names(100, 1, "spoolsv.exe") == ("Spooler",)
    names.keep([[100, "spoolsv.exe", 0, 0, 0, 1]])
    assert names(200, 2, "svchost.exe") == ("BcastDVRUserService_1a2b3c",)


class RecordingPdh(FakePdh):
    """The game draws on the NVIDIA GPU while Game Bar's service host encodes on it, from the third read on."""

    def read(self, path):
        if path == sysmon.G_ENGINE:
            got = {eng(GAME, 0x10F83, 0, "3D"): 60.0, eng(50, 0x10F83, 6, "VideoEncode"): 0.0,
                   eng(4, 0x10F83, 6, "VideoEncode"): 0.0}
            if self.ticks >= 3:
                got[eng(50, 0x10F83, 6, "VideoEncode")] = 16.0
            return got
        return super().read(path)


class RecordingSnap(FakeSnap):
    def snapshot(self, threads_for=()):
        procs = super().snapshot(threads_for)
        procs[50] = p(50, 0, create=1050, name="svchost.exe", session=1)
        return procs


def test_the_sampler_records_other_programs_video_encoding_and_names_game_bars_service():
    asked = []

    def listing():
        asked.append(1)
        return {50: ("BcastDVRUserService_1a2b3c",), 300: ("MadeUpSvc",)}

    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05,
                      pdh_factory=lambda paths: RecordingPdh(paths), snapshotter=RecordingSnap(),
                      foreground=lambda: GAME, layout_check=lambda snapshotter: None,
                      system_folders=NO_FOLDERS, service_names=sysmon.ServiceNames(listing))
    r = _run(s, 9, 0.05)
    col = r["columns"][S.OTHER_ENCODE_PCT]
    assert col[0] == 0.0 and col[-1] == pytest.approx(16.0)       # read before it began: 0, not None
    rows = [{o[0]: o for o in row} for _t, row in r["others"]]
    assert 50 not in rows[0] and rows[-1][50][12] == [16.0, "encode", ["BcastDVRUserService_1a2b3c"]]
    assert all(o[12] is None for row in rows for pid, o in row.items() if pid != 50)
    assert len(asked) == 1                                         # the list was read once, for the one encoder
    assert "services" not in s.status().detail


class EncodeThenStopPdh(RecordingPdh):
    """Game Bar's service host encodes for two reads only, then not at all."""

    def read(self, path):
        got = super().read(path)
        if path == sysmon.G_ENGINE and self.ticks > 4:
            got[eng(50, 0x10F83, 6, "VideoEncode")] = 0.0
        return got


def test_the_sampler_forgets_a_programs_services_once_it_is_no_longer_listed():
    names = sysmon.ServiceNames(lambda: {50: ("BcastDVRUserService_1a2b3c",)})
    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05,
                      pdh_factory=lambda paths: EncodeThenStopPdh(paths), snapshotter=RecordingSnap(),
                      foreground=lambda: GAME, layout_check=lambda snapshotter: None, system_folders=NO_FOLDERS,
                      service_names=names)
    r = _run(s, 12, 0.05)
    assert any(50 in {o[0] for o in row} for _t, row in r["others"])            # it was listed while it encoded
    assert 50 not in {o[0] for o in r["others"][-1][1]} and names._seen == {}    # ... and forgotten since


NO_FOLDERS = sysmon.SystemFolders([SYS32], path_of=lambda pid: None)     # never this PC's paths for made-up PIDs


class FiveEncodersPdh(FakePdh):
    """Five programs encode on the NVIDIA GPU at once, process 54 the least."""

    def read(self, path):
        if path == sysmon.G_ENGINE:
            return {eng(GAME, 0x10F83, 0, "3D"): 60.0,
                    **{eng(pid, 0x10F83, 6, "VideoEncode"): 10.0 - (pid - 50) for pid in range(50, 55)}}
        if path == sysmon.G_PROC_DED:
            return {}
        return super().read(path)


class FiveEncodersSnap(FakeSnap):
    """The five, idle on the CPU, behind eight busier programs; process 54 holds the most RAM of anyone, so the memory
    picks list it too."""

    def snapshot(self, threads_for=()):
        procs = super().snapshot(threads_for)
        for pid in range(400, 408):
            procs[pid] = p(pid, self.calls * 2_000_000, create=1000 + pid, name="busy.exe")
        for pid in range(50, 55):
            procs[pid] = p(pid, 0, create=1000 + pid, name="enc.exe", session=1,
                           wsp=(4000 if pid == 54 else 1) * MIB, priv=MIB)
        return procs


def test_the_sampler_keeps_the_services_of_an_encoder_the_memory_picks_list_between_memory_readings():
    # only 4 encoders are listed every tick; the fifth only by the memory picks, once a second: its answer is kept
    # between those, as the folder answers are, so it costs one list
    asked = []

    def listing():
        asked.append(1)
        return {}

    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05, memory_every_s=0.2,
                      pdh_factory=lambda paths: FiveEncodersPdh(paths), snapshotter=FiveEncodersSnap(),
                      foreground=lambda: GAME, layout_check=lambda snapshotter: None, system_folders=NO_FOLDERS,
                      service_names=sysmon.ServiceNames(listing))
    r = _run(s, 16, 0.05)
    rows = [{o[0] for o in row} for _t, row in r["others"]]
    assert sum(54 in row for row in rows) >= 3 and sum(54 not in row for row in rows) >= 3, rows
    assert len(asked) == 1, len(asked)            # one list for the five, however often 54 left the row


def test_the_guard_keeps_a_samplers_default_from_the_real_service_list(monkeypatch):
    from tests import conftest
    guard = conftest.service_list_guard(monkeypatch, allowed=False)
    caught = next(guard)
    assert sysmon.ServiceNames()(50, 1050, "svchost.exe") is None and len(caught) == 1
    with pytest.raises(AssertionError, match="real list of running services"):
        next(guard)


def test_an_unread_service_list_is_said_in_the_status():
    def refuse():
        raise OSError(5, "Access is denied")

    s = SystemSampler({"pid": GAME, "create_time": 1100}, period_s=0.05,
                      pdh_factory=lambda paths: RecordingPdh(paths), snapshotter=RecordingSnap(),
                      foreground=lambda: GAME, layout_check=lambda snapshotter: None,
                      system_folders=NO_FOLDERS, service_names=sysmon.ServiceNames(refuse))
    r = _run(s, 8, 0.05)
    assert r["others"][-1][1] and {o[0]: o for o in r["others"][-1][1]}[50][12] == [16.0, "encode", None]
    assert "the list of Windows services could not be read" in s.status().detail
