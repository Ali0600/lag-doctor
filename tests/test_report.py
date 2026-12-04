"""The console and HTML reports: escaping, self-containment, spikes survive, honesty about gaps."""
from __future__ import annotations

import base64
import os
import re
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

from lagdoctor.analysis.diagnose import diagnose
from lagdoctor.model import (F, N, S, Capture, Diagnosis, Evidence, Finding, FixSuggestion, LagEvent,
                             SeriesBuilder, SourceStatus)
from lagdoctor.report import charts, console, html as html_report, labels
from lagdoctor.winapi import nvapi
from lagdoctor.winapi import power as winapi_power
from tests import synth

EVIL = '<script>alert(1)</script>'
EVIL_ATTR = '"><img src=x onerror=alert(1)>'


def make_capture(name="game.exe", n_frames=3000, spike_at=(1000,), with_frames=True, adapter_name="RTX"):
    t, ms, x = [], [], 0.0
    for i in range(n_frames):
        f = 400.0 if i in spike_at else 8.33
        t.append(x)
        ms.append(f)
        x += f / 1000
    sysb = SeriesBuilder(S.ALL)
    netb = SeriesBuilder(N.ALL)
    k = 0
    while k * 0.25 < x:
        sysb.add(t=k * 0.25, game_gpu_pct=97.0, game_top_thread_pct=40.0, cpu_total_pct=20.0,
                 vram_used_mb=6000.0, game_shared_mb=300.0)
        netb.add(t=k * 0.25, gw_rtt_ms=3.0, inet_rtt_ms=None if k % 40 == 7 else 24.0)
        k += 1
    sources = {"frames": SourceStatus("ok", tool="PresentMon 2.6.0") if with_frames else
               SourceStatus("unavailable", "PresentMon needs admin rights (access denied)"),
               "system": SourceStatus("ok"), "network": SourceStatus("ok"),
               "net_flows": SourceStatus("unavailable", "needs ETW rights")}
    return Capture(
        started_at="2026-11-04T15:30:00+00:00", clock_origin=100.0, duration_s=x,
        target={"pid": 1, "name": name, "adapter_luid": "0x00000000_0x0000AAAA"}, sources=sources,
        inventory={"os": {"name": "Windows 11 Home", "build": 26200},
                   "cpu": {"name": "i7", "cores": 10, "threads": 16, "hybrid": True}, "ram_gb": 31.6,
                   "adapters": [{"luid": "0x00000000_0x0000AAAA", "name": adapter_name, "vendor": "NVIDIA",
                                 "vram_mb": 8192, "integrated": False}],
                   "displays": [{"device": r"\\.\DISPLAY1", "name": "Panel", "internal": True, "primary": True,
                                 "width": 2560, "height": 1440, "hz": 144.0, "max_hz": 165.0}]},
        frames={F.T: t, F.FRAME_MS: ms} if with_frames else {},
        system=sysb.build(), network=netb.build(), marks=[5.0])


def make_diagnosis(headline="Your game stutters while loading from disk.", evidence_text="19 of 23 stutters"):
    return Diagnosis(
        lag_type="stutter", headline=headline,
        stats={"frames": 3000, "avg_fps": 87.0, "low1_fps": 31.0, "stutters_per_min": 4.4,
               "worst_frame_ms": 400.0, "refresh_hz": 144.0, "ping_inet_ms": 24.0, "loss_pct": 2.5},
        events=[LagEvent(id=1, kind="stutter", t_start=8.3, t_end=8.7, severity=400.0,
                         detail={"worst_t": 8.33}, causes=["asset_streaming"]),
                LagEvent(id=2, kind="fps_drop", t_start=12.0, t_end=15.0, severity=35.0, causes=["background_cpu"])],
        findings=[Finding(cause="asset_streaming", title="The game stalls while loading from disk",
                          category="stutter", confidence="high", score=0.9, summary="It reads mid-frame.",
                          evidence=[Evidence(evidence_text)],
                          fixes=[FixSuggestion("Move the game to an SSD", "Steam: Properties > Installed Files"),
                                 FixSuggestion("Use the High performance power plan", fix_id="power_plan",
                                               needs_restart="game")])],
        measured={"frames": "ok", "net_flows": "needs ETW rights"})


class TagBalance(HTMLParser):
    VOID = {"meta", "br", "circle", "line", "rect", "path", "i"}

    def __init__(self):
        super().__init__()
        self.stack, self.errors, self.tags = [], [], []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.tags.append(tag)

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"unexpected </{tag}> with open {self.stack[-3:]}")
        else:
            self.stack.pop()


def test_html_is_self_contained_with_no_script_or_url():
    page = html_report.render(make_diagnosis(), make_capture())
    low = page.lower()
    for bad in ("<script", "http:", "https:", " src=", "href=", "url(", "<link", "@import"):
        assert bad not in low, bad
    assert "@media (prefers-color-scheme: dark)" in page


def test_untrusted_strings_are_escaped_everywhere():
    cap = make_capture(name=EVIL, adapter_name=EVIL_ATTR)
    page = html_report.render(make_diagnosis(headline=EVIL, evidence_text=EVIL_ATTR), cap)
    assert "<script" not in page.lower()
    assert "<img" not in page.lower()
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    p = TagBalance()
    p.feed(page)
    assert "img" not in p.tags and "script" not in p.tags


def test_html_tags_are_balanced():
    p = TagBalance()
    p.feed(html_report.render(make_diagnosis(), make_capture()))
    assert p.errors == [] and p.stack == []


def test_downsampling_keeps_a_single_spike_among_many_smooth_frames():
    xs = [i * 0.008 for i in range(100_000)]
    ys = [8.0] * 100_000
    ys[61_234] = 400.0
    pts = [p for p in charts.downsample(xs, ys, 0.0, xs[-1], 900, agg="max") if p]
    assert max(y for _, y in pts) == 400.0
    mean_pts = [p for p in charts.downsample(xs, ys, 0.0, xs[-1], 900, agg="mean") if p]
    # Averaging would have hidden it: that bucket's mean is (110 * 8 + 400) / 111 = 11.5 ms.
    assert max(y for _, y in mean_pts) == pytest.approx(11.53, abs=0.01)


def test_the_frame_chart_draws_the_spike_at_the_top():
    cap = make_capture(n_frames=20_000, spike_at=(15_000,))
    page = html_report.render(make_diagnosis(), cap)
    svg = page[page.index("<h2>Frame times</h2>"):page.index("<h2>What is causing it</h2>")]
    d = re.search(r'<path class="ln s1" d="([^"]+)"', svg).group(1)
    ys = [float(m) for m in re.findall(r"[ML][\d.]+,([\d.]+)", d)]
    assert min(ys) == pytest.approx(charts.TOP, abs=0.2)     # the highest point sits at the plot's top edge


def test_missing_sources_are_reported_not_hidden():
    cap = make_capture(with_frames=False)
    page = html_report.render(make_diagnosis(), cap)
    assert "Not measured" in page
    assert "PresentMon needs admin rights" in page
    assert "needs ETW rights" in page
    text = console.render(make_diagnosis(), cap)
    assert "Not measured, so not ruled out" in text and "PresentMon needs admin rights" in text


def _visible(page: str) -> str:
    """The HTML report's text as a reader sees it: no style block, no tags, entities decoded."""
    import html
    return html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<style>.*?</style>", "", page, flags=re.S)))


def test_missing_sources_are_named_in_words_in_both_reports():
    # Ids like net_flows are jargon: each report names a source as a player would (literals here, not
    # labels.SOURCES). A source the labels do not know is still listed, and so is a standard source the capture
    # never recorded, which only the HTML report listed before.
    cap = make_capture(with_frames=False)               # frames and net_flows unavailable, no "gpu" source at all
    cap.sources["future_probe"] = SourceStatus("failed", "it crashed")
    cap.sources["odd"] = "damaged"                       # not a SourceStatus: a damaged capture file
    d = make_diagnosis()
    d.measured = {"gpu": "not recorded in this capture", "system": "ok", "net_flows": "needs ETW rights",
                  "latency_probe": "ok"}                 # measured, though the capture's own list lacks it
    text = " ".join(console.render(d, cap, width=300).split())
    page = " ".join(_visible(html_report.render(d, cap)).split())
    for out in (text, page):
        assert "frame timing (PresentMon): PresentMon needs admin rights (access denied)" in out
        assert out.count("the game's own network traffic (ETW): needs ETW rights") == 1
        assert "NVIDIA telemetry (NVML): not recorded in this capture" in out
        assert "future probe: it crashed" in out
        assert "odd: not measured" in out
        assert "the system sampler:" not in out and "latency probe:" not in out
        assert not re.search(r"\b(net_flows|future_probe)\b", out)


def test_a_pc_listing_no_nvidia_gpu_is_said_once_in_both_reports():
    # A capture whose start found no NVIDIA GPU listed says so where an older one said "not recorded in this capture"
    # (kept above): once, in Not measured; a cause that needed the NVIDIA GPU points there, never repeating it
    from lagdoctor.capture.session import NO_NVIDIA
    cap = make_capture(adapter_name="Radeon RX")
    cap.inventory["adapters"][0]["vendor"] = "amd"
    cap.sources["gpu"] = SourceStatus("off", NO_NVIDIA)
    d = diagnose(cap)
    assert d.measured["gpu"] == NO_NVIDIA and d.unchecked["gpu_throttle"] == labels.needs_source("gpu")
    text = " ".join(console.render(d, cap, width=300).split())
    page = " ".join(_visible(html_report.render(d, cap)).split())
    for out in (text, page):
        assert out.count(NO_NVIDIA) == 1 and f"NVIDIA telemetry (NVML): {NO_NVIDIA}" in out
        assert "NVIDIA telemetry (NVML): not recorded in this capture" not in out
    assert labels.sources_without_hardware(cap.sources) == frozenset({"gpu"})


def test_a_pc_with_no_thermal_zone_says_its_cpu_heat_limit_was_not_read_once_in_both_reports():
    # The system sampler stays "ok" there (every other column was read), so only its note knows the zone is missing:
    # Not measured names the CPU's heat limit once, and an ok sampler without the note, or a failed one, never does
    from lagdoctor.capture.sysmon import NO_ZONE
    line = "the CPU's heat limit (ACPI thermal zone): this PC has none: Windows lists no thermal zone"
    cap = make_capture()
    cap.sources["system"] = SourceStatus("ok", f"120 rows at 4 Hz; {NO_ZONE}")
    d = diagnose(cap)
    text = " ".join(console.render(d, cap, width=300).split())
    page = " ".join(_visible(html_report.render(d, cap)).split())
    for out in (text, page):
        assert out.count(line) == 1, out
        assert "the system sampler" not in out
    assert labels.NO_ZONE_LINE in labels.not_measured(cap.sources, d.measured)
    for other in (SourceStatus("ok", "120 rows at 4 Hz"), SourceStatus("partial", NO_ZONE)):
        assert labels.NO_ZONE_LINE not in labels.not_measured({"system": other}, {}), other


