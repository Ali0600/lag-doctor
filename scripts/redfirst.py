"""Red-first check: prove each test can fail by sabotaging the code it guards.

Usage:  uv run python scripts/redfirst.py path/to/spec.json [--log path/to/new.log]

With --log, each mutation's verdict row is written to that file as soon as it is known (and flushed), so a run whose
own output is lost (a launcher that drops stderr, a killed shell) still leaves every verdict it reached. The file must
not exist yet and must lie outside the repo.

The spec is a JSON list of mutations:
  {"name": "...", "file": "lagdoctor/x.py", "old": "exact text", "new": "replacement",
   "tests": ["tests/test_x.py::test_name", ...]}

The real working tree is never written. Once per run, what the tests need (lagdoctor/, laglab/, tests/, installer/,
scripts/, docs/, .github/, pyproject.toml, uv.lock, LICENSE, .python-version; never .venv, .git, .claude or
__pycache__) is copied into a new temp folder, printed as "working copy: ...", and pytest runs there (cwd = the copy)
with this interpreter, the real repo's venv. The copy is deleted at the end, or kept for inspection after a STOP; a
hard kill leaves only the temp copy behind.

For each mutation, independently: `file` must be a file in the copy and `tests` test ids inside it (not
options), else BAD-SPEC; the `old` text must occur exactly once (BAD-SPEC); the named tests must pass on
the pristine copy (BAD-BASE); the copied file is mutated and its hash must change (NOT-APPLIED); the tests
run with bytecode writing off; the file is put back from its pristine bytes. After every run the copy keeps only
checked-hash bytecode (below), drops any other, and every other file must hash as it was copied (which also proves
the restore); if not, everything stops (exit 3).

Most of a run is Python starting, not the test: about 1.8 s of a one-test run of tests/test_analysis_rules.py
here, against 0.8 s with bytecode (2026-12-04). So before the first mutation every module of the copy (but those
under a fixtures folder) is compiled to checked-hash bytecode (PEP 552), and one collection of the spec's test files,
with writing on, lets pytest keep its rewritten test modules the same way. Whoever loads such bytecode, CPython or
pytest, first compares it with its source's hash, so a mutated or restored file is never run from bytecode of other
text, whatever its size or time stamp; bytecode keyed by time stamp, which a child started with -I may write, could
be, and is dropped after every run. A mutation is CAUGHT only when pytest ran tests and reported failures (exit
code 1). A collection or import error (exit code 2+) means the sabotage broke loading, which proves
nothing, so it is BROKE-LOAD, not CAUGHT. A probe loaded into each pytest run records what that process
touches: if it touched the real tree (outside the venv), or ended without its report, the mutation is
UNISOLATED, since the copy may not be what was tested. The probe also takes the real tree off that process's
sys.path, where the venv's editable install puts the repo's root.

Each pytest run may take TIMEOUT_S (10 minutes; REDFIRST_TIMEOUT_S, in seconds, overrides it). pytest starts
suspended and is put in a job object of its own before it runs any code, so every process it starts, at any depth,
is in that job; past the timeout the whole job is ended, and if any of its processes is still running soon after,
everything stops (exit 3). Ending only the direct child is not enough: the venv's python.exe is a launcher, and a
process a test started outlives it. Its one thread is resumed by the id CreateProcess gave it, checked to be that
process's: a walk of every thread on the PC to find it took about 40 ms a run here (5,051 threads). A mutation whose run timed out is TIMEOUT, not CAUGHT: a hang names no failing
test, and a test that waits without a bound proves nothing until its wait is bounded and fails. A baseline that
times out is BAD-BASE. Exit status is 0 only if every mutation was caught.
"""
from __future__ import annotations

import _winapi
import ctypes
import hashlib
import json
import math
import os
import py_compile
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

