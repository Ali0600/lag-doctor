"""The red-first runner (scripts/redfirst.py) never writes a mutation into the real working tree.

Each test copies the scratch project in tests/fixtures/redfirst/project to tmp_path, puts the runner under
test (this checkout's scripts/redfirst.py, byte for byte) into its scripts/ folder, and runs it there on a
spec, with TEMP pointed into tmp_path so the runner's working copy lands there too.
"""
from __future__ import annotations

import _winapi
import hashlib
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lagdoctor.winapi import ntquery

REPO = Path(__file__).resolve().parents[1]
RUNNER = REPO / "scripts" / "redfirst.py"
PROJECT = REPO / "tests" / "fixtures" / "redfirst" / "project"
TASKKILL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
CHECKS = "tests/check_guard.py::"
VERDICTS = {"CAUGHT", "SURVIVED", "BROKE-LOAD", "BAD-SPEC", "BAD-BASE", "NOT-APPLIED", "UNISOLATED", "TIMEOUT"}
HANG_S = 6          # the runner's timeout in the hang test: one fixture check's pytest run takes about 0.4 s here

sys.path.insert(0, str(REPO / "scripts"))

import redfirst  # noqa: E402

DROP_GUARD = {"file": "lagdoctor/guard.py", "old": "return pid == 0", "new": "return False"}
BUMP_UNUSED = {"file": "lagdoctor/unused.py", "old": "LIMIT = 5", "new": "LIMIT = 6"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tree(root: Path) -> dict[str, str]:
    """Every file under root, by relative path, with its SHA-256."""
    return {p.relative_to(root).as_posix(): _sha(p.read_bytes()) for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def scratch(tmp_path):
    proj = tmp_path / "project"
    shutil.copytree(PROJECT, proj)
    (proj / "scripts").mkdir()
    (proj / "scripts" / "redfirst.py").write_bytes(RUNNER.read_bytes())      # the runner under test
    temp = tmp_path / "temp"
    temp.mkdir()
    return proj, temp


def _start(proj: Path, temp: Path, spec: list[dict], *args: str, **env: str) -> subprocess.Popen:
    path = proj.parent / "spec.json"
    path.write_text(json.dumps(spec, indent=1), encoding="utf-8")
    inherited = {k: v for k, v in os.environ.items() if k.upper() != redfirst.TIMEOUT_ENV}   # a test sets its own
    return subprocess.Popen([sys.executable, str(proj / "scripts" / "redfirst.py"), str(path), *args], cwd=proj,
                            env=dict(inherited, TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp), **env),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")


def _kill_tree(proc: subprocess.Popen) -> subprocess.CompletedProcess:
    # A hard kill of the runner and everything under it, as a harness timeout does: no finally runs.
    done = subprocess.run([str(TASKKILL), "/T", "/F", "/PID", str(proc.pid)], capture_output=True, text=True,
                          timeout=30)
    proc.wait(timeout=30)
    return done


def _run(proj: Path, temp: Path, spec: list[dict], *args: str, timeout: float = 300, **env: str) -> tuple[int, str]:
    proc = _start(proj, temp, spec, *args, **env)
    try:
        out, _ = proc.communicate(timeout=timeout)
    finally:
        if proc.poll() is None:
            _kill_tree(proc)
    return proc.returncode, out


def _verdicts(out: str) -> dict[str, tuple[str, str]]:
    """name -> (verdict, info) from the runner's table."""
    rows = {}
    for line in out.splitlines():
        m = re.match(r"([A-Z][A-Z-]+) +(\S.*?)  +(.*)$", line)
        if m and m[1] in VERDICTS:
            rows[m[2]] = (m[1], m[3])
    return rows


def _copy_dir(out: str) -> Path:
    m = re.search(r"^working copy: (.+)$", out, flags=re.M)
    assert m, out
    return Path(m[1].strip())


def _remove(path: Path) -> None:
    deadline = time.monotonic() + 15
    while True:
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.2)


def _under(root: int, procs: dict[int, ntquery.ProcInfo]) -> set[tuple[int, int]]:
    """(pid, create time) of every process under root, by parent links no older than the child (pids are reused)."""
    found: set[tuple[int, int]] = set()
    todo = [root]
    while todo:
        parent = procs.get(todo.pop())
        for p in procs.values():
            if (parent and p.ppid == parent.pid and p.pid != parent.pid and p.create_time >= parent.create_time
                    and (p.pid, p.create_time) not in found):
                found.add((p.pid, p.create_time))
                todo.append(p.pid)
    return found


def _alive(procs: set[tuple[int, int]], snap: ntquery.Snapshotter) -> set[tuple[int, int]]:
    return procs & {(p.pid, p.create_time) for p in snap.snapshot().values()}


def _still_listed(procs: set[tuple[int, int]], snap: ntquery.Snapshotter,
                  seconds: float) -> dict[tuple[int, int], str]:
    """(pid, create time) -> image name of each of procs still in the snapshot, once none is or `seconds` have
    passed since the call. A process the job no longer counts can stay listed a moment longer (CI, 2026-11-11)."""
    deadline = time.monotonic() + seconds
    while True:
        listed = {(p.pid, p.create_time): p.name for p in snap.snapshot().values()}
        left = {key: listed[key] for key in procs if key in listed}
        if not left or time.monotonic() >= deadline:
            return left
        time.sleep(0.05)


def _end_leftovers(procs: set[tuple[int, int]], snap: ntquery.Snapshotter) -> None:
    # Only when a run got it wrong: end what it left running, each one checked to be the process recorded.
    for pid, _ in _alive(procs, snap):
        subprocess.run([str(TASKKILL), "/F", "/PID", str(pid)], capture_output=True, timeout=30)


def _wait_for(marker: Path, proc: subprocess.Popen, seconds: float = 120) -> None:
    deadline = time.monotonic() + seconds
    while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.exists(), f"the hanging process never said it had started (exit code {proc.poll()})"


def test_a_hard_kill_mid_mutation_leaves_the_real_file_byte_identical(scratch, tmp_path):
    proj, temp = scratch
    guard = proj / "lagdoctor" / "guard.py"
    pristine, before = guard.read_bytes(), _tree(proj)
    marker = tmp_path / "sabotaged-guard-ran-from.txt"
    spec = [{"name": "guard dropped", **DROP_GUARD, "tests": [CHECKS + "test_blocks_while_sabotaged"]}]
    proc = _start(proj, temp, spec, REDFIRST_FIXTURE_MARKER=str(marker))
    try:
        deadline = time.monotonic() + 120
        while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), f"the sabotaged check never started (runner exit code {proc.poll()})"
        kill = _kill_tree(proc)
        out = proc.stdout.read()
    finally:
        if proc.poll() is None:
            _kill_tree(proc)
    assert kill.returncode == 0 and proc.returncode == 1, (kill.stdout, kill.stderr, proc.returncode)
    # The guarded outcome: the real file, and the whole real tree, are exactly as they were.
    assert guard.read_bytes() == pristine
    assert _tree(proj) == before
    # The kill landed mid-mutation: no verdicts, and the copy left behind still holds the sabotage it ran.
    assert not _verdicts(out), out
    copy = _copy_dir(out)
    assert temp.resolve() in copy.parents
    ran_from = Path(marker.read_text(encoding="utf-8"))
    assert ran_from == copy / "lagdoctor" / "guard.py"
    assert "return False" in ran_from.read_text(encoding="utf-8")
    _remove(copy.parent)        # nothing holds it open any more: the whole process tree is gone


