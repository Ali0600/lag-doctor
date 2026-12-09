"""Watts: the processor package's power the system sampler records (cpu_power_w) through the analysis, the summary and
Compare, and the watts the NVIDIA GPU and the processor gave off while heat held the GPU down with the CPU and GPU
fans at full speed (attribute.heat_watts), in the GPU heat finding's fan line, the stats, the summary and Compare.

The sampler's own reading of Windows' energy meter is tested in tests/test_sysmon_sampler.py.
"""
from __future__ import annotations

import dataclasses
import json
import math

import pytest

from lagdoctor.analysis import attribute, crop
from lagdoctor.analysis.diagnose import diagnose
from lagdoctor.app import views
from lagdoctor.model import S, Capture
from lagdoctor.report import labels, summary
from tests import synth
from tests.test_analysis_rules import GPU_BOUND, NV, is_finding, make, run
from tests.test_app_views import demo, entries_of  # noqa: F401 - demo is a fixture
from tests.test_fans import fan_table

# ------------------------------------------------------------------------------------ the processor's power ---


def test_the_diagnosis_keeps_the_processors_median_power_and_the_summary_carries_it(tmp_path):
    cap = synth.capture(synth.frames_table([1000.0 / 60] * 600),
                        synth.system_table(10.0, cpu_total_pct=10.0, cpu_power_w=lambda t: 20.0 + t), duration=10.0)
    cap.sources = synth.sources(("frames", "system"))
    d = diagnose(cap)
    assert d.stats["cpu_power_w"] == pytest.approx(25.125)          # 40 rows, 20.25 to 30 W: the middle two's mean
    out = summary.build(d, cap, "watch")
    assert out["cpu_power_w"] == pytest.approx(25.125)
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps(out), encoding="utf-8")
    assert summary.read(tmp_path)["cpu_power_w"] == pytest.approx(25.125)
    assert summary.headroom_fields({})["cpu_power_w"] is None         # a summary from before the column


def test_the_analysis_reads_only_a_processor_power_over_0_and_under_1_kw():
    bad = {1.0: 0.0, 2.0: -3.0, 3.0: 1000.0, 4.0: 1e300, 5.0: math.nan, 6.0: math.inf, 7.0: None, 8.0: "27"}
    cap = synth.capture(system=synth.system_table(10.0, cpu_power_w=lambda t: bad.get(t, 27.0 if t < 9.5 else 999.9)))
    got = dict(attribute.cpu_power_readings(cap))
    assert not set(got) & set(bad) and got[9.0] == 27.0 and got[10.0] == 999.9
    assert len(got) == 40 - len(bad)
    assert attribute.cpu_power_stats(cap) == {"cpu_power_w": 27.0}


@pytest.mark.parametrize("table", [{}, synth.system_table(5.0), synth.system_table(5.0, cpu_power_w=0.0)],
                         ids=["no-table", "no-reading", "never-read"])
def test_without_a_processor_power_reading_the_stat_is_none(table):
    assert attribute.cpu_power_stats(synth.capture(system=table)) == {"cpu_power_w": None}


def test_an_older_capture_without_the_column_reads_none():
    system = synth.system_table(5.0, cpu_total_pct=10.0)
    del system[S.CPU_POWER_W]
    assert attribute.cpu_power_stats(synth.capture(system=system)) == {"cpu_power_w": None}


def test_a_measured_part_and_a_saved_capture_keep_the_processors_power(tmp_path):
    cap = synth.capture(synth.frames_table([1000.0 / 60] * 5700),
                        synth.system_table(100.0, cpu_total_pct=10.0, cpu_power_w=lambda t: 10.0 + t), duration=100.0)
    cap.sources = synth.sources(("frames", "system"))
    part = crop.crop(cap, 40.0, 80.0)
    times = part.system[S.T]
    assert times[0] >= 40.0 and times[-1] <= 80.0
    assert part.system[S.CPU_POWER_W] == [pytest.approx(10.0 + t) for t in times]
    assert attribute.cpu_power_stats(part)["cpu_power_w"] == pytest.approx(70.0)
    back = Capture.load(cap.save(tmp_path / "c.ldcap.json.gz"))
    assert back.system[S.CPU_POWER_W] == cap.system[S.CPU_POWER_W]