def test_a_pc_with_no_processor_power_meter_says_its_power_was_not_read_once_in_both_reports():
    # As the thermal zone: only the ok sampler's own note knows the meter is missing, and each line shows once, in the
    # order the sampler's notes give
    from lagdoctor.capture.sysmon import NO_POWER_METER, NO_ZONE
    line = ("the processor's power (Windows' energy meter): this PC has none: Windows lists no power meter for its "
            "processor")
    cap = make_capture()
    cap.sources["system"] = SourceStatus("ok", f"120 rows at 4 Hz; {NO_POWER_METER}")
    d = diagnose(cap)
    text = " ".join(console.render(d, cap, width=300).split())
    page = " ".join(_visible(html_report.render(d, cap)).split())
    for out in (text, page):
        assert out.count(line) == 1, out
        assert "heat limit (ACPI thermal zone)" not in out and "the system sampler" not in out
    assert labels.not_measured(cap.sources, d.measured).count(labels.NO_POWER_LINE) == 1
    assert labels.NO_ZONE_LINE not in labels.not_measured(cap.sources, d.measured)
    both = {"system": SourceStatus("ok", f"120 rows at 4 Hz; {NO_ZONE}; {NO_POWER_METER}")}
    assert labels.not_measured(both, {}) == [labels.NO_ZONE_LINE, labels.NO_POWER_LINE]
    for other in (SourceStatus("ok", "120 rows at 4 Hz"), SourceStatus("partial", NO_POWER_METER)):
        assert labels.NO_POWER_LINE not in labels.not_measured({"system": other}, {}), other


def _absence_cases():
    from lagdoctor.capture.fanmon import NO_DEVICE, TOOL
    from lagdoctor.capture.session import NO_NVIDIA
    return [
        ({"gpu": SourceStatus("off", NO_NVIDIA)}, {"gpu"}),
        ({"fans": SourceStatus("unavailable", NO_DEVICE, TOOL)}, {"fans"}),
        ({"gpu": SourceStatus("off", NO_NVIDIA), "fans": SourceStatus("unavailable", NO_DEVICE, TOOL)},
         {"gpu", "fans"}),
        # no proof: a game on another GPU, NVML missing on an NVIDIA PC, a choice, a failure, refused access
        ({"gpu": SourceStatus("off", "the game renders on Intel(R) UHD Graphics (intel), not an NVIDIA GPU; NVML was "
                                     "not started, so a sleeping NVIDIA GPU stays asleep")}, set()),
        ({"gpu": SourceStatus("unavailable", "NVML did not load and nvidia-smi was not found")}, set()),
        ({"gpu": SourceStatus("off", "turned off for this recording (--no-network)")}, set()),
        ({"gpu": SourceStatus("failed", NO_NVIDIA)}, set()),                 # the words, in another state
        ({"gpu": SourceStatus("ok")}, set()),
        ({"fans": SourceStatus("unavailable", "Windows refused lag-doctor access to the ASUS System Control "
                                              "Interface", TOOL)}, set()),
        ({"fans": SourceStatus("failed", NO_DEVICE, TOOL)}, set()),
        ({"fans": SourceStatus("off", NO_DEVICE, TOOL)}, set()),
        ({"gpu": "damaged", "fans": {"state": "unavailable", "detail": NO_DEVICE}}, set()),     # not SourceStatus
        ({}, set()),
        ("damaged", set()),
        (None, set()),
    ]


def test_only_the_missing_hardwares_own_reason_hides_its_charts():
    for sources, absent in _absence_cases():
        assert labels.sources_without_hardware(sources) == frozenset(absent), sources


def test_lost_pings_are_drawn_as_marks():
    page = html_report.render(make_diagnosis(), make_capture())
    net = page[page.index("<h2>Network</h2>"):page.index("<h2>Worst moments</h2>")]
    assert "lost ping (internet)" in net
    assert net.count('<circle class="dot bad"') >= 2


def test_fix_commands_and_restart_notes_are_shown():
    page = html_report.render(make_diagnosis(), make_capture())
    assert "lagdoctor fix power_plan" in page
    assert "Restart the game afterwards." in page
    assert "lagdoctor undo" in page


def test_console_is_ascii_and_wrapped_even_with_unicode_input():
    d = make_diagnosis(headline="Your game \u201cstutters\u201d \u2013 often\u2026 " * 8)
    text = console.render(d, make_capture(), width=80)
    assert text.isascii()
    assert all(len(line) <= 80 for line in text.splitlines()), max(text.splitlines(), key=len)
    # The command sits alone on its own line, so a copy never picks up prose or a line break.
    assert "       run: lagdoctor fix power_plan" in text.splitlines()


def test_the_console_writes_the_degree_sign_as_plain_text():
    # Wording, first capture: "The GPU reached 89 ?C", as the console had no ASCII form for the degree sign
    d = make_diagnosis(evidence_text="The GPU reached 89 °C, at or above its 75 °C target temperature.")
    text = " ".join(console.render(d, make_capture()).split())
    assert "The GPU reached 89 C, at or above its 75 C target temperature." in text


def test_the_console_writes_a_no_break_space_as_a_space():
    # Text from Windows (an error message in a source's reason) can hold one; an edit once retyped the console's entry
    # for it as a plain space, so it printed as "?"
    cap = make_capture()
    cap.sources["net_flows"] = SourceStatus("unavailable", "needs ETW rights:" + chr(0xA0) + "access denied")
    text = " ".join(console.render(make_diagnosis(), cap).split())
    assert "needs ETW rights: access denied" in text


def test_write_is_atomic(tmp_path):
    out = html_report.write(make_diagnosis(), make_capture(), tmp_path / "report.html")
    assert out.read_text(encoding="utf-8").startswith("<!doctype html>")
    assert not list(tmp_path.glob("*.tmp"))


def _segments(path_d: str) -> int:
    return path_d.count("M")


def test_a_line_sampled_more_sparsely_than_pixels_stays_continuous():
    # 4 samples a second over 168 s on a ~900-pixel chart: many pixel columns have no sample.
    xs = [i * 0.25 for i in range(672)]
    ch = charts.Chart("t", 0.0, 168.0, 0.0, 100.0).line(xs, [50.0] * len(xs), "s1", "load", agg="mean")
    d = re.search(r'd="([^"]+)"', ch.svg()).group(1)
    assert _segments(d) == 1, f"line broke into {_segments(d)} pieces"


def test_a_real_missing_value_still_breaks_the_line():
    xs = [i * 0.25 for i in range(672)]
    ys = [50.0] * len(xs)
    for i in range(300, 304):          # a whole second of lost samples
        ys[i] = None
    ch = charts.Chart("t", 0.0, 168.0, 0.0, 100.0).line(xs, ys, "s1", "load", agg="mean")
    d = re.search(r'd="([^"]+)"', ch.svg()).group(1)
    assert _segments(d) == 2


def test_spikes_cut_off_at_the_top_are_explained():
    page = html_report.render(make_diagnosis(), make_capture())
    assert "cut off at the top; the worst took 400 ms" in page


def test_charts_leave_out_points_that_are_not_sane_numbers():
    # A15 at the charts' own seam: a damaged capture can put anything in a column
    assert [charts.number(v) for v in (3, 2.5, -1e7, 1e7 + 1, float("nan"), float("inf"), "4", True, None)] == \
        [3.0, 2.5, -1e7, None, None, None, None, None, None]
    assert charts.fmt_elapsed(75.4) == "1m 15s" and charts.fmt_elapsed(-3) == "0s"
    assert [charts.fmt_elapsed(v) for v in (None, float("nan"), 1e308, "soon")] == ["-"] * 4
    xs = [0.0, "x", float("nan"), 1e308, 2.0, 3.0, None]
    ys = [5.0, 5.0, 5.0, 5.0, "busy", float("inf"), 5.0]
    pts = charts.downsample(xs, ys, 0.0, 4.0, 4)
    assert pts == [(0.5, 5.0), None, None]          # x junk dropped; y junk at 2 and 3 s is a gap
    ch = charts.Chart("t", float("nan"), "end", None, float("inf"))
    assert (ch.x0, ch.x1, ch.y0, ch.y1) == (0.0, 1.0, 0.0, 1.0)
    ch = charts.Chart("t", 0.0, 10.0, 0.0, 100.0)
    ch.dots([(1.0, 50.0), ("x", 50.0), (2.0, float("nan")), (1e308, 1.0)], "bad", "stutter")
    ch.vline("later", "mark", "m").vline(float("nan"), "mark", "m").vline(1e308, "mark", "m").vline(5.0, "mark", "m")
    ch.band(None, 5.0, "drop", "d").band(2.0, "soon", "drop", "d").band(2.0, 4.0, "drop", "d")
    ch.hline(float("nan"), "ref", "r").hline("x", "ref", "r").hline(50.0, "ref", "r")
    svg = ch.svg()
    assert svg.count("<circle") == 1 and svg.count('class="vl mark"') == 1
    assert svg.count('class="band drop"') == 1 and svg.count('class="hl ref"') == 1
    assert "nan" not in svg.lower() and "inf" not in svg.lower()


def test_time_ticks_land_on_clock_friendly_steps():
    assert charts.time_ticks(0, 168, 8) == [0, 30, 60, 90, 120, 150]
    assert charts.time_ticks(0, 3600, 8) == [0, 600, 1200, 1800, 2400, 3000, 3600]
    assert charts.time_ticks(0, 20, 8) == [0, 5, 10, 15, 20]


def test_nice_ticks_and_clock_format_literal_points():
    assert charts.nice_ticks(0, 100, 4) == [0, 25, 50, 75, 100]
    assert charts.nice_ticks(0, 40, 4) == [0, 10, 20, 30, 40]
    assert charts.nice_ticks(0, 300, 8) == [0, 50, 100, 150, 200, 250, 300]
    # wording: m:ss beside a 12:17 start time read as times of day ("13:22"); time into the recording reads as such
    assert [charts.fmt_elapsed(v) for v in (0, 44.6, 75.4, 120.0, 805.0, 3600, 3725.2)] == \
        ["0s", "45s", "1m 15s", "2m", "13m 25s", "1h 00m 00s", "1h 02m 05s"]


def test_checked_and_fine_and_could_not_check_are_both_shown():
    d = make_diagnosis()
    d.cleared = {"gpu_throttle": "the GPU held 2100 MHz with no throttle reason for the whole capture"}
    d.unchecked = {"driver_dpc": "interrupt counters were not readable"}
    page = html_report.render(d, make_capture())
    assert "<h2>Checked and fine</h2>" in page
    assert "<strong>GPU heat and power limits</strong>: the GPU held 2100 MHz" in page
    assert "Causes that could not be checked" in page
    assert "<strong>driver delays (DPC and interrupts)</strong>: interrupt counters were not readable" in page
    text = console.render(d, make_capture())
    # Topics, not problem labels: "checked and fine: the GPU slowing down" would say the opposite.
    assert "Checked and fine: GPU heat and power limits" in text
    assert "- driver delays (DPC and interrupts): interrupt counters were not readable" in text


def test_nothing_cleared_means_no_checked_and_fine_section():
    page = html_report.render(make_diagnosis(), make_capture())
    assert "Checked and fine" not in page
    assert "Checked and fine" not in console.render(make_diagnosis(), make_capture())