SPEC = [
    {"name": "guard dropped", **DROP_GUARD, "tests": [CHECKS + "test_pid_zero_is_refused"]},
    # The same file again: this one is caught only if the copy was restored after the first.
    {"name": "guard inverted", "file": "lagdoctor/guard.py", "old": "return pid == 0", "new": "return pid != 0",
     "tests": [CHECKS + "test_pid_zero_is_refused", CHECKS + "test_a_normal_pid_is_allowed"]},
    {"name": "untested text", "file": "lagdoctor/guard.py", "old": 'f"pid {pid}"', "new": 'f"process {pid}"',
     "tests": [CHECKS + "test_pid_zero_is_refused"]},
    {"name": "never imported", **BUMP_UNUSED, "tests": [CHECKS + "test_pid_zero_is_refused"]},
    {"name": "syntax error", "file": "lagdoctor/guard.py", "old": "return pid == 0", "new": "return (",
     "tests": [CHECKS + "test_pid_zero_is_refused"]},
    {"name": "no change", "file": "lagdoctor/guard.py", "old": "return pid == 0", "new": "return pid == 0",
     "tests": [CHECKS + "test_pid_zero_is_refused"]},
    {"name": "missing pattern", "file": "lagdoctor/guard.py", "old": "return pid < 0", "new": "return False",
     "tests": [CHECKS + "test_pid_zero_is_refused"]},
    {"name": "pattern not unique", "file": "lagdoctor/guard.py", "old": "pid", "new": "p",
     "tests": [CHECKS + "test_pid_zero_is_refused"]},
    {"name": "red baseline", **DROP_GUARD, "tests": [CHECKS + "test_always_red"]},
    # Bytecode a test leaves in the copy is dropped after the run, so it neither stops the run nor goes stale.
    {"name": "bytecode written", **DROP_GUARD,
     "tests": [CHECKS + "test_compiles_the_guard", CHECKS + "test_pid_zero_is_refused"]},
    # A red without the probe's report proves nothing about the copy.
    {"name": "red without report", **DROP_GUARD, "tests": [CHECKS + "test_fakes_a_red_without_a_report"]},
]