ROOT = Path(__file__).resolve().parents[1]
COPY_DIRS = ("lagdoctor", "laglab", "tests", "scripts", "docs", ".github", "installer")   # tests read ci.yml, the .wxs
COPY_FILES = ("pyproject.toml", "uv.lock", "LICENSE", ".python-version")   # LICENSE: the MSI ships it
SKIP_NAMES = (".venv", ".git", ".claude", "__pycache__", ".pytest_cache")
SKIP_SUFFIXES = (".pyc", ".pyo")
PROBE = "_redfirst_probe"              # written into the copy's root, loaded with -p
PROBE_FILE = PROBE + ".py"
TIMEOUT_S = 600.0                      # one pytest run; read at each run, as is TIMEOUT_ENV, which overrides it
TIMEOUT_ENV = "REDFIRST_TIMEOUT_S"
END_WAIT_S = 15.0                      # after a timeout: for the run's processes to be gone, then for its output
CHECKED_HASH = b"\x03\x00\x00\x00"     # a .pyc's flags (PEP 552): hash-based, checked against the source when loaded
NOT_PRECOMPILED = "fixtures"           # a folder of this name holds data a test copies, never modules to import
# pytest plugins no test here needs: about 50 ms of every run (0.81 against 0.76 s, 2026-12-04). A unittest.TestCase
# would then go uncollected, and its baseline, running no test, would read BAD-BASE.
SKIPPED_PLUGINS = ("-p", "no:unittest", "-p", "no:junitxml")

PROBE_SOURCE = r'''"""Loaded into each pytest run by scripts/redfirst.py (-p _redfirst_probe).

Records the paths this process touches inside the real repo (outside the venv) and whether it opened the
mutated file, and writes them as JSON at exit. It never raises into the code it watches. It also takes the
real repo off sys.path, where the venv's editable install puts its root.
"""
import atexit
import json
import os
import sys


def _norm(path):
    return os.path.normcase(os.path.abspath(path))


_REAL = _norm(os.environ["REDFIRST_PROBE_REAL"])
_SKIP = tuple(_norm(p) for p in os.environ["REDFIRST_PROBE_SKIP"].split(os.pathsep) if p)
_WATCH = _norm(os.environ["REDFIRST_PROBE_WATCH"])
_OUT = os.environ["REDFIRST_PROBE_OUT"]
# audit event -> positions of its path arguments
_EVENTS = {"open": (0,), "os.listdir": (0,), "os.scandir": (0,), "os.remove": (0,), "os.rmdir": (0,),
           "os.mkdir": (0,), "os.rename": (0, 1), "shutil.copyfile": (0, 1), "shutil.copytree": (0, 1),
           "shutil.move": (0, 1), "shutil.rmtree": (0,)}
_touched = set()
_seen = {"watch": False}


def _under(path, top):
    return path == top or path.startswith(top.rstrip(os.sep) + os.sep)


def _real(path):
    return _under(path, _REAL) and not any(_under(path, s) for s in _SKIP)


def _hook(event, args):
    where = _EVENTS.get(event)
    if where is None:
        return
    try:
        for i in where:
            if i < len(args) and isinstance(args[i], (str, bytes, os.PathLike)):
                raw = os.path.abspath(os.fsdecode(args[i]))
                path = os.path.normcase(raw)
                if path == _WATCH:
                    _seen["watch"] = True
                elif _real(path):
                    _touched.add(raw)
    except Exception:
        pass


def _report():
    with open(_OUT, "w", encoding="utf-8") as f:
        json.dump({"touched": sorted(_touched), "seen": _seen["watch"]}, f)


# Off sys.path, the real tree can be neither imported from that way nor listed again: Python lists a sys.path
# folder anew after a file in it is saved, which would read as a touch of the real tree.
sys.path[:] = [p for p in sys.path if not _real(_norm(p or "."))]
sys.addaudithook(_hook)
atexit.register(_report)
'''


class Stop(Exception):
    """The working copy can no longer be trusted: stop everything (exit 3)."""