def test_the_limited_by_tile_shows_the_bound_verdict():
    d = make_diagnosis()
    d.stats["bound"] = "cpu_main"
    page = html_report.render(d, make_capture())
    assert '<div class="v">CPU (1 thread)</div><div class="k">Limited by</div>' in page
    assert "limited by CPU (1 thread)" in console.render(d, make_capture())
    d.stats.pop("bound")
    assert '<div class="v">-</div><div class="k">Limited by</div>' in html_report.render(d, make_capture())


def test_the_frame_chart_uses_only_the_main_swap_chain():
    cap = make_capture(n_frames=3000, spike_at=())
    n = len(cap.frames[F.T])
    cap.frames[F.SWAP_CHAIN] = ["0x1A2B"] * n
    cap.frames[F.SWAP_CHAIN][500] = "0x0"            # one frame of a side chain ...
    cap.frames[F.FRAME_MS][500] = 900.0              # ... that is very slow
    d = make_diagnosis()
    d.stats["main_chain"] = "0x1A2B"
    assert "the worst took 900 ms" not in html_report.render(d, cap)
    d.stats.pop("main_chain")                        # without a main chain every frame is charted
    assert "the worst took 900 ms" in html_report.render(d, cap)


def test_causes_blocked_by_the_same_missing_source_are_listed_together():
    from lagdoctor.report import labels
    frames, network = labels.needs_source("frames"), labels.needs_source("network")
    groups = labels.group_unchecked({"game_stall": frames + "; press the lag key", "gpu_limit": frames,
                                     "vsync_judder": frames, "wifi_weak": network})
    # wording: several topics share "these need ..."; one keeps "needs ..."; topics sort whatever their case
    assert groups == [("these need frame timing (PresentMon), which was not recorded (see Not measured)",
                       ["the game waiting on itself", "the GPU as the frame-rate limit", "VSync judder"]),
                      ("needs the ping and Wi-Fi monitor, which was not recorded (see Not measured)", ["Wi-Fi signal"])]


def test_every_cause_has_a_problem_label_and_a_neutral_topic():
    import re
    from pathlib import Path
    from lagdoctor.analysis import attribute, rules
    from lagdoctor.report import labels
    src = (Path(__file__).resolve().parents[1] / "lagdoctor" / "analysis" / "attribute.py").read_text(encoding="utf-8")
    # a cause named by a module constant counts too; the game's memory is the one signal built as a _Cause that is no
    # cause (it never reaches ev.causes, tests/test_analysis_frames_attribute.py), so it alone is left out
    built = {lit or getattr(attribute, const) for lit, const in re.findall(r'_Cause\((?:"([a-z_]+)"|([A-Z][A-Z_]*))', src)}
    assert attribute.MEMORY_SIGNAL in built
    produced = {r.cause for r in rules.RULES} | (built - {attribute.MEMORY_SIGNAL}) | {"game_stall", "gpu_spike"}
    assert len(produced) > 30                       # the scan found the real lists, not nothing
    assert produced <= set(labels.CAUSES), sorted(produced - set(labels.CAUSES))
    assert set(labels.TOPICS) == set(labels.CAUSES), sorted(set(labels.TOPICS) ^ set(labels.CAUSES))


def test_the_settings_check_up_reads_as_a_check_up():
    cap = make_capture(with_frames=False)
    d = make_diagnosis(headline="Frame timing was not measured (not recorded in this capture), so ...")
    d.unchecked = {f"c{i}": "needs frame timing (PresentMon), which was not measured: not recorded" for i in range(30)}
    text = console.render(d, cap, checkup=True)
    assert text.startswith("lag-doctor settings check-up (no game recorded")
    assert "VERDICT" not in text and "Frame timing was not measured" not in text and "fps |" not in text
    assert "Settings that can cost performance" in text
    assert "Not checked without a recording (30 more causes" in text and "lagdoctor watch" in text
    assert "Could not check:" not in text and "Not measured, so not ruled out" not in text


def test_lost_pings_come_from_the_collectors_record_not_from_every_gap():
    cap = make_capture()
    n_none = sum(1 for v in cap.network[N.INET_RTT_MS] if v is None)
    assert n_none >= 2
    cap.net_flows = {"lost": {"internet": [1.75]}}          # only one of those gaps was a probe that got no reply
    net = html_report.render(make_diagnosis(), cap)
    net = net[net.index("<h2>Network</h2>"):net.index("<h2>Worst moments</h2>")]
    assert net.count('<circle class="dot bad"') == 1


def section(page: str, heading: str) -> str:
    """The HTML between <h2>heading</h2> and the next <h2>."""
    start = page.index(f"<h2>{heading}</h2>")
    nxt = page.find("<h2>", start + 4)
    return page[start:nxt if nxt >= 0 else len(page)]


FIRST_CAPTURE_WHY = ("frame timing was skipped: PresentMon 2.6.0 is not installed (C:\\Users\\x\\AppData\\Local\\"
                     "lag-doctor\\presentmon\\2.6.0\\PresentMon-2.6.0-x64.exe). Run `lagdoctor setup` to download it.")


@pytest.mark.parametrize("why, short", [
    (FIRST_CAPTURE_WHY, "PresentMon 2.6.0 is not installed"),
    ("it needs admin rights or membership of Performance Log Users (see `lagdoctor setup`)",
     "it needs admin rights or membership of Performance Log Users"),
    ("PresentMon needs admin rights or Performance Log Users: access denied",
     "PresentMon needs admin rights or Performance Log Users"),
    ("PresentMon could not be started: [WinError 2] The system cannot find the file", "PresentMon could not be started"),
    ("turned off for this recording (--no-network)", "turned off for this recording"),
    ("C:\\Tools\\PresentMon.exe does not exist", "see Not measured"),          # a path is no short reason
    ("`lagdoctor setup` first", "see Not measured"), ("", "see Not measured"), (None, "see Not measured")])
def test_the_verdict_gets_a_short_reason_and_the_not_measured_list_the_whole_one(why, short):
    # Wording: the verdict wrapped the whole PresentMon message in brackets, path and command included
    assert labels.short_reason(why) == short


def test_a_reason_never_repeats_the_source_it_is_listed_under():
    # Wording: "frame timing (PresentMon): frame timing was skipped: ...", in every list
    missing = labels.not_measured({"frames": SourceStatus("off", FIRST_CAPTURE_WHY)}, {})
    assert missing == [("frame timing (PresentMon)", FIRST_CAPTURE_WHY[len("frame timing was skipped: "):])]
    assert labels.not_measured({"frames": SourceStatus("off", "skipped by hand")}, {})[0][1] == "skipped by hand"


def test_the_report_path_is_on_a_line_of_its_own_and_no_line_breaks_at_a_hyphen():
    # Wording: the console wrapped the report path at "lag-" (textwrap breaks on hyphens by default)
    path = "C:\\Users\\someone\\AppData\\Local\\lag-doctor\\sessions\\20261105-121740-ff7rebirth\\report.html"
    cap = make_capture(with_frames=False)
    cap.sources["frames"] = SourceStatus("off", FIRST_CAPTURE_WHY)
    text = console.render(make_diagnosis(), cap, report_path=path, width=60)
    lines = text.splitlines()
    assert lines[lines.index("Full report:") + 1] == "  " + path
    assert not [ln for ln in lines if ln.endswith("-") and not ln.endswith(" -")], lines   # no word broken at a hyphen
    assert any(ln.strip() == f"(C:\\Users\\x\\AppData\\Local\\lag-doctor\\presentmon\\2.6.0\\PresentMon-2.6.0-x64.exe)."
               for ln in lines), lines                                     # a long path stays whole


def test_lists_sort_whatever_the_case_and_name_what_was_not_measured():
    # Wording: "CPU heat and power limits; Game Mode; copies between GPUs" (upper case first); "CPU load" and "GPU load"
    # under Could not check though both were measured (what was missing is whether either limits the frame rate)
    d = make_diagnosis()
    d.cleared = {"cpu_throttle": "fine", "game_mode_off": "on", "hybrid_copy": "none", "wrong_gpu": "right"}
    text = " ".join(console.render(d, make_capture()).split())
    assert ("Checked and fine: copies between GPUs; CPU heat and power limits; Game Mode; which GPU the game runs on"
            in text)
    page = html_report.render(d, make_capture())
    found = re.findall(r"<li><strong>([^<]+)</strong>", section(page, "Checked and fine"))
    assert found == ["copies between GPUs", "CPU heat and power limits", "Game Mode", "which GPU the game runs on"]
    assert labels.topic_text("gpu_limit") == "the GPU as the frame-rate limit"
    assert labels.topic_text("cpu_limit") == "the CPU as the frame-rate limit"
    assert labels.cause_text("vram_overflow") == "video memory over 90% full"      # "full" at 92 % was too much


def test_the_header_names_the_game_by_its_window_and_says_when_frame_timing_was_not_recorded():
    # Wording: "Lag report: ff7rebirth_.exe ... 0 frames" for a recording without frame timing
    cap = make_capture(name="ff7rebirth_.exe", with_frames=False)
    cap.target["window_title"] = "FINAL FANTASY VII REBIRTH"
    cap.duration_s = 845.1
    d = make_diagnosis()
    d.measured = {"frames": "PresentMon needs admin rights (access denied)", "system": "ok"}
    d.stats["frames"] = 0
    page = html_report.render(d, cap)
    assert "<title>Lag report: FINAL FANTASY VII REBIRTH</title>" in page
    head = page[page.index("<header>"):page.index("</header>")]
    assert "ff7rebirth_.exe &middot;" in head and "14m 05s recorded" in head and "frame timing not recorded" in head
    assert "0 frames" not in head
    text = console.render(d, cap)
    assert text.startswith("lag-doctor report: FINAL FANTASY VII REBIRTH (14m 05s recorded, started 2026-11-04 15:30)")
    d.measured["frames"] = "ok"
    d.stats["frames"] = 3000
    assert "3000 frames" in html_report.render(d, cap)                                  # measured: the count
    assert labels.game_name({"name": "game.exe", "window_title": "  "}) == "game.exe"   # a blank title: the exe
    assert labels.game_name({}) == "your game" and len(labels.game_name({"window_title": "x" * 300})) == 80


def test_no_lag_events_is_said_only_where_something_looked_for_them():
    # Wording: "No lag events were found" for a recording without frame timing or the network
    d = make_diagnosis()
    d.events = []
    for measured, said in (({"frames": "ok"}, "No lag events were found."),
                           ({"frames": "off", "network": "ok"}, "No network lag was found. Frame timing was not "
                                                                "measured, so stutters and frame-rate drops could not be "
                                                                "looked for."),
                           ({"frames": "off", "network": "turned off"}, "No lag events could be looked for: frame "
                                                                        "timing and the network were not measured.")):
        d.measured = measured
        assert f'<p class="muted">{said}</p>' in section(html_report.render(d, make_capture()), "Worst moments")