def test_the_processors_power_column_is_labelled_in_plain_words():
    assert labels.COLUMNS[S.CPU_POWER_W] == ("processor power, the whole chip", "W")
    assert S.CPU_POWER_W in S.ALL


def compare_rows(a, b):
    return {r["name"]: r for r in views.compare_view(a, b)["numbers"]}


def test_compare_puts_each_recordings_processor_and_gpu_power_side_by_side(demo):  # noqa: F811 - the fixture
    home, _ = demo
    a, b = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)    # its setup save left out
    a = dataclasses.replace(a, summary=dict(a.summary, cpu_power_w=27.4, gpu_power_w=61.6))
    b = dataclasses.replace(b, summary=dict(b.summary, cpu_power_w=31.0, gpu_power_w=None))
    rows = compare_rows(a, b)
    assert rows["Power drawn (median)"] == {"name": "Power drawn (median)", "a": "processor 27 W, NVIDIA GPU 62 W",
                                            "b": "processor 31 W", "better": None}
    gpu_only = dataclasses.replace(b, summary=dict(b.summary, cpu_power_w=None, gpu_power_w=1250.0))
    assert compare_rows(a, gpu_only)["Power drawn (median)"]["b"] == "NVIDIA GPU 1,250 W"
    neither = dataclasses.replace(b, summary=dict(b.summary, cpu_power_w=None, gpu_power_w=None))
    assert compare_rows(a, neither)["Power drawn (median)"]["b"] == "-"
    old = dataclasses.replace(a, summary={k: v for k, v in a.summary.items() if k not in ("cpu_power_w", "gpu_power_w")})
    assert compare_rows(old, b)["Power drawn (median)"]["a"] == "-"
    names = [r["name"] for r in views.compare_view(a, b)["numbers"]]
    assert names.index("Fans (median)") < names.index("Power drawn (median)") < names.index(
        "Watts at the heat limit (fans full)") < names.index("Headroom")


# ------------------------------------------------------------------- the watts given off at the heat limit ---

SECONDS = 400                    # NVML's readings at 1 to 400 s: heat named from the first, so 241 to 400 count
HEAT = "sw_thermal_slowdown"


def system(seconds=SECONDS, cpu=None):
    """System rows every 0.25 s; the processor 40 W on whole seconds and 20 W between (cpu=None), so the mean over a
    reading's (t - 1, t] is 25 W, over [t - 1, t] 28 W and over (t - 1, t) 20 W."""
    return synth.system_table(seconds, game_gpu_pct=98.0,
                              cpu_power_w=cpu if cpu is not None else (lambda t: 40.0 if t == int(t) else 20.0))


def hot(seconds=SECONDS, *, watts=None, reasons=HEAT, temp=87.0, cpu=None, fans=None, sys_=None):
    """A recording of a laptop GPU held down by heat: NVIDIA readings once a second, the GPU drawing 75 W in the first
    4 minutes and 62 W after (watts=None), the CPU and GPU fans at 6,700 RPM (fans=None)."""
    gpu = synth.gpu_table(seconds, nv_util_pct=99.0, nv_throttle_pct=97.0, nv_power_cap_pct=0.0, nv_temp_c=temp,
                          nv_clock_mhz=780, nv_clock_max_mhz=2100, nv_power_limit_w=102.8,
                          nv_power_w=watts if watts is not None else (lambda t: 75.0 if t <= 240 else 62.0),
                          nv_reasons=reasons)
    cap = make(adapter=NV, ok=("frames", "system", "gpu", "fans"), gpu=gpu, duration=float(seconds),
               system=sys_ if sys_ is not None else system(seconds, cpu),
               inventory={"nvidia": {"clock_max_mhz": 2100, "temp_target_c": 87, "power_default_w": 80.0}})
    cap.fans = fans if fans is not None else fan_table(float(seconds), cpu_fan_rpm=6700, gpu_fan_rpm=6700)
    return cap