def test_a_run_mutates_only_its_copy_keeps_every_verdict_and_deletes_the_copy(scratch):
    proj, temp = scratch
    before = _tree(proj)
    code, out = _run(proj, temp, SPEC)
    assert _tree(proj) == before, out                 # the real tree was never written
    rows = _verdicts(out)
    assert {name: v for name, (v, _) in rows.items()} == {
        "guard dropped": "CAUGHT", "guard inverted": "CAUGHT", "untested text": "SURVIVED",
        "never imported": "SURVIVED", "syntax error": "BROKE-LOAD", "no change": "NOT-APPLIED",
        "missing pattern": "BAD-SPEC", "pattern not unique": "BAD-SPEC", "red baseline": "BAD-BASE",
        "bytecode written": "CAUGHT", "red without report": "UNISOLATED"}, out
    assert code == 1
    assert "found 0 times" in rows["missing pattern"][1] and "found 5 times" in rows["pattern not unique"][1]
    assert "red: tests/check_guard.py::test_a_normal_pid_is_allowed" in out
    # A survivor says when the test process never opened the mutated file; one it did open does not.
    assert "never opened" in rows["never imported"][1] and "never opened" not in rows["untested text"][1]
    copy = _copy_dir(out)
    assert temp.resolve() in copy.parents
    assert not copy.exists() and not list(temp.glob("redfirst-*")), "the working copy was not deleted"


def test_a_spec_cannot_reach_outside_the_copy(scratch, tmp_path):
    proj, temp = scratch
    outside = tmp_path / "outside.py"
    outside.write_text("LIMIT = 5\n", encoding="utf-8")
    basetemp = tmp_path / "basetemp"
    basetemp.mkdir()
    (basetemp / "keep.txt").write_text("pytest empties its --basetemp folder\n", encoding="utf-8")
    before = _tree(proj)
    ok = [CHECKS + "test_pid_zero_is_refused"]
    spec = [
        {"name": "parent folder", **BUMP_UNUSED, "file": "../outside.py", "tests": ok},
        {"name": "absolute path", **BUMP_UNUSED, "file": str(outside), "tests": ok},
        {"name": "never copied", "file": "README.md", "old": "# Scratch project", "new": "# Sabotaged", "tests": ok},
        {"name": "an option", **BUMP_UNUSED, "tests": [f"--basetemp={basetemp}"]},
        {"name": "an args file", **BUMP_UNUSED, "tests": ["@args.txt"]},
        {"name": "a test outside", **BUMP_UNUSED, "tests": ["../elsewhere/check_x.py::test_x"]},
        {"name": "no tests", **BUMP_UNUSED, "tests": []},
        # Real files of the real tree, by absolute path and by a way up out of the copy: not even collected, which
        # the warm-up does with bytecode writing on.
        {"name": "a real test by its path", **BUMP_UNUSED,
         "tests": [str(proj / "tests" / "check_guard.py") + "::test_pid_zero_is_refused"]},
        {"name": "a real test up from the copy", **BUMP_UNUSED,
         "tests": [f"../../../{proj.name}/tests/check_guard.py::test_pid_zero_is_refused"]},
    ]
    code, out = _run(proj, temp, spec)
    assert outside.read_text(encoding="utf-8") == "LIMIT = 5\n" and (basetemp / "keep.txt").is_file()
    assert _tree(proj) == before
    assert {name: v for name, (v, _) in _verdicts(out).items()} == {s["name"]: "BAD-SPEC" for s in spec}, out
    assert code == 1