def test_a_command_in_backticks_shows_as_code_in_the_html_report():
    # Wording: "Run `lagdoctor setup` to download it." printed its backticks
    d = make_diagnosis()
    d.findings[0].fixes = [FixSuggestion(title="Run `lagdoctor setup` first", detail="Then `lagdoctor watch`.")]
    cap = make_capture(with_frames=False)
    cap.sources["frames"] = SourceStatus("off", FIRST_CAPTURE_WHY)
    page = html_report.render(d, cap)
    assert "`" not in page
    assert "Run <code>lagdoctor setup</code> first" in page and "Then <code>lagdoctor watch</code>." in page
    assert "Run <code>lagdoctor setup</code> to download it." in section(page, "Not measured")
    d.findings[0].fixes = [FixSuggestion(title="`<b>`")]                                # escaped first, then code
    assert "<code>&lt;b&gt;</code>" in html_report.render(d, make_capture())


def test_the_console_never_prints_a_control_character_from_a_capture():
    # SEC-8: ESC and BEL in a capture's strings drove the terminal (OSC 52 clipboard writes, cursor moves)
    cap = make_capture(name="Game\x1b]52;c;ZXZpbA==\x07.exe")
    cap.started_at = "2026-11-04T15:30\x1b[2J\x1b[H"
    cap.sources["net_flows"] = SourceStatus("unavailable", "\x1b]8;;x\x07needs ETW rights\x1b]8;;\x07\r")
    d = make_diagnosis(headline="Stutter\x1b[1A\x1b[2K", evidence_text="19 of 23\rstutters\x7f\x08\t")
    d.findings[0].title = "Loading\x07 from disk"
    d.unchecked = {"driver_dpc": "counters \x1b[31mred\x1b[0m"}
    d.cleared = {"gpu_\x1b[5m": "fine"}
    text = console.render(d, cap)
    bad = sorted({hex(ord(c)) for c in text if (ord(c) < 32 and c != "\n") or ord(c) == 127})
    assert bad == [], bad
    assert "Game?]52;c;ZXZpbA==?.exe" in text and "needs ETW rights" in text and "19 of 23?stutters" in text


def test_an_animation_error_pacing_event_reads_as_animation_error_in_the_worst_moments():
    # A11: every shown frame held one refresh, so the event's severity is its animation error, not a swing
    d = make_diagnosis()
    d.events.append(LagEvent(id=3, kind="pacing", t_start=1.0, t_end=19.0, severity=6.4, detail={"criterion": "anim"}))
    d.events.append(LagEvent(id=4, kind="pacing", t_start=20.0, t_end=22.0, severity=7.0, detail={"criterion": "swing"}))
    worst = section(html_report.render(d, make_capture()), "Worst moments")
    assert "6.4 ms animation error" in worst and "7.0 ms swings" in worst and "6.4 ms swings" not in worst


ODD = [None, float("nan"), float("inf"), -float("inf"), 1e308, "fast", [1], True, {"x": 1}]


def odd_diagnosis():
    d = make_diagnosis()
    for i, key in enumerate(("avg_fps", "low1_fps", "stutters_per_min", "worst_frame_ms", "ping_inet_ms", "jitter_ms",
                             "loss_pct", "frames", "refresh_hz")):
        d.stats[key] = ODD[(i + 1) % len(ODD)]
    d.stats["bound"] = ["cpu_main"]
    d.stats["marks"] = [{"t": float("nan"), "events": [1]}, "a mark", {"t": 5.0, "events": "all", "causes": 7},
                        {"t": 6.0, "events": [1, "x", None], "causes": ["background_cpu", 3]},
                        {"t": 7.0, "events": [True]}]                  # True is no event id (it equals 1)
    d.events += [LagEvent(id=7, kind="stutter", t_start=1.0, t_end=1.2, severity=float("nan"), detail=None),
                 LagEvent(id=8, kind="net_spike", t_start=2.0, t_end=1e308, severity=1e308, detail={"worst_t": "x"}),
                 LagEvent(id=9, kind="fps_drop", t_start="soon", t_end=None, severity="bad"),
                 LagEvent(id=10, kind="pacing", t_start=float("nan"), t_end=3.0, severity=4.0, detail=[1])]
    return d


def damaged_capture():
    cap = make_capture()
    n = len(cap.frames[F.T])
    cap.frames[F.T][3], cap.frames[F.T][4], cap.frames[F.T][5] = "x", float("nan"), 1e308
    cap.frames[F.FRAME_MS][6], cap.frames[F.FRAME_MS][7], cap.frames[F.FRAME_MS][8] = "lots", -5.0, None
    cap.frames[F.SWAP_CHAIN] = ["0x1"] * (n - 1)                       # one value short
    cap.system[S.GAME_GPU_PCT][2], cap.system[S.CPU_TOTAL_PCT][3] = "busy", float("inf")
    cap.system[S.VRAM_USED_MB][1], cap.system[S.T][9] = 1e308, "later"
    cap.network[N.INET_RTT_MS][1], cap.network[N.T][2] = "fast", None
    cap.inventory.update(os="Windows", cpu=["i7"], ram_gb="lots", power={"slider": 5, "on_battery": [1]},
                         settings="on", game=None, network=7)
    cap.inventory["adapters"] += ["not an adapter", {"luid": "0x00000000_0x0000AAAA", "vram_mb": "eight"},
                                  {"name": "GPU", "vendor": "nvidia", "driver_version": 5, "driver_date": ["2026"]}]
    cap.inventory.update(bios=["X123.45"], nvidia="591.86")
    cap.inventory["displays"] += [{"hz": "fast"}, None]
    cap.net_flows = {"lost": [1.0, 2.0]}
    cap.marks = ["later", float("nan"), 1e308, 5.0]
    cap.duration_s = 1e308
    return cap


def test_odd_values_in_the_stats_events_and_capture_read_as_not_measured_never_crash():
    # A15: a damaged capture once took html.write down (a string in a column, a non-dict inventory section), and
    # with it the report the user was waiting for. Every part must still be drawn: no part may need the fallback
    d, cap = odd_diagnosis(), damaged_capture()
    text = console.render(d, cap)
    assert "VERDICT [STUTTER]" in text and "could not be shown" not in text
    assert ("avg - fps | 1% low - fps | - stutters/min | worst frame - | limited by - | ping - | loss -"
            in " ".join(text.split()))
    assert ("You marked 3 moments: 1 matched a stutter, FPS drop or network event; 2 showed nothing in what was "
            "measured.") in " ".join(text.split())
    page = html_report.render(d, cap)
    assert "could not be drawn" not in page
    for heading in ("Frame times", "What is causing it", "CPU and GPU", "Video memory", "Network", "Worst moments",
                    "Moments you marked", "This PC"):
        assert f"<h2>{heading}</h2>" in page, heading
    for tile in ("Average FPS", "1% low FPS", "Worst frame", "Limited by", "Jitter", "Packet loss"):
        assert f'<div class="v">-</div><div class="k">{tile}</div>' in page, tile
    worst = section(page, "Worst moments")
    assert "<td>1s</td><td>Stutter</td><td>-</td>" in worst and "<td>2s</td><td>Ping spike</td><td>-</td>" in worst
    assert "FPS drop" not in worst.replace("<td>12s</td><td>FPS drop</td>", "")   # the one without a time is left out
    for junk in (text, page):
        assert not re.search(r"\b(nan|inf|1e\+308)\b", junk, flags=re.I)
    p = TagBalance()
    p.feed(page)
    assert p.errors == [] and p.stack == []


@pytest.mark.parametrize("power, text", [
    ({"scheme_name": "Silent", "personality": "balanced", "slider": "best_performance", "on_battery": False},
     "plan Silent; power mode best performance; plugged in"),
    ({"scheme_name": "High performance", "personality": "high_performance", "slider": None, "on_battery": False},
     "plan High performance; no power mode on this plan; plugged in"),
    # The plan's type wins over a position the capture still holds: that plan has no slider to set
    ({"scheme_name": "Power saver", "personality": "power_saver", "slider": "balanced", "on_battery": True},
     "plan Power saver; no power mode on this plan; on battery"),
    # Saved before the plan's type was read
    ({"scheme_name": "Silent", "slider": "balanced", "on_battery": False},
     "plan Silent; power mode balanced; plugged in"),
    ({"scheme_name": "Silent", "personality": "balanced", "slider": None, "on_battery": None},
     "plan Silent; power mode ?; power source unknown"),
])
def test_the_pc_details_name_a_power_mode_only_where_the_plan_has_one(power, text):
    cap = make_capture()
    cap.inventory["power"] = power
    assert f"<tr><th>Power</th><td>{text}</td></tr>" in html_report.render(make_diagnosis(), cap)


@pytest.mark.parametrize("laptop, on_battery, said", [
    (False, False, "mains power (no battery)"),        # inventory "laptop" False: no system battery to plug in
    (False, None, "power source unknown"),
    (False, True, "on battery"),
    (True, False, "plugged in"),
    (None, False, "plugged in"),
    ("no", False, "plugged in"),                        # not a reading of either kind
])
def test_the_pc_details_say_mains_power_on_a_pc_without_a_battery(laptop, on_battery, said):
    cap = make_capture()
    cap.inventory["laptop"] = laptop
    cap.inventory["power"] = {"scheme_name": "Balanced", "personality": "balanced", "slider": "balanced",
                              "on_battery": on_battery}
    assert (f"<tr><th>Power</th><td>plan Balanced; power mode balanced; {said}</td></tr>"
            in html_report.render(make_diagnosis(), cap))


@pytest.mark.parametrize("end, tail", [
    # the power mode moved: only that part, as the stop's read said it
    ({"scheme_name": "Balanced", "personality": "balanced", "slider": "best_performance", "on_battery": False},
     "; when the recording stopped: power mode best performance"),
    # every part moved, in the start's order
    ({"scheme_name": "Silent", "personality": "balanced", "slider": None, "on_battery": True},
     "; when the recording stopped: plan Silent; power mode ?; on battery"),
    ({"scheme_name": "Balanced", "personality": "balanced", "slider": "best_efficiency", "on_battery": False}, ""),
    ({}, ""),                                           # the stop's read failed outright: nothing to say of it
    ("best_performance", ""),                           # nor of one that is not a reading
])
def test_the_pc_details_name_what_the_stops_read_found_changed(end, tail):
    cap = make_capture()
    cap.inventory["power"] = {"scheme_name": "Balanced", "personality": "balanced", "slider": "best_efficiency",
                              "on_battery": False}
    cap.inventory["power_end"] = end
    assert (f"<tr><th>Power</th><td>plan Balanced; power mode best efficiency; plugged in{tail}</td></tr>"
            in html_report.render(make_diagnosis(), cap))