@dataclass
class Run:
    code: int | None               # pytest's exit code; None: it timed out and its processes were ended
    summary: str
    failed: list[str]
    touched: list[str] | None      # paths touched in the real tree; None: the probe never reported
    seen: bool                     # the test process opened the mutated file


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _raise(exc: OSError) -> None:
    raise exc


def _skipped(name: str) -> bool:
    return name in SKIP_NAMES or name.endswith(SKIP_SUFFIXES)


def _sources(root: Path) -> dict[str, Path]:
    """The files a copy takes from root, by POSIX path relative to it."""
    out = {name: root / name for name in COPY_FILES if (root / name).is_file()}
    for top in COPY_DIRS:
        if not (root / top).is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root / top, onerror=_raise):
            here = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if not _skipped(d))
            for name in filenames:
                if not _skipped(name):
                    out[(here / name).relative_to(root).as_posix()] = here / name
    return out


def _checked_bytecode(path: str | os.PathLike) -> bool:
    """Whether path is bytecode its loader checks against its source's hash every time (PEP 552's checked hash), as
    CPython does for such a .pyc and pytest for every rewritten test module it keeps: it can never run as other text."""
    path = os.fspath(path)
    if not path.endswith(".pyc"):
        return False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_BINARY)       # not open(): this runs for every .pyc after every run
    except OSError:
        return False
    try:
        return os.read(fd, 8)[4:] == CHECKED_HASH          # after the magic number, which its loader checks itself
    except OSError:
        return False
    finally:
        os.close(fd)


def _sweep(folder: str) -> None:
    """Keep only checked-hash bytecode in a bytecode folder: anything else in it, folders too, is deleted."""
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            elif not _checked_bytecode(entry.path):
                os.unlink(entry.path)


def _tree(root: Path) -> dict[str, str]:
    """Every file under root but those in bytecode folders (each swept by _sweep first), by POSIX relative path, with
    its SHA-256. A link to a folder is neither followed nor listed, as os.walk does."""
    out, todo = {}, [(str(root), "")]
    while todo:
        folder, rel = todo.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                if not entry.is_dir():
                    out[rel + entry.name] = _sha(Path(entry.path).read_bytes())
                elif entry.is_symlink():
                    continue
                elif entry.name == "__pycache__":
                    _sweep(entry.path)
                else:
                    todo.append((entry.path, f"{rel}{entry.name}/"))
    return out


def _precompile(copy: Path) -> None:
    """Compile every module of the copy, but those under a fixtures folder, to checked-hash bytecode beside it, as the
    interpreter that runs the tests (this one) names it, and at the level it runs at: no -O, whatever this run's own
    level, since a .pyc does not record the level it was compiled at. A file that does not compile is left to the
    tests."""
    tag = sys.implementation.cache_tag
    for dirpath, dirnames, filenames in os.walk(copy, onerror=_raise):
        dirnames[:] = [d for d in dirnames if d not in ("__pycache__", NOT_PRECOMPILED)]
        for name in filenames:
            if name.endswith(".py"):
                src = Path(dirpath) / name
                try:
                    py_compile.compile(str(src), cfile=str(src.parent / "__pycache__" / f"{src.stem}.{tag}.pyc"),
                                       doraise=True, optimize=0,
                                       invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
                except py_compile.PyCompileError:
                    pass


def copy_tree(src: Path, dst: Path) -> dict[str, str]:
    """Copy what the tests need from src into dst; return {relative path: SHA-256} of the copy."""
    manifest = {}
    for rel, path in _sources(src).items():
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dst / rel)
        manifest[rel] = _sha((dst / rel).read_bytes())
    return manifest


def _check_copy(copy: Path, expected: dict[str, str]) -> None:
    """After every run: keep only checked-hash bytecode (any other could outlive a restore), then every other file of
    the copy must be as copied."""
    now = _tree(copy)
    if now != expected:
        changed = sorted(k for k in now.keys() & expected.keys() if now[k] != expected[k])
        parts = [f"{what}: {', '.join(paths[:5])}" for what, paths in
                 (("changed", changed), ("new", sorted(now.keys() - expected.keys())),
                  ("gone", sorted(expected.keys() - now.keys()))) if paths]
        raise Stop(f"a test changed the working copy ({'; '.join(parts)})")