def figure(cap):
    got = attribute.heat_watts(cap)
    return None if got is None else (got["gpu_w"], got["temp_c"], got["cpu_w"], got["readings"])


def test_the_watts_at_the_heat_limit_are_the_medians_after_the_first_4_minutes_with_the_fans_full():
    assert figure(hot()) == (62.0, 87.0, pytest.approx(25.0), 160)


def test_the_first_4_minutes_after_heat_first_held_it_leave_the_figure():
    # heat named from 101 s on (idle before): 341 to 400 count, exactly the 60 needed, and none of the first 4 minutes
    late = hot(reasons=lambda t: "gpu_idle" if t <= 100 else HEAT, watts=lambda t: 75.0 if t <= 340 else 62.0)
    assert figure(late) == (62.0, 87.0, pytest.approx(25.0), 60)
    assert attribute.HEAT_SOAK_S == 240.0


@pytest.mark.parametrize("seconds, n", [(299, None), (300, 60)])
def test_the_figure_needs_60_readings(seconds, n):
    got = figure(hot(seconds))
    assert (got and got[3]) == n


def test_idle_readings_and_readings_that_name_no_heat_leave_the_figure():
    # 301 to 340 idle (naming heat too) and 341 to 360 at the power cap alone: 241-300 and 361-400 count, drawing 62 W
    def why(t):
        return "gpu_idle,sw_thermal_slowdown" if 300 < t <= 340 else ("sw_power_cap" if 340 < t <= 360 else HEAT)

    def w(t):
        return 75.0 if t <= 240 or 300 < t <= 360 else 62.0

    assert figure(hot(reasons=why, watts=w)) == (62.0, 87.0, pytest.approx(25.0), 100)


def test_readings_without_a_power_leave_the_figure():
    w = {t: v for t, v in zip(range(241, 301), [None, -1.0, 2500.0, math.nan] * 15)}
    assert figure(hot(watts=lambda t: w.get(t, 75.0 if t <= 240 else 62.0))) == (62.0, 87.0, pytest.approx(25.0), 100)


@pytest.mark.parametrize("fan", ["cpu_fan_rpm", "gpu_fan_rpm"])
def test_a_reading_counts_only_with_both_the_cpu_and_the_gpu_fan_at_full_speed(fan):
    # one fan at 5,000 (under 0.9 of its 6,700) from 301 to 400: only 241 to 300 count, the GPU drawing 62 W there
    slowed = {"cpu_fan_rpm": 6700, "gpu_fan_rpm": 6700, fan: lambda t: 5000 if t > 300 else 6700}
    got = figure(hot(fans=fan_table(float(SECONDS), **slowed), watts=lambda t: 62.0 if 240 < t <= 300 else 90.0))
    assert got == (62.0, 87.0, pytest.approx(25.0), 60)
    # a laptop with only one of the two read gives no figure
    one = {"cpu_fan_rpm": None, "gpu_fan_rpm": None, fan: 6700}
    assert figure(hot(fans=fan_table(float(SECONDS), **one))) is None


@pytest.mark.parametrize("rpm, counts", [(6100, True), (6000, False)])
def test_full_speed_is_nine_tenths_of_the_fans_fastest(rpm, counts):
    # the fans ran 6,700 in the first 4 minutes; after, 6,100 is 0.91 of it, 6,000 0.896
    fans = fan_table(float(SECONDS), cpu_fan_rpm=lambda t: 6700 if t <= 240 else rpm, gpu_fan_rpm=6700)
    assert (figure(hot(fans=fans)) is not None) is counts