def test_the_pc_details_name_the_windows_update_the_bios_and_each_gpus_driver():
    cap = make_capture()
    cap.inventory["os"] = {"name": "Windows 11 Home", "build": 26200, "ubr": 4321, "version": "25H2"}
    cap.inventory["bios"] = {"version": "X123.45", "date": "2021-04-07"}
    cap.inventory["adapters"] = [
        {"luid": "0x00000000_0x0000AAAA", "name": "RTX", "vendor": "nvidia", "vram_mb": 8192, "integrated": False,
         "driver_version": "32.0.15.9186", "driver_date": "2026-01-20"},
        {"luid": "0x00000000_0x0000BBBB", "name": "UHD", "vendor": "intel", "vram_mb": 128, "integrated": True,
         "driver_version": "31.0.101.5555", "driver_date": None}]
    cap.inventory["nvidia"] = {"name": "RTX", "driver": "591.86"}
    pc = section(html_report.render(make_diagnosis(), cap), "This PC")
    assert "<tr><th>Windows</th><td>Windows 11 Home 25H2 (build 26200.4321)</td></tr>" in pc
    assert "<tr><th>BIOS</th><td>X123.45, dated 7 Apr 2021</td></tr>" in pc
    assert ("<tr><th>GPU</th><td>RTX, dedicated, 8192 MB (the game used this one); driver 591.86 (32.0.15.9186), "
            "dated 20 Jan 2026</td></tr>") in pc
    # NVIDIA's own number is the NVIDIA GPU's alone; a driver whose date was not read is named without one.
    assert "<tr><th>GPU</th><td>UHD, integrated, 128 MB; driver 31.0.101.5555</td></tr>" in pc


NV_ROW = "<tr><th>NVIDIA driver settings</th><td>"


def nv_settings(game: dict, glob: dict, came_from: dict) -> dict:
    """The inventory's nvidia_profile settings: each at the driver's default (NvApiDriverSettings.h's _DEFAULT) but
    those given for the game and the global profile."""
    defaults = {k: d for k, (_, d) in nvapi.SETTINGS.items()}
    return {k: {"game": game.get(k, d), "from": came_from.get(k, "default"), "global": glob.get(k, d)}
            for k, d in defaults.items()}


def test_the_pc_details_name_the_nvidia_settings_that_applied_and_where_each_came_from():
    cap = make_capture()
    cap.inventory["nvidia_profile"] = {
        "state": "read", "why": None, "scope": "game", "own_profile": True, "profile": "<b>Quest</b>",
        "global_profile": "Base Profile",
        "settings": nv_settings({"max_fps": 40, "vsync": 0x47814940}, {"max_fps": 40},
                                {"max_fps": "global", "vsync": "game"})}
    pc = section(html_report.render(make_diagnosis(), cap), "This PC")
    # the profile's name is text from the driver's own file: on the page as text, never as markup
    assert (NV_ROW + "The game has its own profile (&lt;b&gt;Quest&lt;/b&gt;). For this game: Max Frame Rate 40 (the "
            "global profile), Vertical sync forced on (its own profile). Global profile (Base Profile): Max Frame "
            "Rate 40.</td></tr>") in pc and "<b>Quest" not in pc
    cap.inventory["nvidia_profile"].update(own_profile=False, profile=None,
                                           settings=nv_settings({}, {}, {}))
    pc = section(html_report.render(make_diagnosis(), cap), "This PC")
    assert (NV_ROW + "The game has no profile of its own. For this game: all at the driver&#x27;s defaults. Global "
            "profile (Base Profile): all at the driver&#x27;s defaults.</td></tr>") in pc


def test_an_nvidia_setting_that_was_not_read_is_named_and_never_counted_as_at_its_default():
    cap = make_capture()
    settings = nv_settings({}, {}, {})
    settings["max_fps"] = {"game": None, "from": None, "global": None}      # a value that is not a number
    cap.inventory["nvidia_profile"] = {
        "state": "read", "why": None, "scope": "game", "own_profile": False, "profile": None,
        "global_profile": "Base Profile", "settings": settings}
    pc = section(html_report.render(make_diagnosis(), cap), "This PC")
    assert (NV_ROW + "The game has no profile of its own. For this game: not read: Max Frame Rate. Global profile "
            "(Base Profile): not read: Max Frame Rate.</td></tr>") in pc and "driver&#x27;s defaults" not in pc
    # after the settings read and changed; a setting missing from the record (another build's) was not read either
    settings = nv_settings({"vsync": 0x47814940}, {}, {"vsync": "game"})
    settings["max_fps"]["game"] = None
    del settings["gsync"]
    cap.inventory["nvidia_profile"].update(own_profile=True, profile="Ember Quest", settings=settings)
    pc = section(html_report.render(make_diagnosis(), cap), "This PC")
    assert (NV_ROW + "The game has its own profile (Ember Quest). For this game: Vertical sync forced on (its own "
            "profile), not read: Max Frame Rate, G-SYNC. Global profile (Base Profile): not read: G-SYNC."
            "</td></tr>") in pc


def test_without_the_games_program_the_report_says_only_the_global_profile_was_read():
    cap = make_capture()
    settings = nv_settings({}, {"vsync": 0x08416747}, {})
    cap.inventory["nvidia_profile"] = {
        "state": "read", "why": None, "scope": "global", "own_profile": None, "profile": None,
        "global_profile": "Base Profile",
        "settings": {k: dict(s, game=None, **{"from": None}) for k, s in settings.items()}}
    pc = section(html_report.render(make_diagnosis(), cap), "This PC")
    assert (NV_ROW + "Only the global profile was read: the game&#x27;s program was not known. Global profile (Base "
            "Profile): Vertical sync forced off.</td></tr>") in pc


@pytest.mark.parametrize("profile, errors, said", [
    ({"state": "unavailable", "why": "no NVIDIA driver: nvapi64.dll is not in the Windows system folder",
      "scope": None, "own_profile": None, "profile": None, "global_profile": None, "settings": None}, {},
     "not read: no NVIDIA driver: nvapi64.dll is not in the Windows system folder"),
    (None, {"nvidia_profile": "TimeoutError: NVIDIA's driver settings took over 5 s to read"},
     "not read: NVIDIA&#x27;s driver settings took over 5 s to read"),
    (None, {}, "not read"),
])
def test_nvidia_settings_that_were_not_read_say_why(profile, errors, said):
    cap = make_capture()
    cap.inventory["nvidia_profile"] = profile
    cap.inventory["errors"] = errors
    assert f"{NV_ROW}{said}</td></tr>" in section(html_report.render(make_diagnosis(), cap), "This PC")


def test_the_nvidia_words_cover_every_setting_and_every_value_the_header_names():
    assert set(labels.NVIDIA_NAMES) == set(nvapi.SETTINGS)
    for key, names in nvapi.VALUES.items():
        assert set(labels.NVIDIA_WORDS[key]) == set(names.values()), key
    assert set(labels.NVIDIA_ZERO) == set(nvapi.RANGES)
    assert [labels.nvidia_value_text("max_fps", v) for v in (0, 40, 1023, 5000, None, True, -1)] == [
        "off", "40", "1023", "5000", "not read", "not read", "not read"]
    assert labels.nvidia_value_text("prerender", 0) == "set by the game"
    assert labels.nvidia_value_text("vsync", 0x18888888) == "Fast Sync"
    assert labels.nvidia_value_text("optimus", 0x80000001) == "2147483649"      # bits the header names no value of


def test_an_older_captures_pc_details_read_as_they_did():
    pc = section(html_report.render(make_diagnosis(), make_capture()), "This PC")
    assert "<tr><th>Windows</th><td>Windows 11 Home (build 26200)</td></tr>" in pc
    junk = make_capture()
    junk.inventory["os"] = {"name": "Windows 11 Home", "build": 26200, "ubr": True, "version": 25}
    assert "<tr><th>Windows</th><td>Windows 11 Home (build 26200)</td></tr>" in html_report.render(make_diagnosis(), junk)
    assert "<th>BIOS</th>" not in pc and "driver" not in pc
    assert "<tr><th>GPU</th><td>RTX, dedicated, 8192 MB (the game used this one)</td></tr>" in pc


@pytest.mark.parametrize("power, has, mode", [
    ({"personality": "balanced", "slider": "best_efficiency"}, True, "best_efficiency"),
    ({"personality": "high_performance", "slider": "best_efficiency"}, False, None),
    ({"personality": "power_saver", "slider": "balanced"}, False, None),
    ({"slider": "best_efficiency"}, None, "best_efficiency"),            # saved before the type was read
    ({"personality": "turbo", "slider": "balanced"}, None, "balanced"),   # an unknown type is not "no slider"
    ({"personality": ["balanced"], "slider": 5}, None, None),
    ({"slider": "fast"}, None, None),
    ("power", None, None),
])
def test_power_mode_and_whether_the_plan_has_one_from_a_capture(power, has, mode):
    assert labels.plan_has_power_mode(power) is has
    assert labels.power_mode(power) == mode


def test_the_reports_plan_types_and_slider_positions_are_the_ones_lag_doctor_reads():
    # The report side and winapi/power.py each list the plan types and slider positions: pinned together, so a type
    # added to one is not silently "unknown" to the other.
    p = winapi_power
    assert set(labels.PLAN_TYPES_WITHOUT_POWER_MODE) | {p.SLIDER_PERSONALITY} == set(p.PERSONALITIES.values())
    for kind in p.PERSONALITIES.values():
        assert labels.plan_has_power_mode({"personality": kind}) is (kind == p.SLIDER_PERSONALITY), kind
    assert set(labels.POWER_MODES) == set(p.SLIDER_MODES.values())


