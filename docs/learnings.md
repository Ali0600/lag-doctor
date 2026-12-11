# Learnings

### A write-restricted service token is checked twice, and ETW's descriptors fail the second check
`sc sidtype <service> restricted` puts the service SID, Everyone, the logon SID and WRITE RESTRICTED on the token's
restricted-SID list, and a write access must then be granted by that list as well as by the token's groups. ETW's
descriptors grant Everyone only RegisterGuids and JoinGroup, so `StartTraceW` answers access denied, and creating
even a message-only window fails (PresentMon exit 4).
**Why it came up**: the installer plan hoped a restricted service SID would narrow the capture service; E3 on a
GitHub runner showed it stops every ETW session and PresentMon, while the unrestricted SID with one privilege was
refused nothing.
**Takeaway**: a restricted service SID suits a service that only touches objects it owns; measure every system
object the service must write with a real token before planning on it.

### A trigger-started service's client must retry its first open
With `sc triggerinfo <service> start/namedpipe/<name>` (the bare pipe name), a client's first `CreateFileW` on the
pipe fails with ERROR_PIPE_BUSY (231); the SCM starts the service, whose ServiceMain receives `TriggerStarted 6`
(the trigger type) and no arguments of its own; a retry about 0.1 s later connects.
**Why it came up**: E3b expected file-not-found and a retry loop; the measured first error was "busy", from
Windows' own trigger plumbing, in nine cycles out of nine.
**Takeaway**: treat 231 and 2 alike on the first open and retry with a deadline; a trigger-started service reads its
settings from its command line, since the start arguments are Windows' own.

### PresentMon on a GPU-less VM writes rows only without display tracking
On a `windows-2025` runner (Basic Render and Basic Display drivers) a WARP Direct3D 11 window presented 60 times a
second, and PresentMon with lag-doctor's flags wrote no row for any process in 8 s, administrator or service; with
`--no_track_display --no_track_gpu` it wrote 801 rows, 401 for the window.
**Why it came up**: E3's "rows arrive for the game's PID" read as a service problem until the control run by the
administrator got the same nothing.
**Takeaway**: on a machine with no real display adapter, judge "PresentMon sees the presents" with display tracking
off and leave display timing to a PC with a GPU; and run the control as the account known to work before reading a
zero as the experiment's answer.

### Windows PowerShell 5.1 started from PowerShell 7 inherits a module path it cannot use
A `powershell.exe` child of a pwsh 7 job shell got pwsh's `PSModulePath`, so `Get-AuthenticodeSignature` failed
with "the module could not be loaded" (Microsoft.PowerShell.Security), and a silent JSON parse turned that into
"every binary unsigned".
**Why it came up**: the first Stage 2 run reported python.org's signed runtime as unsigned; WinVerifyTrust, the
reading lag-doctor itself uses, said signed all along.
**Takeaway**: from pwsh, run pwsh; if 5.1 is needed, drop `PSModulePath` from its environment; and a cross-check
that could not run is reported as such, never counted as a verdict.

### A venv's python.exe on Windows is only a launcher
`.venv\Scripts\python.exe` starts the base interpreter (`C:\Python313\python.exe`) as a child process.
**Why it came up**: LagLab's frames come from the child, so a tool targeting the launcher's PID or exe
path (for frame capture, or a per-app GPU preference) would watch the wrong process.
**Takeaway**: identify a Python program by the PID it reports itself, or by `QueryFullProcessImageNameW`,
never by the command you launched.

### Hybrid laptops run unknown OpenGL apps on the integrated GPU
On an NVIDIA Optimus laptop, a program with no driver profile renders on the Intel GPU even when a
discrete GPU is available. `SHIM_MCCOMPAT=0x800000001` in the process environment moves an OpenGL app to
the NVIDIA GPU (undocumented, but confirmed here by the GL renderer string).
**Why it came up**: LagLab rendered on "Intel(R) UHD Graphics" by default, which is the exact "game on
the wrong GPU" problem lag-doctor must detect.
**Takeaway**: on a hybrid machine, check which adapter a game renders on before tuning anything else.

### Windows frees a thread's hotkeys when the thread exits
A sabotage that removed `UnregisterHotKey` left the key free after the listener thread stopped.
**Why it came up**: that mutation survived the red-first check, so the explicit unregister is the
documented pairing rather than the only release.
**Takeaway**: a surviving mutant can mean the guarded behaviour is guaranteed elsewhere; find out which
before writing a test for it.

### Windows PowerShell 5.1 traps
`Out-File -Encoding utf8` writes a byte-order mark (it ended up as the first character of a git commit
subject), and `Get-Process` objects have no `CommandLine` property, so a filter on it silently matches
nothing.
**Why it came up**: a commit message and a "no leftover processes" check both went wrong here.
**Takeaway**: write files with `[IO.File]::WriteAllText(..., UTF8Encoding($false))`, query processes with
`Get-CimInstance Win32_Process`, and prove a "found nothing" check can find something.