def _bad_tests(tests: object) -> str | None:
    """Why a spec's `tests` cannot run safely in the copy, or None."""
    if not isinstance(tests, list) or not tests:
        return "no tests named"
    for t in tests:
        if not isinstance(t, str) or not t.strip() or t.startswith(("-", "@")):
            return f"{t!r} is not a test id"            # an option could point pytest at the real tree
        p = PureWindowsPath(t.split("::", 1)[0])
        if p.drive or p.root or ".." in p.parts:
            return f"{t!r} is outside the working copy"
    return None


def _timeout_s() -> float:
    """The time one pytest run may take, read at each call: TIMEOUT_ENV's seconds if set, else TIMEOUT_S."""
    raw = os.environ.get(TIMEOUT_ENV)
    if raw is None:
        return TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and value > 0):
        raise ValueError(f"{TIMEOUT_ENV}={raw!r} is not a number of seconds above 0")
    return value


_CREATE_SUSPENDED = 0x4
_THREAD_SUSPEND_RESUME = 0x2
_THREAD_QUERY_LIMITED_INFORMATION = 0x800
_JOB_BASIC_ACCOUNTING = 1              # JobObjectBasicAccountingInformation
_RESUME_FAILED = 0xFFFFFFFF


class _JobAccounting(ctypes.Structure):                # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
    _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]