def test_a_part_that_still_breaks_is_announced_and_the_rest_of_the_report_is_written(monkeypatch):
    # A15's last line of defence: one broken part becomes a note, never a lost report
    def broken(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(html_report, "_network_chart", broken)
    page = html_report.render(make_diagnosis(), make_capture())
    net = section(page, "Network")
    assert "This part of the report could not be drawn from this capture (RuntimeError)." in net
    assert "<h2>Worst moments</h2>" in page and "lagdoctor fix power_plan" in page and page.endswith("</html>")
    monkeypatch.setattr(console, "_cleared", broken)
    d = make_diagnosis()
    d.cleared = {"gpu_throttle": "fine"}
    d.unchecked = {"driver_dpc": "interrupt counters were not readable"}
    text = console.render(d, make_capture())
    assert "(Part of this summary could not be shown from this capture: RuntimeError.)" in text
    assert "VERDICT" in text and "Could not check:" in text


def marked_diagnosis():
    d = make_diagnosis()
    d.stats["marks"] = [{"t": 5.0, "events": [1], "causes": []}, {"t": 9.0, "events": [], "causes": ["background_cpu"]},
                        {"t": 14.0, "events": [], "causes": []}]
    return d


def test_the_marked_moments_are_listed_with_what_was_found_at_each():
    # CC-5: the user's lag-key presses reached no part of the report but a line on the frame chart
    d = marked_diagnosis()
    page = html_report.render(d, make_capture())
    marks = section(page, "Moments you marked")
    assert ("You marked 3 moments: 1 matched a stutter, FPS drop or network event; 1 had no lag event but a system "
            "signal moved; 1 showed nothing in what was measured. No stutter or FPS drop was measured at those "
            "moments.") in marks
    assert "<td>5s</td><td>Stutter (400 ms frame)</td>" in marks
    assert "<td>9s</td><td>No lag event; meanwhile another program using the CPU</td>" in marks
    assert "<td>14s</td><td>Nothing in what was measured</td>" in marks
    text = " ".join(console.render(d, make_capture()).split())
    assert ("You marked 3 moments: 1 matched a stutter, FPS drop or network event; 1 had no lag event but a system "
            "signal moved; 1 showed nothing") in text
    assert "- 5s: Stutter (400 ms frame)" in text and "- 9s: no lag event; meanwhile another program using the CPU" \
        in text and "- nothing at 14s" in text
    d.measured["frames"] = "PresentMon needs admin rights (access denied)"
    unseen = "Frame timing was not measured, so a stutter at those moments could not be seen."
    assert unseen in " ".join(console.render(d, make_capture()).split())
    assert unseen in section(html_report.render(d, make_capture()), "Moments you marked")


def test_a_mark_where_only_the_cpu_clock_fell_names_no_heat_or_power():
    # Wording, first capture: at a mark the CPU ran at 56 % of its base clock (70 % the rest of the time) while
    # Windows reported no limit, and the marks list and the verdict said "the CPU slowing down (heat or power)"
    perf = (lambda t: 56.0 if 59.0 <= t <= 62.0 else 70.0)
    cap = synth.capture(system=synth.system_table(120, cpu_perf_pct=perf, cpu_perf_limit_pct=100.0,
                                                  thermal_limit_pct=100.0, game_top_thread_pct=95.0,
                                                  cpu_total_pct=20.0, game_cpu_pct=60.0),
                        duration=120.0, marks=[60.0])
    cap.sources = synth.sources(("system",))
    d = diagnose(cap)
    assert d.stats["marks"] == [{"t": 60.0, "events": [], "causes": ["cpu_throttle"]}]     # only the clock moved
    lead = d.findings[0]
    assert (lead.cause, lead.title) == ("cpu_throttle", "The CPU ran below its base clock")   # no limit was seen
    said = "the CPU running below full speed"
    assert d.headline.endswith(f"; possible: {said}.") and not re.search(r"heat|power", d.headline), d.headline
    assert f"  - 1m: no lag event; meanwhile {said}" in console.render(d, cap).splitlines()
    marks = section(html_report.render(d, cap), "Moments you marked")
    assert f"<td>1m</td><td>No lag event; meanwhile {said}</td>" in marks


def test_marks_are_drawn_on_the_frame_cpu_gpu_and_network_charts():
    page = html_report.render(marked_diagnosis(), make_capture())
    for heading in ("Frame times", "CPU and GPU", "Network"):
        assert section(page, heading).count('class="vl mark"') == 3, heading
    assert 'class="vl mark"' not in section(page, "Video memory")


def test_no_marks_no_marked_moments_section():
    d = make_diagnosis()
    d.stats["marks"] = []
    page = html_report.render(d, make_capture())                  # the capture lists a press at 5 s ...
    assert "Moments you marked" not in page and 'class="vl mark"' not in page     # ... the analysis found none
    assert "You marked" not in console.render(d, make_capture())
    older = html_report.render(make_diagnosis(), make_capture())  # a diagnosis without the key: the capture's own
    assert "Moments you marked" not in older and section(older, "Frame times").count('class="vl mark"') == 1


def test_console_shows_at_most_three_findings():
    d = make_diagnosis()
    base = d.findings[0]
    d.findings = [Finding(cause=f"c{i}", title=f"Finding number {i}", category="stutter", confidence="medium",
                          score=1 - i / 10, summary="") for i in range(5)]
    text = console.render(d, make_capture())
    assert "3. Finding number 2" in text and "Finding number 3" not in text
    assert "... and 2 more in the full report." in text
    assert base.title not in text


# ------------------------------------------------------------------ the user's folder --
PROFILE = "C:\\Users\\Jo Tester"          # made up (the repo is public), with a space as a local account can have
SESSION = "lag-doctor\\sessions\\20261108-101500-game\\capture.ldcap.json.gz"


def _profile(monkeypatch, root: str = PROFILE) -> None:
    monkeypatch.setenv("USERPROFILE", root)
    monkeypatch.setenv("LOCALAPPDATA", root + "\\AppData\\Local")
    monkeypatch.setenv("APPDATA", root + "\\AppData\\Roaming")


def test_the_html_report_never_shows_the_user_folder(monkeypatch):
    # The report is meant to be shared, and its footer showed the capture's path, which holds the Windows user
    # name, twice; the game's exe, a reason quoting PresentMon's path and a finding's evidence can hold it too
    _profile(monkeypatch)
    cap = make_capture(with_frames=False)
    game = PROFILE + "\\Games\\Some Game\\game.exe"
    cap.target["exe"] = game
    cap.inventory["game"] = {"exe": game, "drive": "C:", "media": "SSD"}
    tool = PROFILE + "\\AppData\\Local\\lag-doctor\\presentmon\\2.6.0\\PresentMon-2.6.0-x64.exe"
    cap.sources["frames"] = SourceStatus("unavailable", f"PresentMon 2.6.0 is not installed ({tool}). Run "
                                                        "`lagdoctor setup` to download it.")
    d = make_diagnosis(evidence_text=f"19 of 23 stutters came while the game read {PROFILE}\\Games\\Some Game\\a.pak")
    page = html_report.render(d, cap, capture_path=Path(PROFILE + "\\AppData\\Local\\" + SESSION))
    assert "tester" not in page.lower()
    assert f"capture saved at <code>%LOCALAPPDATA%\\{SESSION}</code>" in page        # still names the file
    assert f"<code>lagdoctor analyze &quot;$env:LOCALAPPDATA\\{SESSION}&quot;</code>" in page
    assert "<td>%USERPROFILE%\\Games\\Some Game\\game.exe on C: (SSD drive)</td>" in section(page, "This PC")
    assert "(%LOCALAPPDATA%\\lag-doctor\\presentmon\\2.6.0\\PresentMon-2.6.0-x64.exe)" in section(page, "Not measured")
    assert "read %USERPROFILE%\\Games\\Some Game\\a.pak</li>" in page
    custom = "D:\\LagDoctor\\sessions\\20261108-101500-game\\capture.ldcap.json.gz"     # LAGDOCTOR_HOME, say
    page = html_report.render(d, cap, capture_path=Path(custom))
    assert f"capture saved at <code>{custom}</code>" in page                           # outside: as it is
    assert f"<code>lagdoctor analyze &quot;{custom}&quot;</code>" in page


def test_the_pc_details_list_what_lay_beside_the_game_without_the_user_folder(monkeypatch):
    _profile(monkeypatch)
    cap = make_capture(with_frames=False)
    folder = "D:\\Games\\Racer\\Racer\\Binaries\\Win64"
    config = PROFILE + "\\OneDrive\\Documents\\My Games\\Racer\\Saved\\Config\\WindowsNoEditor"
    cap.inventory["game"] = {
        "exe": folder + "\\Racer.exe", "drive": "D:", "media": "SSD", "exe_bytes": 81_234_567,
        "exe_modified": "2026-10-30T09:12:44-07:00",
        "drop_ins": {"folder": folder, "more": 0, "files": [
            {"path": folder + "\\dxgi.dll", "name": "dxgi.dll", "bytes": 1_843_200,
             "modified": "2026-11-02T18:00:00-07:00", "sha256": "a" * 64, "why": None}]},
        "unreal": {"found": True, "project": "Racer", "looked_in": [PROFILE + "\\AppData\\Local\\Racer"],
                   "config": [{"path": config + "\\GameUserSettings.ini", "name": "GameUserSettings.ini",
                               "bytes": 1089, "modified": "2026-11-06T12:20:52-08:00", "sha256": None, "why": None}],
                   "config_more": 0, "mods": [{"path": "x", "name": "~mods\\Sky_P.pak", "bytes": 40 << 20,
                                               "modified": None, "sha256": None, "why": None}], "mods_more": 2}}
    pc = section(html_report.render(make_diagnosis(), cap), "This PC")
    assert "tester" not in pc.lower()
    assert f"<td>{folder}\\Racer.exe on D: (SSD drive), 77.5 MB, dated 30 Oct 2026, 09:12</td>" in pc
    assert "<tr><th>Drop-in files</th><td>dxgi.dll (1.8 MB, 2 Nov 2026, 18:00); ~mods\\Sky_P.pak (40.0 MB); and 2 " \
           "more</td></tr>" in pc
    assert ("<tr><th>Unreal settings files</th><td>GameUserSettings.ini (1.1 KB, 6 Nov 2026, 12:20) in "
            "%USERPROFILE%\\OneDrive\\Documents\\My Games\\Racer\\Saved\\Config\\WindowsNoEditor</td></tr>") in pc

    cap.inventory["game"]["unreal"].update(config=[], mods=[], mods_more=0)
    cap.inventory["game"]["drop_ins"]["files"] = []
    pc = section(html_report.render(make_diagnosis(), cap), "This PC")
    assert "<td>none found beside the game&#x27;s exe or in its ~mods folder</td>" in pc
    assert "<td>none found in the Saved\\Config folders of %LOCALAPPDATA%\\Racer</td>" in pc

    cap.inventory["game"].update(drop_ins=None, unreal=None)
    cap.inventory["errors"] = {"game.drop_ins": "OSError: " + folder + " could not be read: Access is denied"}
    pc = section(html_report.render(make_diagnosis(), cap), "This PC")
    assert f"<tr><th>Drop-in files</th><td>not read: {folder} could not be read: Access is denied</td></tr>" in pc
    assert "<tr><th>Unreal settings files</th><td>not read</td></tr>" in pc

    for key in ("exe_bytes", "exe_modified", "drop_ins", "unreal"):          # a capture from before the check
        del cap.inventory["game"][key]
    pc = section(html_report.render(make_diagnosis(), cap), "This PC")
    assert "Drop-in files" not in pc and "Unreal settings" not in pc and "on D: (SSD drive)</td>" in pc


def test_the_players_note_heads_the_report_as_text_without_the_user_folder(monkeypatch):
    # watch --note keeps the player's own words, which can name a folder of theirs or look like markup: the shared
    # page shows them in its header through e(), like every string.
    _profile(monkeypatch)
    cap = make_capture(with_frames=False)
    cap.note = f"moved the game to {PROFILE}\\Games, `fps` {EVIL}"
    page = html_report.render(make_diagnosis(), cap)
    head = page[page.index("<header>"):page.index("</header>")]
    assert ('<p class="note"><strong>Your note:</strong> moved the game to %USERPROFILE%\\Games, `fps` '
            '&lt;script&gt;alert(1)&lt;/script&gt;</p>') in head            # backticks stay: a note is not prose
    assert "tester" not in page.lower()
    cap.note = " \x07\x1b\t\n "                                               # nothing printable: no note
    assert 'class="note"' not in html_report.render(make_diagnosis(), cap)
    cap.note = None
    assert 'class="note"' not in html_report.render(make_diagnosis(), cap)


@pytest.mark.parametrize("root, text, shown", [
    (PROFILE, "c:/users/jo tester/appdata/local/lag-doctor/x", "%LOCALAPPDATA%/lag-doctor/x"),   # any case, and /
    (PROFILE, "'C:\\\\Users\\\\Jo Tester\\\\AppData\\\\Roaming\\\\x'", "'%APPDATA%\\\\x'"),     # a repr's doubled \
    (PROFILE, f"see {PROFILE}", "see %USERPROFILE%"),
    (PROFILE, "C:\\Users\\Jo Tester2\\x", "%USERPROFILE%\\x"),          # a name that starts the same is another
    (PROFILE, "C:\\Users\\JOTEST~1\\AppData\\Local\\x", "%USERPROFILE%\\AppData\\Local\\x"),     # an 8.3 short name
    (PROFILE, "E:\\Users\\Sam Sample\\Games\\g.exe", "%USERPROFILE%\\Games\\g.exe"),   # a capture from another PC
    ("D:\\Profiles\\Jo Tester", "D:\\Profiles\\Jo Tester\\AppData\\Local\\x", "%LOCALAPPDATA%\\x"),   # moved
    (PROFILE, "C:\\Users\\Public\\Games\\g.exe", "C:\\Users\\Public\\Games\\g.exe"),   # the shared ones name no one
    (PROFILE, "C:\\Users\\Default\\x", "C:\\Users\\Default\\x"),
    (PROFILE, "D:\\Games\\g.exe", "D:\\Games\\g.exe"),
])
def test_a_folder_under_a_profile_is_shown_by_its_variable(monkeypatch, root, text, shown):
    _profile(monkeypatch, root)
    assert html_report.user_neutral(text) == shown


def test_powershell_reads_the_analyze_command_as_the_same_file(monkeypatch, tmp_path):
    # The footer's command is pasted into Windows PowerShell 5.1: "$env:LOCALAPPDATA\..." must expand to the capture
    # itself, and a $ or ` in a folder's name must stay part of the name
    local = tmp_path / "Jo Tester" / "AppData" / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    files = [local / SESSION, tmp_path / "Lag $HOME" / "`odd" / "capture.ldcap.json.gz"]
    for f in files:
        f.parent.mkdir(parents=True)
        f.write_bytes(b"")
    odd = str(local) + "?x"                   # no file: PowerShell would read the ? as part of the variable's name
    args = [html_report.powershell_path(p) for p in (*files, odd)]
    assert args[0] == f'"$env:LOCALAPPDATA\\{SESSION}"'
    script = ("[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
              "function show { [Console]::Out.WriteLine($args[0]) }; " + "; ".join(f"show {a}" for a in args))
    run = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                          base64.b64encode(script.encode("utf-16-le")).decode("ascii")],
                         capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    *shown, last = run.stdout.splitlines()
    assert [Path(line).resolve() for line in shown] == [f.resolve() for f in files]
    assert last == odd