### A console program's output encoding can depend on where its output goes
PresentMon writes narrow Latin-1 text with no BOM into a pipe, UTF-16LE with a BOM into an empty disk file
(PowerShell's `>` redirection), and UTF-8 with a BOM through its own `--output_file`. An earlier note here
said "PresentMon's console text is UTF-16LE": true only for the redirect it was seen through.
**Why it came up**: the research replayed captures through every output path and the bytes differed.
**Takeaway**: sniff the BOM on the exact handle type production uses (a pipe, here), and never generalise
an encoding from one redirect.

### psutil opens a handle just by being asked about a process
Constructing `psutil.Process(pid)` already calls `OpenProcess` (it reads the create time), and so do
`process_iter()` and `pid_exists()`. Only `psutil.pids()` does not.
**Why it came up**: lag-doctor promises never to open the game; a one-line `psutil.Process(game_pid).name()`
would have broken that silently. The research traced it through psutil 7.2.2's source.
**Takeaway**: when a library's "read-only" call has side effects on another process, read its source once;
guard the rule with a test that greps for the call, not with a comment.

### Fast performance counters can be wrong, not just noisy
At 4 Hz, PDH's idle-based `% Processor Time` failed whole calls and items and read 0–73 % under a steady
load, and per-engine `GPU Engine` values reached 3,652 % for long GPU submissions.
**Why it came up**: the sampler design measured every counter at its real rate before trusting it.
**Takeaway**: treat a failed counter read as a missing sample (never 0), average raw values over a window
before clamping, and prefer counters that stayed valid at the rate you sample (`% User Time` +
`% Privileged Time`, `% Processor Utility`).

### Thread CPU times move in 15.625 ms steps
Windows accounts thread and process CPU time on the clock tick, so a 250 ms window can only tell a thread's
load to about ±6 % of a core.
**Why it came up**: every thread time in a 4 Hz snapshot was an exact multiple of 156,250 × 100 ns.
**Takeaway**: decide "this thread is saturated" over windows of 1 s or more.

### PresentMon's CPU Busy is wall time, so it cannot show CPU headroom
`MsCPUBusy` runs from the moment the previous `Present()` returned to the next `Present()` call, so time the game
spends waiting outside `Present()` (for the GPU, a frame-latency object or a frame limiter's sleep) counts as busy.
In a GPU-bound game it stretches to fill the frame, and `1000 / MsCPUBusy` only restates the frame rate.
**Why it came up**: asked whether lag-doctor could say which part of a PC to upgrade, the obvious CPU-headroom figure
on a GPU-bound recording matched the frame rate: `MsCPUBusy` 16.55 ms beside `MsGPUBusy` 16.6 ms and a 16.9 ms frame
(`MsCPUWait` 0.34 ms), while the game's busiest thread ran only 75% of one core, so the presenting thread spent
roughly a quarter or more of that "busy" time not running at all.
**Takeaway**: judge the CPU side from thread CPU time, never from PresentMon's CPU Busy; how fast the CPU could go in
a GPU-bound game takes a second recording with lighter graphics.

### A per-sample maximum over several noisy series reads high
Averaging "the busiest of N threads" at each sample gives more than the busiest thread's own average: each sample
picks whichever thread's noise ran high that time. Thread time moves in 15.625 ms steps, 16 to a 250 ms sample, so
that noise is large: simulated with Windows' accounting, one thread at 75 % reads 75.0 %, two read 81.2 %, four read
85.9 % (past the 85 % at which lag-doctor calls a thread saturated) and eight read 89.1 %.
**Why it came up**: the headroom estimate divides the frame rate by the busiest-thread figure, so a game with several
busy threads gets a CPU ceiling that leans low, and the 2026-11-09 audit had found the same figure can call such a
game main-thread bound.
**Takeaway**: a mean of per-sample maxima is an upper bound, never an estimate of the busiest one. Pick the series on
earlier samples and read it on the current one (the thread busiest over the second before, read at its share in this
tick, reads 75 % for four threads at 75 %): averaging each series over a window first and taking the maximum still
reads high, four threads at 80 % still reading 85 %.

### Max-per-pixel downsampling must not treat empty buckets as gaps
The report's charts keep the maximum of each pixel column so one stutter among 100,000 frames still reaches
the top. Marking every empty bucket as a gap turned a 1 Hz ping line into dots.
**Why it came up**: the first rendered report drew dotted lines for continuous data.
**Takeaway**: a gap is a bucket whose samples were all missing, not a bucket with no samples.

### Headless Edge screenshots follow the OS theme and have a minimum width
Headless Edge lays out at 492 px or wider whatever size it is given, and renders `prefers-color-scheme`
from the Windows theme. `--blink-settings=preferredColorScheme=1` forces light.
**Why it came up**: both "light" and "dark" report screenshots came out dark, and the phone-width check
measured 492 px.
**Takeaway**: check narrow layouts inside a fixed-width iframe, and set the colour scheme explicitly.

### A second Ctrl+C lands in your cleanup, not in the wait it interrupted
On Windows, a SIGINT that arrives while the main thread sits in `Thread.join()` or `Event.wait()` is held
until that wait returns, then raised as `KeyboardInterrupt` right there. A tool that stops quietly for a few
seconds after the first Ctrl+C invites a second one, which escapes the `finally` doing the stopping and saving.
**Why it came up**: the review reproduced a whole recording lost to a second Ctrl+C during the stop phase.
**Takeaway**: say "stopping and saving..." at once, and defer SIGINT (count the presses) around cleanup and
saves you cannot afford to lose.

### Closing a console window gives you five seconds, and sign-out gives you nothing
Clicking a console's X sends CTRL_CLOSE_EVENT; Windows terminates the process when the handler returns, or
after 5 s. A process that loads user32.dll never receives CTRL_LOGOFF or CTRL_SHUTDOWN at all, and without a
handler neither `finally` nor `atexit` runs.
**Why it came up**: the elevated recording runs in its own console window, and closing it lost the capture
and left a kernel ETW session running until reboot.
**Takeaway**: register a native console control handler; on close, release external state (trace sessions,
child processes) first, then save within the budget; put helper children in a kill-on-close job object.

### Private ETW sessions are a different animal
A private (in-process) ETW session is allowed unelevated, but it cannot be real time (it logs to a file,
delivered when you stop), it is invisible to QUERY/STOP by name (4201), and a same-name start returns 183.
Skipping CloseTrace leaks 2 handles per session while the .etl file still deletes fine.
**Why it came up**: the network tracker's test suite proves the consumer path with private sessions,
because the real Kernel-Network session needs admin rights.
**Takeaway**: a private session tests the consumer, not the controller; count handles to catch leaks that
a file deletion would not show.

### A test that never reads its subject's status can pass with the subject degraded
A component with a degraded mode says so (a status, a count of what it dropped). A test that checks only the outputs
passes whenever the degraded path still happens to produce them, and fails by chance when it does not.
**Why it came up**: the tracker's real-ETW test flaked on CI with `AssertionError: []` (no gap at all). Every run,
passing or not, the tracker had said "partial: 96 game packets arrived more than 2 s late" (up to 126): the private
session hands its events over inside `stop()`, and the live loop had already finalised all but the last 2 s. Whether
the server was picked before the planted gap then hung on the phase: on this laptop, delaying the writer by a fixed
0.05, 0.1, 0.15, 0.85 or 0.95 s failed every time, and 0, 0.2, 0.3, 0.5 or 0.7 s passed every time.
**Takeaway**: when a test flakes, read the subject's own status in a passing run first. Degraded there means the test
runs it in the wrong regime: fix the regime, assert the status, and sweep the suspected phase to show the failure is
gone, not rarer.

### A process handle outlives the process
`OpenProcess` keeps succeeding on a process that has exited for as long as anyone holds a handle to it, and
`SetPriorityClass(REALTIME)` unelevated reports success while setting HIGH. The process list does not wait for the
handles: an exited process leaves the NtQuerySystemInformation snapshot and EnumProcesses at once, while an open
handle only keeps its PID from being handed out again (measured 2026-11-07, a killed child with its Popen handle open).
**Why it came up**: the priority fix spawns, lowers and restores a test child, and must never act on a PID
Windows has handed to another process. Later, the PID-list liveness check that replaced psutil: it sees the game exit
even though PresentMon holds a handle to the game, and its test kills a child it still holds, so the PID cannot be
reused before the check looks.
**Takeaway**: check identity (create time) and liveness (exit code) on the handle you then act through,
better still without any handle first, and verify a write by reading the effective value back.

### Rates from a counter that refreshes on its own grid are quantised
NVML refreshes utilisation, power and its cumulative throttle counters together every ~500 ms. A rate taken
between free-running reads read 35 % instead of 40 %, or 50 %/150 % of continuous throttling, depending on
phase.
**Why it came up**: the GPU sampler's throttle share wandered until it read just after each refresh.
**Takeaway**: find a source's refresh grid before computing rates from it, then align reads to the grid or
average over several periods.

### A median baseline collapses on a quantised series
When a series can only take whole multiples of a period (displayed frame intervals on a fixed-refresh
screen), its median is the lower mode: one refresh at 120 FPS on 144 Hz, though the regular cadence also
holds frames for two. Any "N x baseline" rule then fires on a one-refresh slip.
**Why it came up**: the smooth control case got "stutters" from single frames held three refreshes.
**Takeaway**: on quantised data, compare against the longest regular value the cadence produces, not the
median alone.

### A fake that replaces the consumer hides the consumer's own checks
The parent built the elevated child's command with `--steam-log ""` for "no Steam log", and its test checked
that list. But the elevation fixture replaced `launch_elevated` whole, and the real one refuses empty
arguments: on every PC without Steam, `watch --elevate` crashed before the UAC prompt.
**Why it came up**: a verifier drove `cli.main(['watch', '--elevate'])` through the real `launch_elevated`
with only `ShellExecuteExW` faked, and it raised.
**Takeaway**: fake the outermost side effect (the OS call), not the function that validates what you built;
test a writer through its real reader.

### Inline citations leak from comments into user text
The code cites its research notes beside each constant ("WT 8", "LC 4.9"), and the habit crossed into strings:
eleven report and fix texts told players "(WT 8)" or "(NE 7 row 9)", which they cannot look up.
**Why it came up**: the README's picture of the HTML report showed "community-documented, not
Microsoft-documented (WT 8)".
**Takeaway**: keep provenance in comments, and scan string literals on the syntax tree (docstrings excluded);
a plain text grep would flag every comment too.

### A packaged app's shell can save into that app's private copy of AppData
A program a packaged (MSIX) app starts can have what it writes in `%LOCALAPPDATA%` and `%APPDATA%` kept in
`%LOCALAPPDATA%\Packages\<app>\LocalCache\...`. It sees the files at the usual path; other windows never do.
**Why it came up**: `setup` ran in the agent's shell inside the Claude desktop app, so PresentMon was "not
installed" for the user's own terminal and the admin window, and a 14-minute game recording had no frame timing.
That shell even reported no package identity, so asking "am I packaged?" would have missed it.
**Takeaway**: ask the handle where a file is (`GetFinalPathNameByHandleW`), not the path, and check an install from
the context that will use it.

### A power plan's name says nothing about its settings, but can say which mode the maker's tool is in
An ASUS plan called "Silent" set the CPU exactly as Balanced does (same maximum state, boost and cooling), yet
Armoury Crate switches the Windows plan to "Silent", "Performance" or "Turbo" with its own operating mode, and that
mode sets the fans and power limits that no plan setting shows.
**Why it came up**: the first real report blamed "Silent" and offered a switch to Balanced that would only have
changed the screen brightness; then the review found 163 plan switches by Armoury Crate in the System log, so the
name is how its quiet mode shows.
**Takeaway**: read a plan's settings (`PowerReadACValueIndex`, the P-core cap `PROCTHROTTLEMAX1` too) before judging
it, match names as whole words ("eco" is inside "Recommended"), and look for who switches the plan before deciding
what its name means.

### Python's gzip.open compresses at level 9 unless told otherwise
`gzip.open(path, "wt")` defaults to compresslevel 9. For a 47 MB JSON capture that was 24 s of a 36 s save;
streaming the JSON column by column at level 1 saves the same capture in 2.6 s, 12 MB instead of 9 MB.
**Why it came up**: closing the recording window gives a console 5 s to finish, and long captures were lost.
**Takeaway**: when a save sits on a deadline, measure each level; level 1 is usually most of the size win at a
tenth of the time.

### A group that may start trace sessions can still be refused a provider
Windows checks an ETW recording twice: who may start and read a session (the default descriptor), and who may
enable each provider into it (that provider's own descriptor, when it has one).
**Why it came up**: Performance Log Users may start sessions and enable every provider PresentMon needs, but
Kernel-Network and Kernel-Process carry their own descriptor (SYSTEM, LocalService and Administrators only). So a
member gets frame timing but never the game-server tracker, measured with `scripts/etw_access.py` (E1).
**Takeaway**: before promising that an account or group can trace something, read each provider's own descriptor,
not only the session rights.

### Ask Windows for a permission verdict instead of re-implementing it
AuthzAccessCheck evaluates a security descriptor for a chosen set of SIDs as Windows does: entry order, denies,
inherit-only entries, integrity labels and conditional entries included.
**Why it came up**: the probe's first verdicts walked the entries by hand, with each account's own SID plus Everyone;
the adversarial review measured them against AccessCheck and found them wrong in both directions (inherit-only
entries counted; Authenticated Users, Users and INTERACTIVE, which every real token carries, missed).
**Takeaway**: build an Authz client context holding the groups to model and let AuthzAccessCheck answer; cross-check
it once against AccessCheck on a real token.

### A handle-count leak test must collect garbage before it counts
On Python 3.11 each stopped ETW session left 4 handles in cyclic garbage until the collector ran: over 40 sessions the
count climbed in steps of 4 and fell back every 18 or so, stayed flat with a `gc.collect()` before each count, and
never moved on 3.13.
**Why it came up**: `test_stopping_closes_the_consumer_handle` failed on CI's Python 3.11 job with 40 extra handles,
and every time when run alone on 3.11 here, while the real leak it guards (no CloseTrace) costs 2 a session.
**Takeaway**: collect before both counts; a sawtooth is garbage waiting for the collector, and a leak is what still
stands after a collection.

### whoami does not list every group in a token
On a built-in Administrator's token (CI's runner), `whoami /groups` left out the machine's "None" group (RID 513)
as well as the logon SID, though the token held both as enabled groups: 14 groups against whoami's 12.
**Why it came up**: the test that checks lag-doctor's token reader against whoami failed only on the runner; a
temporary CI step printed both lists, and this laptop's token holds no such group.
**Takeaway**: before trusting a tool's output as a test's oracle, compare it with the raw source once on every kind
of machine the test runs on, and name each known gap in the test.

### Rewrite history by swapping whole blobs, then prove the rewrite against the original
`git filter-branch --index-filter` with a reviewed map of old blob to new blob changes only the file versions that
held a detail, byte for byte, while a tree filter re-adds every file and can renormalise line endings on the way.
**Why it came up**: removing the owner's personal details before the first public push took three passes. Each
built its map from exact text rules, refused to write if anything personal survived, re-pointed cited commit ids
with `--msg-filter` and `map`, and was checked by a script that paired every original commit with its rewrite:
same author, dates and parents, trees differing only by mapped blobs, nothing personal in any blob, message or path.
**Takeaway**: rewrite from a map you can review, and push only after a check against the original commit by commit
plus a scan of a fresh clone.

### Skip a test on a declared absence, never a detected one
A test that skips when it cannot find its hardware also skips when a bug hides that hardware, and stays green.
**Why it came up**: the NVIDIA tests skipped whenever `Nvml.open()` returned None; the mutation "NVML never opens"
survived on main. CI's runner lacks a GPU, so its workflow now declares what is missing (`LAGDOCTOR_ABSENT`), the
tests that need it skip there by name, and an undeclared absence fails.
**Takeaway**: let whoever runs the suite say what the machine lacks; when a capability is not declared absent, its
absence is a failure.

### A setting's getter still answers where the setting does not exist
Windows shows the power-mode slider only on Balanced and plans derived from it, yet its getters
(`PowerGetUserConfigured{AC,DC}PowerMode`) answer on every plan, with a position nobody can see or set. Whether a plan
has the slider is its personality (`GUID_POWERSCHEME_PERSONALITY`, "the base plan I am most like"): an index whose
possible values Windows lists as the three base plans' GUIDs (`PowerReadPossibleValue`).
**Why it came up**: on CI's High performance plan lag-doctor reported "power mode balanced" while Windows' effective
mode said high performance. The first fix declared the slider absent on CI, which hid a wrong answer any player on
such a plan would also have got.
**Takeaway**: before reporting a setting, check the condition under which it applies; and before declaring a
capability absent to quiet a test on a new machine, ask what the product would tell a user of that machine.

### Git Bash rewrites arguments that look like POSIX paths
Before Git Bash (MSYS) starts a native program, it turns any argument that begins with `/` into a Windows path.
`git sparse-checkout set --no-cone /Tests/Gold/` stored `C:/Program Files/Git/Tests/Gold/`, and the checkout after it
wrote no files and reported no error.
**Why it came up**: trying the gold-capture fetch for CI from the agent's Git Bash shell. From Python's `subprocess`
or PowerShell, the same command stores the pattern as typed.
**Takeaway**: from Git Bash, set `MSYS_NO_PATHCONV=1` for a native program's slash-led argument, and read back what a
silent tool stored (here `.git/info/sparse-checkout`) before trusting an empty result.

### `pytest.raises(pytest.fail.Exception)` lets a skip through
`pytest.skip` and `pytest.fail` raise different exceptions. A test that expects the failure but gets the skip does not
fail: the skip escapes `pytest.raises` and the test is reported as skipped, which reads as fine.
**Why it came up**: red-first on `tests/redfirst/downloads.json`. Turning "fail when the run requires the download"
into "skip" left the unit test skipped, not red ("1 failed, 1 skipped"); only its twin through pytest itself caught it.
**Takeaway**: when a test checks which outcome a helper raises, catch both and assert the kind; and read red-first's
counts, not only its CAUGHT verdict.

### A child pytest run shares the parent's temp folder unless it gets its own `TEMP`
pytest keeps each run's temp folder in `%TEMP%\pytest-of-<user>\pytest-N` and, as a run ends, deletes all but the
newest three. A test that starts a child pytest with the inherited `TEMP` adds numbered folders there, so the suite's
own folder drops out of those three and the next pytest run deletes it, thousands of test folders at once.
**Why it came up**: after `tests/test_downloads.py` started five child runs, the timing-sensitive ETW tracker test
that CI runs after the suite took about 2 s longer and failed 3 times in 16 runs, while runs without the change in the
same hour were normal. A diagnostic branch showed it only right after the full suite, never after a minute idle, and
gone once the child runs got their own `TEMP` (12 of 12 normal).
**Takeaway**: give every child run of a tool that keeps shared state (temp roots, caches, locks) a private root, and
compare a suspicious slowdown with runs from the same hour without your change before calling it noise.

### The library you replace can check its replacement, as far as its own API differs
Once code moves off a library, the library is the obvious independent readout for the new code, but it is only as
independent as the call underneath it. psutil 7.2.2's `virtual_memory()` reads GetPerformanceInfo, so it checks a
GlobalMemoryStatusEx reader from another API (they agreed to the byte); its `net_if_addrs()` calls the same
GetAdaptersAddresses, so it checks only how the buffer is parsed.
**Why it came up**: replacing psutil under `lagdoctor/` for the installer's embeddable runtime. Its C source at the
pinned tag said which Windows call each of the three readouts makes, before any of them was trusted as a test oracle.
**Takeaway**: before using a replaced library as the oracle, read which system call it makes: a different API checks
the value, the same API checks only your parsing, and the value then needs a second witness.

### A C API that fills your buffer with linked lists lets you bounds-check every pointer
GetAdaptersAddresses writes its adapters, names and addresses into the one buffer the caller passes, linked by
pointers. So every pointer must land inside that buffer, and one that does not means the ctypes offsets are wrong:
refuse it with an error instead of reading through it, and bound each list walk so a cycle cannot loop forever.
**Why it came up**: the adapter reader in `winapi/iphlp.py`. Its tests build such a buffer from literals and break one
pointer at a time, aiming it at a valid buffer elsewhere, so a sabotaged check returns a wrong answer instead of
crashing the test process.
**Takeaway**: when an API's output is self-contained in your buffer, check each pointer against the buffer before
following it; and test such a guard with readable memory on the wrong side, never with a wild pointer.

### A driver's own counter can disagree with the reasons it reports
NVML's cumulative clock-event counters are meant to add up the time each reason its bitmask names was active. On
driver 591.86 the SW power-cap counter read 42 % over 169 readings whose reasons never named the cap, and the thermal
counter kept growing (99-100 % a reading) through idle readings that named only `gpu_idle`.
**Why it came up**: the review of the first real capture recomputed the power-cap and heat shares from the raw rows;
the rules had trusted the counters alone.
**Takeaway**: before turning a counter into a share, check it against the instantaneous flags of the same reading,
and count it only where they agree (or leave out the state, here idle, where it is known to drift).

### Running an installed command proves only the modules that command imports
A smoke test that installs a wheel and runs its commands sees only what those commands import. `lagdoctor analyze`
imported 22 of the package's 56 modules and never psutil, and the fix catalog finds its fixes by listing its own
folder, so a wheel missing most of `capture/`, `fixes/` and `winapi/`, or one that forgot to declare psutil, still
passed `--help` and `analyze`.
**Why it came up**: the Stage 3 wheel job. Of seven wheels broken on purpose (a module left out, psutil undeclared,
`laglab/` let in, and so on), five passed both commands.
**Takeaway**: check an installed package three ways: its file list against what git tracks, an import of every
module in a fresh venv, and its commands; then break one artifact per check and watch each go red.

### An editable install of a flat layout puts the whole checkout on sys.path
uv_build's editable install is a `.pth` file naming the folder above the package, which in a flat layout is the
checkout's root. Every process in the venv can then import every top-level folder there (`laglab`, `tests`,
`scripts`) from any working folder. Two effects followed. A regular package found there (one with `__init__.py`)
beats a same-named folder without `__init__.py` found earlier on sys.path: Python looks past a namespace folder for a
regular package. And Python lists a sys.path folder again whenever a file in it has been saved.
**Why it came up**: making lag-doctor a package, so that `uv run lagdoctor` works. Five of the red-first harness's 10
self-tests went red: their scratch project's `lagdoctor/` had no `__init__.py`, so `from lagdoctor import guard`
found the real package, which has no `guard` (all 10 passed with the `.pth` moved aside). Then saving CLAUDE.md during
a red-first run turned 3 of 28 verdicts into UNISOLATED: the probe saw the checkout's root being listed.
**Takeaway**: after making a flat-layout project editable, give every same-named package in fixtures and copies an
`__init__.py`, and take the real tree off sys.path in any process that must test a copy.

### A robust z-score is infinite wherever most of the baseline is one value
The median absolute deviation is 0 as soon as more than half the baseline holds one value (a game that reads nothing
most seconds), and a z-score divided by it calls every change, however ordinary, infinitely unusual: only the
absolute floor is left to decide.
**Why it came up**: the first real capture's disk reads were 0 in 54 % of its quiet seconds, so any read of 1 MiB/s
or more "moved", in 39 % of all seconds, and every mark listed "loading from disk".
**Takeaway**: give a MAD-based score a fallback spread (the mean absolute deviation × √(π/2), which equals the
standard deviation on normal data) and keep "no spread at all" for a baseline that truly never moves.

### Compare an event with chance at the event's own window length
A signal judged "active in the event" when its busiest second in the event's window clears a threshold is more likely
to be active in a long window than in a 1 s one. Measuring its baseline rate on 1 s windows inflates every lift
computed from longer events.
**Why it came up**: a mark covers 4.25 s; against plain 1 s quiet windows the capture's disk reads had a 0.36 chance,
where quiet stretches as long as a mark's window gave 0.64, so routine reads looked linked to the lag.
**Takeaway**: compute a base rate with the same statistic and the same window length as the events it is compared
with, or the comparison measures the windows, not the cause.

### A lift test cannot see a condition that is on all the time
A lift test asks whether a signal rises above its normal level at the lag's events. When the condition is the normal
level, it cannot rise anywhere, so "it never coincided with a stutter" is certain and says nothing against it.
**Why it came up**: a GPU-bound recording's GPU was held down by heat 97 % of the time; the lift test read
"contradicts" against its 55 stutters and FPS drops, which cost the finding 2 points, dropped it from likely to
possible and out of the summary's top three. The same coupling hid a small page file: the paging test counts paging
only while RAM is nearly full, and RAM stayed free.
**Takeaway**: let event-linked evidence only support a steady cause, and count a "contradicts" only where the
condition could have risen at the events.

### A headline that only follows event claims never names a steady cause
Choosing the cause to name by "which finding claims the lag's events" works for stutters, but a low frame rate is
mostly steady time, and the finding that explains it (the part at its limit) claims no events at all.
**Why it came up**: a game held at 58 FPS by its GPU for 12 minutes had 6 FPS drops, 4 of them claimed by background
programs, and the headline said "most likely background programs".
**Takeaway**: pick the cause a summary names by the share of the problem it explains, steady time included.

### A number printed under the wrong label misleads its next reader, its author included
A report line "the game's own frame times swung ... (median swing 7.0 ms)" took its number from the displayed frames,
not the game's presents.
**Why it came up**: reading that line for a V-sync judder bug, I took 7.0 ms (one refresh at 144 Hz) for a measurement of
the game's presents and briefed an investigation that the presents followed the display; the presents were in fact a
single hump at 16.9 ms, and the line's number was the screen's own swing.
**Takeaway**: a number on screen is named by the quantity it was computed from; before building on one, trace it back to
its column.

### A process's read counter is not a disk read counter
Windows' per-process I/O counters (`ReadTransferCount`, Task Manager's "I/O read bytes") count every read the
process asked for, and the file cache serves many of them from memory without touching a disk.
**Why it came up**: a real recording read "471.7 MB/s from disk" at its stutters while the physical disks read
0.07 MB/s. A buffered 64 MiB read of a cached file grew the reading process's counter by 64.0 MiB while
`\PhysicalDisk(_Total)\Disk Read Bytes/sec` showed 0.00 MiB; read unbuffered, the disk showed 64.22 MiB.
**Takeaway**: to say a process read from disk, check the disks' own counters; the process counter is only an upper
bound.

### One number doing two jobs can make a label unreachable
A cause's lift weight was capped at 1 so that it ranks last when each stutter is pinned on one cause; the same weight
was its whole score, and "possible" needs 2.
**Why it came up**: the driver-delay finding was documented as "capped at possible", and nothing it measured could
ever lift it above "worth checking".
**Takeaway**: when one value serves two purposes, check each outcome at its limit, and split the value when they need
different ones.

### A "see the other list" pointer must land for every case it can come from
Replacing a repeated detail with a pointer ("which was not recorded (see Not measured)") moves the duty of saying
why to the list it points at, and that list may be built from a different predicate than the one behind the pointer.
**Why it came up**: the rules call a source missing when it has no rows, but the Not measured list read only each
source's own state; a sampler that ran ("ok") and recorded nothing was pointed at and listed nowhere.
**Takeaway**: when a message starts pointing elsewhere, check the target is derived from the same condition (or a
wider one) and test the case where the two used to differ.

### An invisible character in source is one edit away from another
A literal no-break space looks like a space and a byte-order mark like nothing, so an editor, a formatter or an
agent's edit tool can swap one for another character, and the diff shows nothing anyone would notice.
**Why it came up**: the console's table of ASCII forms mapped the no-break space to a space; an edit retyped the key
as a plain space, the entry became a no-op, and every no-break space printed as "?". Writing the fix, the agent's
edit tool turned the escape `\u00a0` back into the literal character.
**Takeaway**: write invisible and look-alike characters as escapes (`"\u00a0"`, `"\ufeff"`), and after an
edit read the line back with `ascii()` to see which one landed.