def test_a_check_that_reads_the_real_tree_is_unisolated_not_caught(scratch):
    # Under the old in-place runner this mutation was CAUGHT; in a copy, a test that reads the real tree
    # tests something other than the sabotage, so the runner must say so instead of giving a verdict.
    proj, temp = scratch
    spec = [{"name": "guard dropped", **DROP_GUARD, "tests": [CHECKS + "test_reads_the_real_tree"]}]
    code, out = _run(proj, temp, spec, REDFIRST_FIXTURE_REAL=str(proj))
    verdict, info = _verdicts(out)["guard dropped"]
    assert verdict == "UNISOLATED" and code == 1, out
    assert "real tree" in info and str(proj.resolve() / "lagdoctor" / "guard.py").lower() in out.lower(), out


def test_a_real_root_on_sys_path_listed_again_mid_run_still_gets_its_verdict(scratch):
    """The venv's editable install puts the real checkout's root on sys.path, and a file saved there mid-run makes
    Python list that folder again. The probe takes the real tree off the test process's sys.path, so that listing
    never happens and the run keeps its verdict. Here PYTHONPATH puts the scratch project's real root there."""
    proj, temp = scratch
    spec = [{"name": "root listed", **DROP_GUARD, "tests": [CHECKS + "test_lists_the_real_root_again"]}]
    code, out = _run(proj, temp, spec, PYTHONPATH=str(proj), REDFIRST_FIXTURE_REAL=str(proj))
    assert _verdicts(out)["root listed"][0] == "CAUGHT" and code == 0, out


def test_a_run_that_ends_without_the_probe_report_is_unisolated(scratch):
    proj, temp = scratch
    spec = [{"name": "exits hard", **DROP_GUARD, "tests": [CHECKS + "test_exits_without_a_report"]}]
    code, out = _run(proj, temp, spec)
    verdict, info = _verdicts(out)["exits hard"]
    assert verdict == "UNISOLATED" and "report" in info and code == 1, out


def test_a_hang_is_a_timeout_whose_processes_all_end_and_the_run_goes_on(scratch, tmp_path):
    proj, temp = scratch
    before = _tree(proj)
    marker = tmp_path / "hang.json"
    spec = [{"name": "hangs", **DROP_GUARD, "tests": [CHECKS + "test_hangs_while_sabotaged"]},
            {"name": "hangs at baseline", **BUMP_UNUSED, "tests": [CHECKS + "test_always_hangs"]},
            # The file the hang ran on: this baseline is green only if the copy was put back after the hang.
            {"name": "after the hang", **DROP_GUARD, "tests": [CHECKS + "test_pid_zero_is_refused"]}]
    snap, started, left = ntquery.Snapshotter(), set(), set()
    proc = _start(proj, temp, spec, REDFIRST_TIMEOUT_S=str(HANG_S), REDFIRST_FIXTURE_MARKER=str(marker))
    try:
        _wait_for(marker, proc)
        hung = json.loads(marker.read_text(encoding="utf-8"))
        started = _under(proc.pid, snap.snapshot())       # all the runner had started, the hang's processes too
        out, _ = proc.communicate(timeout=300)
        left = _alive(started, snap)
    finally:
        if proc.poll() is None:
            _kill_tree(proc)
        _end_leftovers(started, snap)
    # The snapshot saw the hanging check and the process it started while they ran...
    assert {hung["check"], hung["child"]} <= {pid for pid, _ in started}, (hung, started, out)
    # ... and none of them, nor anything else the runner started, outlived the run.
    assert not left, f"still running after the runner ended: {sorted(left)}\n{out}"
    rows = _verdicts(out)
    assert {name: v for name, (v, _) in rows.items()} == {
        "hangs": "TIMEOUT", "hangs at baseline": "BAD-BASE", "after the hang": "CAUGHT"}, out
    assert proc.returncode == 1, out                     # a hang is not a red, so the run is not all caught
    assert f"did not finish within {HANG_S} s" in rows["hangs"][1], out
    assert f"not green before sabotage: pytest did not finish within {HANG_S} s" in rows["hangs at baseline"][1], out
    assert out.index("[1/3] TIMEOUT hangs") < out.index("[3/3] CAUGHT after the hang"), out
    assert _tree(proj) == before, out
    copy = _copy_dir(out)
    assert not copy.exists() and not list(temp.glob("redfirst-*")), "the working copy was not deleted"