@pytest.mark.parametrize("rpm, n", [(5500, 160), (5400, 60)])
def test_full_speed_is_at_least_the_slowest_top_speed_known_for_an_asus_fan(rpm, n):
    # 5,800 RPM to 300 s, so the fans are judged "full"; then `rpm`, within nine tenths of 5,800 (5,220) either way:
    # 5,500 still counts, 5,400 does not, so only 241 to 300 count
    def speed(t):
        return 5800 if t <= 300 else rpm

    cap = hot(fans=fan_table(float(SECONDS), cpu_fan_rpm=speed, gpu_fan_rpm=speed))
    assert attribute.fan_verdict(cap).kind == "full"
    assert figure(cap) == (62.0, 87.0, pytest.approx(25.0), n)


def test_a_reading_counts_only_with_a_fan_reading_within_a_second():
    # the fans were last read at 320 s: the readings from 322 s on have none within FAN_NEAR_S; 241 to 321 count
    fans = fan_table(320.0, cpu_fan_rpm=6700, gpu_fan_rpm=6700)
    assert figure(hot(fans=fans, watts=lambda t: 62.0 if 240 < t <= 321 else 90.0)) == (
        62.0, 87.0, pytest.approx(25.0), 81)


def test_the_processors_watts_are_the_mean_over_the_second_up_to_each_reading():
    # (t - 1, t]: not the row at t - 1, but the one at t (DESIGN: NVML's own period)
    assert figure(hot())[2] == pytest.approx(25.0)
    # one second wide: with the processor's watts rising as the time, a reading's mean is t - 0.375 (over two seconds
    # it would be t - 0.875), and the median over 241 to 400 s is 320.5 - 0.375
    assert figure(hot(sys_=system(cpu=lambda t: t)))[2] == pytest.approx(320.125)
    # the processor's rows ending before 300 s: the readings after have none, so they say nothing
    early = synth.system_table(300.0, game_gpu_pct=98.0, cpu_power_w=lambda t: 30.0)
    assert figure(hot(sys_=early)) == (62.0, 87.0, pytest.approx(30.0), 160)


@pytest.mark.parametrize("sys_", [synth.system_table(SECONDS, game_gpu_pct=98.0),
                                  synth.system_table(SECONDS, game_gpu_pct=98.0, cpu_power_w=0.0)],
                         ids=["no-reading", "never-read"])
def test_without_the_processors_power_the_figure_is_the_gpus_alone(sys_):
    assert figure(hot(sys_=sys_)) == (62.0, 87.0, None, 160)


def test_without_its_temperature_the_figure_says_none():
    assert figure(hot(temp=None)) == (62.0, None, pytest.approx(25.0), 160)


def throttle(cap):
    return run("gpu_throttle", cap, stats={"avg_fps": 58.0}, bound=GPU_BOUND)


FULL = ("While heat held it down, the CPU fan ran at a median 6,700 RPM and the GPU fan at 6,700 RPM; the fastest they "
        "ran in the capture was 6,700 and 6,700 RPM. The CPU and GPU fans held near their fastest, at or past 5,500 "
        "RPM, the slowest top speed known for an ASUS laptop fan, so they were likely at full speed, and the cooler "
        "itself, not a fan setting, likely the limit")


def test_the_gpu_heat_finding_says_the_watts_given_off_with_the_fans_full_in_its_fan_line():
    res = throttle(hot())
    assert is_finding(res)
    assert res.evidence[2].text == (FULL + "; from 4 minutes after heat first held it, with the CPU and GPU fans at full "
                                    "speed, the GPU gave off a median 62 W at 87 °C and the processor 25 W.")
    assert res.evidence[1].text.startswith("While heat held it down, it ran at a median 780 MHz")
    short = throttle(hot(200))                                   # no figure: the line as it was
    assert is_finding(short) and short.evidence[2].text == FULL + "."
    assert res.score == short.score and res.confidence == short.confidence      # context, never scored
    no_cpu = throttle(hot(sys_=synth.system_table(SECONDS, game_gpu_pct=98.0)))
    assert no_cpu.evidence[2].text.endswith(", the GPU gave off a median 62 W at 87 °C.")