assert ctypes.sizeof(_JobAccounting) == 48                     # its documented size

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
for _name, _args, _result in (
        ("CreateJobObjectW", [wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE),
        ("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        ("TerminateJobObject", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        ("QueryInformationJobObject", [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                       wintypes.LPDWORD], wintypes.BOOL),
        ("OpenThread", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        ("GetProcessIdOfThread", [wintypes.HANDLE], wintypes.DWORD),
        ("ResumeThread", [wintypes.HANDLE], wintypes.DWORD),
        ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL)):
    getattr(_k32, _name).argtypes, getattr(_k32, _name).restype = _args, _result


def _win_error() -> OSError:
    return ctypes.WinError(ctypes.get_last_error())


def _popen_suspended(argv: list[str], **popen) -> tuple[subprocess.Popen, list[int]]:
    """Start argv suspended, with the id of the thread CreateProcess made for it: Popen closes that thread's handle
    and drops its id, so this keeps the id as CreateProcess returns it."""
    real, tids = _winapi.CreateProcess, []

    def create(*args):
        process, thread, pid, tid = real(*args)
        tids.append(tid)
        return process, thread, pid, tid

    _winapi.CreateProcess = create
    try:
        return subprocess.Popen(argv, creationflags=_CREATE_SUSPENDED, **popen), tids
    finally:
        _winapi.CreateProcess = real


def _resume(pid: int, tids: list[int]) -> None:
    """Let a process started suspended run: resume the one thread CreateProcess made for it, which must still be
    that process's and suspended once."""
    if len(tids) != 1:
        raise OSError(f"CreateProcess made {len(tids)} threads for the process, not 1")
    thread = _k32.OpenThread(_THREAD_SUSPEND_RESUME | _THREAD_QUERY_LIMITED_INFORMATION, False, tids[0])
    if not thread:
        raise _win_error()
    try:
        owner = _k32.GetProcessIdOfThread(thread)
        if owner != pid:
            raise OSError(f"thread {tids[0]} belongs to process {owner}, not to {pid}")
        before = _k32.ResumeThread(thread)
        if before == _RESUME_FAILED:
            raise _win_error()
    finally:
        _k32.CloseHandle(thread)
    if before != 1:
        raise OSError(f"its thread's suspend count was {before}, not 1: it was not started suspended")


class _Job:
    """A pytest run in a job object of its own. The process starts suspended and joins the job before it runs any
    code, so every process it starts, at any depth, is in the job too. The job takes the handle Popen holds, so no
    process is ever opened. Closing the job ends nothing: only end() does."""

    def __init__(self, argv: list[str], **popen) -> None:
        self.handle = _k32.CreateJobObjectW(None, None)
        if not self.handle:
            raise Stop(f"could not make a job object for pytest's processes: {_win_error()}")
        try:
            self.proc, tids = _popen_suspended(argv, **popen)
        except BaseException:
            self.close()
            raise
        try:
            process = getattr(self.proc, "_handle", None)     # CreateProcess's handle, full access to our own child
            if not process:
                raise OSError("Popen holds no handle to the process")
            if not _k32.AssignProcessToJobObject(self.handle, int(process)):
                raise _win_error()
            _resume(self.proc.pid, tids)
        except OSError as exc:
            _k32.TerminateJobObject(self.handle, 1)        # if it is in the job and ran after all, all it started
            self.proc.kill()
            self.proc.communicate()
            self.close()
            raise Stop(f"could not put pytest's processes in a job object of their own: {exc}") from exc

    def active(self) -> int:
        """How many of the job's processes are running."""
        info = _JobAccounting()
        if not _k32.QueryInformationJobObject(self.handle, _JOB_BASIC_ACCOUNTING, ctypes.byref(info),
                                              ctypes.sizeof(info), None):
            raise Stop(f"could not count pytest's processes: {_win_error()}")
        return info.ActiveProcesses

    def end(self) -> None:
        """End every process of the run, wait until none is left, and read its output to the end."""
        if not _k32.TerminateJobObject(self.handle, 1):
            raise Stop(f"could not end the pytest run that timed out: {_win_error()}")
        deadline = time.monotonic() + END_WAIT_S
        left = self.active()
        while left and time.monotonic() < deadline:
            time.sleep(0.05)
            left = self.active()
        if left:
            raise Stop(f"{left} process(es) of the pytest run that timed out still ran {END_WAIT_S:g} s after it "
                       f"was ended")
        try:
            self.proc.communicate(timeout=END_WAIT_S)
        except subprocess.TimeoutExpired:
            raise Stop("the output of the pytest run that timed out stayed open after its processes ended") from None

    def close(self) -> None:
        if self.handle:
            _k32.CloseHandle(self.handle)
            self.handle = None


def _run(tests: list[str], copy: Path, watch: Path, work: Path, *, collect: bool = False) -> Run:
    """One pytest run of tests in the copy, with bytecode writing off; collect=True only collects them, with writing
    on, so that pytest keeps its rewritten test modules (checked-hash bytecode) for the runs after it."""
    report = work / f"{uuid.uuid4().hex}.json"
    env = {k: v for k, v in os.environ.items()          # bytecode goes beside each source: the copy's own is checked
           if k.upper() not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
    if not collect:
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(PYTHONIOENCODING="utf-8", REDFIRST_PROBE_REAL=str(ROOT),
               REDFIRST_PROBE_SKIP=os.pathsep.join(sorted({sys.prefix, sys.exec_prefix, sys.base_prefix})),
               REDFIRST_PROBE_WATCH=str(watch), REDFIRST_PROBE_OUT=str(report))
    timeout = _timeout_s()
    job = _Job([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", PROBE,
                *SKIPPED_PLUGINS, "-q", "-rf", *(["--collect-only"] if collect else []), *tests], cwd=copy, env=env,
               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    try:
        stdout, stderr = job.proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        job.end()
        return Run(None, f"pytest did not finish within {timeout:g} s", [], None, False)
    except BaseException:
        _k32.TerminateJobObject(job.handle, 1)      # Ctrl+C, say: as subprocess.run kills its child, but all of it
        raise
    finally:
        job.close()
    out = stdout + stderr
    failed = re.findall(r"^FAILED (\S+)", out, flags=re.M)
    summary = next((ln for ln in reversed(out.splitlines()) if re.search(r"\d+ (passed|failed|error)", ln)), "")
    try:
        probe = json.loads(report.read_text(encoding="utf-8"))
        touched, seen = [str(p) for p in probe["touched"]], bool(probe["seen"])
    except (OSError, ValueError, KeyError, TypeError):
        touched, seen = None, False
    return Run(job.proc.returncode, summary.strip("= "), failed, touched, seen)


def _warm(spec: list, copy: Path, work: Path) -> None:
    """Before the first mutation: checked-hash bytecode for the copy's modules, then one collection of every test file
    the spec names, after which pytest keeps its rewritten test modules too. Only test ids a spec may run are taken."""
    _precompile(copy)
    files = sorted({t.split("::", 1)[0] for m in spec if isinstance(m, dict) and not _bad_tests(m.get("tests"))
                    for t in m["tests"] if (copy / t.split("::", 1)[0]).is_file()})
    if files:
        touched = _run(files, copy, copy / PROBE_FILE, work, collect=True).touched
        if touched:
            raise Stop(f"collecting the spec's test files touched the real tree ({', '.join(touched[:5])})")


def _unisolated(run: Run) -> tuple[str, list[str]] | None:
    """Why this run's result says nothing about the copy, with the paths behind it, or None."""
    if run.touched:
        more = [f"real: ... and {len(run.touched) - 5} more"] if len(run.touched) > 5 else []
        return (f"the test process touched {len(run.touched)} path(s) in the real tree, so the copy may not "
                f"be what it tested", [f"real: {p}" for p in run.touched[:5]] + more)
    if run.touched is None and (run.code == 0 or (run.code == 1 and run.failed)):
        return f"pytest ended (exit code {run.code}) without the isolation probe's report", []
    return None


def _mutation(m: dict, copy: Path, copied: dict[str, str], expected: dict[str, str],
              work: Path) -> tuple[str, str, str, list[str]]:
    """One mutation, in the copy only: (name, verdict, info, lines to print under it)."""
    name = m["name"]
    key = PurePosixPath(str(m["file"]).replace("\\", "/")).as_posix()
    if key not in copied:
        return name, "BAD-SPEC", f"{m['file']} is not a file in the working copy", []
    problem = _bad_tests(m["tests"])
    if problem:
        return name, "BAD-SPEC", problem, []
    target = copy / key
    original = target.read_bytes()          # pristine: checked by copy_tree, then after every run
    text = original.decode("utf-8")
    count = text.count(m["old"])
    if count != 1:
        return name, "BAD-SPEC", f"pattern found {count} times in {m['file']}", []
    base = _run(m["tests"], copy, target, work)
    _check_copy(copy, expected)
    why = _unisolated(base)
    if why:
        return name, "UNISOLATED", f"baseline: {why[0]}", why[1]
    if base.code != 0:
        return name, "BAD-BASE", f"tests not green before sabotage: {base.summary}", []
    try:
        target.write_bytes(text.replace(m["old"], m["new"]).encode("utf-8"))
        if _sha(target.read_bytes()) == copied[key]:
            return name, "NOT-APPLIED", "file unchanged after mutation", []
        run = _run(m["tests"], copy, target, work)
    finally:
        target.write_bytes(original)
    _check_copy(copy, expected)             # also proves the restore
    if run.code is None:
        return name, "TIMEOUT", (f"{run.summary} and was ended: a hang names no failing test, so give the test's "
                                 f"wait a bound past which it fails (baseline: {base.summary})"), []
    why = _unisolated(run)
    if why:
        return name, "UNISOLATED", why[0], why[1]
    verdict = "CAUGHT" if run.code == 1 and run.failed else ("SURVIVED" if run.code == 0 else "BROKE-LOAD")
    info = f"{run.summary} (baseline: {base.summary})"
    if verdict == "SURVIVED" and not run.seen:
        info += "; the test process never opened the mutated file"
    return name, verdict, info, [f"red: {f}" for f in run.failed]


def _rows(results: list[tuple[str, str, str, list[str]]], width: int) -> list[str]:
    out = []
    for name, verdict, info, lines in results:
        out.append(f"{verdict:11} {name:{width}}  {info}")
        out.extend(f"{'':11} {'':{width}}    {line}" for line in lines)
    return out


def _table(results: list[tuple[str, str, str, list[str]]]) -> None:
    if results:
        print("\n".join(_rows(results, max(len(r[0]) for r in results))))


def _open_log(raw: str):
    """The --log file, new and outside the repo, written a line at a time; or the reason it cannot be."""
    path = Path(raw).resolve()
    if path.is_relative_to(ROOT):
        return f"the log {path} is inside the repo {ROOT}; name a file somewhere else"
    try:
        return path.open("x", encoding="utf-8", buffering=1)      # never another run's log, which would be lost
    except OSError as exc:
        return f"cannot start the log {path}: {exc}"


def _writable_retry(func, path, _exc) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _remove(path: Path) -> bool:
    """Delete the temp folder; a process a test left behind may hold a file there for a moment."""
    deadline = time.monotonic() + 10
    while True:
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_writable_retry)
            else:
                shutil.rmtree(path, onerror=_writable_retry)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.25)


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 3) or (len(argv) == 3 and argv[1] != "--log"):
        print(__doc__)
        return 2
    spec = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    if not isinstance(spec, list) or not spec:
        print(f"{argv[0]}: a spec must be a non-empty JSON list of mutations", file=sys.stderr)
        return 2
    try:
        _timeout_s()
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    log = _open_log(argv[2]) if len(argv) == 3 else None
    if isinstance(log, str):
        print(log, file=sys.stderr)
        return 2

    def note(text: str) -> None:
        if log:
            log.write(text + "\n")

    try:
        return _main(spec, note)
    finally:
        if log:
            log.close()


def _main(spec: list, note) -> int:
    width = max((len(m["name"]) for m in spec if isinstance(m, dict) and isinstance(m.get("name"), str)), default=0)
    tmp = Path(tempfile.mkdtemp(prefix="redfirst-")).resolve()
    copy, work = tmp / ROOT.name, tmp / "probe"
    results: list[tuple[str, str, str, list[str]]] = []
    keep = False
    try:
        if tmp.is_relative_to(ROOT):
            raise Stop(f"the temp folder {tmp} is inside the repo {ROOT}; point TEMP somewhere else")
        work.mkdir()
        copied = copy_tree(ROOT, copy)
        (copy / PROBE_FILE).write_text(PROBE_SOURCE, encoding="utf-8")
        expected = {**copied, PROBE_FILE: _sha((copy / PROBE_FILE).read_bytes())}
        print(f"working copy: {copy}", flush=True)
        note(f"working copy: {copy}")
        _warm(spec, copy, work)
        _check_copy(copy, expected)
        for i, m in enumerate(spec, 1):
            results.append(_mutation(m, copy, copied, expected, work))
            note("\n".join(_rows(results[-1:], width)))     # before stderr's line: a broken stderr cannot lose it
            print(f"[{i}/{len(spec)}] {results[-1][1]} {results[-1][0]}", file=sys.stderr, flush=True)
        caught = sum(r[1] == "CAUGHT" for r in results)
        note(f"done: {caught} of {len(results)} caught")    # the log first, as for each row
        _table(results)
        return 0 if caught == len(results) else 1
    except Stop as stop:
        keep = copy.exists()
        kept = f"; the working copy is kept for inspection: {copy}" if keep else ""
        note(f"STOP: {stop}{kept}")
        _table(results)
        print(f"STOP: {stop}{kept}", file=sys.stderr)
        return 3
    finally:
        if not keep and not _remove(tmp):
            print(f"WARNING: could not delete the working copy {tmp}; delete it by hand", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