# Started through redfirst._Job in pytest's place: it starts a process, which says both ids, and both wait.
TREE_CHILD = """\
import json, os, pathlib, sys, time
marker = pathlib.Path(sys.argv[1])
part = marker.with_name(marker.name + ".part")
part.write_text(json.dumps({"parent": int(sys.argv[2]), "child": os.getpid()}), encoding="utf-8")
os.replace(part, marker)
time.sleep(300)
"""
TREE_PARENT = """\
import os, subprocess, sys, time
subprocess.Popen([sys.executable, "-c", sys.argv[2], sys.argv[1], str(os.getpid())], stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(300)
"""
TREE_GONE_S = 10.0           # how long the ended tree may stay in the snapshot (60 runs here: never listed after end)


def test_the_job_counts_every_process_under_pytest_and_ending_it_ends_them_all(tmp_path):
    marker = tmp_path / "tree.json"
    snap, tree = ntquery.Snapshotter(), set()
    job = redfirst._Job([sys.executable, "-c", TREE_PARENT, str(marker), TREE_CHILD], stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        _wait_for(marker, job.proc, 60)
        ids = json.loads(marker.read_text(encoding="utf-8"))
        procs = snap.snapshot()
        tree = {(job.proc.pid, procs[job.proc.pid].create_time)} | _under(job.proc.pid, procs)
        assert {ids["parent"], ids["child"]} <= {pid for pid, _ in tree}, (ids, tree)
        # The venv's python.exe is a launcher, so the child is a launcher's grandchild: the job holds it all the same.
        assert job.active() == len(tree), (job.active(), tree)
        job.end()
        assert job.active() == 0
        # The job counts none, yet Windows may list one a moment longer: wait for the tree to leave, with a bound.
        left = _still_listed(tree, snap, TREE_GONE_S)
        assert not left, f"still listed {TREE_GONE_S:g} s after the job ended them: {sorted(left.items())}"
    finally:
        _end_leftovers(tree, snap)
        job.close()


def test_a_timeout_that_is_not_a_positive_number_of_seconds_is_refused(scratch):
    proj, temp = scratch
    spec = [{"name": "guard dropped", **DROP_GUARD, "tests": [CHECKS + "test_pid_zero_is_refused"]}]
    for raw in ("nan", "inf", "0", "-5", "ten"):
        code, out = _run(proj, temp, spec, REDFIRST_TIMEOUT_S=raw)
        assert code == 2 and redfirst.TIMEOUT_ENV in out, (raw, out)
        assert not list(temp.glob("redfirst-*")), (raw, out)        # refused before anything was copied
    code, out = _run(proj, temp, spec, REDFIRST_TIMEOUT_S=" 1.5e1 ")   # the control: a number of seconds is taken
    assert code == 0 and _verdicts(out)["guard dropped"][0] == "CAUGHT", out


def test_a_check_that_writes_into_its_tree_stops_the_run(scratch):
    proj, temp = scratch
    before = _tree(proj)
    spec = [{"name": "writes", **BUMP_UNUSED, "tests": [CHECKS + "test_writes_into_its_own_tree"]},
            {"name": "after it", **DROP_GUARD, "tests": [CHECKS + "test_pid_zero_is_refused"]}]
    code, out = _run(proj, temp, spec)
    assert _tree(proj) == before, out                 # the stray file landed in the copy only
    assert code == 3 and "tests/left_behind.txt" in out, out
    assert "after it" not in _verdicts(out), out      # nothing more ran on a copy that is no longer pristine
    kept = _copy_dir(out)                             # kept for inspection after a STOP
    assert (kept / "tests" / "left_behind.txt").is_file(), out


def test_a_temp_folder_inside_the_repo_is_refused(scratch):
    proj, _ = scratch
    inside = proj / "tmp"
    inside.mkdir()
    before = _tree(proj)
    code, out = _run(proj, inside, [{"name": "guard dropped", **DROP_GUARD,
                                     "tests": [CHECKS + "test_pid_zero_is_refused"]}])
    assert code == 3 and "inside" in out, out
    assert not any(inside.iterdir()) and _tree(proj) == before, out


def test_the_probe_records_touches_of_the_real_tree_outside_the_venv(tmp_path):
    real, other = tmp_path / "Real", tmp_path / "other.txt"
    venv = real / ".venv"
    venv.mkdir(parents=True)
    for p in (real / "a.txt", real / "w.py", venv / "site.py", other):
        p.write_bytes(b"x")
    (tmp_path / "probe").mkdir()
    (tmp_path / "probe" / f"{redfirst.PROBE}.py").write_text(redfirst.PROBE_SOURCE, encoding="utf-8")
    report = tmp_path / "report.json"
    code = "\n".join([
        "import os, shutil, sys",
        f"sys.path.insert(0, {str(tmp_path / 'probe')!r})",
        f"import {redfirst.PROBE}",
        f"open({str(real / 'a.txt')!r}).close()",                       # touched
        f"open({str(venv / 'site.py')!r}).close()",                     # the venv: allowed
        f"open({str(other)!r}).close()",                                # outside the real tree
        f"open({str(real / 'W.PY')!r}).close()",                        # the watched file, in other case
        f"os.listdir({str(real)!r})",                                   # touched: the root itself
        f"shutil.copyfile({str(other)!r}, {str(real / 'copied.txt')!r})",   # touched as the destination
    ])
    env = dict(os.environ, REDFIRST_PROBE_REAL=str(real), REDFIRST_PROBE_SKIP=str(venv),
               REDFIRST_PROBE_WATCH=str(real / "w.py"), REDFIRST_PROBE_OUT=str(report))
    subprocess.run([sys.executable, "-I", "-c", code], env=env, check=True, timeout=60)
    got = json.loads(report.read_text(encoding="utf-8"))
    assert got["seen"] is True
    assert sorted(got["touched"]) == sorted(str(p) for p in (real / "a.txt", real, real / "copied.txt"))


def test_the_probe_takes_the_real_tree_off_sys_path_but_keeps_the_venv(tmp_path):
    real = tmp_path / "Real"
    site = real / ".venv" / "Lib" / "site-packages"
    site.mkdir(parents=True)
    (real / "scripts").mkdir()
    (tmp_path / "probe").mkdir()
    (tmp_path / "probe" / f"{redfirst.PROBE}.py").write_text(redfirst.PROBE_SOURCE, encoding="utf-8")
    report, seen = tmp_path / "report.json", tmp_path / "path.json"
    entries = [str(tmp_path / "probe"), str(real) + os.sep, str(real / "scripts"), str(site)]   # the .pth's form
    code = "\n".join([
        "import json, sys",
        f"sys.path[:0] = {entries!r}",
        f"import {redfirst.PROBE}",
        f"json.dump(sys.path, open({str(seen)!r}, 'w', encoding='utf-8'))",
    ])
    env = dict(os.environ, REDFIRST_PROBE_REAL=str(real), REDFIRST_PROBE_SKIP=str(real / ".venv"),
               REDFIRST_PROBE_WATCH=str(real / "w.py"), REDFIRST_PROBE_OUT=str(report))
    subprocess.run([sys.executable, "-I", "-c", code], env=env, check=True, timeout=60)
    left = json.loads(seen.read_text(encoding="utf-8"))
    assert left[:2] == [str(tmp_path / "probe"), str(site)], left      # the real root and its scripts/ are gone


def test_an_empty_spec_is_an_error_not_a_pass(scratch):
    proj, temp = scratch
    code, out = _run(proj, temp, [])
    assert code == 2 and "non-empty" in out, out
    assert not list(temp.glob("redfirst-*")), out      # refused before anything was copied


def test_the_copy_takes_only_what_the_tests_need(tmp_path):
    src = tmp_path / "repo"
    taken = {"lagdoctor/a.py": "x = 1\n", "lagdoctor/sub/b.py": "y = 2\n", "laglab/app.py": "z = 3\n",
             "tests/test_x.py": "def test_x(): pass\n", "tests/fixtures/f.csv": "a,b\n", "scripts/s.py": "",
             "docs/d.md": "# d\n", ".github/workflows/ci.yml": "name: CI\n", "pyproject.toml": "[project]\n",
             "uv.lock": "version = 1\n", "installer/lag-doctor.wxs": "<Wix />\n", "LICENSE": "MIT License\n",
             ".python-version": "3.13\n"}
    left = {"lagdoctor/__pycache__/a.cpython-313.pyc": "pyc", "lagdoctor/a.pyc": "pyc",
            "tests/.pytest_cache/v/x": "1", "tests/fixtures/.git/HEAD": "ref", "docs/.claude/s.json": "{}",
            ".venv/pyvenv.cfg": "home = C:\\Python313\n", ".git": "gitdir: elsewhere\n",
            ".claude/settings.json": "{}", "README.md": "# r\n", "captures/c.ldcap.json": "{}", "other/o.py": ""}
    for rel, text in {**taken, **left}.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_bytes(text.encode("utf-8"))
    manifest = redfirst.copy_tree(src, tmp_path / "copy")
    want = {rel: _sha(text.encode("utf-8")) for rel, text in taken.items()}
    assert manifest == want
    assert _tree(tmp_path / "copy") == want


def test_the_copy_check_keeps_only_bytecode_checked_against_its_source(tmp_path):
    copy = tmp_path / "copy"
    src = copy / "lagdoctor" / "a.py"
    src.parent.mkdir(parents=True)
    src.write_text("X = 1\n", encoding="utf-8")
    expected = {"lagdoctor/a.py": _sha(src.read_bytes())}
    cache, modes = src.parent / "__pycache__", py_compile.PycInvalidationMode
    for mode in modes:
        py_compile.compile(str(src), cfile=str(cache / f"a.{mode.name.lower()}.pyc"), doraise=True,
                           invalidation_mode=mode)
    (cache / "notes.txt").write_text("not bytecode\n", encoding="utf-8")
    (cache / "short.pyc").write_bytes(b"\x00\x01")
    (cache / "nested").mkdir()
    (cache / "nested" / "a.pyc").write_bytes((cache / "a.checked_hash.pyc").read_bytes())
    redfirst._check_copy(copy, expected)          # bytecode alone never reads as a changed copy
    left = sorted(p.relative_to(copy).as_posix() for p in copy.rglob("*") if p.is_file())
    assert left == ["lagdoctor/__pycache__/a.checked_hash.pyc", "lagdoctor/a.py"], left
    src.write_text("X = 2\n", encoding="utf-8")   # the control: a changed source still stops the run
    with pytest.raises(redfirst.Stop, match="changed: lagdoctor/a.py"):
        redfirst._check_copy(copy, expected)


def test_a_run_uses_checked_bytecode_of_the_copys_modules_and_of_pytests_rewritten_checks(scratch, tmp_path):
    proj, temp = scratch
    (proj / "tests" / "fixtures").mkdir()
    (proj / "tests" / "fixtures" / "sample.py").write_text("DATA = 1\n", encoding="utf-8")   # data, never compiled
    prefix = tmp_path / "prefix"                  # a bytecode folder of the shell's own, which runs must not use
    spec = [{"name": "writes", **BUMP_UNUSED, "tests": [CHECKS + "test_writes_into_its_own_tree"]},
            # A renamed test file: left out of the warm-up's collection, which it would otherwise end at once.
            {"name": "renamed", **BUMP_UNUSED, "tests": ["tests/check_renamed.py::test_x"]}]
    # Writing off for the runner itself, so anything in the prefix came from a run: with it on, the runner's own
    # imports put their bytecode there (CI's runner, 2026-12-04).
    code, out = _run(proj, temp, spec, PYTHONPYCACHEPREFIX=str(prefix), PYTHONDONTWRITEBYTECODE="1")
    assert code == 3, out                         # the stray file stops the run and keeps the copy to look at
    kept, tag = _copy_dir(out), sys.implementation.cache_tag
    guard = kept / "lagdoctor" / "__pycache__" / f"guard.{tag}.pyc"
    rewritten = list((kept / "tests" / "__pycache__").glob(f"check_guard.{tag}-pytest-*.pyc"))
    assert redfirst._checked_bytecode(guard), sorted(p.name for p in guard.parent.glob("*"))
    assert len(rewritten) == 1 and redfirst._checked_bytecode(rewritten[0]), out
    assert all(p.read_bytes()[4:8] == b"\x03\x00\x00\x00" for p in (guard, *rewritten)), out   # PEP 552's flags
    assert not list((kept / "tests" / "fixtures").rglob("*.pyc")), out
    assert not prefix.exists() or not any(prefix.rglob("*")), out


def test_the_log_holds_each_verdict_as_it_lands_even_when_the_run_is_killed(scratch, tmp_path):
    proj, temp = scratch
    log, marker = tmp_path / "gate.log", tmp_path / "sabotaged-guard-ran-from.txt"
    spec = [{"name": "guard dropped", **DROP_GUARD, "tests": [CHECKS + "test_pid_zero_is_refused"]},
            {"name": "guard dropped and waits", **DROP_GUARD, "tests": [CHECKS + "test_blocks_while_sabotaged"]}]
    proc = _start(proj, temp, spec, "--log", str(log), REDFIRST_FIXTURE_MARKER=str(marker))
    try:
        _wait_for(marker, proc)                   # the second mutation's sabotaged run has begun
        _kill_tree(proc)                          # as a lost shell does: nothing at the end runs
        out = proc.stdout.read()
    finally:
        if proc.poll() is None:
            _kill_tree(proc)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0] == f"working copy: {_copy_dir(out)}", (lines, out)
    rows = _verdicts("\n".join(lines))
    assert {name: verdict for name, (verdict, _) in rows.items()} == {"guard dropped": "CAUGHT"}, lines
    assert "red: tests/check_guard.py::test_pid_zero_is_refused" in lines[-1], lines
    _remove(_copy_dir(out).parent)