# ------------------------------------------------------------------- a measured part ---

def _part(cap: Capture, t0: float, t1: float) -> Diagnosis:
    from lagdoctor.analysis.crop import crop
    return diagnose(crop(cap, t0, t1))


def test_a_measured_part_is_named_in_both_headers_and_shaded_on_every_chart():
    cap = make_capture()                      # about 25 s, a lag-key press at 5 s
    d = _part(cap, 9.0, 20.0)
    page = html_report.render(d, cap, capture_path=Path(r"C:\Users\Jo Tester\cap.ldcap.json.gz"))
    assert "25s recorded &middot; 11s analysed &middot; " in page
    assert ("Analysed 11s, from 9s to 20s of the recording (the part you chose); the rest is not counted, nor the 1 "
            "lag-key press in it. It is shaded on the charts.") in page
    assert page.count('class="band skip"') == 8              # before and after the part, on all four time charts
    assert html_report.OUTSIDE_MARK in page and "--from 9 --to 20</code>" in page
    text = console.render(d, cap)
    assert "lag-doctor report: game.exe (25s recorded, 11s analysed, started 2026-11-04 15:30)" in text
    assert "Analysed 11s, from 9s to 20s of the recording (the part you chose)" in text


def test_a_report_of_the_whole_recording_shades_and_names_no_part():
    cap = make_capture()
    d = diagnose(cap)
    page = html_report.render(d, cap, capture_path=Path(r"C:\Users\Jo Tester\cap.ldcap.json.gz"))
    assert 'class="band skip"' not in page and "analysed &middot;" not in page and "--from" not in page
    assert html_report.OUTSIDE_MARK not in page and "analysed" not in console.render(d, cap).splitlines()[0]
    assert page.count("<svg") == 4 and "could not be drawn" not in page            # and every chart was drawn


def _loading_capture() -> Capture:
    """60 fps, then a 5 s load that presents nothing, then 60 fps again: the load's end is the first frame after it."""
    hz = 1000.0 / 60
    ms = [hz] * 600 + [5000.0] + [hz] * 1800
    cap = synth.capture(synth.frames_table(ms, display_ms=ms, displayed=1), None, hz=60.0, duration=50.0)
    cap.sources = synth.sources(("frames",))
    return cap


def test_a_wait_the_part_starts_in_is_never_the_charts_worst_or_its_scale():
    """A part that starts inside the load: the analysis leaves out the frame that carried it (crop.frames_inside), and
    so does the chart, in its note and in a short part's scale (where the 99.9th percentile would reach it)."""
    cap = _loading_capture()
    load_end = cap.frames[F.T][600]
    for t1 in (load_end + 12.0, 50.0):                          # a short part (about 720 frames) and a long one
        d = _part(cap, load_end - 0.5, t1)
        page = html_report.render(d, cap)
        assert d.stats["worst_frame_ms"] < 20.0
        assert "the worst took" not in page and ">1000 ms<" not in page
    assert "the worst took 5000 ms" in html_report.render(diagnose(cap), cap)


def test_a_part_without_frames_of_its_own_says_nothing_of_frames_cut_off():
    cap = make_capture(spike_at=(100,))                         # a 400 ms frame about 1 s in, frames to about 25 s
    cap.duration_s = 60.0
    page = html_report.render(_part(cap, 30.0, 50.0), cap)
    assert "cut off at the top" not in page


def test_the_parts_length_is_the_difference_of_its_shown_ends():
    part = {"from_s": 12.6, "to_s": 47.4, "recorded_s": 60.0, "how": "set"}
    assert labels.part_note(part).startswith("Analysed 34s, from 13s to 47s of the recording")
    assert labels.part_length(dict(part, from_s=192.6, to_s=793.4)) == "10m"


def test_the_frame_charts_scale_and_note_follow_the_part():
    """A loading screen's long frame before the part is drawn, clamped at the top, and never named as the worst."""
    cap = make_capture(spike_at=(100,))                      # the 400 ms frame comes about 1 s in
    assert "the worst took 400 ms" in html_report.render(diagnose(cap), cap)
    assert "the worst took" not in html_report.render(_part(cap, 10.0, 25.0), cap)


def test_the_frame_charts_note_never_names_a_frame_behind_another_window():
    """A game that stops drawing while covered shows one frame as long as the time behind: the analysis leaves it out,
    and so do the chart's scale and its "the worst took" note."""
    def stopped(focus_behind):
        cap = synth.laglab("smooth").cap
        fr = cap.frames
        keep = [i for i, x in enumerate(fr[F.T]) if not 10.0 < x < 13.0]
        cap.frames = {k: [v[i] for i in keep] for k, v in fr.items()}
        k = next(i for i, x in enumerate(cap.frames[F.T]) if x >= 13.0)
        gap = 1000.0 * (cap.frames[F.T][k] - cap.frames[F.T][k - 1])
        cap.frames[F.FRAME_MS][k] = cap.frames[F.DISPLAY_MS][k] = gap
        cap.system[S.GAME_FOCUSED] = [(0 if 10.0 <= t <= 13.0 and focus_behind else 1) if v is not None else None
                                      for t, v in zip(cap.system[S.T], cap.system[S.GAME_FOCUSED])]
        return cap
    cap = stopped(True)
    assert "the worst took" not in html_report.render(diagnose(cap), cap)
    cap = stopped(False)                                  # in front: a frozen screen, named
    assert re.search(r"the worst took 30\d\d ms", html_report.render(diagnose(cap), cap))


def test_frames_that_all_came_behind_another_window_are_never_said_not_recorded():
    """The frames were recorded, yet none was judged: both headers say why, for a whole recording and for a part."""
    from lagdoctor.analysis.crop import crop
    whole = synth.laglab("smooth").cap
    n = len(whole.frames[F.T])
    whole.frames[F.DISPLAYED] = [0] * (n - 1) + [1]
    whole.frames[F.DISPLAY_MS] = [None] * (n - 1) + [1000.0 * (whole.frames[F.T][-1] - whole.frames[F.T][0])]
    whole.system[S.GAME_FOCUSED] = [0 if v is not None else None for v in whole.system[S.GAME_FOCUSED]]
    covered = synth.laglab("smooth", covered=[(5.0, 25.0)]).cap
    for d, cap in ((diagnose(whole), whole), (diagnose(crop(covered, 9.5, 20.5)), covered)):
        assert labels.no_frames_text(d.measured) == "every frame came while another window was in front", d.measured
        page = html_report.render(d, cap)
        assert "every frame came while another window was in front" in page and "frame timing not recorded" not in page
    assert labels.no_frames_text({"frames": "PresentMon ran but recorded no frames from the game"}) == \
        "frame timing not recorded"


def test_a_parts_frame_chart_takes_the_time_behind_another_window_from_the_parts_own_chain():
    """A part can run on another swap chain than the whole recording's main one (a game that made a new chain after
    its menus): the chart judges the part's time behind another window on the part's chain, as its analysis did."""
    from lagdoctor.analysis import frames as fa

    def two_chains(focus_behind):
        cap = synth.laglab("smooth").cap
        fr = cap.frames
        keep = [i for i, x in enumerate(fr[F.T]) if not 20.0 < x < 23.0]
        cap.frames = {k: [v[i] for i in keep] for k, v in fr.items()}
        cap.frames[F.SWAP_CHAIN] = ["0xA" if x < 16.0 else "0xB" for x in cap.frames[F.T]]
        k = next(i for i, x in enumerate(cap.frames[F.T]) if x >= 23.0)
        gap = 1000.0 * (cap.frames[F.T][k] - cap.frames[F.T][k - 1])
        cap.frames[F.FRAME_MS][k] = cap.frames[F.DISPLAY_MS][k] = gap
        cap.system[S.GAME_FOCUSED] = [(0 if 20.0 <= t <= 23.0 and focus_behind else 1) if v is not None else None
                                      for t, v in zip(cap.system[S.T], cap.system[S.GAME_FOCUSED])]
        return cap
    cap = two_chains(True)
    assert set(fa.main_chain(cap)[F.SWAP_CHAIN]) == {"0xA"}   # the whole recording's main chain is the other one
    d = _part(cap, 16.5, 30.0)
    assert d.stats["main_chain"] == "0xB"
    assert "the worst took" not in html_report.render(d, cap)
    cap = two_chains(False)                                  # in front: a frozen screen, named
    assert re.search(r"the worst took 30\d\d ms", html_report.render(_part(cap, 16.5, 30.0), cap))