### A total that no PR touches goes stale without a merge conflict
A figure in a doc (a test count, a size) moves with every change that adds to what it counts, but only a change to
its own line touches the text, so PRs merged in parallel apply cleanly and leave the figure wrong.
**Why it came up**: PR #2 set the README's totals to 2,632 tests and 1,467 sabotages in 28 specs; #5 and #4 then
added 13 tests and 18 sabotages without touching that line, and main went green with a stale README (and again after
#7). Recounting caught a second trap: CI's download summary said 33 PresentMon tests where the README said 32, but it
already said 33 at the commit that set the 32, so the two count different things.
**Takeaway**: after the last of a batch of parallel merges, recount each doc total on main from its source, and
before correcting a figure against a counter, read the counter at the commit that set the figure.

### An extra is published with the package; a dependency group is not
`[project.optional-dependencies]` lands in the wheel's metadata (`Provides-Extra`, `Requires-Dist: ...; extra ==`),
so anyone can install it from the published package; `[dependency-groups]` (PEP 735) stays in `pyproject.toml` and
the lockfile, for the checkout alone.
**Why it came up**: LagLab's pyglet was an extra, so the wheel offered `lag-doctor[laglab]`, which would have
installed a graphics library for a `laglab/` the wheel does not ship.
**Takeaway**: an extra is for a feature of what you ship; tools for the tests or the repo's own scripts go in a
group.

### Python writes bytecode beside an installed package whenever it can
Importing a module whose `__pycache__` has no valid `.pyc` makes Python write one next to the source, if the folder
is writable, and an administrator can write into Program Files.
**Why it came up**: a sabotaged MSI without its bytecode ran fine, but CI, as an administrator, wrote
`lagdoctor\__pycache__\*.pyc` into `C:\Program Files\lag-doctor`, and the uninstall then left the folder behind,
since Windows Installer removes only the files it installed.
**Takeaway**: ship unchecked-hash `.pyc` files compiled by the very runtime that loads them
(`compileall --invalidation-mode unchecked-hash`), and check after a run that the install folder is byte for byte
as installed.

### A PATH change reaches only processes started after it
An installer that edits the system PATH changes the registry; every process already running keeps the environment
it started with, and so does each child it starts.
**Why it came up**: the MSI check had to run `lagdoctor` "from a fresh shell", but every shell the CI job starts
inherits the job's old PATH. `CreateEnvironmentBlock` with the job's own token builds the environment a new sign-in
would get, from the registry, and the check runs cmd and PowerShell in that.
**Takeaway**: to test what a new window sees after an install, build its environment from the registry; a child of
the installing process proves nothing about PATH.

### `PurePosixPath` folds away the very path parts a safety check looks for
`PurePosixPath("a//b").parts` and `PurePosixPath("a/./b").parts` are both `('a', 'b')`: the empty and `.` parts
never reach a check written over `.parts`.
**Why it came up**: the MSI build refuses unsafe names in the wheel; its first version checked `.parts` and let
`lagdoctor//x.py` and `lagdoctor/./x.py` through, which a test caught.
**Takeaway**: validate a name from an archive on its raw text (`name.split("/")`), before any path class
normalises it.

### A signed exe ends in zero padding, so a changed last byte may be no change
An Authenticode signature sits at the end of a PE file, padded to 8 bytes with zeros, so overwriting the last byte
with `\0` usually leaves the file as it was.
**Why it came up**: two tests "tampered" with PresentMon that way and expected its check to fail; the check passed,
because the bytes had not changed.
**Takeaway**: tamper by flipping a byte inside the code (`data[500_000] ^= 0xFF`), and assert the hash changed
before trusting the test.

### Windows hands out port 0 in sequence, and excludes ports per protocol
A socket bound to port 0 gets the next free number after one hint that every process and every `connect()` shares,
one step at a time, the hint jumping somewhere else now and then. Excluded ports are kept per protocol (`netsh int
ipv4 show excludedportrange protocol=udp`): on GitHub's runners, Docker's NAT holds 200 UDP ports in a row, at a new
place on each runner, that TCP still hands out.
**Why it came up**: the self-test's loopback DNS stand-ins took TCP's next port-0 number and tried UDP on it, ten
times, and twice on CI all ten failed. On ten fresh runners, nine had that UDP block; with the hint inside it (1.2 %
of its positions), the real tests failed 36 times out of 36. With random dynamic ports instead, they passed 60 of 60
there.
**Takeaway**: one protocol's port-0 choice says nothing about another protocol's ports, and retries taken from a
sequential allocator are one try, not ten: draw them independently, and name each refusal.

### An interpreter's list of its standard library is not what a distribution of it ships
`sys.stdlib_module_names` is compiled into CPython from its whole source tree, the same in every build of a version;
python.org's embeddable ZIP of that very build leaves out tkinter, IDLE, turtle, venv, ensurepip and the tests.
**Why it came up**: `tests/test_stdlib_only.py` allowed `lagdoctor/` every name on the test interpreter's list, so
`import tkinter` would have passed CI and failed in the MSI's runtime. Asked itself, that runtime imports 264 of the
290 names on its own list (`scripts/runtime_modules.py`).
**Takeaway**: judge what a shipped runtime can import by asking that runtime (look up and import each name there),
never by the catalogue of the interpreter that happens to run the check.

### In a PowerShell double-quoted string, `?` and `:` carry on a variable's name
`"$env:LOCALAPPDATA\x"` expands as expected, but `"$env:LOCALAPPDATA?x"` and `"$env:LOCALAPPDATA:x"` expand to
an empty string (Windows PowerShell 5.1, measured): PowerShell reads the `?` or `:` as part of the variable's name.
A `$` or a backtick later in the string is code too.
**Why it came up**: the HTML report's analyze command names the capture as `"$env:LOCALAPPDATA\..."`, so the
Windows user name stays off a page people share; a test runs the command's argument through a real
`powershell.exe`.
**Takeaway**: write `${env:NAME}` unless a separator follows, put a backtick before `$`, backticks and quotes in
the rest, and prove the string by running PowerShell on it.

### Opening a store URI starts the game elsewhere; opening the game's exe starts it inside you
`ShellExecuteEx` of `steam://rungameid/<id>` starts the scheme's handler with the URI, and without
`SEE_MASK_NOCLOSEPROCESS` the caller gets no handle at all: the running store client starts the game. `ShellExecuteEx`
of an `.exe` calls CreateProcess inside the caller, which becomes the game's parent, and CreateProcess makes
full-access handles whether or not they are passed back. The handler itself is still the caller's child: Steam's is
`steam.exe -- "%1"`, which passes the link on and exits when Steam runs, and becomes the Steam client when it does
not. A child inherits its parent's environment and, by default, its job object, and Task Manager's End process tree
on the parent ends it too. The desktop's `IShellDispatch2::ShellExecute` makes Explorer the parent instead, as when
the user clicks an icon.
**Why it came up**: the desktop-app plan (`docs/LAUNCHER-PLAN.md`) needs a Play button that keeps "never touch the
game", and `tests/test_no_handles.py` scans only psutil and OpenProcess, so it would have noticed neither launch.
Then Steam's own log showed the link starting Steam itself, so the owner chose to have Explorer open Play's links
(DECISIONS 2026-11-09).
**Takeaway**: start a game through its launcher's URI, never from your own process, and have Explorer open the URI
when the launcher may not be running yet; a "no handles" guard must cover the launch APIs too.

### A local web UI is a server: Windows lets another account share its port, and cookies ignore ports
CPython's `HTTPServer` sets `allow_reuse_address`, so it binds with SO_REUSEADDR, and on Windows another account's
socket that also sets it may bind the same port and take its connections. Cookies are scoped by host, not by port
(RFC 6265, section 8.5), so a login cookie for `127.0.0.1:PORT` reaches every local server the browser talks to.
**Why it came up**: the first draft of lag-doctor's UI was a page served on 127.0.0.1 into an Edge window. The
review found both problems, and the owner then chose a desktop window with no server (DECISIONS 2026-11-08).
**Takeaway**: a local UI server binds with SO_EXCLUSIVEADDRUSE and checks a per-launch secret sent in a header, never
a cookie; a window that needs no server at all is simpler still.

### A rerun hides its failed attempt from the run list
GitHub lists a workflow run once, with its last attempt's verdict: a run that failed and then passed on a rerun shows
green in `gh run list` and on the Actions page, and its failed attempt is reachable only through `run_attempt` and the
attempts API.
**Why it came up**: counting the loopback port flake over CI's history. Both sightings were first attempts that a
rerun had turned green, so the run list showed it in none of 64 runs; over every attempt it was 2 of 136 test jobs.
**Takeaway**: count a flake over every attempt (`/actions/runs/<id>/attempts/<n>/jobs`), never over the run list:
reruns are where flakes go to hide.

### An empty `os.environ` value deletes the variable on Windows
On Windows, CPython's `os.environ[name] = ""` calls `_wputenv("NAME=")`, which the C runtime treats as "remove": the
variable leaves the process's environment block while `os.environ` still shows `""`. `SetEnvironmentVariableW(name,
"")` keeps it present and empty. `GetEnvironmentVariableW` tells the two apart only if the last error is cleared
first, since it sets one only when it fails: 0 with error 0 means empty, error 203 means absent.
**Why it came up**: the window spike sets WebView2's own `WEBVIEW2_*` variables empty before the runtime loads (Wails'
loader notes that WebView2 checks only that they exist). Its control set a scratch variable through `os.environ` and
read it back as absent.
**Takeaway**: to leave a variable present but empty for native code, set it with `SetEnvironmentVariableW`, and read it
back with `SetLastError(0)` then `GetEnvironmentVariableW`, telling error 203 from an empty value.

### ctypes turns a crash beneath a foreign call into a Python OSError
CPython's release builds for Windows run each ctypes call into native code inside a structured-exception handler. An
access violation beneath that call, even deep in code it reached, comes back from the innermost such call as
`OSError: exception: access violation reading 0x...`, and left uncaught it ends the process with exit code 1, not
0xC0000005. faulthandler still logs "Windows fatal exception" first, even when ctypes then handles the fault and the
process lives on; a fail-fast crash (0xC0000409) bypasses both.
**Why it came up**: the window spike's sabotage drops a WebView2 handler's references. The child died inside
`DispatchMessageW` with faulthandler's line, and its exit code, 1, was the one any ordinary Python error gives; the
first version of the check accepted any non-zero exit, and a later catch-all in the spike's own `main()` swallowed the
fault so the child exited 0.
**Takeaway**: identify a crash by its signature (the `OSError` text, faulthandler's line) together with the exit code,
and never catch every exception in a process whose crash is the result being measured.

### Modal loops drop messages posted to the thread
A message posted with `PostThreadMessage` has no window, and the loops Windows runs inside a call (moving or sizing a
window, a menu, a message box) dispatch it to nothing. In about 2.5 s of the move loop, every message posted to the
window during it arrived (432 to 463), and of 431 to 465 posted to the thread during it, 8 or 9 did.
**Why it came up**: the window spike's worker check, which enters the move loop through `SC_MOVE` and leaves it with
Esc, so no person has to drag the window. Counting every post of the run first made the loss look like 78 %: the
messages posted before and after the loop all arrived.
**Takeaway**: worker threads post their results to a window (`PostMessage(hwnd, ...)`), never to the UI thread; and a
loss rate counts only what was posted while the loss could happen.

### A runner image's software list is not what the runner has
GitHub's runner-image README lists what the image installs and pins; parts of Windows itself are on the runner
without being listed. The `windows-2025` image lists Microsoft Edge and no WebView2 Runtime, yet the runner had
WebView2 Runtime 156.0.4314.58 and opened lag-doctor's window, passing all 30 of the spike's automated checks.
**Why it came up**: the desktop-app plan feared M1's window tests could not run in CI; the research had only the image
list and a maintainer's remark that the runtime is "not installed or pinned by the runner image". The window spike's
CI probe measured it on PR #18.
**Takeaway**: before planning around a dependency's absence on a CI runner, probe the runner itself, and check an
"absent" answer a second way, since a broken finder says "absent" too.

### Named-pipe squatting: the first instance owns the descriptor
Every instance of a named pipe shares the descriptor of the first one. A server that creates its pipe after another
process already took the name does not fail by default: it quietly becomes another instance of that process's pipe,
under that process's DACL, so its clients may reach the squatter. `FILE_FLAG_FIRST_PIPE_INSTANCE` turns that into
ERROR_ACCESS_DENIED. Measured here: with the squatter at 2 or 255 instances, a server asking for one instance and no
flag joined it, and read back the squatter's `D:(A;;FA;;;WD)`.
**Why it came up**: the locked pipe (`lagdoctor/winapi/pipe.py`), which the capture service will hold under a fixed
name that any local process could try to create first.
**Takeaway**: a server of a pipe with a known name always creates it with `FILE_FLAG_FIRST_PIPE_INSTANCE`, and its
clients still check who answered (the server's PID), since the squatter may simply be the first and only instance.

### A thread's pending I/O ends with the thread
Windows cancels the overlapped I/O a thread started when that thread exits (for handles not bound to a completion
port), so a wait left pending for a later call fails with ERROR_OPERATION_ABORTED once the thread that began it is
gone.
**Why it came up**: the first version of `PipeServer.wait_client` left its `ConnectNamedPipe` armed between calls, so
that a client arriving between two calls was not missed. A test called it once from a short-lived thread; the next
call, from another thread, found the wait cancelled. Nothing was missed by ending each wait inside its call: a client
that arrives between calls opens the listening pipe anyway, and the next `ConnectNamedPipe` answers
ERROR_PIPE_CONNECTED at once.
**Takeaway**: never leave an overlapped call pending past the function that started it: wait for it or cancel it and
wait out the cancel before returning.

### Ctrl+C between an overlapped call and its end leaves Windows writing freed memory
An overlapped `ReadFile` keeps writing into its buffer and `OVERLAPPED` until it ends. Python raises KeyboardInterrupt
in the main thread as soon as a blocking call returns, here right after `WaitForSingleObject` and before any cancel, so
a call whose buffer is a local variable goes on after the frame that owned it is gone.
**Why it came up**: the review of `lagdoctor/winapi/pipe.py`. After a Ctrl+C mid-read, the next read was woken by the
old call's completion and failed with ERROR_IO_INCOMPLETE, replies landed in memory Python had reused, and the
reviewer's probes crashed in 2 of 3 runs. The module's own tests had a pointer into a freed temporary buffer too:
`ctypes.c_void_p.from_buffer(make_buffer()).value` read a garbage integrity level once and crashed once.
**Takeaway**: give an overlapped call's buffer and `OVERLAPPED` to an object that outlives the call, cancel and wait it
out on every exception path, wait in short slices so Ctrl+C lands promptly, and keep a ctypes buffer referenced for as
long as any pointer into it is used.

### A write-only integrity label still lets a lower process in
A mandatory label of `NW` (no write up) refuses a lower-integrity process only the write rights. It may still open the
object to read, or (through `NtOpenFile`) just to wait on it, and an open of a single-instance pipe takes that
instance. `NWNRNX` refuses every right. Objects without a label count as medium with `NW` only.
**Why it came up**: the locked pipe was first labelled `S:(ML;;NW;;;ME)`, and its test passed because the test's low
client went through `pipe.connect`, which asks for write rights. The review opened the same pipe read-only from low
integrity and held it.
**Takeaway**: label an object you mean to keep from lower integrity `NWNRNX`, and test the refusal with the opens an
attacker would choose (read-only, `SYNCHRONIZE` alone), not only with your own client.

### A check a person performs must show what it has registered, and keep each event
Step 2 of the window spike asked for eight keys, a wheel turn and a right-click in one paragraph, showed nothing of
what had registered, and kept only a count of the window's key events (36, then 9). The owner's first run did seven
keys and no right-click; the second did four keys and four right-clicks; neither counted, and the record could not
tell a key not pressed from one the page never got.
**Why it came up**: M0's gate is the owner's own run; two runs of about three minutes each ended INCOMPLETE on the same
step, each for a different reason. The rebuilt step lists one action per line, ticks each off from either side that
can see it (the page or the view's key event), and keeps every event with its time; the third run, the first with it,
completed the step, and its record even showed the owner switching windows mid-step.
**Takeaway**: give a person-run check a live checklist, one action per line, ticked off as each registers, and keep
the raw events from every place that can see them; a bare count cannot be turned back into which ones happened.

### An object's owner can prove its creator ran elevated
When a process creates a securable object (a named pipe, a file), the owner it may name is limited to its token's
user and to groups the token holds with the right to own. A UAC-filtered token holds Administrators only as
deny-only, so asking for `O:BA` (Administrators) as the owner fails with ERROR_INVALID_OWNER (1307), and so do
SYSTEM and LocalService. An elevated token may. So a client that finds Administrators owning a server's object knows
an elevated process made it; checking the server's pid beside it rules out a same-user squatter twice.
**Why it came up**: the relay's recorder must know the pipe it reached was made by the elevated relay it started. The
relay creates its pipe with `O:BA`; measured on the laptop, an unelevated process asking for the same owner is refused
with 1307, and the recorder refuses any other owner.
**Takeaway**: to prove a server's privilege to a less-privileged client, have the server set an owner only that
privilege may set, and have the client check it, beside the server's pid.

### GitHub's Windows runner takes real input
A job on GitHub's x64 `windows-2025` runner can bring its own window to the front with `SetForegroundWindow` and type
and click into it with `SendInput`, as a person would. No GitHub document says so; it was measured.
**Why it came up**: the window spike's step 2 had to run on real input before the owner's third run. Its CI rehearsal
typed the step's 11 actions on the runner (41 of 41 input events taken, PR #20): the window took the foreground, every
key reached the WebView2 page, and the step's own check passed.
**Takeaway**: UI tests can drive real keys and clicks on GitHub's x64 Windows runners; let only those runners inject
input (`scripts/stage2/guard.py`), since on a person's PC the keys go to whatever window has the keyboard.

### Testing a web view's recovery: crash its renderer on purpose through the DevTools protocol
`ICoreWebView2::CallDevToolsProtocolMethod("Page.crash", "{}")` ends the page's render process from the host, even
with DevTools turned off; ProcessFailed then reports kind 1 (render process exited), and the app can load its page
again. Ending the browser process (kind 0) is a separate path: a new environment, once BrowserProcessExited says the
exclusive data folder is free.
**Why it came up**: M1 renavigates its entry page after a render process exits, a path nothing else reached; the
app's page test now crashes the page, then ends the browser process, and both come back within seconds.
**Takeaway**: a recovery path needs a way to cause its failure on demand; look for the platform's own fault hooks
(a debugging protocol, a test-only API) before writing recovery code that no test can reach.

### A bounded read is not a size check
Reading at most N+1 bytes keeps memory bounded, but whatever fits in those bytes can still parse: a valid JSON
object followed by spaces past the cap reads as the whole record when only the first N+1 bytes are parsed. The
explicit "more than N bytes: refuse" is what refuses it.
**Why it came up**: M1's red-first run removed the summary's size check and its test stayed green, because the test's
oversized file was cut mid-string and failed to parse on its own; a file whose first 64 KB is a complete summary
needs the check.
**Takeaway**: test a size cap with input whose first N bytes are valid; input that is broken anywhere tests the
parser, not the cap.

### A DLL beside a game's exe is loaded in place of Windows' own
When a program loads a DLL by name, Windows looks in the program's own folder before System32, unless the name is on
Windows' KnownDLLs list, which always loads Windows' own copy. So a `dinput8.dll`, `dxgi.dll` or `xinput1_3.dll`
dropped next to a game's exe is loaded instead of Windows' copy and runs inside the game's process. Most fan fixes
get in this way (Ultimate ASI Loader, DXVK, Special K's local install), and so do DLL-planting attacks.
**Why it came up**: the owner asked how people make bug and frame-rate fixes for PC games, and whether lag-doctor
could. Those fixes run inside the game, which lag-doctor's first principle rules out (no injection, hooks, memory
reads or handles), and anti-cheat treats such files as cheats: BattlEye's FAQ tells players to make sure no
`d3d9.dll`, `dxgi.dll` or `dsound.dll` sits in the game's folder.
**Takeaway**: whoever can write to an exe's folder can run code inside that exe; mods use that on purpose, so judge a
mod from outside the process (record before and after), and run anything elevated only from a folder that only
administrators can write.

### A path-filtered push leaves its commit with no run, which looks like CI never started
GitHub matches a `push` path filter against the whole pushed range (before to after) and a `pull_request` filter
against the pull request's whole diff. A push it skips gets no run and no commit status: `gh run list --commit <sha>`
prints nothing and exits 0, the same answer a pull request with a merge conflict gets (no workflow starts for it). A
required check whose workflow a path filter skipped stays Pending, while a job skipped by `if:` reports success.
**Why it came up**: CI was made to skip pushes to main that change only docs (20 of 42 pushes had re-run every job on
unchanged code), and the habit of confirming main's run for every pushed commit would then wait forever on a docs
commit, or pass without having checked anything.
**Takeaway**: once a workflow filters by path, prove that a commit was meant to be skipped from its diff against the
last commit that ran, never from the missing run; and keep path filters off any check that is, or may become,
required.

### A bound UDP endpoint is not a server, and Windows' tables cannot say which it is
TCP has a state for a server (LISTEN); UDP does not. Windows lists every UDP socket as a bound endpoint, a client's
too: a socket that only called `connect()` is listed at the address Windows bound it to (0.0.0.0 or ::), not the one
it sends from, and no UDP table records a peer. A probe from outside cannot tell either, since a connected socket
drops a stranger's datagram without an answer. What the owner-module table does give: the bound address (a loopback
or interface address means the program chose it), the SpecificPortBind flag (the program named the port), and the
owning PID, which the program's own process list can name (WebView2's `GetProcessInfos`: browser, renderer,
utility, GPU).
**Why it came up**: the Window spike's no-server check failed 3 of 20 workflow attempts on one "bound" UDP port in a
WebView2 process. Watching every socket for a whole run showed 70 UDP sockets, all in WebView2's utility process,
all on 0.0.0.0 with a port Windows chose: its own lookups, which the check's two readings caught only when the timing
lined up.
**Takeaway**: to tell a UDP client from a server, read who holds it and how it was bound, and fail on every other
shape; and before calling a point-in-time check flaky, watch the state for the whole run to see what its instants
miss.

### A path filter has to name what the code imports, not just the code's own folder
A workflow filtered to its own scripts' folder does not run when a module those scripts import changes, so a pull
request can change what the workflow runs without running it. The fix is to compute the scripts' import closure (lazy
imports inside functions too, since they run when the function does) and keep the filter equal to it with a test.
**Why it came up**: the Service experiments workflow named only `scripts/stage2/**`, and PR #6 changed four lagdoctor
modules the experiments run as a service without starting a run; its closure was 25 files, its filter covered 8.
**Takeaway**: derive a path filter from the import graph and test it both ways: nothing reached is missing, and
nothing listed is unreached.

### Windows' KnownDLLs list is longer than its registry key
The `KnownDLLs` key under `HKLM\SYSTEM\CurrentControlSet\Control\Session Manager` names the DLLs Windows always loads
from System32, but the list Windows actually uses is the `\KnownDlls` object directory it builds at boot, which also
holds the DLLs those import: 42 DLLs (beside its `KnownDllPath` link) against the key's 38 on the owner's PC
(2026-11-08), `ntdll.dll`,
`kernelbase.dll`, `ucrtbase.dll` and `comctl32.dll` among the extra ones. `NtOpenDirectoryObject` and
`NtQueryDirectoryObject` list it, as WinObj does.
**Why it came up**: the game folder check lists DLLs beside a game's exe that Windows would load instead of its own,
so no name on its list may be one Windows never loads from there. `tests/test_gamefiles.py` checks the list against
both readouts.
**Takeaway**: to know which DLL names cannot be planted beside a program, read the object directory, not only the key.

### Reading a OneDrive file that is kept online only downloads it
A file OneDrive keeps online only carries `FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS` (or `RECALL_ON_OPEN`, or `OFFLINE`):
its data comes down the moment something reads it. The folder listing already carries those bits, through
`FindFirstFile`'s data, which `os.scandir` keeps (`DirEntry.stat(follow_symlinks=False)` makes no call), so a file can
be judged without opening it. A user's Documents folder can sit inside OneDrive, and only `SHGetKnownFolderPath`
(`FOLDERID_Documents`) says where; `%USERPROFILE%\Documents` may be an empty folder.
**Why it came up**: some Unreal games keep their user settings in `Documents\My Games\<game>\Saved\Config`, and the
folder check hashes those files when a recording starts, while the game is running.
**Takeaway**: before reading a user's files, check the recall bits from the listing; find the user's folders through
the known-folder API, never by joining names onto the profile folder.

### Interleave A/B runs, or the drift becomes the difference
When what you measure drifts during a session (a laptop heating up, a cache warming, a CPU's boost budget running
down), running every repeat of A and then every repeat of B puts a steady drift into A minus B. Interleaving the
variants in blocks, shuffled within each block with the baseline in every one, spreads the drift over all of them.
Identical runs first (A/A) measure the noise floor that a difference has to clear. In cloud benchmarks, single or
back-to-back trials reported a 38 % difference between identical systems at 95 % confidence (Abedi and Brecht, ICPE
2017).
**Why it came up**: designing a settings sweep for a laptop whose GPU heat-throttles; on a similar laptop one fan and
power mode ran the GPU 5 to 10 % slower than the next (`docs/research/settings-sweeps.md`, section 4).
**Takeaway**: never measure all of one variant before the next; block and shuffle, keep the baseline in every block,
and run A/A first.

### A laptop's boost window fakes a regression unless the A/B warms up first
A laptop often runs a new heavy load faster for its first seconds (a short-term boost or power limit) and then
settles lower, so in back-to-back short runs whichever condition runs second inherits the slower state.
**Why it came up**: measuring what attaching lag-doctor costs a game, two separate 22 s runs of uncapped LagLab read
as a 44 % slowdown with the recorder: the first held about 1,950 FPS throughout, while the second fell after about
3 s, with the recorder starting and nearly twice the background load. In a quiet 380 s run LagLab held about
2,050 FPS for 22 s and then about 1,600 FPS before any recorder ran (the cause is inferred: there is no power readout,
and the one limit counter read no limit). One long run with a 60 s warm-up and 10 s windows, attached and detached in
turns, showed no change beyond the noise between two detached windows (+1.0 %, 95 % interval −1.3 to +3.0 %).
**Takeaway**: on top of interleaving (the entry above), warm the load until the metric settles before the first
window, and log the machine's busy CPUs in every window, so background load, your own jobs included, can be told
apart from your change.

### Several comparisons at 95 % each: widen every interval for the number compared
A 95 % interval misses 5 % of the time, so comparing five variants with one baseline gives five chances for one to
read "faster" or "slower" by luck: up to 23 % when the comparisons are independent (1 - 0.95^5). Bonferroni's
correction gives each of k comparisons 5 % / k (each interval at 99 % for five), so all of them hold together at
least 95 % of the time, however they depend on each other; the wider intervals cost runs.
**Why it came up**: `lagdoctor sweep` compares up to five settings with the settings file as it was. Its review
simulated five settings that changed nothing, at 3 runs each: 13.6 % of sweeps called one faster or slower on average
FPS alone (`docs/DECISIONS.md`, 2026-11-09). The sweep's intervals are now widened for the number of settings compared.
**Takeaway**: when one experiment makes several comparisons, choose the false-alarm rate for the whole set, divide it
among the comparisons, and add runs to pay for the wider intervals.

### "No measurable difference" says little until it says what difference the test could see
A comparison that finds nothing has two readings: the variants are alike, or the runs were too few or too noisy to
see what separates them. The smallest difference the test finds most of the time tells them apart: for two samples
of n runs each with spread sd, (t at the test's level + t at 80 %) x sd x sqrt(2/n) is found 80 % of the time (the
test's power). The extreme is a test that cannot find anything: at 3 runs a side a rank test (Mann-Whitney) has 20
equally likely orderings, so its smallest two-sided p is 0.1, and it says "no difference" before a single run.
**Why it came up**: at its default 3 counted runs a setting, `lagdoctor sweep` can see only a difference about three
times A's run-to-run spread (more once widened for several settings), so "no measurable difference" may only mean
"too small for this sweep". Its last lines give that spread and the difference the sweep could see 80 % of the time
(`results.detectable`). A rank test was weighed for the comparison and rejected for the reason above
(`docs/DECISIONS.md`, 2026-11-09).
**Takeaway**: give every null result its detectable difference, and check that a test can reject at all at your
sample size before choosing it.

### Turning on a game's ETW provider can change what the game does
An ETW provider gets an enable callback, so a program can act when a trace session starts listening to it. NVIDIA's PC
Latency (Reflex) stats code in a game starts a ping thread at launch that idles until a session enables its provider;
from then on the game gets a ping every 100-299 ms, and every latency marker becomes a real ETW write.
**Why it came up**: lag-doctor passed `--track_pc_latency` to PresentMon on every capture, and in PresentMon issue
#570 a CapFrameX developer tied stutter in FINAL FANTASY VII REBIRTH to that switch, blaming the game's own latency
code rather than PresentMon (one report, closed with no maintainer reply). lag-doctor stored no PC-latency column; for
such games the flag only changed how PresentMon computes the animation error (`docs/research/overhead.md`, section
5.1), so the flag was dropped (DECISIONS 2026-11-09).
**Takeaway**: enabling a provider is an action, not just an observation: a system provider adds work on the target's
own threads (DXGI writes its present events there), and a provider the target owns can change what it does; enable
only the providers and keywords whose data you use, and read what each does when enabled.

### Testing whether a periodic task causes stutter: shift the events, then check the test with decoys
Comparing the frames that overlap a sampler tick with all frames is biased, because a long frame overlaps more
moments, and a game locked to 60 Hz keeps a fixed phase with a 4 Hz sampler. Moving every event by one random offset
keeps both effects, so the real statistic can be ranked among the shifted ones. On heavy-tailed frame times that test
still flagged 25-28 % of synthetic no-effect runs at a nominal 5 %; decoy event trains at other periods, on the same
frames, measure its real false-positive rate, and planted stutters measure what it can see.
**Why it came up**: checking whether lag-doctor's 4 Hz sampler and 1 Hz NVML reads made the owner's real recording
stutter. The plain shift test said p = 0.001 for both; ranked against every phase of the period, neither was
significant (the sampler +0.3 ms on the overlapping frames, calibrated p 0.02-0.06; NVML 1.5 times the stutters,
calibrated p 0.025-0.04, borderline). 100-400 decoy trains showed the calibrated verdict still flagging 5-12 % of
trains with no link at a nominal 5 %, and planted stutters of +1.6 to +2.5 a minute at the sampler's ticks went unseen.
**Takeaway**: for an event-locked effect in a time series, use a shift null for the bias, rank against every phase for
the p-value, run decoys to measure the false-positive rate that remains, and report the planted effects of known size
the test missed.

### `str.isprintable()` cleans typed text for display in one pass, invisible characters included
`ch.isprintable()` is False for more than control characters: also for Unicode's format characters (the marks that
reorder text, such as U+202E, and zero-width ones), lone surrogates, private-use characters, and every space but the
plain one (no-break, ideographic) and line and paragraph separators; letters of any script and emoji stay. Replacing
each non-printable character with a space, then joining `str.split()`, turns any typed text into one clean line.
**Why it came up**: `watch --note` keeps the player's own words, which go into a shared HTML report and the app's
Compare. A note holding U+202E would read backwards there, and a broken command line can hand Python a lone surrogate,
which cannot be written as UTF-8. Checked on Python 3.13 here, character by character, before relying on it.
**Takeaway**: to show free text a person typed, map non-printable characters to spaces and collapse whitespace, at the
one place every reader goes through; know that it also splits an emoji built with a zero-width joiner into its parts.

### A default bound when the function is defined hides a test's monkeypatch
A parameter written `say=say` captures the function object once, when the `def` runs. A test that later replaces the
module's `say` (monkeypatch) changes the attribute, not the captured default, so the code keeps the old function and the
test checks nothing. A default of `None`, resolved inside the call (`say = say if say is not None else <module>.say`),
reads the attribute as it is at that moment.
**Why it came up**: M2 gave every function on `watch`'s path a `say` parameter, so the app's control channel can take
every line. Tests already replace `cli.say` and `builtins.print` (`tests/test_app_views.py`, `test_private_copy.py`);
`cli._teller(say)` resolves the default at call time. Naming the parameter `say`, the same as the module function, also
kept the body's anchored `say(...)` lines byte for byte, so the red-first sabotages on them still applied.
**Takeaway**: inject a dependency as `param=None` and resolve the default inside the call; never `param=module_func`,
which a test's monkeypatch cannot reach.

### A program's own logs can say how it behaves, without running it
Before staging a run to watch what a program does, look for the record it already keeps. Steam writes each launch to
`logs\console_log.txt` (the command line that asked for it, then each step: cloud sync, a shader check, a notice that
waits on the player) and each process it tracks for a game to `logs\gameprocess_log.txt` (its command line, and its
exit code when tracking stops); `appcache\appinfo.vdf` holds every app's launch options.
**Why it came up**: Play (M6) needed to know whether `steam://rungameid/<appid>` shows a launch-options dialog, what
runs between Steam and the game, and how long Steam takes. The research note had listed these for an owner run.
Steam's files answered them read-only, with nothing launched: FINAL FANTASY VII REBIRTH has one launch option and no
logged launch had a launch-option step; Unreal's bootstrap `ff7rebirth.exe` starts `ff7rebirth_.exe` within a second
and both exit together; most launches create the process within 5 s; and a launch while the game still runs starts
nothing (research note, section 14).
**Takeaway**: a third-party program's logs and caches are a handle-free record of what it did, many times over: read
them before staging a run, and keep the run for what they do not record (here, which process is the game's parent).

### A per-tick cache: clear it at the top of the tick, once, and nowhere else
Two readers that each take an expensive reading every tick (here a whole-system process snapshot, 6-9 ms) can share
one: a field cleared at the top of each tick, filled by whichever reader asks first. The tick's other exits all come
after that clear, so a second clear before a later reader is redundant.
**Why it came up**: M2 sights lag-doctor's own processes every tick, and to add no snapshot it shares the liveness
check's (`Session._snapshot_once`). A second reset, before the last sighting at the stop, looked like a safety net, but
red-first showed that its sabotage survived: `_watch` returns only from inside a tick, after the top-of-tick clear, so
the last look always had this tick's snapshot or a fresh one. The reset was removed.
**Takeaway**: give a cache one invalidation point that every path passes through; a sabotage of a second one that no
test can catch marks it as redundant defence, so remove it rather than test around it.

### A thread still blocked reading sys.stdin can crash Python as it exits
At shutdown CPython flushes and closes `sys.stdin`'s buffered reader, which needs the reader's lock. A daemon thread
blocked in `sys.stdin.buffer.readline()` holds that lock, so the interpreter aborts: "Fatal Python error:
_enter_buffered_busy", exit code 0xC0000005 on Windows, after the program's own work had finished.
**Why it came up**: M4a's recorder reads the window's messages on a thread while `watch` runs, and the window keeps its
stdin open the whole time; a recorder that had saved its recording then crashed on its way out. Its reader now reads a
private `os.dup(0)` and points file 0 itself at NUL. The red-first sabotage that only swapped the reader back to
`sys.stdin.buffer` survived, because file 0 then read NUL: a different fault (the window's messages never arrive),
which a real-recorder test told the Stop now catches. Recreating the crash took undoing both halves of the fix.
**Takeaway**: a thread that may still be blocked on stdin at exit reads its own duplicate of the handle; and when a
fix has two halves, the sabotage that recreates the bug undoes both.

### One "gone" flag cannot mean both "the peer stopped sending" and "my writes fail"
A two-way pipe has two ends that fail apart: the peer can close what it sends while still reading what it is sent,
and a write can fail while reads still arrive. A single flag for both makes one direction's end stop the other.
**Why it came up**: M4a's channel set one `gone` flag when the window's stdin ended, and its writer dropped everything
after it, so a window that closed its end early never saw `done`. The channel now has `gone` (nothing more will be
read) and `broken` (nothing more can be written), and the writer looks only at `broken`.
**Takeaway**: track each direction of a channel with a flag of its own, and let each loop stop only on its own.

### Closing a buffered reader that another thread is reading from can hang forever
On Windows, `close()` on a `BufferedReader` waits for its lock, which a thread blocked in `readline()` on it holds,
and that thread waits for data that never comes.
**Why it came up**: an M4a test closed the channel's reading end to end it while the reader thread was blocked on
it, and the test hung. The channel's tests now end a reader by closing the pipe's writing end
(`tests/test_control.py`, `_pipe`), so the reader sees end of file.
**Takeaway**: end a reader blocked on a pipe from the other side (close the writer), never by closing the reader's own
buffered object from another thread.

### winsound plays a sound held in memory only while its caller waits
`winsound.PlaySound` with `SND_MEMORY` cannot be combined with `SND_ASYNC` (Python raises RuntimeError), so a sound
built in memory holds up whatever thread plays it. From a file, `SND_FILENAME | SND_ASYNC` returns at once, and
`SND_NODEFAULT` keeps Windows' default sound from standing in for one that will not play.
**Why it came up**: M4b's recording sounds play on the window's own thread, which must never wait. lag-doctor makes
its tones itself (`app/sounds.py`), writes each once as a WAV file under its home, and plays the file.
**Takeaway**: to play a generated sound without blocking, write it to a file once and play the file asynchronously.

### Before drawing attention over a game, ask Windows whether this is the moment
`SHQueryUserNotificationState` (Shell32) says whether a full-screen game (QUNS_BUSY, or
QUNS_RUNNING_D3D_FULL_SCREEN for exclusive Direct3D), a presentation or a locked screen is in front; Microsoft's page
says to notify only when it answers QUNS_ACCEPTS_NOTIFICATIONS. No message comes when a full-screen program starts or
stops, so ask again later.
**Why it came up**: M4b's review: flashing the taskbar button at a recording's end can show an auto-hidden taskbar
over a borderless game and keep it there. The window now flashes once Windows answers that state, asking again on its
250 ms heartbeat, and gives up once the player comes to the window.
**Takeaway**: anything meant to catch a player's eye asks SHQueryUserNotificationState first and waits for
QUNS_ACCEPTS_NOTIFICATIONS; the game's own sound channel is the polite way in meanwhile.

### Hold a background thread at a seam to make a race a test can repeat
A race between a user's action and a background step (a Cancel while a prompt is being raised) usually passes or
fails by luck. Give the step an injectable seam (here the snapshot and the launcher the prompt thread calls), make the
test's stand-in signal that it was reached and then wait for the test's go-ahead, act in between, and release it.
**Why it came up**: M4b's review found that a Cancel crossing the relay's prompt could still raise it. The tests hold
the prompt thread in its snapshot (Cancel before the prompt: no prompt) and in its launcher (Cancel while Windows asks:
the relay is let go), each order made certain rather than likely (`tests/test_app_recording.py`, `Gate`).
**Takeaway**: to test "X happens between A and B", stop the code at A with a gated seam, do X, then let it reach B;
never sleep and hope.

### On a fixed-refresh screen, any frame rate that does not divide the refresh rate judders
With V-sync on and no variable refresh (VRR), each frame stays on screen for a whole number of refreshes. A game at
58 FPS on a 144 Hz screen (6.9 ms a refresh) cannot hold every frame for the same time, so its frames alternate
between 2 and 3 refreshes (13.9 and 20.8 ms) and motion judders. That is not only the 1-and-2 alternation of a game a
little under the refresh rate: at 144 Hz everything between 48 and 72 FPS alternates 2 and 3. Display times that sit
on whole refresh periods also show that VRR was not in use.
**Why it came up**: a GPU-bound recording at 58 FPS on a 144 Hz monitor kept 92% of its frames on screen for 2 or 3
refreshes, yet the report called it the game's own uneven pacing: `vsync_judder` only looked for frames that mostly
took one refresh, and the 7.0 ms median swing that `uneven_pacing` printed was one refresh period.
**Takeaway**: judge pacing in refreshes: count how many each frame stayed on screen, and read a mix of two neighbouring
counts as judder at any multiple; the steady fixes are VRR or a cap that divides the refresh rate (48 or 72 FPS at
144 Hz).

### A higher power limit does not speed up a GPU that heat holds back
A GPU's clock stops at whichever limit it meets first, power or temperature. When temperature binds, raising the power
limit changes nothing: the GPU cannot use the extra watts without getting hotter. On this laptop the heat limit was a
cliff, not a slope: the RTX 3070 Laptop ran about 1,700 MHz at 80-83 °C, then dropped to a fixed 780 MHz (of 2,100)
once it reached about 86 °C, with NVML naming `sw_thermal_slowdown`.
**Why it came up**: Armoury Crate's Turbo mode raised the GPU's power limit from Silent's 55 W to 103 W, but under a
game the GPU drew about 61 W and sat at 780 MHz and 87-89 °C; only the first seconds of a recording, before it got
hot, showed the 1,700 MHz it can run. No analysis code read the clock then, so the report never said so; since the
headroom estimate, GPU throttling's evidence gives the median clock against the top clock (DESIGN, Headroom).
**Takeaway**: before tuning power modes, read the GPU's clock against its temperature and its throttle reason; when
heat binds, the fixes are cooling or less work per frame (a lower render resolution, a frame cap), not more watts.

### A GPU at its temperature target shows a better cooler in watts, not degrees
A GPU that heat holds back keeps itself at its temperature target (87 °C on this laptop) and gives up clock speed to
stay there, so its temperature reads the same however good the cooling is. What the cooler decides is how much heat it
carries away at that temperature: the GPU's watts there, with the fans at the same speed. More watts at the same
temperature is a better cooler, and the clock follows the watts.
**Why it came up**: three recordings of one game on one day, the last after dust was cleaned out of the laptop's fans
and fins. All three sat at 86-87 °C with both fans at about 6,500 RPM, so neither temperature nor fan speed changed.
At that temperature the GPU drew about 61 W at its 780 MHz floor before the cleaning and about 87 W at about
1,260 MHz after: about 40 % more heat carried away, which a cooler room could explain only if it had been at least
14 °C colder. Under the game's 60 FPS cap the average stayed at 60, while frames that missed their slot fell from 3-5 %
to 0.5 %.
**Takeaway**: judge a cooling change (cleaning, a stand, a pad, new paste) by the GPU's watts and clock at its
temperature target with the fans at the same speed, after the first minutes' warm-up; under a frame cap, read the late
frames, not the average.

### Windows has one vendor-neutral query for GPU temperature and clocks, and a 0 from D3DKMT means "not reported"
DXCore's `IDXCoreAdapter::QueryState` gives temperature and engine and memory clocks, each behind
`IsQueryStateSupported`. `D3DKMTQueryAdapterInfo`'s perf data (types 61 to 63) gives temperature in tenths of a degree,
the throttle-start and maximum temperatures, fan speed, power as tenths of a percent (not watts) and clocks. Both come
from the WDDM driver, so the same ctypes code can ask AMD, Intel and NVIDIA drivers, unelevated; so far only NVIDIA
cards are known to fill them. D3DKMT answers 0 for what a driver does not fill. The Learn page gives
`D3DKMT_NODE_PERFDATA` 64 bytes and the SDK header 56; a 64-byte buffer fails with STATUS_INVALID_PARAMETER, the same
answer as "no more engines".
**Why it came up**: the research into reading AMD and Intel GPUs probed this laptop (2026-11-09). The RTX 3070 Laptop
GPU gave its temperature and clocks through both; the Intel UHD gave zeros (D3DKMT) and "unsupported" (DXCore); Basic
Render refused the perf-data queries (D3DKMT) and answered "unsupported" (DXCore)
(`docs/research/other-hardware.md`, section 5.1).
**Takeaway**: read vendor-neutral GPU sensors from DXCore where it says supported and from D3DKMT for the rest, map 0
to "not reported" (a stopped fan reads 0 too), and size the structs from the SDK header, not the Learn page.

### A sensor value that looks right can be another sensor's: read the same quantity from a second source
On this laptop's Intel UHD, the "GPU energy" counter of Intel's Graphics Control Library (IGCL), `gpuEnergyCounter`,
gave 28.5 to 34.3 W over five one-second intervals: a steady, well-formed reading in the right units, if high for an
integrated GPU. In the same seconds Windows' Energy Meter counters (RAPL, the CPU's own energy counters) read the CPU
package at 28.9 to 35.3 W and the graphics plane (PP1) at 0: the counter was the whole package's energy.
**Why it came up**: the fact-check of the research into other hardware (2026-11-09, `docs/research/other-hardware.md`,
section 5.2) ran the IGCL probe again beside `Get-Counter` on the Energy Meter counters, and the "GPU power" moved with
the package second by second.
**Takeaway**: before a new sensor's value reaches a report, read the same quantity from an independent source over the
same seconds; on an integrated GPU, "GPU energy" may be the whole package's.

### A running program's path is the path it was opened through: junctions resolved, short names kept
Windows gives a process's image path (NtQuerySystemInformation class 88, as QueryFullProcessImageName does) as the
file was opened. A program started through a junction or a subst drive comes back as its real path. One started
through an 8.3 short name (`C:\PROGRA~1\...`) comes back short. One on a volume that no drive letter names (a disk
mounted on `C:\SteamLib`) comes back as `\Device\HarddiskVolumeN\...`, until something maps that device to its mount
folder through the mount manager's volume list.
**Why it came up**: Play's folder wait finds the game by its install folder (`capture/target.py`, 2026-11-09). Its
review measured a program started through a junction in `%TEMP%`, which came back as the junction's target, and one
started through `C:\PROGRA~1`, which came back short. The first version matched the junction's real path in the wait
but not in the relay's check, so the two sides disagreed on the same game.
**Takeaway**: before testing whether a process runs from a folder, resolve the folder (`os.path.realpath`) and write
the image's short names out long (GetLongPathNameW, which opens no file), and do both inside the one function every
side calls.

### Edit one value of a text file without knowing its encoding, and leave every other byte as it was
A program that changes one setting in someone else's file must not rewrite the rest: a different line ending, a lost
byte-order mark or a re-encoded accented letter is a change the file's owner never asked for. Python can do it
without knowing the encoding: detect a byte-order mark (UTF-8, UTF-16 LE or BE) and decode with that codec; decode a
file without one as UTF-8 with `errors="surrogateescape"`, which turns every byte that is not UTF-8 into a placeholder
that encodes back to the same byte; split lines on `\r\n|\n|\r` keeping each ending; change only the value's
characters; and before writing anything, check that encoding the unchanged text gives the original bytes.
**Why it came up**: `lagdoctor sweep` writes each setting it tries into a game's `GameUserSettings.ini` and puts the
original back, and its tests prove the file comes back byte for byte in four encodings and with an ANSI byte in it.
**Takeaway**: for an in-place edit of a file you do not own, round-trip first (decode, encode, compare with the raw
bytes) and refuse a file that does not survive it; never write text you decoded with a guessed codec.

### Cut a recording at its own clock, and count totals again or drop them
To analyse part of a timed recording, keep every timestamp as it was and make the length the part's: shifting the
part to start at zero has to reach every time the data holds, and some sit inside text ("stopped at t=812.3 s") that
cannot be shifted. Counters kept over the whole recording do not cut at all: count them again from the events they
were built from when those are logged, or drop them.
**Why it came up**: M5's `crop` (`lagdoctor/analysis/crop.py`). Keeping the clock left one change in the analysis
(shader_compile's "first third" counted from 0) instead of about a dozen places in the reports and the app adding the
start back. The ping probes could be counted again exactly from their logged losses; each program's network bytes
could not, so a part drops them rather than spread a startup download over play.
**Takeaway**: slice timed data in its own coordinates, read every length-versus-end use of its duration, and
recount or drop each running total, never keep it.

### A number shown beside its threshold rounds toward the side it fell on
A value measured just under a limit and printed with ordinary rounding can print as the limit itself, and the
sentence then contradicts its own verdict: round it down when it fell short of a minimum (up when it went past a
maximum), and name only the requirement that failed.
**Why it came up**: a 10 s measured part (the shortest M5a's crop allows) sums 9.96–9.99 s of steady frames, and the
bound verdict's note read "only 402 steady frames over 10.0 s; a verdict needs 300 frames and 10 s": 402 frames were
plenty, and the time shown was the need. The GPU-limit evidence quotes that note to the player; it now reads "only
9.9 s of steady frames; a verdict needs 10 s" (`frames._too_short_note`).
**Takeaway**: format a measurement compared against a threshold with the rounding that keeps it on its side (floor
below a minimum, ceiling above a maximum), and say which of several requirements it missed.

### Quote how a figure behaves from the code that reads it, not from the raw column
A number given for how a measurement behaves has to come out of the consumer's own arithmetic (its windows, its
median, its rounding), over everything the real data varies. The raw column's plain mean is a different
statistic, and it can lean the other way.
**Why it came up**: DESIGN said the lead thread read 62 % for a thread at 87.5 % whose work moved every 2 s, and
82.5 % when it moved every 10 s. Both were the plain mean of the per-sample column. Re-running that probe gave the
same wrong numbers, because the probe itself took the plain mean. The correction, read from the bound verdict
(the median of 1 s window means) but over a few alignments only, still said 62–88 % at every 2 s and the truth at
every 4 s; sweeping where the moves fall against the sampler's ticks in 0.125 s steps gave 33–88 % at every 2 s,
66–88 % at every 3 or 4 s, and the true 87.5 % only from every 5 s.
**Takeaway**: feed a probe's made-up data through the consumer's own function, sweep what the real data varies
(phase, alignment, seed), and quote what it returns; re-running a measurement checks its arithmetic, not whether it
measures what the code reads.

### Look at a path's links without following them, one part at a time
On Windows a folder path can pass through a junction or a symbolic link at any part, and opening it follows them, so
a check of the drive letter alone can still end on a network share. `os.lstat` opens each part itself (no link is
followed), and `os.readlink` reads where a link points without opening the target; walking a path from its drive down
this way, and reading each link's target before going on there, finds a share before anything waits on it. A junction
can only point to a folder on a local volume, while a symbolic link can point to a share but needs admin rights or
Developer Mode to make; a volume mounted in a folder is a junction onto a `\\?\Volume{...}\` path, which
`GetDriveTypeW` also answers for.
**Why it came up**: M6c's library readers (`target.local_problem`, `lagdoctor/stores/`). The first version checked
only the drive letter, and a review showed that a library behind a link onto a sleeping network drive would hang the
app's game list for the drive's whole timeout. Libraries moved with a junction still had to keep working, so the walk
reads links rather than refusing them.
**Takeaway**: when a path must not leave the local disks, walk it part by part with lstat and readlink, judging each
link's target, never open it to find out.

### A side effect turned on by default reaches every test that runs the real entry point
When a change makes something happen by default that a test must never do on the developer's own machine (register a
global hotkey, play a sound, open a window), every existing test that drives the real entry point starts doing it,
silently: the code under test swallows the errors a refusal would raise, by design. The protection is a suite-wide
tripwire, added in the same change and before the first test run: an autouse fixture that replaces the side effect
with one that records the attempt, and fails the test at its end, since raising inside swallowed code would pass.
**Why it came up**: M5b turned watch's start key on by default. Tests that build a real session without a stand-in
key would have registered Ctrl+Alt+S on the owner's PC, where their own watch or sweep may hold it, and a console
watch would have played its chimes. `tests/conftest.py`'s `_no_real_keys_or_sounds` caught the sweep's real-watch test
doing exactly that on its first run. The same shape came back from the other side in PR #98 (2026-12-07): six test
files moved the capture lock's name in fixtures of their own, a seventh ran watch in-process without one, and it read
"busy" while the owner recorded a game, failing a red-first gate. Isolation kept per file misses the file that forgets;
the lock became an autouse guard too (`_no_real_capture_lock`).
**Takeaway**: before the first test run of a change that turns a side effect on by default, guard the whole suite
with a tripwire that records and fails at teardown, then fix each test it catches; keep a test away from real shared
state (a lock, a key, a folder) in one autouse fixture, never in each file's own.

### A timeout that kills the child leaves the processes the child started
`subprocess.run(..., timeout=)` ends a run that hangs with `Popen.kill()`, which on Windows is `TerminateProcess` on
the direct child only: Windows has no process groups, so whatever that child started keeps running. Through a venv
the direct child is the `python.exe` launcher; its own job object takes the real interpreter down with it, but that
job lets processes started inside it leave, so a test's own child survives (2 of the 3 processes below the launcher
did, measured). Starting the child suspended, putting it in a job object of your own before it runs any code, and
then letting it run puts every process it starts, at any depth, in that job; `TerminateJobObject` ends them all, and
the job's `ActiveProcesses` count says when none is left.
**Why it came up**: `scripts/redfirst.py` ran each pytest under `subprocess.run(timeout=600)` with no handler, so a
sabotage that made a test hang would have crashed the whole red-first run, and fixing only that would still have left
the test's own processes running in the copy it was about to delete.
**Takeaway**: to end a process tree on Windows, put its root in a job object while it is suspended, end the job, and
wait for its process count to reach zero before trusting that nothing of it is left.

### Background load cannot slow a timed busy-wait, and barely touches a foreground thread
A loop that spins until a deadline ends on time whatever else runs: when the CPU is shared it only does less work, so
a stressor aimed at it shows nothing. And Windows favours the threads of the foreground process over busy threads of
the same priority (longer time slices, and a boost when they wake from a wait [inferred, the documented scheduler
behaviour]), so a game thread at normal priority is seldom kept waiting by them. What still reaches it is the
hardware: a busy thread on the other half of its core, and the lower clock every core runs at when all are busy, which
stretch a fixed amount of work.
**Why it came up**: LagLab's hog mode burned 4 ms by the clock each frame while 32 hogs held every CPU at 95 %, and
its frames stayed at 8.34 ms, also when it spun out its frame cap instead of sleeping (measured 2026-11-10); the
end-to-end run could never have found the hogs. With 6 ms of work counted as loop turns, the bursts took LagLab from
120 to 86 FPS; hogs one priority class higher took it to 8 FPS, and would starve every normal-priority thread with it.
**Takeaway**: to make background load hurt a test program, give it a fixed amount of work rather than a fixed time,
and measure that the victim slowed before judging anything against it.

### Windows gives a window's child processes that window's QoS
A process that owns a window, and every process descended from it, gets a quality of service (QoS) from that window:
high while it has the focus, medium while it is visible, low when it is minimized or fully covered (Microsoft's
"Quality of Service" page). On a CPU with performance and efficient cores, lower QoS can steer work to the efficient
cores: the page says so for low QoS on battery, and it was measured here on mains power too. A tool's helper processes
therefore slow down or speed up with its window, not with their own work.
**Why it came up**: LagLab's hogs are its child processes. In the owner's run LagLab's window was never in front and
the 32 hogs added only about 4 logical CPUs of load; in a run here the hogs' load on the performance cores fell from
95 % to 68-90 % the moment LagLab lost the focus, while the 4 efficient cores stayed at 99 %.
**Takeaway**: on Windows, a load test's helper processes inherit the focus of their parent's window; keep that window
in front, or measure where the load landed.

### PresentMon holds the frames a covered window never showed
PresentMon 2.6.0's default metrics need each shown frame's successor to compute its time on screen, so a frame not
shown while a shown one waits is queued behind it and written only when the next shown frame arrives. A window that is
covered shows no frames, so everything after its last shown frame stays queued: few rows or none, and since the CSV
header is written with the first row, none at all.
**Why it came up**: in the owner's end-to-end run, the hitch and hitch-wait captures read "PresentMon ran but wrote no
CSV" while LagLab drew 120 FPS, and the hog capture's rows began 7.4 s in: LagLab's window was not in front in those
modes (`IntelPresentMon/CommonUtilities/mc/UnifiedSwapChain.cpp`, `Enqueue`, at v2.6.0).
**Takeaway**: no frame timing from PresentMon while the game runs means its frames are not reaching the screen; check
whether its window was covered or minimized before suspecting the tracing.

### Judge a sampled state from readings well inside an event, never at its edges
When the state you sample changes at the same moment as the event you are delimiting, the reading just before the
event and the one just after it come from the other side: they say what the state was before it changed. Ask only the
readings at least one sample period inside the event, and give the event a minimum length so that some exist.
**Why it came up**: the first design for leaving covered time out asked every foreground reading from the last one
before a cover to the first one after it. An Alt+Tab covers the game as it takes the foreground, so with 4 Hz
readings both of those said "in front", and a critique estimated that about 93 % of real covers would have stayed
read as freezes. The test fixtures had passed because LagLab never had the foreground at all.
**Takeaway**: when a sample and an event share a cause, pad the event by a sample period before reading the sample,
and build the test fixture with the state flipping exactly at the event's edges.

### A contrast test is blind when the baseline already sits at the signal's ceiling
A lift test counts the moments at which a signal rose above its quiet level. When the quiet level is already the most
the signal can read, no moment can rise, so a count of 0 is no evidence that the moments lacked the cause, though it
reads as "only 0 of 12 coincided". Check that a rise was possible before reporting its absence.
**Why it came up**: a game behind another window in most quiet seconds has its "behind another window" signal at 1.0
there, so the not_focused lift test said "only 0 of 12 stutters coincided with another window being in front" while
all 12 came behind it. A signal that never moved off 0 is the opposite case: there "0 of 12" is true.
**Takeaway**: a test that compares moments with a baseline says nothing either way when the baseline is the signal's
ceiling; label it blind rather than contradicting.

### A median of times that alternate between two values lands on one of them
With frame times split near 50/50 between two values (VSync judder at two and three refreshes, uneven pacing), the
median is whichever value holds just over half, so 1000 / median can be 2x off the real frame rate either way, and
a shift of a few frames between the two flips it. The rate of a run of frames is their count over their summed time.
**Why it came up**: not_focused's first measured cost compared 1000 / median frame time behind another window and in
front; a review found that 4 / 20 ms frames at 51/49 in front and 49/51 behind read as 250 against 50 FPS, a 5x
"cost" where the real rates differ by 3 %.
**Takeaway**: never quote a rate from a median interval; use count over total time, and keep medians for typical
values that are not summed.

### Judge a short burst in the readings that hold it, against its own length
A 4 Hz CPU reading is a counter's delta over its tick, so a 150 ms burst of work shows whole in the one or two ticks
that hold it, while a 1 s mean spreads it over four ticks and the quieter ones around it. Sum the extra time in just
those ticks, compare it with what working through the burst would add, and size the noise from those ticks' own
spread: a counter charged one 15.625 ms clock tick at a time can swing from tick to tick while its 1 s means stay
flat, so twice the 1 s spread can understate one tick's.
**Why it came up**: the e2e hitch, a 150 ms busy wait every 3 s, read 23-33 % of a CPU over 1 s against 17 %, under
the z cut in 5 of 8, so those read "the game waited on itself". The ticks that held it ran 85-101 ms more than usual,
and a 150 ms sleep's -42 to +5 ms.
**Takeaway**: to ask whether a thread worked through a short event, read the ticks that hold the event and weigh the
extra time against the event's length, never a mean wider than the event.

### Turbo runs slower as more cores work, so a clock drop is throttling only at a similar load
A CPU's top speed depends on how many cores are busy: with one or two working it boosts far past its base clock, with
all of them working it settles near base. `% Processor Performance` falling as the load spreads to every core is that
design, not heat or a power limit; a fall below base speed, or one at the same load, is the throttling to name.
**Why it came up**: the e2e hog filled all 16 CPUs in bursts; the clock went from about 137-156 % of base to 100-105 % at
each one, with Windows' % Performance Limit at 100 throughout, and every FPS drop named "the CPU slowing down" first.
**Takeaway**: compare a CPU's speed only between moments of a similar load, and read a fall that stays at or above
base speed under rising load as turbo.

### PresentMon tells a game that stopped from a screen that held
PresentMon lists every frame the game presented and whether Windows showed it. In a long stall of the game's own,
nothing is presented until it ends; when the screen holds while the game keeps presenting at its usual rate and
Windows leaves frames off the screen that it had a whole refresh to show, the hold came after the game, in Windows'
composition or the display. A frame replaced before the next refresh is dropped by design, so the burst a game
catches up with after a stall proves nothing.
**Why it came up**: the e2e smooth control's one stutter, a frame held 36 ms, read "the game waited on itself", yet
the game presented 17 frames through it (83 % of its rate) and Windows showed 9, while LagLab's own log showed its
frames on time; the game's own 100-160 ms hitches presented 5-18 % of their rate, though a short stall of its own can
keep its rate. A review then found a stall followed by a 1 ms catch-up burst passing the frame count alone.
**Takeaway**: before blaming the game for a frozen screen, count the frames it presented through the freeze and which
of them Windows had time to show and did not.

### A z-score off a near-silent baseline says only that something moved
A robust z divides a rise by how much the signal usually varies. A signal that sits near zero, such as other
programs' disk reads when nothing is copying, has almost no spread, so any burst lands hundreds or thousands of
spreads out and hits the cap. Comparing such a z with one from a busy, noisy signal ranks the causes by how quiet each
signal usually is, not by which one could have made the moment happen.
**Why it came up**: on the e2e hitch, other programs reading 32-521 MB/s over three of LagLab's
150 ms busy waits scored z 554-9,129 against 0.3 MB/s normally, past the cap of 10, while the game's own busiest thread
scored 5.4-8.9; "another program did 48.8 MB/s of I/O" came first, although the game's thread ran 105-137 ms more than
usual in those 160 ms frames and so was not waiting on any disk.
**Takeaway**: before letting the strongest z win, ask whether that cause could produce the effect at that moment (a
busy thread was not waiting), and rule it out there when it could not.

### A headless browser's screenshot follows the system's dark mode
Headless Chrome and Edge report the operating system's colour scheme to the page, so a page with a
`prefers-color-scheme: dark` style is shot dark on a PC set to dark mode, whatever the picture it replaces looked like.
`--blink-settings=preferredColorScheme=1` makes the page see light (0 is dark).
**Why it came up**: retaking the README's report picture with `msedge --headless=new --screenshot`, the first shot came
out dark against the light one it replaced.
**Takeaway**: when a headless browser takes a picture for the docs, set the colour scheme on the command line, and give
it its own `--user-data-dir` so it never touches the user's profile.

### Session 0 and System32 tell Windows' own processes from programs named like them
An image name proves nothing: any program can be called `svchost.exe`. Two facts a monitor can read without opening the
process tell Windows' own copies apart: its session (every service runs in session 0, which a signed-in user's programs
never do) and the folder its program sits in (System32, where an ordinary user cannot put one). Neither is enough
alone: `csrss.exe` and `dwm.exe` run from System32 in each user's session, and Defender's services run in session 0 from
Defender's own folder.
**Why it came up**: the analysis told players to "pause or close" Windows' own `svchost.exe` and `dwm.exe`, because the
recorder kept names only; PR #50 records each listed process's session and one bit for "its program is in System32".
**Takeaway**: to judge a process by what it is, record where it runs (its session, its program's folder), never only its
name, and keep only the bit you decide on, not the path.

### A process's memory has three sizes, and each answers a different question
Windows reports a process's working set (every page it has in RAM, shared DLL pages included, so a browser's 30
processes count the same DLLs 30 times), its private working set (the pages in RAM only it holds: Task Manager's
"Memory" column) and its private bytes, or commit (the memory Windows has promised it, in RAM or the page file: Task
Manager's "Commit size"). "RAM is full" is about private working sets; "Windows ran out of memory to hand out" is about
commit, which a program can hold while keeping it out of RAM.
**Why it came up**: naming the programs behind lag-doctor's "low on RAM" and "the page file is small" findings; this
PC's recordings hit the second, with gigabytes of RAM free, where the RAM each program held would have named the wrong
ones.
**Takeaway**: before blaming a process for memory, pick the measure that fills the resource the finding is about: the
private working set for RAM, commit for the commit limit, and never the whole working set summed over processes.

### "The Windows folder" has two answers, and only one is the one every user shares
`GetWindowsDirectoryW` can return a private folder per user on a multi-user PC (Terminal Services), unless the program
is marked as Terminal Server aware; `GetSystemWindowsDirectoryW` always returns the shared one, where Windows itself
lives. On a single-user PC both give the same path, so a test there cannot tell them apart.
**Why it came up**: telling the real `explorer.exe`, which Windows runs from the Windows folder itself rather than
System32, from a look-alike: the check must compare with the folder Windows' own programs sit in, not a user's copy.
Counting every program in that folder as Windows' own also turned a `svchost.exe` dropped there, a usual place for a
look-alike, into Windows' own, so the folder counts for `explorer.exe` alone.
**Takeaway**: for "where Windows keeps its own files", call the System-prefixed function, and widen a trust rule only
for the names that needed it.

### The busiest item of a whole is not the busiest item of each part
A pick such as "the swap chain with the most displayed frames" depends on the range it is taken over: a game that
draws its menus on one chain and its play on another has one main chain for the whole recording and another for a
part of it. Code that takes the whole recording's pick to describe a part's analysis describes the wrong rows.
**Why it came up**: merging main into M5b, a review found the HTML chart taking a measured part's time behind another
window from the whole recording's main chain while the part's analysis used the part's own, so the chart could name a
9 s frame the analysis had left out; the app drew the whole recording's chain, with none of the part's frames. The
analysis records the chain it used (`main_chain` in its stats), and both now follow it.
**Takeaway**: when a result was computed over a subset, read every "main", "top" or "busiest" pick from what that
computation recorded, never recompute it over the whole.

### The difference of two rounded numbers is not rounded
Two times each rounded to the millisecond are exact decimals on paper, but a float holds neither exactly, and their
difference picks up the error: 1024.033 - 424.033 is 599.9999999999999 in Python, not 600.0. Code that floors it, or
asks whether it is a whole number of minutes, then reads one second or one minute short.
**Why it came up**: M5c's running screen counts the measured window as `until - at`, both in the recorder's
milliseconds. A reviewer swept every press time from 0 to 1200 s: past about 424 s, a quarter of presses gave
599.999..., which the page's clock would floor to "of 09:59" and the words would call "10m" instead of "10 minutes".
The tests had pressed only at 70 s and 30 s, whose floats are exact.
**Takeaway**: round a difference (or a sum) back to the precision its inputs were rounded to before you floor,
compare or format it, and test with values that are not exact in binary.

### Tie a process's path to the process by reading it between two snapshots
Windows reuses process ids, and a path read by pid (`NtQuerySystemInformation` class 88, which opens no handle) names
whichever process holds that number at the moment of the read. A process is the pair (pid, create time), and a number
never names two live processes at once, so a path read between two snapshots that both list the same (pid, create time)
is that process's own: it held the number from before the read to after it. One snapshot is not enough either way: read
after it, the path can be a newer holder's; read before it, an older one's.
**Why it came up**: M6d's relay (`target.check_proposed`), which runs with administrator rights and judges the process
the recorder names by its program's path. The first design read the path and then took one snapshot; a design review
showed the older holder's path could pass for the newer process.
**Takeaway**: when a check reads something about a process by its id, bracket the read with two snapshots that both
show the same identity, and refuse when either does not.

### A device whose reads and writes share one control code cannot be made read-only by its handle
Windows checks a handle's rights per control code: a code declared FILE_ANY_ACCESS is passed to the driver for any
handle at all, even one opened with no rights. ASUS's ATKACPI device takes every firmware call through one such code,
and the first four bytes of the buffer pick the method: DSTS reads a device's status, DEVS sets it, and DEVS on the same
fan ids pins a fan at full speed. Opening the device "read only" therefore protects nothing.
**Why it came up**: recording an ASUS laptop's fan speeds (`lagdoctor/winapi/atkacpi.py`, PR #57). The research
found the shared code; the measured open with no rights read both fans, which shows the rights were never checked.
**Takeaway**: when one control code carries both reads and writes, build read-only into the code (one function that
can only build the read, checked again right before the call), and hold it with a source scan that refuses any other
way to the device.

### Hold a choice for a while before acting on it, and re-arm without a blacklist
A detector that takes the first candidate passing a short test (here: a program from the game's folder that draws on two
GPU samples in a row) can take a stand-in: a launcher that draws, then leaves when the player clicks its Play button.
Watching the choice for a fixed hold (30 s) before acting on it, and looking again when it fails, catches that. A
failed hold must not blacklist the candidate, though: a blacklist lasts as long as the candidate lives, and the real
target fails the same test for a moment too (a game blocks its drawing while it loads, or makes its window again), so
one hiccup would lose it for good. Without the blacklist a stand-in is only chosen again, which costs one more round
inside the same deadline.
**Why it came up**: M6e's `watch --wait-folder` (`target.wait_for_game` and `hold_target`, PR #58). The plan's first
wording left a failed hold's process out of later waits; a design review agreed that the cost of losing the game
outweighs the rounds it saves.
**Takeaway**: verify a first match by holding it before committing, re-arm on failure, and keep exclusions for
verdicts that cannot change (a refusal for good), never for a check that a transient state can fail.

### A verdict printed beside figures must be judged from those same figures
When a line prints numbers and then a judgement of them, any second computation of "the same" numbers can disagree
with the printed ones, and the reader sees a sentence contradict the one before it. The judgement must take the very
values the first sentence prints, from the same readings, by the same definition.
**Why it came up**: the GPU heat finding's fan verdict (PR #60). Its first version judged each fan against its 95th
percentile while the line printed its maximum, so "held near its fastest" followed "the fastest it ran was 9,000 RPM"
beside a median of 6,500. Its second version judged only the readings that named heat itself while the line printed
medians over heat or the power brake, so "ran under 4,000 RPM" followed "ran at a median 6,500 RPM". Each review
caught one; the fix made `fans_while` the only source of both sentences.
**Takeaway**: compute the figures once and pass them to both the text and the verdict; where the verdict must not
speak (a confounder such as the power brake), withhold it, rather than judge a different subset than the one shown.

### A cap on an image's bytes is not a cap on what it decodes to

An image file says how big it is in its header, and a decoder allocates that much before it draws anything. A PNG of
zeros deflates about a thousand to one, so a file well under a 4 MB cap can declare 23,000 x 23,000 pixels: about 2 GB
to decode, and WebView2 would decode it again each time the tile is painted. The size worth capping is the declared
one (PNG's IHDR, JPEG's first frame header, WebP's VP8X, VP8L or VP8 header), read before the bytes are kept, and a
file whose size cannot be read is refused.
**Why it came up**: M6h's cover art (`stores/art.py`, PR #62), read from Steam's cache, which any local account can
write. The first version capped only the file size; a review traced the decode in Blink's image decoder.
**Takeaway**: for untrusted media, bound the declared dimensions as well as the bytes, from the header, before
keeping the file.

### Check a hand-written file parser against the platform's own reader of the same bytes

When you parse a format yourself and also build its test files yourself, one misreading of the spec can sit in both,
and every test agrees with it. Windows can read the same files independently: `LoadLibraryExW` as a data file,
`FindResourceW` and `LoadResource` for a resource's bytes, `VerQueryValueW` for the version strings,
`LookupIconIdFromDirectoryEx` for the icon Windows would pick, and `CreateIconFromResourceEx` to prove an image is
one Windows can show. Comparing the parser's answers with those, on the made-up files and on a real program, checks
the parser and the test files' builder at once.
**Why it came up**: M6i's Add a game reads a picked program's name and icon from its PE resources in Python
(`stores/exe.py`), so Windows never loads the program, and `tests/pe_build.py` makes the programs its tests read.
`tests/test_stores_exe.py` has Windows read the same files, and this Python's own `python.exe`.
**Takeaway**: give a hand-rolled parser, and the fixtures you built for it, an independent reader of the same bytes:
the platform's own API.

### A window cut from a recording keeps the recording's judgement of what it cuts
Judging an item again on the remnant a window's edge leaves gives another answer at that edge: the remnant is
shorter and has lost the context that decided it (the neighbour it bridged to, the reading that ruled it out).
**Why it came up**: PR #65. A measured part cut at 14 s inside a cover shown in bursts judged the bursts' short runs
again on what was left and named a 312 ms stutter the whole recording left out as time behind another window; the
reverse, a run the whole recording judged because of a reading the cut dropped, read as time behind. The part's
frame-less ends had the same flaw, which only the review found after the rows were fixed.
**Takeaway**: classify once over the whole recording, carry the result by row and for the gaps between rows, and cut
that; never classify the remnant again.

### A baseline drawn where the event can never be seen is a selection bias
A "usual level" taken over time in which the event being tested could not have been observed compares the events
with a population they could never belong to.
**Why it came up**: PR #65. The lift test's quiet baseline counted the seconds a game spent behind another window,
where no stutter can be found. A game that slowed itself to 3 % of a CPU there read six stutters in front, at its
usual 25 %, as its own CPU work, "(normally 3%)", lift 13.5.
**Takeaway**: draw the baseline from the same time the events could have come from; where too little is left, say so
("too little quiet time") rather than fall back to the time that was left out.

### A measurement's own procedure can disturb what it measures at the window's edge
When starting a measurement takes an action that touches the subject, the first moments of the window measure that
action, not the subject.
**Why it came up**: PR #67. A settings sweep run starts with Enter in the sweep's own window, then a key in the game.
A game coming back to the front can show nothing new for a second or two (exclusive fullscreen most), and a key
pressed then put that freeze in the window: counted, it halved a run's 1 % low and would have scored fullscreen as
slower. The owner chose to keep such a run out and tell the player to wait a moment.
**Takeaway**: find what the procedure itself does at the window's edges; keep a run that caught it out, with a reason
the person can act on, rather than count it or drop it silently.

### "Move to the Recycle Bin" deletes for good when the path is not a full one

Windows' `SHFileOperationW` sends what it deletes to the Recycle Bin only with `FOF_ALLOWUNDO` and a fully qualified
path: Microsoft's page on `SHFILEOPSTRUCTW` says a name without one is deleted permanently, flag or no flag. The same
call also expands `*` and `?` in the name, fails on a `\\?\` path, and can return 0 for an operation that was
cancelled, so its `fAnyOperationsAborted` must be read too. A folder too large for the Recycle Bin, or on a drive
with none, is deleted for good rather than recycled: `FOF_WANTNUKEWARNING` has Windows warn first, and shellapi.h's
own comments say it partially overrides `FOF_NOCONFIRMATION` and that the progress and error flags still let it show.
**Why it came up**: M6j's Delete moves recordings to the Recycle Bin (`winapi/recycle.py`). The app's home can be
named by a relative path (`LAGDOCTOR_HOME`), so the app hands over `os.path.abspath` of each folder, and the module
refuses anything but a drive letter's full path, with no wildcard and no `.` or `..` part, before Windows is called.
**Takeaway**: before relying on an undoable delete, read what the API does with a path that is not a full one, and
refuse such paths yourself.

### A fix checked against the old code over random inputs: the difference must be exactly the defect

A unit test pins the shapes someone thought of. A differential check runs the old and the new code over many random
inputs and asserts the new result is the old one with exactly the defect taken out, nothing more and nothing less.
**Why it came up**: the report's time behind another window counted a frozen screen as well (it was judged as a
stall too). The known shape was a game that drew nothing while covered; reading `frames._row_spans` found two more,
one where a shown burst joined two runs and put the freeze on a row inside the run, where the code never looked. A
seeded run over 1,500 random covers asserted that the new spans equal the old ones less every frozen screen, and
that none overlaps one: all held, and 469 of them changed, so the bug was common rather than a corner case.
**Takeaway**: when a fix removes something, compute what should be removed independently and assert over random
inputs that old minus new is exactly that; the share that changed tells you how often the bug struck.

### Confirm exactly what was shown: keep the plan, hand out a token

A two-step action in a user interface ("show what will change, then do it") must not work the change out again on
the confirming click: the app keeps the plan it showed, read at that moment, under a one-shot token; the page sends
back only the token; and the confirm applies exactly that plan, with the action's own "has it moved since?" check
refusing when the world changed in between.
**Why it came up**: M7's Apply in lag-doctor's window. The page is untrusted territory, so it names neither the fix
nor its params. A newer plan or a second click with the same token each finds the token gone or replaced, and a setting changed by hand in between is refused by the fix's own stale check (`fixes/base.apply`).
**Takeaway**: for show-then-do, have the confirm carry a server-side token for what was shown, used once, never the
values themselves.

### A value a controller holds at a limit never settles: gate a warm-up on time, not on its spread

A thermal limit is a control loop: the GPU's firmware lowers and raises the clock to hold a temperature, so at the
limit the clock keeps swinging (780 to 1,000 MHz here, at a flat 86-87 °C) instead of settling to one value. A rule
that waits for the clock to stop moving waits for good.
**Why it came up**: the settings sweep kept out a run whose clock's 90th percentile passed 1.15 times its 10th, meant
to catch a GPU still heating up. Replaying the sweep's own `window_metrics` and `problems` over the owner's recordings
before their first sweep showed it would have kept out 53 of 55 settled minutes. A fitted fall of the clock did little
better, and any rule on the clock also leans on the setting tried, since a lighter one can run the clock faster. The
fix (PR #69) counts time with the game in front before the press, and tells the player a wait 30 s past the one it
checks.
**Takeaway**: judge "warmed up" by time spent under the load, which the thing compared cannot move, and record the
swinging value instead of gating on it; replay any acceptance rule over real data before a person spends time on it.

### A service's security, declared in the installer, is checked from the running service

An installer can declare how a Windows service runs (its account, its privileges, its service SID, who may start it),
but what matters is the token and descriptor the service actually gets, and the installer's own documentation may not
say when its settings take effect. Read them back where they bite: the SCM's configuration, the running service's own
token, and a real caller with the rights you granted.
**Why it came up**: Stage 4's MSI declares the capture service's trimmed privileges and unrestricted SID through Windows
Installer's MsiServiceConfig table, whose page says such a change "takes effect the next time the system is started",
and WiX warns that the element may "not work as expected". CI's install check read the running service's token right
after the install: one privilege, its own unrestricted SID, at the first start, with no reboot. A throwaway standard
account then started the service and recorded through it, and a build with the start right taken out failed exactly
there (research note, section 13). The same readback on the owner's Windows 11 Home matched.
**Takeaway**: verify a service's least-privilege setup from the outside it faces (its live token, a standard caller,
its folder's DACL), and prove the check with one sabotaged build, rather than trusting the installer's tables or docs.

### A named object's existence is a lock only while no one else can open the name
A Windows named mutex can lock two ways: by existing (create it, keep the handle; "already exists" means held) or by
being owned (a thread waits on it and holds it until it lets go). An object lives as long as any handle to it is
open, by anyone, so existence locks only where no other account can open the name. Ownership survives that: a handle
someone else keeps open locks nothing, and a holder that dies leaves the mutex abandoned, which the next waiter takes.
Ownership belongs to a thread, so the lock needs a thread that lives as long as the hold.
**Why it came up**: the capture lock (`Local\lag-doctor-capture`) locks by existence, which is safe inside one
Windows session. The trace lock that keeps the capture service and elevated recordings in other sessions apart had to
live in `Global\`, which every account can open. Drafted the same way, any standard account could have opened the
name, kept the handle, and made every later recording read as busy. A check of Microsoft's pages before building
caught it ("The mutex object is destroyed when its last handle has been closed"). `capture/tracelock.py` holds the
mutex on a thread of its own, lets other accounts read its owner and state but never wait on it, and trusts it only
when its owner is one a standard account cannot set.
**Takeaway**: when a lock's name moves to a namespace others share, lock by ownership, deny everyone else the right
to take it, and trust it by an owner they cannot set.

### A security descriptor read back as SDDL names well-known accounts by alias
Windows writes a descriptor back in SDDL with two-letter aliases for well-known SIDs wherever it has one: SY, BA, WD,
and also an account's own SID when that account is the machine's built-in Administrator (LA). Code that builds an
expected descriptor from raw S-1- strings and compares text then fails only on the machines where an alias applies.
**Why it came up**: the trace lock's DACL test passed on the laptop and failed on GitHub's runner (PR #75): the
runner's tests run as the local Administrator, so the ACE for the test's own account came back as LA, not as the
S-1-5-21-...-500 the test expected. `tests/test_tracelock.py` now turns every ACE's SID into its S-1- form
(ConvertStringSidToSid, then ConvertSidToStringSid) before comparing.
**Takeaway**: compare SIDs read from SDDL in their S-1- form, never as text, and expect the alias set to depend on the
account the test runs as.

### Release the bytes the checks ran on, and let a draft hold the tag until a person publishes
A release built again is a file no test ever installed, and builds differ: two MSIs CI built a few commits apart,
with `lagdoctor/` unchanged between them, were both 12,378,112 bytes and had different SHA-256s. Promote the artifact
the checks ran on instead, and judge it against the repository's files at that artifact's own commit, not the
checkout. On GitHub a draft release is seen only by those who may push, and it gets its tag only
when it is published: the draft's page is `releases/tag/untagged-<hash>` until then. No current GitHub page states
that, so the readback checked it live.
**Why it came up**: Stage 5's preview (PR #77). `release.yml` takes the `lag-doctor-msi` artifact of main's newest CI
run, which built, installed and uninstalled it, and makes a draft at that run's commit; on 2026-11-26 the first one,
v0.1.0, read back with no `v0.1.0` tag. `gh release create --draft` does not delete its draft when an upload fails
(cli/cli's create.go cleans up only the draft it makes for a non-draft release), so the script does: only while the
release is still the tag's one draft at that commit, and never a tag, since its owner may have published it meanwhile.
**Takeaway**: ship the artifact your checks ran on, made private until a person publishes it; clean up a half-made
one only after reading again that it is still yours.

### A name the system hands out by position is no identity to keep
Windows names displays `\\.\DISPLAY1`, `DISPLAY2` and on in the order it lists them, so a dock, another screen or a
driver update gives a name to another monitor; the monitor's device interface path (`monitorDevicePath`) stays with
one monitor on one port. Data kept for later must hold the lasting identity and look up the current name when it acts.
**Why it came up**: applying a fix from an older recording in lag-doctor's window (M7b). Its refresh-rate offer named
the screen only by its display name, which may belong to another monitor by then. Reports now name the monitor by
its path, the fix follows that monitor to the name it has now (for the change and its undo), and an older offer
without one is applied from the last recording only.
**Takeaway**: store what a thing is (a stable id), not where the system put it (a slot, an index), and resolve the
slot when you act.

### A burst's chance of meeting a moment grows with the moment's length
When you test whether a signal moves at the lag moments more often than chance, the chance is how often a window as
long as the moment catches a move in quiet time, not how often one second does: a longer window holds more seconds,
each a chance to meet a burst. With a bursty signal that difference decides the verdict.
**Why it came up**: naming what the game's memory did at the stalls that read "the game waited on itself" (PR #81).
Its page faults burst in about 15 % of quiet seconds, so a review's simulation passed pure coincidence in 12 of 15
tries once 25 s stalls had their chance taken at the longest length the short quiet stretches reached. Stalls too long
for the quiet time to judge are now left out, never judged shorter.
**Takeaway**: compare an event's hit rate with quiet windows of the event's own length, and when quiet time cannot
supply that length, say "can't tell" instead of borrowing a shorter one.

### Ask a device for its own record instead of matching records to it
A GPU's driver version and date sit in its display class key (`\Control\Class\{4d36e968-...}\0000`), but nothing
there names the adapter as DXGI lists it, so picking the subkey by description or vendor id guesses: twin GPUs
share both, and a removed card's key stays behind.
`D3DKMTQueryAdapterInfo` with `KMTQAITYPE_QUERYREGISTRY` (48) and the adapter key reads that adapter's own key by its
LUID, unelevated, with nothing to match.
**Why it came up**: recording each GPU's driver for "what changed since it ran well" (PR #84). Both GPUs of this
hybrid laptop answered through their LUIDs, and the test reads the layout of `D3DDDI_QUERYREGISTRY_INFO` back from
the SDK's headers.
**Takeaway**: when an API will hand you the record for the object you already hold, take it; matching records to
the object by a name it shows is a guess.

### A checkout's commit can be read without running git
HEAD holds `ref: refs/heads/<branch>` or a bare commit. A ref is a loose file under `.git`, else a line of
`packed-refs`; a worktree's `.git` is a file (`gitdir: <path>`) whose folder holds its own HEAD and a `commondir`
pointing at the shared one. A loose ref that exists decides, as git reads it: one holding no commit names none, never
the packed copy it replaced.
**Why it came up**: naming lag-doctor's own build when it runs from a checkout (PR #85), from code that may start no
process. A review found an empty loose ref falling through to a stale packed one, and a NUL in a `gitdir:` line
crashing every command, since `open()` raises ValueError, not OSError, on such a path.
**Takeaway**: read the files in git's own order, bound each read, refuse a ref holding `..`, and treat anything of
another shape as "no commit".

### Probe with the rights the action needs
A check that asks whether something exists can pass while the action it stands for fails. Ask with the action's own
rights instead, and read the state that action depends on: `OpenServiceW` checks the access it is asked for and does
nothing else.
**Why it came up**: the app's readiness strip (PR #86). It first asked the SCM only for the capture service's status,
so a service an administrator had disabled, or one this account may not start, would still have read "with no
prompt" while every recording raised the UAC prompt. `winapi/service.startable` opens it with the rights a start
needs, reads its start type, and starts nothing.
**Takeaway**: a "can I do X" check opens with X's rights and reads X's preconditions; "does it exist" answers another
question.

### Judder is arithmetic: the refresh must be a whole multiple of the frame rate
A fixed-refresh screen shows a frame only on its beat, so a frame stays up a whole number of refreshes. 60 FPS on a
144 Hz screen is 2.4 refreshes a frame, so two frames in five stay one refresh longer (14 ms, then 21 ms): steady FPS
that still looks jerky. At 120 Hz each frame takes exactly two refreshes.
**Why it came up**: PR #87. The owner's 144 Hz recordings held 40-44 % of their frames three refreshes, the 40 % the
arithmetic predicts, and at 120 Hz 95 % held two. The owner saw the difference, and `vsync_judder` now offers the
rate the game's frame rate divides. A review then caught the inverse mistake: a rate seen under VSync can be VSync's
rounding (a GPU that could make 45 FPS shown at 30 on a 60 Hz screen), so the check of whether a faster refresh helps
uses the game's own ceiling, not the rate on screen.
**Takeaway**: for smooth motion pick a refresh the frame rate divides (120 Hz for 60 FPS), never one just above it;
60 Hz divides 60 FPS too, but every late frame then waits a whole 17 ms.

### A switch is not the state: measure what the setting is meant to stop
A setting records what someone asked for, not what is running. A recording started before the switch went off can go
on, and a setting left unset can mean either. Where the work leaves a trace you can read, read the trace.
**Why it came up**: PR #88. Game Bar's "Record what happened" was turned off mid-game; its registry value read 0 at
once, but Game Bar's service kept the GPU's video encoder busy (10-27 %) until the game closed. The check now reads the
encoder (GPU engine counters, per process, named through the service list), and the setting only adds to that.
**Takeaway**: to know whether something is running, read its effect (a counter, a process, traffic); use the setting
for advice and as a fallback where the effect cannot be read.

### At a limit, the share of time limited saturates: compare how deep, not how often
Once a part sits at its limit nearly all the time, "how much of the time was it limited" reads close to 100 % on a
good run and a bad one alike. What still moves is how far the limit pulled it down.
**Why it came up**: PR #89. Two recordings of the same game at the same settings ran 59 and 48 FPS. Heat held the
laptop's GPU down 95 % and 97 % of the time, almost no difference. Its clock was 990 MHz in one and 780 MHz in the
other, from the first second: a cooling pad had been under the laptop for the faster run only. Results now names the
clock beside the heat share.
**Takeaway**: when a limiter is on most of the time, compare its depth (the clock, the queue length, the throttled
rate), not its duty cycle.

### A VPN may let DNS reach only its own servers
To stop DNS queries leaking outside the tunnel, a VPN client can drop or refuse DNS to any server but its own. On
Windows a refused TCP connection then fails with WinError 10013, and a UDP query just times out. The VPN's own servers
are the ones Windows lists for the tunnel's interface (GetAdaptersAddresses' DNS server list).
**Why it came up**: PR #90. With a VPN connected, the network tracker's self-test got no answer from 1.1.1.1, and
none from the router either, so the address layout stayed unverified and an offline game could not be proven offline.
The two DNS servers on the tunnel answered both queries, so the self-test now falls back to the servers listed for
the interface on the route toward 1.1.1.1.
**Takeaway**: a check that needs a DNS reply should fall back to the resolvers Windows lists for the outgoing
interface, never assume a public resolver is reachable.

### A made-up id table must not share its numbers with the real process
A test that builds a fake world of ids (process ids, ports) but lets the code compare one of them with a real id,
such as its own `os.getpid()`, fails at random: the operating system hands out the real id, and now and then it lands
on one of the made-up ones.
**Why it came up**: PR #91. The priority fix's tests made up PIDs 1000 to 3008 while the fix compared with the real
`os.getpid()` for "lag-doctor itself". A CI runner gave pytest 2000, the made-up background program's number, and 20
tests failed. The folder-wait tests had met the same collision on 2026-11-17. Swapping only `priority.py`'s own `os`
for one whose `getpid()` returns 2000 reproduced it on every run, without changing the id anything else saw.
**Takeaway**: give the code a seam for its own id, set it in fake worlds to a number no real allocator gives (a Windows
PID that is not a multiple of 4), and reproduce such a flake by forcing the real id into the made-up range.

### Scale a threshold by what the user aims for, not by the hardware's ceiling
A bar set as a share of what the hardware can do (80 % of the screen's refresh rate) moves with the hardware, so the
faster the screen, the more ordinary results it calls bad: 180 FPS on a 240 Hz screen read as "Low frame rate", and so
did a steady 58 FPS on a 144 Hz one, though both players were getting what they aimed for.
**Why it came up**: PR #92. The low-frame-rate rule took 80 % of the refresh with no ceiling. The owner set the base
at 60 FPS, "it is more common for people have a monitor with high Hz rates but still target 60fps", so a steady rate
is now low under 48 FPS on any screen of 60 Hz or more. Replayed over the owner's own recordings, most ~60 FPS runs on a
144 Hz screen stopped leading with a low frame rate and led with the uneven pacing they actually had.
**Takeaway**: anchor a "too low" bar to the user's goal, and let the hardware lower the bar (a 50 Hz screen) but never
raise it past that goal; keep "is the hardware fully used?" as a separate finding.

### Absent hardware is not a failure, but it still has to be said
A source can be missing because its hardware does not exist (no thermal sensor, no NVIDIA GPU, no ASUS fan device) or
because reading it failed. Treating the first as a failure makes a working PC look broken; turning it into "fine" can
silently drop the only sign that something was never measured.
**Why it came up**: PR #92. A PC with no ACPI thermal zone made the system sampler "partial", which every report listed
as not measured. The fix marked it "ok" with a note, but the reports list only sources that are not ok, so the note
reached no one and the CPU-heat check still read "checked and fine" until a review caught it. Absence is now decided
from exact reasons only (an empty instance list or an unregistered counter set, an adapter list naming no NVIDIA GPU,
the fan reader's no-device answer), charts whose hardware cannot exist are left out, and each reason is said once in
Not measured.
**Takeaway**: decide absence only from an answer that proves it (a failed read proves nothing), and test the rendered
report for the sentence that says what was not measured, not the status object behind it.

### Two reads of a setting: compare only what each read could see
Reading a setting twice (when a recording starts and when it stops) tells whether it moved only for what both reads
could have shown. A read that failed, or that can never show the problem (passive cooling on battery is Windows' own
default there, and Windows reports a game's effective power mode, not the one the user set, while the game runs), says
nothing either way.
**Why it came up**: PR #93. The power settings were read only at the start, so a power mode switched in the first
minute still read as power saving for the whole recording. Comparing the two reads' problems naively made a failed
slider read clear a real problem, made the same plan count twice (judged by its settings at one read and by its name at
the other), and made a laptop unplugged mid-recording "lose" a passive-cooling problem it never stopped having. Two
review rounds found these. The comparison is now by setting, and a setting one read could not judge is left to the
other read's word.
**Takeaway**: before calling a value "changed" between two snapshots, ask for each one whether it could have shown
the value at all; group the readings that describe one setting, and let an unreadable side defer, never decide.

### Read another program's file with every share mode
On Windows, a file opened for reading without FILE_SHARE_DELETE cannot be replaced while it is open: the writer's
ReplaceFile (.NET's File.Replace) or MoveFileEx over it fails with a sharing violation. Python's built-in `open()`
leaves FILE_SHARE_DELETE out.
**Why it came up**: PR #94 reads G-Helper's settings file every quarter second while waiting for G-Helper to save a mode
change. G-Helper saves once, about 2 s after the change, by File.Replace with a backup, and does not try again when that
fails. A probe here showed ReplaceFile failing with error 32 while a builtin-`open()` reader held the file, and working
while a reader opened with every share mode held it (`winapi/sharedfile.open_shared`, CreateFileW and
`msvcrt.open_osfhandle`). The second review round found it from G-Helper's source.
**Takeaway**: when polling a file another program writes, open it with FILE_SHARE_READ | WRITE | DELETE, or the poll can
be the reason the write it waits for never lands.

### A hotkey another program holds is a safe channel for SendInput
SendInput delivers keys to whichever window has the keyboard, unless a program holds that combination as a global
hotkey: Windows then takes it before any window sees it. RegisterHotKey for the same combination tells which: it fails
with ERROR_HOTKEY_ALREADY_REGISTERED while another program holds it.
**Why it came up**: PR #94 switches G-Helper's mode by pressing G-Helper's own direct-mode hotkeys. Pressing a key that
nobody held would have typed Ctrl+Shift+Alt+F18 into the game or the store, so `winapi/modekeys.press` asks first and
sends nothing otherwise, and only on the user's own input desktop (not the sign-in screen's or a prompt's). A check run
before building found that a key sent without administrator rights reaches G-Helper running with them.
**Takeaway**: before injecting a key meant for one program, prove that program holds it (a registration that fails as
taken), send nothing otherwise, and treat "Windows took none of it" as nothing sent.

### Windows' Energy Meter counters give a chip's watts without administrator rights
Windows publishes Intel's RAPL energy meters as the PDH counter set "Energy Meter", one instance per power domain
(`RAPL_Package0_PKG` for the whole package, `PP0` for the cores, `PP1` for the built-in graphics, `DRAM`), each with
Power (milliwatts, averaged since the last read), Energy (picowatt-hours) and Time. An ordinary user can read them.
**Why it came up**: PR #95 records the processor package's watts beside the GPU's. A probe read them from an unelevated
shell, and Power / 1000 matched the watts derived from Energy within 0.06 W. `_Total` reads 0 W and its Energy sums the
domains, counting the cores twice (the package contains PP0 and PP1); DRAM read 0 on this laptop; and an explicit
instance that does not exist is added without an error and then reads nothing on every tick.
**Takeaway**: for a CPU's power on Windows, read `\Energy Meter(*)\Power` and sum the `_PKG` instances by name: never
`_Total`, never an explicit instance path, and a 0 is a meter that was not read.

### Resolve a vendor API's functions through an allow-list of ids
NVIDIA's NVAPI exports one function, `nvapi_QueryInterface`, which hands out any of several hundred functions by a 32-bit
id, many of which change settings. A reader that asks only for ids on a fixed list of reads, and refuses any other
before the lookup, cannot reach a write by accident; a scan of the code for the writes' names and ids catches one added
later.
**Why it came up**: PR #95 reads the game's NVIDIA driver profile (Max Frame Rate, Vertical sync and others) read only.
`winapi/nvapi.py` holds ten read ids taken from NVIDIA's own SDK headers at a pinned commit; its tests refuse a write id
before `nvapi_QueryInterface` is called, and fail if any module names a settings write by name, by its id in hex or
decimal, or through an alias of the module.
**Takeaway**: when a native API hands out functions by id, make the allow-list the only way to get one, and scan for the
forbidden ids as well as their names.

### Checked-hash bytecode cannot go stale, so a mutation tool can keep it
By default Python decides whether a `.pyc` still fits its source by the source's modification time (whole seconds)
and size. PEP 552's checked-hash `.pyc` stores a hash of the source instead, and the loader compares it with the file's
current bytes on every import, so it can never run in place of other text. pytest 9.2 writes its rewritten test modules
the same way. `PYTHONDONTWRITEBYTECODE=1` stops the writing, not the reading, so every new process compiles everything
again unless the bytecode already exists.
**Why it came up**: `scripts/redfirst.py` deleted every `__pycache__` after each run. A mutation that keeps a line's
length (`==` to `!=`), written and restored within the same second, could otherwise run from the other text's
bytecode. That made each of a mutation's two pytest runs compile the code and rewrite the test modules again: about
1.8 s of a one-test run of `tests/test_analysis_rules.py`, of which the test was 0.1 s. PR #96 compiles the copy to
checked-hash bytecode once, runs one collection with writing on so pytest keeps its rewritten tests, and after each run
deletes only bytecode that is not checked-hash. The same run took 0.8 s.
**Takeaway**: when a tool rewrites source files in place and runs Python many times, keep checked-hash bytecode
(`py_compile` with `PycInvalidationMode.CHECKED_HASH`) and delete only the time-stamped kind, instead of deleting all
bytecode.

### A store's desktop icon is a link with no room for a second program
Steam's and Epic's desktop icons are Internet shortcuts (`.url`): a store link (`steam://rungameid/<appid>`) and an
icon, with no arguments, which Explorer hands straight to the store. Nothing can be attached to one. The way to start a
game through another program is a second icon of that program's own, a shell link (`.lnk`), which carries a target,
arguments, a working folder, an icon and an AppUserModel ID.
**Why it came up**: the owner asked whether lag-doctor could be attached to the games' desktop icons. Rewriting the
stores' icons would replace their files (a reinstall writes them back, uninstalling lag-doctor breaks them, and
security tools flag a program that rewrites another's shortcut). Steam's `%command%` launch option would make
lag-doctor start the game itself, and Image File Execution Options would make it the game's debugger. So Make a
desktop icon writes `<game> (lag-doctor).lnk` beside the store's (PR #97).
**Takeaway**: to start something through your program, give it an icon of its own and leave the original alone. Point
the icon's picture only at a local file: Explorer reads it each time it draws the desktop, and one on a share would be
fetched over the network.

### A second start hands its work to the running window through WM_COPYDATA
A single-instance app (a named mutex) cannot simply exit on a second start that carries work. It finds the first
instance's window by its class and sends WM_COPYDATA, whose bytes Windows copies into the receiving process for the
length of the message. The receiver takes them as untrusted input:
- it checks an agreed number and the exact length before reading;
- it parses strictly and acts through the same checks as any other request;
- nothing raises out of the window procedure;
- it keeps the work until its UI can show the outcome.

Windows' UIPI keeps most messages from lower-integrity programs (a browser's sandbox) unless the receiver lets them
through with ChangeWindowMessageFilterEx, which it should not.
**Why it came up**: a game's desktop icon runs `lagdoctor app --play <game id>`. With lag-doctor's window already
open, a second start used to bring it forward and drop the game. Now `main.hand_over` sends the id,
`window.take_hand_over` checks it, and the App keeps it until the page says ready. PR #97's reviews found the cases a
first version missed: a page loading again after its own crash, a view hidden during a recording, and a click while a
recording runs.
**Takeaway**: hand a second start's work over by WM_COPYDATA with a fixed number and length, check it as any request,
and hold it until the receiver can act on it and say what happened.

### A hidden window can still take the foreground
Whether a window is shown and whether it is active are separate. `SetWindowPos` activates the window it moves unless
it carries `SWP_NOACTIVATE`, and that holds for a hidden window too: activated, it becomes the foreground window and
gets the keyboard, though nothing of it is on screen. So making a window hidden, or moving it off every monitor,
does not keep it out of the user's way. Every call that can activate it must say not to: `SWP_NOACTIVATE`,
`SW_SHOWNOACTIVATE`, no `SetForegroundWindow`. That includes the calls a library makes for you. The user can activate
it too: an off-screen window still has its taskbar button, and a click on it gives the invisible window the keyboard.
`WS_EX_NOACTIVATE` takes the button away and keeps clicks from activating it.
**Why it came up**: the owner asked for test windows out of the way (2026-12-08). With LagLab's window made hidden and
shown off-screen without activating, a watcher of the foreground still saw each LagLab start take it twice from the
window in front: pyglet 2.1.19 makes every window, its hidden shadow window too, with a `SetWindowPos` that
leaves out `SWP_NOACTIVATE`. LagLab now makes them inside `out_of_sight.quiet`, which adds the flag to pyglet's calls.
**Takeaway**: to keep a window from taking the focus, find every call that can activate it, a library's included, give
it `WS_EX_NOACTIVATE` against the user's clicks, and prove the outcome with an outside watcher of the foreground, never
with the window's own flags.

### Reading a PC's setup needs no administrator rights; only tracing it does
What a PC runs with can be read as an ordinary user: Windows' build and update, the BIOS, each GPU's driver, the
settings in the registry, NVIDIA's driver settings (NVAPI, read only) and its driver number (NVML), the power plan and
mode, and the displays' refresh rates. What needs administrator rights is watching events as they happen: ETW sessions
such as PresentMon's frame timing and the kernel's network events.
**Why it came up**: the owner wanted the PC's setup kept without recording a game, to check what changed when the frame
rate drops. Read alone, lag-doctor's record of the setup took 0.3 to 0.6 s from an unelevated shell, with no section
failing. So a setup save (`watch --setup-only`, PR #100) runs the recorder's front half (the store link, Play in's
switch, the wait for the game) and then reads that record, with no UAC prompt, capture service, ETW session or trace
lock.
**Takeaway**: before building a feature on the elevated path, time the read it needs as an ordinary user. Reading
state rarely needs rights; tracing events does.

### Moving a test's assertions orphans the mutations that name the test
A red-first mutation is paired with the tests it names, not with the assertions inside them. Move a test's assertions
into another test and every mutation that names the first one still runs it, but that test no longer asserts what the
mutation breaks, so the mutation survives. An anchor check, which reads the sabotaged code, cannot see it.
**Why it came up**: PR #100's first review fixes put a new window test in the middle of the add-a-game test, and its
last seven assertions (the Library's new game, Remove's first and second click) went with the new test.
`add_game.json`'s "Remove at the first click" still named the add-a-game test. The second review read the diff of the
test file against the specs and found it before the gate ran.
**Takeaway**: when a change moves assertions between tests, grep the mutation specs for the old test's name, and point
each mutation at the test that now asserts what it breaks, or move the assertions back.