def test_a_log_inside_the_repo_or_one_that_exists_already_is_refused(scratch, tmp_path):
    proj, temp = scratch
    spec = [{"name": "guard dropped", **DROP_GUARD, "tests": [CHECKS + "test_pid_zero_is_refused"]}]
    before = _tree(proj)
    code, out = _run(proj, temp, spec, "--log", str(proj / "gate.log"))
    assert code == 2 and "inside the repo" in out, out
    assert _tree(proj) == before and not list(temp.glob("redfirst-*")), out    # refused before anything was copied
    earlier = tmp_path / "earlier.log"
    earlier.write_text("an earlier run's verdicts\n", encoding="utf-8")
    code, out = _run(proj, temp, spec, "--log", str(earlier))
    assert code == 2 and earlier.read_text(encoding="utf-8") == "an earlier run's verdicts\n", out
    fresh = tmp_path / "fresh.log"                # the control: a new file outside the repo is taken
    code, out = _run(proj, temp, spec, "--log", str(fresh))
    assert code == 0, out
    assert fresh.read_text(encoding="utf-8").splitlines()[-1] == "done: 1 of 1 caught", out


def test_a_suspended_process_is_resumed_only_by_the_thread_createprocess_made_for_it():
    real = _winapi.CreateProcess
    proc, tids = redfirst._popen_suspended([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _winapi.CreateProcess is real and len(tids) == 1, tids     # the wrapper is gone once Popen returns
        with pytest.raises(OSError, match="not 1"):
            redfirst._resume(proc.pid, [])
        with pytest.raises(OSError, match="belongs to process"):
            redfirst._resume(os.getpid(), tids)   # a thread of another process is never resumed
        time.sleep(0.5)
        assert proc.poll() is None                # still suspended
        redfirst._resume(proc.pid, tids)
        assert proc.wait(timeout=60) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)


def test_a_collection_that_touches_the_real_tree_stops_the_run_before_any_mutation(scratch):
    proj, temp = scratch
    (proj / "tests" / "check_reads_at_import.py").write_text(
        "import os\nfrom pathlib import Path\n\n"
        "Path(os.environ['REDFIRST_FIXTURE_REAL'], 'lagdoctor', 'guard.py').read_text(encoding='utf-8')\n\n\n"
        "def test_nothing():\n    pass\n", encoding="utf-8")
    spec = [{"name": "guard dropped", **DROP_GUARD, "tests": [CHECKS + "test_pid_zero_is_refused"]},
            {"name": "reads at import", **DROP_GUARD, "tests": ["tests/check_reads_at_import.py::test_nothing"]}]
    log = proj.parent / "gate.log"
    code, out = _run(proj, temp, spec, "--log", str(log), REDFIRST_FIXTURE_REAL=str(proj))
    assert code == 3 and "collecting the spec's test files touched the real tree" in out, out
    assert not _verdicts(out), out                # stopped before the first mutation
    last = log.read_text(encoding="utf-8").splitlines()[-1]
    assert last.startswith("STOP: collecting the spec's test files touched the real tree"), last


def test_the_copys_bytecode_keeps_its_asserts_when_the_runner_runs_optimized(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "strict.py").write_text("assert False, 'the assert ran'\n", encoding="utf-8")
    code = (f"import sys; sys.path.insert(0, {str(REPO / 'scripts')!r}); import redfirst; from pathlib import Path; "
            f"redfirst._precompile(Path({str(tree)!r}))")
    subprocess.run([sys.executable, "-O", "-c", code], check=True, timeout=60)
    assert len(list((tree / "__pycache__").glob("strict.*.pyc"))) == 1        # the bytecode a plain run finds
    done = subprocess.run([sys.executable, "-c", "import strict"], cwd=tree, capture_output=True, text=True,
                          env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"), timeout=60)
    assert done.returncode == 1 and "the assert ran" in done.stderr, done.stderr