def assert_no_figure(cap):
    """No watts at the heat limit anywhere: not the figure, not the stats, not the GPU heat finding's fan line."""
    assert figure(cap) is None
    assert {k: v for k, v in attribute.nvidia_stats(cap).items() if k.startswith("heat_")} == {
        "heat_gpu_w": None, "heat_cpu_w": None, "heat_temp_c": None}
    res = throttle(cap)
    assert is_finding(res)
    fans = [ev.text for ev in res.evidence if "the CPU fan ran at a median" in ev.text]       # the fan line is said
    assert len(fans) == 1 and not any("gave off" in ev.text for ev in res.evidence)


@pytest.mark.parametrize("reasons", ["hw_power_brake_slowdown", "sw_thermal_slowdown,hw_slowdown"],
                         ids=["power-brake", "hw-slowdown"])
def test_no_figure_where_the_power_brake_or_nvidias_hw_slowdown_was_named(reasons):
    # every reading would count by its own fans (6,700 RPM, 4 minutes in), but what held the GPU may be the brake,
    # which more cooling may not lift: the fans get no verdict, and the watts would not measure the cooler
    cap = hot(reasons=reasons)
    assert attribute.held_by(cap) == "heat or its power brake" and attribute.fan_verdict(cap) is None
    assert_no_figure(cap)


@pytest.mark.parametrize("seconds, slow_rpm, until, kind", [(400, 5400, 300, "unknown"), (900, 3800, 780, "held")])
def test_no_figure_unless_the_fan_verdict_is_full(seconds, slow_rpm, until, kind):
    # the fans ran slower until `until`, then at 6,700 RPM: the 100 or 120 readings after count by their own fans,
    # but the verdict over the whole hold is not "full", and the line saying so would end with the fans at full speed
    def speed(t):
        return slow_rpm if t <= until else 6700

    cap = hot(seconds, fans=fan_table(float(seconds), cpu_fan_rpm=speed, gpu_fan_rpm=speed))
    assert attribute.fan_verdict(cap).kind == kind
    assert_no_figure(cap)


def test_the_stats_and_the_summary_keep_the_watts_at_the_heat_limit(tmp_path):
    cap = hot()
    s = attribute.nvidia_stats(cap)
    assert (s["heat_gpu_w"], s["heat_temp_c"], s["heat_cpu_w"]) == (62.0, 87.0, pytest.approx(25.0))
    assert {k: v for k, v in attribute.nvidia_stats(hot(200)).items() if k.startswith("heat_")} == {
        "heat_gpu_w": None, "heat_cpu_w": None, "heat_temp_c": None}
    fields = summary.headroom_fields(s)
    assert (fields["heat_gpu_w"], fields["heat_temp_c"], fields["heat_cpu_w"]) == (62.0, 87.0, pytest.approx(25.0))
    assert all(summary.headroom_fields({})[k] is None for k in ("heat_gpu_w", "heat_cpu_w", "heat_temp_c"))


def test_compare_shows_the_watts_at_the_heat_limit_with_the_fans_full(demo):  # noqa: F811 - the fixture
    home, _ = demo
    a, b = (e for e in entries_of(home) if e.game == "Demo Racer" and e.is_recording)    # its setup save left out
    a = dataclasses.replace(a, summary=dict(a.summary, heat_gpu_w=61.6, heat_cpu_w=27.2, heat_temp_c=87.0))
    b = dataclasses.replace(b, summary=dict(b.summary, heat_gpu_w=64.0, heat_cpu_w=None, heat_temp_c=86.4))
    rows = compare_rows(a, b)
    name = "Watts at the heat limit (fans full)"
    assert rows[name] == {"name": name, "a": "GPU 62 W at 87 °C + processor 27 W", "b": "GPU 64 W at 86 °C",
                          "better": None}
    none = dataclasses.replace(b, summary=dict(b.summary, heat_gpu_w=None, heat_cpu_w=30.0, heat_temp_c=87.0))
    assert compare_rows(a, none)[name]["b"] == "-"                   # no GPU figure: no figure at all
    old = dataclasses.replace(a, summary={k: v for k, v in a.summary.items() if not k.startswith("heat_")})
    assert compare_rows(old, b)[name]["a"] == "-"