def test_a_parts_frame_chart_never_names_a_frame_of_a_cover_its_edge_cut():
    # cut at 14 s inside a cover shown in bursts, the chart's note named a 312 ms frame the whole recording left out as
    # time behind another window, and so did the part's analysis
    from tests.test_analysis_covered import BURSTS, bursts_focus, game
    cap = game(BURSTS, focus=bursts_focus)
    cap.sources = synth.sources(("frames", "system"))
    d = _part(cap, 14.0, 30.0)
    assert d.stats["hidden_s"] == pytest.approx(4.0, abs=0.05)
    assert not re.search(r"the worst took 3\d\d ms", html_report.render(d, cap))


def test_presses_outside_the_part_are_counted_as_the_recording_keeps_them():
    """A part that ends with the recording keeps a press up to 1 s past its end, as the recording does."""
    to_end = {"from_s": 10.0, "to_s": 25.0, "recorded_s": 25.0, "how": "set"}
    assert labels.outside_marks([5.0, 12.0, 25.5, 26.5], to_end) == [5.0, 26.5]
    earlier = dict(to_end, to_s=20.0)
    assert labels.outside_marks([5.0, 12.0, 20.5], earlier) == [5.0, 20.5]
    assert labels.outside_marks([5.0], None) == [] and labels.outside_marks("junk", to_end) == []


def test_dots_outside_the_chart_are_left_out_like_its_lines_and_bands():
    ch = charts.Chart("t", 0.0, 10.0, 0.0, 100.0)
    ch.dots([(5.0, 50.0), (20.0, 50.0), (-1.0, 50.0)], "bad", "lost ping")
    assert ch.svg().count("<circle") == 1


def test_the_summary_keeps_the_recordings_length_and_the_part_apart(tmp_path):
    import json
    from lagdoctor.report import summary
    cap = make_capture()
    s = summary.build(_part(cap, 9.0, 20.0), cap, "watch")
    assert s["duration_s"] == 11.0 and s["recorded_s"] == pytest.approx(cap.duration_s)
    assert (s["measured_from_s"], s["measured_to_s"], s["measured_how"]) == (9.0, 20.0, "set")
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps(s), encoding="utf-8")
    back = summary.read(tmp_path)
    assert (back["duration_s"], back["measured_from_s"], back["measured_to_s"], back["measured_how"]) == \
        (11.0, 9.0, 20.0, "set")
    whole = summary.build(diagnose(cap), cap, "watch")
    assert whole["duration_s"] == whole["recorded_s"] == pytest.approx(cap.duration_s)
    assert whole["measured_from_s"] is None and whole["measured_to_s"] is None and whole["measured_how"] is None
    assert whole["frames_measured"] is True and s["frames_measured"] is True


def test_a_parts_summary_says_frame_timing_was_not_measured_when_the_part_has_no_frames():
    """PresentMon recorded, but not in the part: the part's diagnosis says so, and so does its summary."""
    from lagdoctor.report import summary
    cap = make_capture()                                        # frames to about 25 s
    cap.duration_s = 60.0
    assert summary.build(_part(cap, 30.0, 50.0), cap, "analyze")["frames_measured"] is False


@pytest.mark.parametrize("bad", [{"measured_from_s": 30.0}, {"measured_to_s": 99999.0}, {"measured_how": "guess"},
                                 {"measured_from_s": "10"}, {"recorded_s": None}, {"measured_from_s": float("nan")}])
def test_a_summarys_part_that_cannot_be_one_reads_back_as_none(tmp_path, bad):
    import json
    from lagdoctor.report import summary
    cap = make_capture()
    s = dict(summary.build(_part(cap, 9.0, 20.0), cap, "watch"), **bad)
    (tmp_path / summary.SUMMARY_NAME).write_text(json.dumps(s), encoding="utf-8")
    back = summary.read(tmp_path)
    assert back["measured_from_s"] is None and back["measured_to_s"] is None and back["measured_how"] is None


# ------------------------------------------------------------------ the start key (M5) ---

def _keyed(at, registered=True):
    cap = make_capture()                      # about 25 s
    cap.start_key = {"key": "ctrl+alt+s", "registered": registered, "window_s": 15.0, "at": at}
    return cap


def test_a_start_key_that_measured_nothing_is_said_in_both_reports_and_a_part_or_none_says_nothing():
    note = ("The start key Ctrl+Alt+S was not pressed in time, so the whole recording was analysed, startup included. "
            "To analyse only part of it, run lagdoctor analyze on the capture with --from (and --to).")
    assert labels.unmeasured_note("the start key Ctrl+Alt+S was not pressed in time", pickable=True) == note
    assert labels.unmeasured_note("", pickable=True) is None
    cap = _keyed(None)
    d = diagnose(cap)
    assert note in html_report.render(d, cap) and note in " ".join(console.render(d, cap).split())
    for quiet in (make_capture(), _keyed(5.0)):           # no start key; one whose part was analysed whole, as asked
        d = diagnose(quiet)
        assert "startup included" not in " ".join((html_report.render(d, quiet) + console.render(d, quiet)).split())
    from lagdoctor.analysis.crop import crop
    keyed = _keyed(5.0)
    d = diagnose(crop(keyed, 5.0, 20.0, how="key"))        # the start key's part: its own note, none of this one
    assert "startup included" not in " ".join((html_report.render(d, keyed) + console.render(d, keyed)).split())


def _shown(cap) -> str:
    return " ".join((html_report.render(diagnose(cap), cap) + console.render(diagnose(cap), cap)).split())


def test_a_recording_of_unknown_length_is_not_told_to_pick_a_part_analyze_would_refuse():
    cap = _keyed(5.0)
    cap.duration_s = 0.0                                  # a damaged file: no part can be picked from it
    from lagdoctor.analysis.crop import key_part, part_pickable
    why = key_part(cap)[1]
    assert why == "the start key Ctrl+Alt+S's part cannot be found: the recording's length is not known"
    assert not part_pickable(cap)
    assert labels.unmeasured_note(why, pickable=False) == (
        "The start key Ctrl+Alt+S's part cannot be found: the recording's length is not known, so the whole recording "
        "was analysed, startup included.")
    shown = _shown(cap)
    assert "length is not known, so the whole recording was analysed" in shown and "--from" not in shown
    cap = _keyed(None, registered=False)                  # another why, the same unknown length
    cap.duration_s = 0.0
    assert "could not be registered, so the whole" in _shown(cap) and "--from" not in _shown(cap)


def test_a_recording_no_longer_than_a_part_is_not_told_to_pick_one():
    from lagdoctor.analysis.crop import MIN_SPAN_S, part_pickable
    cap = _keyed(None)                                    # not pressed in time, and only 8 s long
    cap.duration_s = 8.0
    assert not part_pickable(cap) and "was not pressed in time, so the whole" in _shown(cap)
    assert "--from" not in _shown(cap)
    cap.duration_s = MIN_SPAN_S                           # a part of all of it only: still none to pick
    assert not part_pickable(cap)
    cap.duration_s = MIN_SPAN_S + 0.5
    assert part_pickable(cap) and "run lagdoctor analyze on the capture with --from" in _shown(cap)


def test_a_header_with_no_frames_says_whether_a_part_or_the_recording_had_none():
    from lagdoctor.analysis.crop import EMPTY_IN_SPAN
    assert labels.no_frames_text({"frames": EMPTY_IN_SPAN}) == "no frame timing in the measured part"
    for measured in ({"frames": "not recorded in this capture"}, {}, None):
        assert labels.no_frames_text(measured) == "frame timing not recorded"
    d = diagnose(make_capture())
    d.measured = dict(d.measured, frames=EMPTY_IN_SPAN)
    assert html_report._frames_text(d) == "no frame timing in the measured part"


def test_the_footers_command_makes_the_same_analysis_again():
    keyed, plain = _keyed(5.0), make_capture()
    assert html_report.rerun_args(None, plain) == ""                       # the whole recording: as analyze does
    assert html_report.rerun_args(None, _keyed(None)) == ""                # no part was measured: the same
    assert html_report.rerun_args(None, keyed) == " --from 0"              # all of a recording that measured one
    from lagdoctor.analysis.crop import crop
    key_part = crop(keyed, 5.0, 20.0, how="key").span
    assert html_report.rerun_args(key_part, keyed) == ""                   # analyze finds the start key's part
    set_part = crop(keyed, 9.0, 20.0, how="set").span
    assert html_report.rerun_args(set_part, keyed) == html_report.part_args(set_part) == " --from 9 --to 20"
    # A set part that is the whole recording to the millisecond: its own arguments are none, which now means the
    # start key's part, so the footer asks for all of it.
    whole_set = crop(keyed, 0.0, keyed.duration_s - 0.0005, how="set").span
    assert html_report.part_args(whole_set) == "" and html_report.rerun_args(whole_set, keyed) == " --from 0"
    assert html_report.rerun_args(whole_set, plain) == ""


def test_a_part_the_player_set_says_nothing_of_a_start_key_that_measured_nothing():
    from lagdoctor.analysis.crop import crop
    cap = _keyed(None)                                    # the start key was not pressed
    d = diagnose(crop(cap, 5.0, 20.0, how="set"))
    shown = " ".join((html_report.render(d, cap) + console.render(d, cap)).split())
    assert "the part you chose" in shown and "startup included" not in shown


def test_a_moments_causes_say_what_the_whole_check_of_the_first_found():
    for state, tag in labels.CAUSE_CHECK_TAGS.items():
        ev = LagEvent(1, "stutter", 1.0, 1.15, 150.0, {"cause_check": state}, causes=["cpu_throttle", "background_cpu"])
        assert labels.moment_causes(ev) == [f"{labels.cause_text('cpu_throttle')} ({tag})",
                                            labels.cause_text("background_cpu")]
    for junk in ("x", None, 3, ["ruled_out"]):          # a damaged or newer diagnosis.json adds nothing
        ev = LagEvent(1, "stutter", 1.0, 1.15, 150.0, {"cause_check": junk}, causes=["cpu_throttle"])
        assert labels.moment_causes(ev) == [labels.cause_text("cpu_throttle")]
    assert labels.moment_causes(LagEvent(1, "stutter", 1.0, 1.15, 150.0, {"cause_check": "weak"}, causes=[])) == []
    damaged = LagEvent(1, "stutter", 1.0, 1.15, 150.0, {"cause_check": "weak"}, causes=[3, "cpu_throttle"])
    assert labels.moment_causes(damaged) == [f"{labels.cause_text('cpu_throttle')} (too little overall to report)"]
    damaged.causes, damaged.detail = None, ["cause_check"]
    assert labels.moment_causes(damaged) == []
    damaged.causes = ["cpu_throttle"]
    assert labels.moment_causes(damaged) == [labels.cause_text("cpu_throttle")]
    d = make_diagnosis()
    d.events.append(LagEvent(id=5, kind="stutter", t_start=3.0, t_end=3.2, severity=900.0,
                             detail={"cause_check": "weak"}, causes=["cpu_throttle"]))
    worst = section(html_report.render(d, make_capture()), "Worst moments")
    assert f"{labels.cause_text('cpu_throttle')} (too little overall to report)" in worst, worst
