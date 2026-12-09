# lag-doctor design

lag-doctor watches a running PC game from outside its process, works out why it lags, and fixes what
can be fixed safely. This document is the contract the modules are built against. Exact Windows names
(counter paths, CSV columns, struct offsets, event layouts, registry values) live in the fact-checked
research notes, cited below as `PM` (`docs/research/presentmon.md`), `WT` (`windows-telemetry.md`),
`LC` (`lag-causes.md`) and `NE` (`network-and-etw.md`) with their section numbers. Each note ends with a
verification log; trust a note's *Corrected* entries over its body.

## Principles

1. **Never touch the game.** No DLL injection, no hooks, no memory reads, no handles to the game process.
   Everything comes from OS telemetry: ETW (via PresentMon and our own Kernel-Network session),
   performance counters (PDH), the system-wide `NtQuerySystemInformation` snapshot, NVML. Nothing is
   injected or hooked for anti-cheat to object to, though no tool can promise what a given anti-cheat accepts.
   - **The one exception is PresentMon itself**: its child process opens the game with
     `PROCESS_QUERY_LIMITED_INFORMATION` (the access Task Manager uses) and holds it until the game exits
     (PM 8.1). lag-doctor's own process never opens the game.
   - **No psutil, no handles.** PIDs, names, paths, CPU, threads, I/O and parent PIDs come from
     `winapi/ntquery.py`, which opens no process; `OpenProcess` exists only in `winapi/process.py`.
     `tests/test_no_handles.py` enforces this. `lagdoctor/` does not use psutil at all (principle 5); the tests
     still read it as an independent readout, and there its trap stands: `psutil.Process(pid)` (the
     constructor itself), all its methods, `psutil.process_iter()` and `psutil.pid_exists()` open the process
     (WT 9.4), and only `psutil.pids()` does not.
   - **Play starts nothing itself.** A game starts only through its store's link, which Explorer opens
     (`winapi/launch.py`), so neither the store client nor the game is ever lag-doctor's child. Every other place that
     starts a program is listed by file and function in `tests/test_no_handles.py` (`SPAWN_ALLOWED`), which fails on
     a new one until it is listed on purpose. The place listed is where the program starts: a starter kept under
     another name is followed to each use, a spawning module passed around counts, and lag-doctor's own launchers
     (`open_through_explorer`, `launch_elevated`, PresentMon's `spawn`) count as starters. The app's opener
     (`app.main.open_local`) opens only lag-doctor's own existing files and folders, never a link, so no page request
     can open a store link inside lag-doctor's process.
   - **The only keys lag-doctor sends are G-Helper's mode keys** (`winapi/modekeys.py`: Ctrl+Shift+Alt with F16 to
     F20, which no keyboard has), for a game's Play in setting (The app, Play in), and only while a program holds the
     key, so none reaches the window in front. It never sets the laptop's own mode (`winapi/atkacpi.py` only reads).
2. **Evidence or silence.** Every finding carries the numbers behind it. A source that did not run is
   reported as *not measured*, never as *fine*; a cause that was checked and ruled out is listed as
   *checked and fine* with what was measured.
3. **Fixes are opt-in, reversible and journaled.** The original value is written to the journal before
   anything changes; the change is verified by reading the effective state back through an independent
   path; `undo` restores from the journal, never from an assumed default.
4. **Least privilege.** Only frame timing and the ETW network flows need ETW rights. Everything else runs
   as a normal user, fixes never need elevation, and the tool says plainly what it cannot see.
5. **Standard library only, as the installed runtime has it.** The installer ships python.org's embeddable
   runtime, which holds no package beyond the standard library and leaves part of that out (tkinter and Tcl/Tk,
   IDLE, turtle, venv, ensurepip and the tests), and Smart App Control, which blocks unknown unsigned code, would
   block psutil's unsigned native module (`docs/research/install-and-rights.md`, sections 5 and 10). So `lagdoctor/`
   imports only itself and the modules that runtime imports, by its own answer (`scripts/runtime_modules.json`), and
   reads Windows through `winapi/` (ctypes); `tests/test_stdlib_only.py` enforces it.

## Data flow

```
                  ┌─────────────────────────── capture session (capture/session.py) ───────────────────────────┐
 capture/target ─►│ frames   : PresentMon 2.6.0 child, CSV on a pipe ──► F columns (all swap chains)            │
  (pid, exe,      │ system   : 4 Hz sampler (one PDH query + NtQuerySystemInformation) ──► S columns, others   │
   window,        │ gpu      : NVML, 1 Hz, only when the game renders on the NVIDIA GPU ──► G columns          │
   adapter)       │ fans     : ASUS laptops' fan speeds, 1 Hz, read only (ATKACPI DSTS) ──► C columns          │
                  │ network  : ICMP rounds at 2 Hz + Wi-Fi + NIC counters ──► N columns, lost probes, scans   │
                  │ net_flows: ETW Microsoft-Windows-Kernel-Network (when allowed) ──► server flow, gaps        │
                  │ marks    : global hotkey "it lagged now" ──► marks                                          │
                  └─────────────────────────────────────────────────────────────────────────────────────────────┘
 capture/inventory ─ static snapshot at start (hardware, adapters, displays, power, settings, game file) ─┐
                     and the power settings once more as the recording stops (inventory power_end)        │
                                                                                                           ▼
                                                                              Capture (.ldcap.json.gz, model.py)
                                                                                                           │
 analysis/frames    ──► main swap chain, frame stats, bound verdict (GPU / CPU / VSync / cap / waiting)   │
 analysis/events    ──► lag events (stutters, FPS drops, pacing, ping spikes, loss, server gaps, marks)  │
 analysis/attribute ──► per-event causes from the aligned system/gpu/network samples (lift test)         │
 analysis/rules     ──► session findings (wrong GPU, limits, throttling, settings, network ...)          │
 analysis/diagnose  ──► Diagnosis: ranked findings, lag type, headline, stats, cleared, unchecked     ◄┘
          ├─► report/console (terminal summary)     ├─► report/html (one self-contained page, inline SVG)
          └─► fixes/catalog (apply with consent ─ journal ─ verify ─ undo)
```

## Privileges and elevation

| Needs | Works unelevated | Needs ETW rights |
|---|---|---|
| Capture | system sampler, NVML, pings, Wi-Fi, inventory (NVIDIA's driver settings too: measured unelevated, 2026-12-03), hotkey | PresentMon frame timing: an elevated token or membership of Performance Log Users (exit 6 "access denied" otherwise, PM 6.2); ETW network flows: an elevated token only (E1) |
| Fixes | everything in the catalogue (HKCU, power scheme, display mode, priority of the user's own processes) | nothing: fixes never run elevated |

- E1 (`scripts/etw_access.py`, measured 2026-11-06 on build 26200; `docs/research/install-and-rights.md`):
  Microsoft-Windows-Kernel-Network and Kernel-Process have descriptors of their own that let only SYSTEM,
  LocalService and Administrators enable them. Every other provider PresentMon needs falls under the default
  descriptor, which Performance Log Users may use. So a member records frame timing unelevated (without process
  start and stop events, which PresentMon tolerates losing) but not the game-server tracker.
- E3 (2026-11-07, on a GitHub runner; research note section 8): a real LocalService token with its privileges
  trimmed to SeChangeNotifyPrivilege enables every provider and runs the tracker and PresentMon; with a restricted
  service SID it can start no session at all. The capture service (`docs/INSTALLER-PLAN.md`) is built on that.

- `winapi/elevation.can_trace()` = `CheckTokenMembership(Administrators S-1-5-32-544)` OR
  `CheckTokenMembership(Performance Log Users S-1-5-32-559)`; both count enabled SIDs only, so a UAC-filtered
  admin token answers False (PM 6.3, verify log).
- `lagdoctor watch` without ETW rights asks: start the relay (one UAC prompt), or continue without frame
  timing (frames reported *not measured*). `--elevate` / `--no-elevate` answer it up front. A member of
  Performance Log Users is not asked (frame timing works unelevated), but an explicit `--elevate` still elevates
  them, for the game-server tracker; a member who declines records frame timing here. An administrator window is
  never elevated again. Without rights, the tracker's not-measured reason names what helps: `--elevate`, and for a
  member, that the group cannot start it (`netflows._refused_why`).
- The recording stays in the user's own window: the live line, Ctrl+C, the inventory, the samplers, the save,
  the analysis and the fixes all run there, in the user's account. Only PresentMon and the Kernel-Network session
  run in the relay (next section), with administrator rights; their data comes back over a locked pipe. So an
  administrator approving the prompt for a standard user changes only who runs those two: the inventory, the Steam
  log and the capture file are the user's.
- The relay runs as `pythonw -B -E -s -m lagdoctor.relay`: no console window, no bytecode written (it writes no
  file at all), and the user's PYTHON* variables and user site-packages left out. From a checkout it still runs
  the checkout's own code, which the user can write: UAC shows the signed Python launcher, not the code it runs,
  and is not a security boundary for same-user code. Installed by the MSI (Stage 3), its interpreter is the
  bundled runtime's `pythonw.exe`, whose `._pth` gives `sys.path` its own ZIP and folder only, so the relay runs
  only code under Program Files, which only an administrator can change. The capture service (Stage 4) takes the
  prompt away too (DECISIONS 2026-11-06, `docs/INSTALLER-PLAN.md`).
- One recording at a time: the window that records holds the named mutex `Local\lag-doctor-capture`
  (`session.CaptureLock`) for the whole recording, the relay's part included; a second `watch` refuses before
  starting PresentMon or any ETW session.
- One trace on the whole PC: PresentMon's session and the network trace's have fixed names, and starting either stops
  a running one of that name (so an orphan a crash left is replaced), in any Windows session. So whatever starts them
  itself (the elevated relay, the capture service for each caller, an elevated `watch` recording in its own window)
  holds the machine-wide trace lock `Global\lag-doctor-trace` (`capture/tracelock.py`) from before the first starts
  until both have stopped. The lock is a mutex's ownership, held by a thread of its own, never the name's existence (a
  handle anyone keeps open locks nothing; a holder that crashed leaves it abandoned, which reads free). It is created
  with an owner only a trusted token can set (SYSTEM, Administrators, the capture service's own SID) and a DACL that
  lets everyone else read its owner and state but never take it. Held by a trusted owner it is BUSY: `watch` refuses
  with exit 4 (the relay exits 8), before the capture service is asked and before the UAC prompt, both of which it
  checks first. A name something else holds is TAKEN: an elevated recording, approved at the prompt, goes on and says
  so once; the capture service, which records for any interactive account, refuses. An unelevated member of
  Performance Log Users may set no trusted owner, so it only checks the lock (DECISIONS 2026-11-25).
- `lagdoctor setup` explains the alternative: join Performance Log Users once (an admin command the user
  runs, then sign out and in), after which frame timing needs no prompt. The tool never changes group
  membership.
  - The printed `Add-LocalGroupMember` command names the account by its SID: it runs in an administrator's
    window, which may belong to another account. Only a well-formed SID goes in; without one the command
    names the account when the name is printable ASCII, else it holds a placeholder and says what to put
    there (`cli.say` prints other characters as `?`).
  - It prints one of four texts, picked by `elevation.trace_rights()`, so an account that already joined is
    never told to join again: `after_sign_in` (it joined after this sign-in began) asks for one sign-out;
    `filtered` (the group is in this token but not enabled, e.g. deny-only, which a sign-out does not change)
    says each recording asks for one UAC prompt.
  - The group covers frame timing only (E1, above): setup says so in the join steps, and tells a member
    (`now` without elevation) and a pending member (`after_sign_in`) that the game-server tracker still needs
    one UAC prompt, through `--elevate` (`cli.TRACKER_NOT_IN_GROUP`).
- **Frame timing is never silently dropped.** If PresentMon is missing or fails its check, `watch` stops before
  it looks for the game (exit 6) unless `--no-elevate` asked for a recording without it; a recording without
  frame timing says so before "Recording.", and when the relay's own check of PresentMon fails, nothing is recorded
  (exit 6). A 14-minute recording of a real game was once made with every frame missing and the reason only in the
  report afterwards.

### The relay (lagdoctor/relay/)

The recording's administrator part (LAUNCHER-PLAN M3, and Play's folder mode, M6), and the protocol of Stage 4's
capture service. `client.py` is the recorder's side, `server.py` the relay process, `protocol.py` the messages
(`protocol.VERSION` 2 since M6d, 3 since the capture service's `ask`).

- **What the prompt approves** is the whole command line (`client.relay_argv`): `--pipe` a fresh random name
  (`lagdoctor-relay-` and 32 hex digits), `--recorder pid:create_time` (the process running `watch`, never a venv
  launcher), `--sid` the recorder's account, the game, and `--frames --presentmon-exe X` (the PresentMon the recorder
  verified, a plain local drive path: never a share or a device path, which the relay would open with an
  administrator's credentials) and/or `--network`. The game is either `--game pid:create_time`, a game already
  running (M3), or for Play `--folder FORM` once per form of its install folder (`target.folder_forms`, worked out on
  the player's side before the prompt and written as `target.check_forms` gives them) with `--wait-s` how long the
  recorder will wait for the store to start it (at most `target.MAX_WAIT_S`): Play's prompt comes before the game
  exists. The relay parses it strictly (`server.parse_args`, also run by `relay_argv` before any prompt) and resolves
  no path in it. From the pipe it takes, for Play, up to `protocol.MAX_GAMES` `game` messages naming the process the
  recorder found (a proposal it judges itself, below), then `start` and `stop`, once each, and nothing after `stop`:
  no other PresentMon or ETW argument, and its queue of commands stays bounded.
- **Its checks, before any pipe exists**, on its own handle-free snapshot: the recorder is running as that exact
  process in the relay's Windows session, and with `--game` `target.accept_target` accepts the game: running as that
  exact process, in that session, the one approved (the recorder calls the same predicate before asking for the
  prompt, so they cannot drift); with `--folder` each form passes `target.check_forms` again. Then PresentMon must be
  on a fixed or removable drive (`storage.drive_type`) and pass `setup.verify` again.
- **Play's game** (`--folder`): the hello names no game, only the forms, and each `game` the recorder names is judged
  by `target.check_proposed` on the relay's own snapshots: the program's path, read by the relay itself
  (`ntquery.image_path`, no handle) between two snapshots that both list the process with its create time, so the
  path is that process's own; the process in the relay's session, started after the relay (`since`, its own create
  time), a program under one of the forms compared as Windows gave it (`resolve=False`: the relay reads no folder,
  so an 8.3 short name is refused with the reason), and none of lag-doctor's own processes (the recorder's tree and
  the relay's); the recorder must still be running at the end. The answer is `game` (it records that one) or
  `refused {why, retry}`, and the relay waits on: a later `game` takes the place of the one before, and `start`
  records the last one it accepted (with none, it stops with the reason). The recorder asks the same function with the
  same arguments first (`RelayLink.aim`, which raises `client.GameRefused`), so a game the relay would refuse is never
  sent. The reasons are cleaned to one line of printable text before they go.
- **How long it waits**: `START_WAIT_S` (300 s) from its hello for `start`, which the PC's details come before. With
  `--folder` it waits for a game it accepts until `--wait-s` plus `GAME_SLACK_S` (60 s; the recorder's wait ends that
  much before, `RelayLink.aim_by` less the slack, so the slack holds one round of the wait, the re-arm's hold and its
  last round, the recorder's own check with its tries and the relay's answer; a test holds it above their sum and
  below 120 s), then `START_WAIT_S` for `start`. `--wait-s` takes at most three decimals, as `relay_argv` writes it. In every wait it looks for the recorder on its snapshot once a second and
  ends when it is gone, even while its pipe lives on in another process. Stage 4's service will set its own, short,
  deadline for a client's first request.
- **Its pipe** (`winapi/pipe.py`): first instance only, remote clients refused, a DACL for the recorder's SID
  (`client_dacl`), a medium label, and Administrators as its owner (`O:BA`), which Windows refuses an unelevated
  token (error 1307, measured). It serves the first client whose pid and session (read from the pipe, no handle)
  are the recorder's, and lets anyone else go.
- **The recorder's checks** (`client.launch`): the server's pid is the pid of the process it launched (the
  process handle it holds since the launch keeps Windows from giving that number away), the pipe's owner is
  Administrators, and the relay's hello names that pid, what it runs and what the prompt approved: the game, or the
  folder's forms. For a folder it also reads, from its own snapshot, when the relay started (the game's `since`) and
  its own session, and fails closed without them. The link takes a game only until the relay's own deadline less one
  answer's time (`aim_by`); `start` without an accepted game, or a frames collector for another process than that
  game, tells the relay to stop and ends the link with the reason.
- **What leaves the relay**, after `start` (which carries only the capture clock's origin):
  - the game's frame rows, only the columns the recorder reads (`protocol.FRAME_COLUMNS`); its PresentMon runs as
    `PresentMonSource(..., forward=)`, which passes rows on and keeps none, and starts only if `accept_target` still
    accepts the game, as that exact process, on a fresh snapshot (the network trace's start takes a moment, and with
    `--game` minutes may have passed since the first check);
  - the Kernel-Network events of the game's processes and of the recorder (the tracker's DNS self-test), whole. The
    game's processes are its tree while it runs plus those seen before that still run as the same process, each
    in the recorder's session, from a snapshot once a second on a thread of its own (a slow reader cannot stretch
    it): a pid Windows gives to another program is dropped at once. A recorder whose pid names another process
    ends the recording;
  - for every other program, bytes received and sent as running totals, only for processes in the recorder's
    Windows session (DECISIONS 2026-11-08), the largest 64; bytes of programs gone before their session could be
    read, or in another session, are only counted;
  - statuses: PresentMon's (`frames`, final once its run is over), the ETW session's start result and health
    (`net`), with the relay's own counts (`health.relay`: events it did not decode, rows or events it could not
    pass on, bytes it kept back). An event of an unknown layout is only counted: whose it was cannot be read.
- **Stopping**: on `stop`, or when the recorder hangs up, the relay stops the network trace, then PresentMon, sends
  what is left and each final status, then `end`; the recorder lets it go as soon as the recording stops, before
  the save. Messages are one JSON object per pipe message of at most 64 KiB; each side checks every field
  (`protocol.from_relay`, `protocol.from_recorder`), and a message the protocol does not allow ends the link with
  the reason.
- **Exit codes of the relay**, read by the recorder when it ends before the pipe can say why
  (`protocol.EXIT_*`): 2 a command line lag-doctor does not build, 3 the game or the recorder not running as
  approved or in another session (also the recorder gone while the relay waited), 4 its pipe could not be made, 5
  the recorder did not connect within 30 s, name a game it accepted in time (Play) or start in time, 6 PresentMon
  failed its check, 7 the recorder broke the protocol, 8 another lag-doctor recording on this PC holds the
  machine-wide trace lock (above), 1 anything else. A refused game is no exit: the relay answers
  and waits on.
- **In the recorder**, `session.SessionOptions(relay=link)` makes the session's "frames" collector
  `client.RelayedFrames` (PresentMonSource fed from the pipe: the same storage, live frame rate and result, with
  `presentmon.relay` `{pid, rows_received, rows_refused}`) and hands the link to `FlowTracker(relay=)`, whose ETW
  session it stands in for (`client.RelayedEtwSession`). `tool_procs` holds the relay, and its whole process tree
  (its PresentMon) joins `target["tool_pids"]`. A link that breaks ends both collectors' data there, with the
  reason, and the rest of the recording goes on. The relay is asked to stop only by a collector that is stopping
  (a tracker that fails never ends frame timing), and the stop is announced to the tracker first
  (`netflows.expect_external_stop`), so the relay's consumer ending is never read as dying by itself. Network
  messages that come before the tracker has made its session (the frames may start the relay first) are kept for
  it, up to 50,000 events, and the rest counted (`health.early_dropped`).

### The capture service (lagdoctor/service/)

Stage 4 (`docs/INSTALLER-PLAN.md`): the relay core run as a LocalService Windows service, so a recording raises no UAC
prompt. `lagdoctor/winapi/service.py` holds the service control manager's two sides (the service's `run`, a caller's
`query` and `start`), `lagdoctor/service/__init__.py` the host, and `python.exe -B -m lagdoctor.service` is what the SCM
starts (anything else starting it runs nothing and exits 1063).

- **Installed by the MSI** (`installer/lag-doctor.wxs`, component `CaptureService`): the runtime's `python.exe` on
  `protocol.SERVICE_ARGUMENTS`, LocalService, demand start, an unrestricted service SID and SeChangeNotifyPrivilege alone
  (`ServiceConfig`), its descriptor `protocol.SERVICE_SDDL` (`PermissionEx`), stopped on install and uninstall and
  deleted on uninstall, in an install folder whose DACL is protected (SYSTEM and Administrators alone may write it,
  wherever an administrator puts it); CI's install check reads all of it back and records through it as a standard account
  (research note, section 13).
- **Started by its caller**: on demand, by StartServiceW, which interactive users may call because the install grants
  them SERVICE_START on the service and nothing more (E9; DECISIONS 2026-11-25). It stops itself after `IDLE_S` (120 s)
  without a caller.
- **Its pipe** is `protocol.SERVICE_PIPE`, fixed, one instance (one recording on the PC at a time), owned by the
  service's own SID (`service.service_sid("lagdoctor")`: by default LocalService would own it, which any LocalService
  service can set), and open to interactive users alone (`client_dacl(["S-1-5-4"])`, with the medium label). A
  client checks the owner and that the pipe's server is the process the SCM names.
- **What it records comes from its caller**, where the relay's comes from the prompt: the caller's first message is
  `ask` (`protocol.from_caller`: the running game, or Play's install folder with the recorder's wait, and frames and
  network), within `FIRST_ASK_S` (5 s) or it is let go. `protocol.VERSION` is 3 since then; another version is refused
  in words.
- **Who the caller is comes from its own token** through the pipe (`pipe.PipeServer.caller`: ImpersonateNamedPipeClient,
  OpenThreadToken as itself, RevertToSelf before anything is read; a failed revert ends the process), never from what
  it says. Its session there, the pipe's client session and its process's session in the service's snapshot must
  agree, the caller's process must have started before it connected (a pid reused since is refused), and the game is
  judged in that session: the running one by `target.accept_target` and its program's folder by Play's folder rule
  (`target.check_folder`: never the Windows folder or a drive's root, read without a handle and checked again on a
  fresh snapshot), Play's by the folder rule on each process named, started after the ask (`Relay(since=)`, with the
  service's own process in `me=`), its folder's forms checked at the ask (`target.check_forms`).
- **Only the installed PresentMon** (`setup.BUNDLED`), after `setup.verify`; none installed, and frame timing is
  refused.
- **The game's tree**: only the game and the processes under its own program's folder count as the game's
  (`GameFolderTree`, `Relay(tree=)`), read without a handle; a path that cannot be read counts as elsewhere. A refresh
  that cannot run ends the recording with its reason (`Relay._refresh_loop`, the elevated relay's too), since a game
  pid Windows gives away would otherwise keep the game's standing. Nothing tells the service another process's account
  without opening it (E9), so a descendant from elsewhere, which may be another account's, counts only in the
  per-program totals of the caller's session (DECISIONS 2026-11-25).
- **Between callers** the recording's pipe reader is stopped and waited out (`Relay.close`) before the next caller is
  taken, and a refusal waits for the caller to hang up before the pipe is disconnected (a disconnect drops what the
  caller has not read). A stop from the SCM closes the pipe, which ends a recording in progress.
- **The recorder's side** is `relay/client.via_service`, which `watch` tries before it would offer the UAC prompt
  (`cli._via_service`; never with `--no-elevate`): StartServiceW, the pipe checked as the relay's is (its server the
  process the SCM names, its owner the service's SID), the `ask`, and a `RelayLink` like the relay's, with no process
  of its own (`close()` waits for none) and Play's `since` the ask's time, while `own()` and `tool_procs()` name the
  service's process. `ServiceUnavailable` sends the recording to the prompt (said, unless the service is not
  installed); `ServiceBusy`, a service recording for another window (its pipe answered busy), ends it with
  `EXIT_BUSY`, since a relay would stop that recording (their trace sessions share names). A running service whose
  pipe never appeared is unavailable, not busy, and one that stopped itself as it was asked (its idle end) is started
  once more. Before the service is asked, and again before the UAC prompt, `watch` checks the trace lock
  (`cli._TraceGuard`): BUSY ends the recording with `EXIT_BUSY` before either. The app
  needs nothing of its own: its recorder asks the window
  for the prompt only when it starts the relay. `LAGDOCTOR_NO_SERVICE` turns it off (every test run sets it).
- **It writes no file and prints nothing.** What a caller is refused is said on the pipe (`error`, then `end`), in
  printable text; another `protocol.VERSION` is told so whatever its ask holds. A recording whose pipe reader would not
  leave ends the service (the SCM's next start gives a fresh one).
- **One caller's hold** is at most `protocol.SERVICE_HOLD_S` (2 hours), counted from its ask (`Host(hold_s=)`,
  `Relay(until=)`): every wait before `start`, and the recording itself, end by then, with the cap's words
  (`protocol.hold_text`) on the pipe, and the relay core returns `EXIT_HELD` (9). Every recording `watch` and the app
  make with their default start-by fits, with the longest window and Play's default wait (a test holds the sums under
  it). A recorder through the service stops itself `client.HOLD_MARGIN_S` (3 minutes) before the hold ends
  (`client.hold_left`, `cli._held_duration`), and says so when that comes before its own end ("at the latest" with a
  start key, whose own ends count only once Windows gives the key), so it ends with its frames. The hold bounds one
  ask, not an account: an account that asks again the moment it is let go keeps the service busy, and with it the
  trace lock, which also holds off an elevated `watch` in another session (accepted, DECISIONS 2026-11-25; the PC's
  administrator can stop the service).
- **The trace lock** (`capture/tracelock.py`; Privileges and elevation, above): taken as `_judge`'s last check, owned
  by the service's own SID, and let go once the recording's pipe reader has left, on every path. BUSY, TAKEN and a
  Windows error each refuse the caller in words; the recorder then checks the lock itself, so BUSY ends the recording
  with exit 4 and anything else raises the UAC prompt.
- **Not yet**: the app titles a Play recording that fails through the service as "failed", not as the relay failing:
  its recorder sends no `elevate` then.

### The control channel (lagdoctor/control.py)

`lagdoctor watch --control stdio` is a recording that lag-doctor's window drives (M4). The window starts it with no
console and two pipes, which carry JSON lines both ways: one object a line, ASCII, at most 64 KiB, each naming
itself in `t`. `control.from_app` and `from_recorder` check every message and field, and `control.py`'s docstring
lists them. The recorder runs `cli.cmd_watch` as a console does, through its seams: every line it says goes to the
window as `say`, the session's events (Who follows a recording) as messages of their own (a mark as `mark {at}`,
since `t` names the message; the start key's `start_key` and `measuring` as they are), and nobody is asked
anything. Whatever ends it, the last line is `done {reason, code, session}`; `control.done_reason` maps watch's exit
code, the events that went out and the stop's reason to one of `control.REASONS` (a recording that stopped by
itself, by its duration, its start key's window or no press in time, is `completed`; so is a setup save, `watch
--setup-only`, once its folder is written: it sends `saving` `{frames: 0}` and `saved` and never `recording`, and one
whose write failed is `failed`; the protocol's `VERSION` is as it was).
- **The app measures from a start key of its own** (M5c): its recorder passes `--start-key` `recording.START_KEY`,
  `--window` `WINDOW_S` and `--start-by` `START_BY_S` (watch's own defaults, which a test holds them equal to) and
  `--duration` `LENGTH_S`, past every window a press in time starts. The app follows `start_key` and `measuring`,
  tells a window's end from no press in time by the `stopping` reason (both are `completed`), and plays its own
  sounds from the messages.
- **Play's order** (M6, `hello.v` 2): `watch --control stdio --wait-folder FOLDER` sends `elevate` first (the
  relay's command line names the folder, not a game), then `launch` and `waiting`, then `target` and `recording`.
  `launch` asks the window to open the game's store link now: it goes out only once the prompt is answered (or
  declined, or not needed) and every check that could end watch has passed (the relay's time left, a program from
  the folder that started while the prompt was up), right before the wait begins, so the link is never opened for a
  recording that cannot take the game it starts. The window builds the link itself from its own library entry: the
  recorder names no link, only the folder. A program from the folder that already has a window, at the pre-flight or
  while the prompt was up, is `already_running {name, pid}` instead, and watch ends with no `launch` (`done`'s
  `game_running`). `tests/test_watch_folder.py` pins the order as the window hears it.
- **Nothing else reaches the channel.** Before anything can print, `serve` keeps a private copy of stdout's file
  for the channel and points stdout itself at stderr, the window's log file.
- **Nothing waits on the window.** One writer thread drains a bounded queue (`MAX_QUEUED` lines; past that they are
  dropped and counted). A write that fails ends the writing quietly (`broken`). stdin ending (`gone`) means the
  window has closed or died, and the recording goes on to its end and is saved: a closed window cannot lose a
  recording.
- **Stop and Cancel.** `stop` and `cancel` from the window both ask the session to stop
  (`session.request_stop`, reason `control.STOPPED_REASON`). Until `recording` has gone out, both also set watch's
  `cancel`. `cmd_watch` checks it before the game is looked for, once it is found, while the relay's prompt is up and
  before the recording starts, and the session checks it once everything has started, before it says `recording`
  (`SessionOptions.cancel`; the inventory and the relay's trace can take seconds). Any of these ends watch with
  nothing recorded and no session folder (`cli.EXIT_CANCELLED`, 130). After `recording`, it is a stop, and the
  capture is kept.
- **The command line comes first.** `main` parses it before the channel exists, so a value the parser refuses ends
  the recorder with exit 2 and the usage on stderr, and no `hello` or `done`. The window builds only command lines
  the parser takes (a note no longer than `model.NOTE_MAX`, say).
- **The window starts the recorder itself, with its base interpreter** (`Path(sys.base_exec_prefix) /
  "pythonw.exe"`, cwd at the tree, as `relay/client.relay_python` does for the relay), never a venv's
  `python.exe`, which is a launcher. The recorder is then the window's own child: its parent is the window, and the
  process handle the window holds is the recorder's, which the relay's handle is handed over into. The window
  checks `hello.pid` against that handle's pid before it hands anything over.
- **The relay's prompt is the window's.** Microsoft's guidance says the elevation mechanism uses the HWND passed to
  ShellExecuteEx to decide whether a prompt is foreground or background, and that without one it only blinks on
  the taskbar. It never says a window of another process counts, so the window raises the prompt itself. The
  recorder's launcher (`Channel.relay_launcher`, given to `relay/client.launch`) sends `elevate {argv, cwd}`: the
  command line `client.relay_argv` built, which the window checks before it raises the prompt with its own window
  (`launch_elevated(..., hwnd=)`). Then the window copies the relay's process handle into the recorder
  (`ElevatedChild.hand_over`, with the recorder's own process handle, which it holds from starting it) and sends
  `elevated {handle, pid}`. The recorder adopts the handle (`ElevatedChild.adopt`: a process handle here, for that
  pid), so from there everything is as in a console's recording: the handle pins the relay's pid, its exit codes
  reach `_relay_failure`, and `server_pid`, the pipe's owner and the hello are checked as before. `declined`,
  `elevate_refused` and `elevate_failed` raise what launch_elevated would raise (PermissionError, ValueError,
  OSError), and a Cancel or a window that went away ends the wait. A window that goes away before the recording
  begins (its end of stdin closes before `recording` went out) is a Cancel; after that, the recording goes on.
- **The window's processes are lag-doctor's own.** The recorder's parent, when it is a Python that started first,
  counts alone (`tool_alone`), and its children named `msedgewebview2.exe`, its WebView2 browser processes, are
  roots found again in each snapshot (`tool_roots`), only while the window is still that process: once it has
  closed, its number may name another program, whose WebView2 processes are not lag-doctor's.

### Where files go: another app's private copy

A program started by a packaged (MSIX) app can have what it writes under `%LOCALAPPDATA%` and `%APPDATA%` kept in
that app's private folder, `%LOCALAPPDATA%\Packages\<app>\LocalCache\...`: it and its own children see the files
at the usual path, the user's other windows and an elevated window never do. Measured on 2026-11-05: a shell the
Claude desktop app started has no package identity (`GetCurrentPackageFullName` answers
APPMODEL_ERROR_NO_PACKAGE), yet its new files in `%LOCALAPPDATA%` landed in
`...\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Local`; `%TEMP%` and the user's home were not moved. PresentMon set
up from there was "not installed" for the user's terminal and the elevated recording window.

- `paths.private_copy(folder)` asks Windows where a new file really lands (`winapi/storage.new_file_path`: a
  hidden, delete-on-close probe and its `GetFinalPathNameByHandleW`, in drive-letter form, else NT or volume-less
  form, which RAM disks without a Mount Manager entry still give), never whether the process has a package
  identity; `paths.redirected()` is the pure reading of that path.
- `cli.main` runs it once, before anything is written (the journal healing writes), per
  `cli.PRIVATE_COPY_POLICY`: `setup`, `watch`, `fix`, `undo`, `app` (its log and WebView2's data folder; from M4
  its recordings) and `sweep` (its state, the journal and its runs; it also probes the settings file's own folder)
  save files other windows must find and refuse
  (exit 5, saying where the files would go and to open PowerShell from the Start menu); `check` and `analyze`
  only read the PC and print a one-line note, and the journal is not healed under a private copy. A probe that
  cannot be made refuses the savers too. The relay saves nothing, so it needs no probe. When lag-doctor's own
  Python is the packaged app (a Microsoft
  Store Python: every window has the same private copy), the advice is another Python, not another window
  (`paths.private_copy_advice`).
- `scripts/e2e.py` makes the same check, and checks PresentMon, before its UAC prompt (exit 3).

## Package map and ownership

```
lagdoctor/
  model.py clock.py paths.py                         shared contract (done)
  winapi/   hotkey.py (done)
            pdh.py ntquery.py windows.py                system side          (capture/sysmon, capture/target)
            dxgi.py display.py power.py storage.py      machine state        (capture/inventory, fixes)
            memory.py folders.py
            nvml.py                                     NVIDIA telemetry     (capture/gpumon)
            atkacpi.py                                  an ASUS laptop's fans, read only (capture/fanmon)
            nvapi.py                                    NVIDIA's driver settings, read only (capture/inventory)
            icmp.py iphlp.py wlan.py                    network probes       (capture/netmon)
            etw.py                                      ETW sessions         (capture/netflows)
            elevation.py                                rights + UAC relaunch, the locks' named mutexes
            pipe.py                                     the locked named pipe (the relay, the capture service)
            webview2.py                                 WebView2 from ctypes, through the runtime's own export (the app)
            launch.py                                   Explorer opens a link, as from a click (Play's store launch)
            dialogs.py                                  Windows' Open dialog, for Add a game's program (the app)
            recycle.py                                  a recording's folder to the Recycle Bin (the app's Delete)
            modekeys.py                                 G-Helper's mode keys, the only keys sent (the app's Play in)
            sharedfile.py                               a file read with every share mode (G-Helper's settings)
  stores/   launch.py                                   Play's store links, built from fixed templates (M6)
            __init__.py steam.py epic.py keyvalues.py   the games each store has installed, from its own files (M6)
            art.py exe.py                               a Steam game's cover; a program's name and icon (M6)
  relay/    protocol.py server.py client.py __main__.py   frame timing and the network trace with admin rights
            process.py                                  priority of other processes (fixes/priority)
  capture/  base.py (done) target.py sysmon.py gpumon.py fanmon.py netmon.py netflows.py presentmon.py inventory.py
            gamefiles.py (what lay beside the game, for the inventory) session.py
            tracelock.py (the machine-wide trace lock)
  analysis/ stats.py (done) frames.py events.py attribute.py rules.py diagnose.py
            window.py                                   the samples around a moment (the app's Results)
  fixes/    base.py journal.py registry.py catalog.py (done) + power.py refresh_rate.py gpu_preference.py
            gamebar.py windowed.py priority.py game_setting.py (the settings sweep's edits; no report offers it)
            ghelper.py                                  G-Helper's mode, for the app's Play in (no report offers it)
            flow.py                                     what `fix`, `undo` and the app's Apply and Undo share (M7)
  sweep/    inifile.py plan.py results.py runner.py command.py   `lagdoctor sweep`: settings tried run by run
  report/   charts.py labels.py console.py html.py (done) summary.py (summary.json, for the app's library)
  app/      main.py window.py bridge.py library.py views.py assets/ lag-doctor.ico     the desktop app (M1)
            added.py                                    the games added by hand, in added-games.json (screen 6)
            play_in.py mode_switch.py                   each game's Play in mode (play-in.json), and its switch
  setup.py  fetch + verify PresentMon
  control.py                                            `watch --control stdio`: a recording the app drives (M4)
  cli.py __main__.py
laglab/     the fake laggy game used by tests (done)
scripts/    redfirst.py e2e_truth.py (done) e2e.py etw_access.py (E1: who may enable the trace providers)
            stage2/ (the capture-service experiments E3, E3b, E3c: GitHub's runners only, never this PC)
            wheel_check.py; msi_build.py msidb.py wix_tool.py runtime_pin.py (the MSI); msi_check.py (installs it:
            GitHub's runners only, never this PC); runtime_modules.py + .json (what the pinned runtime imports);
            webview_spike.py (M0); make_icon.py (lag-doctor's icon)
installer/  lag-doctor.wxs (WiX v7, per-machine, with the app's Start-menu shortcut), lagdoctor.cmd (the PATH shim),
            PresentMon-LICENSE.txt
```

**lag-doctor's own build** (`lagdoctor/build.py`). The version stays one number between builds (an MSI upgrades in
place at the same version), so the commit names the build. CI's msi job passes `--commit "$env:GITHUB_SHA"` to
`scripts/msi_build.py`, which writes `lag-doctor-build.json` (`{"commit": ...}`) at the install's root, beside
`lagdoctor\`: the package stays exactly the wheel's. `build.identity()` reads that stamp, else a checkout's `.git` (HEAD,
the ref it names, a worktree's `gitdir:` and `commondir`, the packed refs; no git process, every read bounded, a ref
holding `..` refused), else names no commit. `lagdoctor --version` says it ("lag-doctor 0.1.0 (built from commit
979ed5b8a1c2)"), and `scripts/msi_check.py` proves the installed code reads its own stamp: its `files` verdict wants
the stamp naming the run's commit, and `--version` naming it from cmd and from PowerShell. The wheel check wants a
wheel to name no build at all. A pull request's build names GitHub's test merge commit (`refs/pull/N/merge`), which
is what it built; a released MSI comes from a push to main, so it names main's commit. Every recording keeps the
recorder's build in `inventory["lagdoctor"]`, and Compare lines it up; Results' "since" leaves it out, as how the
recording measured (`NOT_CHANGES`). The build named is the recorder's own: frames timed through the capture service
(an install's relay) were timed by that install's build, which no recording names yet.

`winapi/` modules are thin ctypes wrappers with no policy: plain Python values in and out, `OSError`
(with `.winerror`) on failure, every struct size asserted at import (the sizes are in the research notes).
Policy (what to sample, what it means) lives above them.

## winapi interfaces

Signatures other modules may rely on. Anything else in a module is private.

```python
# winapi/pdh.py (WT 1, 2) ------------------------------------------------------------------------------
class PdhQuery:
    def __init__(self, paths: list[str]) -> None   # English paths (PdhAddEnglishCounterW), "(*)" wildcards ok
    def collect(self) -> None                      # PdhCollectQueryData; rate counters need two collects
    def read(self, path: str) -> dict[str, float | None]  # instance -> value (PDH_FMT_DOUBLE|NOCAP100);
                                                   # a failed item -> None; a failed whole call -> {}
    def close(self) -> None

# winapi/ntquery.py (WT 3, 9.4; LC 1.3) -----------------------------------------------------------------
@dataclass(slots=True)
class ThreadInfo:  tid: int; create_time: int; user_100ns: int; kernel_100ns: int; priority: int; state: int
@dataclass(slots=True)
class ProcInfo:
    pid: int; ppid: int; create_time: int; name: str; session_id: int
    user_100ns: int; kernel_100ns: int; ws_bytes: int; private_bytes: int; page_faults: int
    read_bytes: int; write_bytes: int; other_bytes: int; read_ops: int; write_ops: int; other_ops: int
    thread_count: int; threads: list[ThreadInfo] | None      # parsed only for the pids asked for
class Snapshotter:                                 # one reusable buffer, grown on 0xC0000004
    def snapshot(self, threads_for: Iterable[int] = ()) -> dict[int, ProcInfo]
def pids(snapshotter: Snapshotter | None = None) -> frozenset[int]   # every running PID, 0 included, from one
                                                  # snapshot: the list EnumProcesses (psutil.pids) gives, no handle
def image_path(pid: int) -> str | None            # SystemProcessIdInformation (88) + QueryDosDeviceW; a volume
                                                  # with no drive letter by the folder it is mounted on (the mount
                                                  # manager's volume list), else its NT path
def folder_mounts(entries) -> dict[str, str]      # NT device -> mount folder, for volumes no drive letter names
def self_check(snapshotter=None) -> None          # compare our own process with GetProcessTimes /
                                                  # GetProcessIoCounters; raise if the layout drifted
# CreateTime is raw FILETIME ticks (100 ns since 1601 UTC), the number GetProcessTimes returns.

# winapi/windows.py (no process handles) ---------------------------------------------------------------
def top_windows() -> list[dict]   # visible, uncloaked top-level windows:
                                  # {hwnd, pid, title, cls, area, minimized, monitor_device}
                                  # (cls lets target.py skip console windows, which name their client's PID)
def foreground_pid() -> int | None
def window_monitor(hwnd: int) -> str | None       # "\\.\DISPLAY1" via MonitorFromWindow + GetMonitorInfoW

# winapi/dxgi.py (WT 5) ---------------------------------------------------------------------------------
def list_adapters() -> list[dict]
# {luid: "0xHHHHHHHH_0xLLLLLLLL" (lower-case, PDH's order: HighPart then LowPart), name, vendor:
#  "nvidia"|"amd"|"intel"|"microsoft"|"other", vendor_id, vram_mb, integrated: bool|None (DXCore),
#  software: bool, hags: bool|None (D3DKMT HwSchEnabled), hybrid: "discrete"|"integrated"|None,
#  pci: "BB:DD.F" upper-case hex or None (D3DKMT gives no domain; match NVML by its bus id's tail),
#  driver_version: "32.0.15.9186" (Windows' four numbers, every vendor) or None, driver_date: "2026-01-20" or None}
# The driver's version and date are its own driver key's DriverVersion and DriverDateData (a FILETIME), read by LUID
# through D3DKMTQueryAdapterInfo(KMTQAITYPE_QUERYREGISTRY, the adapter key; WDDM 2.4 and later), so no adapter is
# matched to a registry key by name; tests/test_machine_winapi.py reads the layout back from the SDK's headers.
# PDH spells LUIDs in upper case: compare through inventory.norm_luid.

# winapi/display.py (WT 6; LC 9) -------------------------------------------------------------------------
def list_displays() -> list[dict]
# {device: "\\.\DISPLAY1", name, monitor: str|None (the monitor it shows now: monitor_path's answer),
#  adapter_luid, internal: bool|None, primary: bool, width, height,
#  hz: float (QueryDisplayConfig rational, e.g. 144.003), max_hz: int (best at this resolution),
#  modes_hz: list[int] (offered at this resolution)}
def current_mode(device: str) -> dict             # {width, height, hz: int|None} (None = "hardware default")
def stored_mode(device: str) -> dict | None       # the profile's mode (ENUM_REGISTRY_SETTINGS)
def monitor_path(device: str) -> str | None       # the monitor's stable identity (QDC monitorDevicePath)
def set_refresh(device: str, hz: int, test_only: bool) -> int   # DISP_CHANGE_* code; CDS_TEST or CDS_UPDATEREGISTRY

# winapi/power.py (WT 7) --------------------------------------------------------------------------------
def active_scheme() -> tuple[str, str]            # (guid, friendly name)
def list_schemes() -> list[tuple[str, str]]
def set_active_scheme(guid: str) -> None
def power_status() -> dict                        # {on_battery: bool|None, battery_pct: int|None, saver: bool|None}
def battery_present() -> bool | None              # inventory.laptop
def slider_mode(on_ac: bool) -> str | None        # "best_efficiency"|"balanced"|"best_performance"|None;
                                                  # None also on a plan without the slider (personality not Balanced)
def scheme_personality(scheme: str, on_ac: bool) -> str | None   # "balanced"|"high_performance"|"power_saver"|None:
                                                  # the base plan it is most like (Balanced-derived = "balanced"),
                                                  # its index looked up in Windows' list of possible values
def effective_mode(timeout_s: float = 1.0) -> str | None
# EFFECTIVE_POWER_MODE V2, hard-coded 0..6: "battery_saver","better_battery","balanced",
# "high_performance","max_performance","game_mode","mixed_reality"
def plan_settings(scheme: str) -> dict            # {max_cpu_ac/dc, max_cpu1_ac/dc (P-cores): 0..100 %,
                                                  #  boost_ac/dc: 0 Disabled .. 6, cooling_ac/dc: 0 Passive,
                                                  #  1 Active}; None = not readable

# winapi/memory.py (SDK um\sysinfoapi.h) ---------------------------------------------------------------
def total_physical_bytes() -> int                 # GlobalMemoryStatusEx ullTotalPhys; OSError when Windows cannot say

# winapi/folders.py (SDK um\KnownFolders.h) ------------------------------------------------------------
def known_folder(folder_id: str) -> str           # SHGetKnownFolderPath for this process's user (freed with
                                                  # CoTaskMemFree); OSError (.winerror = the HRESULT) on failure
def documents() -> str                            # FOLDERID_Documents, wherever OneDrive moved it
def local_app_data() -> str                       # FOLDERID_LocalAppData
def long_path(path: str) -> str | None            # GetLongPathNameW: 8.3 short names written out long (it reads
                                                  # folder entries, opens no file); None when the path is gone

# winapi/storage.py (WT 9.5) ---------------------------------------------------------------------------
def media_type(path: str) -> str                  # "SSD" | "HDD" | "Unknown"  (seek penalty, access 0)
def free_gb(path: str) -> float | None
def drive_type(root: str) -> int                  # GetDriveTypeW of a drive root: 2 removable, 3 fixed, 4 network
def new_file_path(folder: str) -> str             # "\\?\..." where a new file in folder really lands (probe,
                                                  # deleted on close); NT form on a volume without drive-letter
                                                  # paths; OSError if it cannot be made
def own_package_family() -> str | None            # this process's package family (a Store Python), else None

# winapi/nvml.py (WT 4.4, 4.5) -------------------------------------------------------------------------
class Nvml:
    @classmethod
    def open(cls) -> "Nvml | None"                # None when nvml.dll is missing or init fails (why: last_open_error)
    def devices(self) -> list[dict]               # {index, name, pci_bus_id, mem_total_mb, clock_max_mhz, temp_target_c}
    def sample(self, index: int) -> dict          # {util_pct, mem_used_mb, temp_c, power_w, power_limit_w,
                                                  #  clock_mhz, pstate, reasons: int, throttle_ns: {reason: cumulative ns}}
    def refresh_mark(self, index: int)            # ~10 us fingerprint of the values the driver refreshes together
    def close(self) -> None
# nvml.dll and nvidia-smi.exe load from GetSystemDirectoryW() by absolute path. Failures raise NvmlError
# (an OSError) carrying the NVML return code in .code; .winerror is None.

# winapi/nvapi.py (NVIDIA's NVAPI SDK at 51e5aae; docs/research/nvidia-profile.md) -----------------------------
def read(exe: str | None, setting_ids) -> dict      # {load_s, global: {name, settings: {id: {value, location}|None}},
                                                  #  game: None without exe, else {found, name, settings|None}}
# One read of NVIDIA's driver settings (DRS): Initialize, CreateSession, LoadSettings, the current global profile,
# FindApplicationByName(exe) (application struct version 4, then 3, 2, 1 on NVAPI_INCOMPATIBLE_STRUCT_VERSION),
# GetSetting per id, DestroySession, Unload, FreeLibrary. A setting None is NVAPI_SETTING_NOT_FOUND (set in no
# profile: the driver's default applies); a program no profile names is NVAPI_EXECUTABLE_NOT_FOUND (measured).
# Read only: nvapi64.dll loads from GetSystemDirectoryW() by absolute path, and `_query` refuses any id outside
# READ_IDS (Initialize, Unload, GetErrorMessage and seven DRS reads) before nvapi_QueryInterface is asked. Every
# struct's size is checked as the module loads (NVDRS_SETTING_V1 12320 bytes, NVDRS_APPLICATION_V4 20492,
# NVDRS_PROFILE_V1 4116). Unavailable without nvapi64.dll or when NVAPI finds no NVIDIA GPU; NvapiError (an
# OSError, .code the NvAPI_Status) when a call fails. SETTINGS {key: (id, the driver's default)}, VALUES (the
# header's value names) and RANGES are NvApiDriverSettings.h's.

# winapi/icmp.py (NE 1) ---------------------------------------------------------------------------------
def ping(ip: str, timeout_ms: int = 1000, ttl: int = 128) -> tuple[int, float | None, str | None]
# (ICMP status, RTT in ms timed with perf_counter around the call, replying address); IPv4 and IPv6;
# success means status == 0, never just a non-zero return value; network outcomes come back as the status
# with RTT None; ValueError for an unspecified, multicast or broadcast target. Pinger reuses handles and
# buffers per worker; self_check(4|6) proves the reply layout on loopback.

# winapi/iphlp.py (NE 1.5) -----------------------------------------------------------------------------
def best_route(dest_ip: str) -> dict | None       # {if_index, next_hop, source}; GetBestRoute2
def if_row(if_index: int) -> dict                 # {in_octets, out_octets, type, description, oper_status, tunnel,
                                                  #  alias, guid, media_type, physical_medium, hardware,
                                                  #  tx_link_bps, rx_link_bps}
def default_gateway() -> str | None               # next hop toward 1.1.1.1; a tunnel route falls back to the
                                                  # physical /0 route
def adapter_addresses() -> list[dict]             # [{alias, if_index, addresses: [text]}]: every adapter's unicast
                                                  # IPv4 and IPv6 addresses (GetAdaptersAddresses), adapters that are
                                                  # down included; an IPv6 link-local address carries "%zone"; a
                                                  # pointer that leads outside the returned buffer is an OSError

# winapi/wlan.py (NE 3) ---------------------------------------------------------------------------------
class Wlan:
    @classmethod
    def open(cls) -> "Wlan | None"                # why it failed: open_error
    def interfaces(self) -> list[dict]            # {guid, description, connected}
    def quality(self, guid: str) -> dict | None   # opcode 19: {rssi_dbm, signal_pct, rx_mbps, tx_mbps, freq_mhz,
                                                  #  channel, phy (a name such as "802.11ac")}
    def retries(self, guid: str) -> int | None    # driver statistics, cumulative
    def bssid(self, guid: str) -> str | None      # queried only when location consent already says Allow
    def on_scan_complete(self, callback) -> None  # ACM notification 7: callback(t, guid), t on the raw shared
                                                  # clock, called on a foreign thread
    def close(self) -> None

# winapi/etw.py (NE 5) ----------------------------------------------------------------------------------
def stop_session(name: str) -> int                # ControlTraceW STOP by name; 0 stopped, 4201 none
def query_session(name: str) -> int
class RealtimeSession:                            # controller + consumer thread, one named session
    def __init__(self, name, providers: list[tuple[str, int, int]], on_event, private: bool = False)
    def start(self) -> None                       # stops an orphan of the same name first
    def stop(self) -> None
    def health(self) -> dict                      # {events, lost, callback_errors, pump_alive, process_trace_rc, ...}
# on_event gets EtwEvent(timestamp, provider, id, version, opcode, level, task, keyword, process_id, thread_id,
# data); timestamps are raw QPC ticks (ClientContext 1 + PROCESS_TRACE_MODE_RAW_TIMESTAMP), on the capture
# clock. private=True (tests, self-tests) logs to a temp .etl and delivers everything inside stop(): private
# sessions cannot be real time and are invisible to QUERY/STOP by name. Provider wraps EventRegister/EventWrite.

# winapi/elevation.py (PM 6) ----------------------------------------------------------------------------
def is_elevated() -> bool
def in_performance_log_users() -> bool
def can_trace() -> bool
def token_user_sid() -> str
def group_member_sids(group_sid: str) -> list[str]   # SIDs of a local group's direct members (its translated name
                                                     # is looked up from the SID); OSError when Windows cannot say
def trace_rights() -> str                         # "now" this token may trace; "filtered" Performance Log Users is
                                                  # in this token but not enabled (deny-only); "after_sign_in" the
                                                  # account, or a group enabled in its token, joined after this
                                                  # sign-in began; "no"; "unknown" Windows could not say (the
                                                  # token, its groups or the group's members unreadable)
def launch_elevated(argv: list[str], cwd: str, *, hwnd: int | None = None) -> ElevatedChild
                                                  # ShellExecuteExW "runas", new console; PermissionError when
                                                  # declined (1223); ValueError, before any prompt, for a relative
                                                  # program or folder or a bad hwnd. hwnd: the window the prompt
                                                  # belongs to (M4: lag-doctor's window), None for none. It blocks
                                                  # until the prompt is answered: a window calls it off its UI thread
class ElevatedChild:
    pid: int                                      # the child's; the open handle keeps Windows from reusing it
    def hand_over(self, to_process) -> int        # a copy of the handle, same rights, put into the process that
                                                  # to_process names (DuplicateHandle); this one is closed. M4: the
                                                  # window gives the relay's handle to the recorder it started
    @classmethod
    def adopt(cls, handle: int) -> ElevatedChild  # the child whose handle was handed over to this process;
                                                  # ValueError unless it is a process handle here (left open then)
    def wait(self, timeout_s: float | None = None) -> int | None  # exit code; a Ctrl+C leaves the child running;
                                                                  # wait(0) only polls
    def close(self) -> None
def relaunch_elevated(argv: list[str], cwd: str) -> int   # launch + wait + close (scripts/e2e.py)
def hold_named_mutex(name: str)                   # handle, or None when another process holds it
def release_named_mutex(handle) -> None
# The trace lock's (capture/tracelock.py): a mutex's ownership, not its existence.
def create_mutex(name: str, sddl: str, *, own: bool) -> tuple[int, bool]   # CreateMutexExW under sddl
                                                  # (pipe.security_attributes): (handle, made by this call); OSError
                                                  # 5 access denied, 6 another kind of object, 1307 an owner this
                                                  # token may not set
def open_mutex(name: str, access: int) -> int | None   # None when no object has that name
def mutex_owner(handle) -> str                    # its owner's SID (GetSecurityInfo; READ_CONTROL)
def take_mutex(handle) -> bool                    # WaitForSingleObject 0: True when this thread holds it now
                                                  # (abandoned counts as free)
def release_mutex(handle) -> None                 # ReleaseMutex, on the holding thread
def mutex_state(handle) -> tuple[int, bool, bool]  # NtQueryMutant (MUTANT_QUERY_STATE, undocumented, measured by
                                                  # tests/test_tracelock.py): (count, held here, abandoned);
                                                  # count 1 while free, 0 or below while held

# winapi/pipe.py (the relay's and the capture service's channel; install-and-rights.md section 11) --------
def path(name: str) -> str                        # \\.\pipe\<name>; ValueError unless 1-100 of [A-Za-z0-9._-], not
                                                  # starting with . _ or -: "..\C:\x" would open an ordinary file
def client_dacl(sids: list[str]) -> str           # "D:P(A;;0x12018b;;;<sid>)...S:(ML;;NWNRNX;;;ME)": exactly what
                                                  # connect() asks for, and a medium label denying everything below
                                                  # medium every right (NW alone still lets it open to read or wait)
class PipeServer:                                 # the first and only instance; the name taken already raises
    def __init__(self, name, sddl, max_message=65536)  # ERROR_ACCESS_DENIED (or ERROR_PIPE_BUSY when that pipe
                                                  # allows one instance); message mode; remote clients refused
    def wait_client(self, timeout_s) -> bool      # False on timeout; any thread may call it; a client that came and
                                                  # went is let go and the wait goes on
    def client_pid(self) -> int                   # GetNamedPipeClientProcessId: no handle on the client
    def client_session(self) -> int
    def disconnect(self) -> None                  # unread data is lost: the protocol ends a conversation first
def connect(name, timeout_s, max_message=65536) -> PipeClient   # identification level, message read mode; retries
                                                  # FILE_NOT_FOUND and PIPE_BUSY to the deadline (TimeoutError with
                                                  # .attempts, .errors), raises any other refusal at once
class PipeClient:
    def server_pid(self) -> int                   # the pipe's first creator (one instance: the server; maybe exited)
    def server_session(self) -> int
# both ends:
    def read(self, timeout_s) -> bytes            # one whole message; TimeoutError keeps the pipe usable; PEER_GONE
                                                  # winerrors once the other end has gone; a message over max_message
                                                  # raises ERROR_MORE_DATA, and so does every read until disconnect()
    def write(self, data, timeout_s) -> None      # 1..max_message bytes (ValueError first); after a timed-out or
                                                  # interrupted write every write raises ERROR_BROKEN_PIPE
    def owner_sid(self) -> str                    # the pipe's owner, from its creator's token: check it beside the PID
    def descriptor(self) -> str                   # the DACL and label Windows holds, in SDDL
    def remote_clients_rejected(self) -> bool     # FilePipeLocalInformation, read back
    def close(self) -> None                       # never waits: a running call sees it within a slice and raises
                                                  # ERROR_OPERATION_ABORTED; the last call to leave closes the handle
# One read and one write may run at once. Waits run in 100 ms slices, so Ctrl+C and close() land within one. Each
# direction's OVERLAPPED and buffer belong to the pipe, and a call an exception interrupts is cancelled and waited out
# before the exception goes on (a message it had received is the next read's): Windows never writes freed memory.

# winapi/launch.py (Play's store launch; research note desktop-app.md, sections 5 and 14) -------------------
def open_through_explorer(target: str, args: str = "", show: int = SW_SHOWNORMAL) -> dict
                                                  # the desktop's IShellDispatch2::ShellExecute, reached through
                                                  # ShellWindows' desktop folder view: what starts is Explorer's
                                                  # child; {explorer_pid, foreground_allowed}; OSError when the
                                                  # desktop cannot be reached, which is never worked around
SLOTS; IIDS; CLSID_SHELL_WINDOWS; SID_TOP_LEVEL_BROWSER   # 6 slots and 7 IIDs, each read back from the SDK's
                                                  # C headers (tests/test_launch.py, needs windows_sdk)

# winapi/modekeys.py (G-Helper's mode keys, for the app's Play in; G-Helper's InputDispatcher.cs at f4b1435) --------
KEYS = {VK_F16 .. VK_F20}; MODIFIERS = Ctrl+Shift+Alt   # anything else is refused (ValueError) before Windows is asked
def held(vk: int) -> bool                         # another program holds Ctrl+Shift+Alt+vk: RegisterHotKey for this
                                                  # thread fails ERROR_HOTKEY_ALREADY_REGISTERED (one it grants is
                                                  # released at once); OSError when Windows would not say
def press(vk: int) -> None                        # SendInput of the key's 8 events, only while held (else NotSent,
                                                  # nothing sent; NotSent too when Windows took none of them); a key
                                                  # taken only in part sends the keys up again (OSError)
def on_users_desktop() -> bool                    # the user's own desktop has the input (OpenInputDesktop's name is
                                                  # "Default"): never the sign-in screen's or a prompt's, where a key
                                                  # cannot reach G-Helper; a desktop object is opened, never a process
# Measured 2026-12-01: a key sent without administrator rights switched G-Helper running with them. Its two seams,
# _register, _send and _desktop_name, are what tests/conftest.py's _no_real_ghelper replaces. NotSent (an OSError):
# refused, nothing sent.

# winapi/sharedfile.py (a file read without getting in its writer's way) ------------------------------------------
def open_shared(path) -> BinaryIO                 # CreateFileW, GENERIC_READ, FILE_SHARE_READ | WRITE | DELETE: the
                                                  # writer's ReplaceFile still works meanwhile (Python's open() leaves
                                                  # delete sharing out, and G-Helper's save then fails, once, for good)

# winapi/webview2.py (the app's window; research note desktop-app.md, sections 3 and 11) -----------------
SLOTS: dict[str, dict[str, int]]; IIDS: dict[str, str]   # only what lag-doctor calls or implements, every entry
                                                  # checked against the SDK's WebView2.idl (tests/test_webview2_idl.py)
def find_runtime() -> dict | None                 # {folder, version, build, dll, exe} of the installed Evergreen
                                                  # runtime (EdgeUpdate ClientState EBWebView, HKLM then HKCU)
def environment_creator(dll) -> fn                # CreateWebViewEnvironmentWithOptionsInternal(check, 0, folder,
                                                  # options, handler): the runtime's own export, no loader DLL
class Com(ptr, iface, owned=True)                 # an interface pointer: call/do by method name, get_*/put_*, qi(),
                                                  # get_ptr(), release(); ComError (an OSError) with .hr on a failure
class Handler(iface, proto, fn, guard)            # one-method COM object; guard(iface, fn) must never raise into C
class EnvOptions(strings, bools)                  # EnvironmentOptions 1-3 as one object; .asked lists what the
                                                  # runtime read
def env_state(name) -> str | None; set_env(name, value | None)   # SetEnvironmentVariableW: "" stays present
# plus the user32/kernel32/ole32/shell32 calls a host window needs (CreateWindowExW ... MessageBoxW). Whoever makes a
# Handler or EnvOptions keeps it referenced for as long as WebView2 may call it.

# winapi/process.py (WT 9) ------------------------------------------------------------------------------
# Every call takes an optional create_time; when given, identity is checked WITHOUT a handle (an
# NtQuerySystemInformation snapshot) before OpenProcess, and again on the handle (ProcessGone otherwise).
def priority_class(pid: int, *, create_time=None) -> int     # GetPriorityClass via PROCESS_QUERY_LIMITED_INFORMATION
def set_priority_class(pid: int, cls: int, *, create_time=None) -> None  # read back: PriorityNotApplied if it differs
def same_user(pid: int, *, create_time=None) -> bool          # token user SID equals ours
def is_service_or_protected(pid: int, *, create_time=None) -> bool   # a service PID, session 0, or access refused
def is_running(pid: int, create_time: int) -> bool            # handle-free
def running_name(pid: int, create_time: int) -> str | None    # handle-free image name
def creation_time(pid: int) -> int; user_sid(pid) -> str; session_id(pid) -> int; service_pids() -> dict[int, list[str]]
```

## Collector contract

Every collector subclasses `capture/base.Collector` and implements:

```python
class Collector(Protocol):
    name: str                                   # key in Capture.sources
    def start(self, origin: float) -> None      # origin = clock.now() at t = 0; starts its own thread
    def stop(self) -> None                      # idempotent; returns within 5 s (PresentMon: 25 s); never raises
    def status(self) -> SourceStatus            # ok / partial / unavailable / failed / off + why
    def result(self) -> dict                    # what goes into the Capture (columns, extras)
    def live(self) -> dict                      # latest values for the live status line; thread-safe
```

Rules every collector follows:
- **One writer per series.** The collector's own thread owns its `SeriesBuilder`; others only read `live()`.
- **Timestamps** are `clock.now() - origin` seconds when the sample was read; PresentMon rows use their own
  `TimeInQPC` converted the same way (`clock.qpc_to_seconds(ticks) - origin`), never arrival time.
- **A failure degrades, loudly.** A collector that cannot start sets `status()` to `unavailable`/`failed`
  with the reason (e.g. "PresentMon needs admin rights: access denied") and returns empty columns; it never
  raises into the session and never fakes data. A failed sample is `None`, never `0`.
- **Bounded.** Fixed rates, bounded buffers, reused ctypes buffers, no unbounded growth per tick
  (`others`: the top 8 by CPU, then of the rest the top 4 by reads and writes, by RAM, by memory committed and by
  video memory, the last three once a second: 24 entries a tick at most).
- **No handles to the game** (Principle 1).

### Who follows a recording (capture/session.py)

`Session(target, opts, ..., printer=None, observers=None).run(stop=None, ctrl_c=None) -> Capture`. Besides the
console's status line (`printer`), a caller follows the recording through `session.Observers(on_tick=None,
on_event=None)` (M4: the app's window, through `watch`):
- `on_tick(elapsed, live)` once a status period (1 s), after the status line, with `{collector name: live()}`.
- `on_event(kind, data)`: `waiting` `{}` (from `cli.cmd_watch`: the game is being looked for); `target` `{name,
  pid, how}` (from `cli.cmd_watch`: the game was chosen); `recording`
  `{duration_s, hotkey, frames, network}` (everything has started; the origin was set just before the collectors
  started); with a start key, right after it unless the recording is already stopping, `start_key` `{key,
  registered, window_s, start_by_s}` (whether Windows gave it, the window, and when the recording stops for want of
  a press, null for a key it did not give or when the recording's set length comes first; a press also needs
  `session.MIN_PART_S` before the set length to count); `measuring` `{at, until}` (the start key's press, seconds from the start;
  `until` the window's end, or the set length's when that comes first, null for one that runs to the recording's
  end); `mark` `{t}`; `frames_lost` `{why}` (the "Frame timing is not working" line); `stopping`
  `{reason}` (the stop began: "duration", "game exited", "Ctrl+C", the start key's `session.WINDOW_ENDED` or
  `NO_START`, or the reason given to `request_stop`); `saving` `{frames}` and `saved` `{session}` (from
  `cli._record`; `session` is the folder's name, which is the app's id for it).
- Each is contained as the status line is: one that raises is not called again, and the capture's notes say so in
  plain words (unless it first fails at `saved`, when the capture is on disk already); neither can stop the
  recording or lose it. They run on the thread where the thing happened (the lag key's own for a mark), so they
  must return at once: stop, duration and the game's exit are checked on the thread that calls `on_tick`, and
  `stopping` and `saving` come before the collectors stop and before the save.
- `Session.mark(when=None) -> float | None`: a mark at `when` (`clock` time, default now) in seconds from the
  start, also told as `mark`; None before the recording started, and nothing is kept. The lag key calls it.
- `Session.start(when=None) -> float | None`: the start key's press (M5, DECISIONS 2026-11-09). Only the first
  between `recording` and `stopping` counts: it is kept (`Session.start_at`, seconds from the start, to the
  millisecond), told as `measuring`, and never becomes a mark; any other press returns None and changes nothing. So
  does a first press that leaves less than `session.MIN_PART_S` (`crop.MIN_SPAN_S`, 11 s; a test holds them equal)
  before the recording's set length, past it included, to the millisecond as `crop.check_span` judges a part: no
  part can come of it, so it closes the key, is not told, plays no chime, and the loop says so once, before any
  stop ("Ctrl+Alt+S was pressed only 10.6 s before the recording stops at its set length (2:00), and a part needs
  at least 11 s, so all of it will be analysed."); the analysis then says the key was not pressed in time, and no
  `start_by_s` stop follows it, nor a wait cut short for one. watch turns the key off before anything starts for a
  `--duration` of a part or less (`cli._too_short_for_a_part`): it is never registered, the capture has no
  `start_key`, and watch says once "Ctrl+Alt+S is off for this recording: a part needs at least 11 s after the
  press, and the recording stops after 10 s, so all of it is analysed.". The
  start key calls it (`SessionOptions.start_key`, `window_s`, `start_by_s`; one listener per key, each made by
  `hotkey_factory(key, on_press)`). The recording stops `WINDOW_TAIL_S` (3 s, for PresentMon's late rows) after the
  window, or at `start_by_s` with no press (only before the recording's own set length); both are decided on the
  loop's thread, under the press's lock, and the wait between ticks is cut so each lands on time. Once Windows has
  given the key the session says "Ctrl+Alt+S is ready" (a press before it went to the game), unless the recording
  is already stopping (Ctrl+C as it started, a sweep's run closed on `recording`), which says nothing of its key,
  not even a refused key's advice (its note stays);
  the press is said
  ("Measuring from 3:12 for 10 minutes, until 13:12.", or "until 2:00, when the recording stops at its set length.")
  on the loop's thread, between status lines. A start key Windows will not give is said at once and noted, and the
  recording runs as one without a start key; `SessionOptions.start_advice` (True: watch's console) adds what that
  means and what to do: the whole recording is analysed, it no longer stops by itself, and, only when Windows said
  another hotkey holds the key (`HotkeyListener.taken`), to close that program or use another `--start-key`.
- `session.Joined(*observers)`: several Observers told the same ticks and events, each contained on its own (the
  console's chimes beside a caller's).

### What each collector's `result()` returns

The session copies these into the `Capture`. Keys not listed here go nowhere, so add them here first.

| collector (`name`), module, class | `result()` keys → Capture field |
|---|---|
| `frames`, capture/presentmon.py, `PresentMonSource(pid, exe=None, etl_file=None, *, is_alive=None, forward=None)` (relayed: relay/client.py `RelayedFrames`) | `columns` (F, every swap chain of the target) → `frames`; `swap_chains` `{"0x…": {"frames", "displayed", "runtime"}}` (an unfiltered replay keys them `"<pid>:0x…"`), `main_chain` (most displayed frames), `presentmon` `{version, exe, args, exit_code, stop_path, rows, malformed, rejoined, headers, stderr_tail}` → `target["presentmon"]`; `live()` = `{frames, fps, malformed}` |
| `system`, capture/sysmon.py, `SystemSampler(target)` | `columns` (S) → `system`; `others` → `others`; `game_adapter_luid` (adapter whose 3D engine the game used most) → `target["adapter_luid"]`; `game_pids` (game + children seen) → `target["pids"]`; `cost` `{ticks, median_ms, max_ms, mean_ms}` (also in the status detail); `windows_folder` (whether the others table's `system_folder` check covered the Windows folder itself, since 2026-11-16) → `target["windows_folder"]`, set only when True |
| `gpu`, capture/gpumon.py, `NvidiaSampler(adapter)` | `columns` (G) → `gpu`; `device` `{name, clock_max_mhz, mem_total_mb, temp_target_c, power_default_w}` or None → `inventory["nvidia"]`; `driver` NVIDIA's own number for the driver ("591.86", NVML's; None through nvidia-smi) → `inventory["nvidia"]["driver"]`; `live()` adds `source` ("nvml"/"nvidia-smi") |
| `fans`, capture/fanmon.py, `FanSampler(reader_factory=None, period_s=1.0)` | `columns` (C) → `fans`; `device` `{fans: ["cpu", "gpu", "mid" the firmware has]}` or None → `inventory["fans"]`; `cost` `{median_ms, max_ms}` per round of reads (also in the status detail) |
| `network`, capture/netmon.py, `NetworkSampler(server_ip=None, *, steam_log=None)` | `columns` (N) → `network`; `targets` `{gateway, internet, server}` (IPs or None), `probes` `{target: {"sent", "lost", "from_t"}}`, `lost` `{target: [t, …]}`, `wifi_scans` `[t, …]`, `route` `{if_index, description, vpn: bool \| None, toward}` → `net_flows[…]` under the same keys; `interface` `{name, kind: "wifi"/"ethernet"/"other", band, channel}` → `inventory["network"]`; `downloads` `[{t, source, mbps}]` from the Steam log, or None when no download log was read, with `download_sources` (the logs read) → `net_flows[…]` |
| `net_flows`, capture/netflows.py, `FlowTracker(game_pids or a callable, *, relay=None)` | `server` `{ip, port, proto, pid, rx_packets, tx_packets, rx_bytes, tx_bytes, tick_ms, first_rx_t, last_rx_t}` or None; `talkers` `[{pid, name, rx_bytes, tx_bytes}]` top 8, with `talkers_scope` "all" (its own ETW session) or "session" (through the relay: the programs in this Windows session only); `game_wire_bytes` `[rx, tx]` the game's bytes that crossed the network (one end this PC's), never its loopback traffic; `gaps` `[[t, ms, kind], …]` (t = the last packet before the silence; kind: "delay" burst after the gap / "loss" no burst / "local" our own tx paused too / "open" the server went silent for good while we kept sending / "unknown" a late delivery hides which); `server_rx` `[[t, pps], …]` (t = end of each 1 s bin); talkers, game_wire_bytes, gaps and server_rx are None when the session never ran; `layout` "verified"/"unverified"; `health` → `net_flows[…]` |

`others` rows are `[t, [[pid, name, cpu_pct, io_bps, gpu_pct, create_time, gpu_game_pct, session, system_folder,
ram_mb, commit_mb, vram_mb, encode], …]]`: up to 8 non-game processes that did something that tick, ranked by CPU, then up to 4
of the rest that read or wrote, ranked by `io_bps` (since 2026-11-15: a disk user with little CPU was never listed
before), then up to 4 of the rest that used a GPU engine able to encode video, ranked by that use (since 2026-11-30:
Game Bar's background recording holds the encoder with almost no CPU), then up to 4 of the rest by each of `ram_mb`,
`commit_mb` and `vram_mb`, busy or idle, on the rows that read
memory (since 2026-11-16: a program holding memory while idle was never listed), `cpu_pct` with
100 = one logical CPU, `io_bps` read + write bytes, `gpu_pct` their busiest engine on any adapter, `create_time` raw
FILETIME ticks (so a fix can prove a PID was not reused), `gpu_game_pct` their busiest engine on the game's adapter
(None while that adapter is unknown), `session` their Windows session (0: services and Windows' own), and
`system_folder` True when their program sits directly in Windows' own System32 or SysWOW64 folder
(`winapi.folders.system_folders`), or, since 2026-11-16, when it is Windows' shell, `explorer.exe`
(`sysmon.WINDOWS_FOLDER_PROGRAMS`, equal to `rules.WINDOWS_FOLDER_PARTS`), directly in the Windows folder itself
(`winapi.folders.windows_folder`, GetSystemWindowsDirectoryW: the folder every user shares; `target["windows_folder"]`
says the check covered it; any other program there, such as a `svchost.exe` dropped in it, and a folder below it such
as `Temp`, are not it), False elsewhere,
None when it cannot say: the path could not be read, is no drive
path (System, Registry, Memory Compression), or names another program than the snapshot did (a reused PID)
(`ntquery.image_path`, handle-free; an answer is kept while the process stays listed: `sysmon.SystemFolders`; a
System32 or Windows folder that cannot be read is said in the status). The path itself is never kept. `ram_mb` is the RAM the process
alone holds (its private working set, `ntquery.ProcInfo.ws_private_bytes`, Task Manager's "Memory"), `commit_mb` the
memory committed to it (its private bytes, which count toward the commit limit), `vram_mb` its dedicated video memory
on the game's adapter (`\GPU Process Memory(*)\Dedicated Usage`, `sysmon.pid_vram`; 0 for a process the counter does
not list, None while the adapter is unknown or the counter lists nobody there), each in whole MiB, None when not
read. They are readings at that moment, where `cpu_pct` and `io_bps` are rates over the interval, and memory is read
once a second (`sysmon.MEMORY_EVERY_S`): every fourth row at 4 Hz has them and the memory picks, and the rows between
have None there (not read at that tick), so the analysis counts only the rows that read memory.
`encode` is `[pct, kind, services]` for a process whose busiest engine able to encode averaged `sysmon.ENCODE_LIST_PCT`
(0.1 %) or more over the trailing second (`sysmon.pid_encode`), else None. `kind` is "encode" for a VideoEncode
engine and "codec" for a VideoDecode or VideoCodec engine on an adapter that lists no VideoEncode
(`sysmon.encode_kind`): Intel encodes on the engines Windows labels VideoDecode, so use there may be video playing
instead; a process's VideoEncode reading counts before its codec one. Every process with a context on an adapter has
an instance of each of its engines (measured 2026-11-30), so one read says which adapters list a VideoEncode engine,
taken from every instance, read or not. `services` names the running Windows services the process hosts, so the
`svchost.exe` that runs Game Bar's recording reads as `BcastDVRUserService_<suffix>`: one SCM list
(`winapi.service.running_by_pid`, EnumServicesStatusExW, which opens no process), read only for a process not seen
yet, answering every process of the same row (each was in the snapshot taken before the list, so none started after
it; the list is forgotten when the row ends), and kept while the process stays listed, the memory picks' rows
included (`sysmon.ServiceNames`); `[]` when it hosts none, None while the SCM refuses (asked again after
`SERVICES_RETRY_S`, 5 s, and said in the status). The S column `other_encode_pct` is the same engines' use summed
over every process but the game's own (the game and the child processes the sampler has seen, as the analysis
counts them), the busiest engine, a 1 s mean clamped like the other GPU columns: 0 when read and nobody used one,
None when no read in the window listed an engine able to encode (every item failed, or a driver that names no video
engine). On rows of 13 fields `gpu_game_pct` (field 6) leaves out the engines able to encode, which the game never
shares (`sysmon.gpu_sample`'s `per_pid_adapter`; on an adapter that lists no VideoEncode that is its codec engine,
so video playing there no longer counts either): Game Bar's service host reads 0 there, and a recorder that composes
its scene on the 3D engine while it encodes reads that 3D use, so neither is named the game's GPU competitor for its
encoder; `gpu_pct` (field 4) stays its busiest engine of any kind. No test reads the real service list unless it is
marked `real_service_list` (`tests/conftest.py`): the
sampler tests that build a process table by hand use made-up PIDs, to which a real list would lend another
process's services, and a live sampler test passes a stand-in.
Older captures have 5 to 7 fields, and the analysis reads a row of 9 as one that lists the disk users too, one of
12 as one that lists the memory holders and their memory, and one of 13 as one that lists the encoders. lag-doctor's own process is included: its load is real, and `target["tool_pids"]` lets the analysis
keep it out of the blame and out of the background-CPU signals (the listed totals, and the machine-wide reading
minus the game): its sampling is the measurement's cost, never "another program using the CPU". The session writes
it from handle-free snapshots, at every status tick from `TOOL_SIGHT_S` (0.5 s) on and once more just before the
stop, sharing each tick's snapshot with the liveness check (a whole-system snapshot costs several milliseconds:
docs/research/overhead.md, section 5.3): this process and its venv launcher with what they started (PresentMon,
nvidia-smi), each `SessionOptions.tool_procs` root (the relay) and each root `tool_roots(snapshot)` finds (the
window's WebView2 browser processes, which a recovery replaces) with what those started, and each `tool_alone`
process by itself (lag-doctor's window, whose other children stay countable);
never the game's own tree. Roots and lone processes count only while they are the process named (pid and create
time). It holds at most `MAX_TOOL_PIDS` (64); when one more is seen, the capture's notes say so. A `tool_roots` that
raises leaves the rest listed, and the notes say lag-doctor could not find some of its own processes.

### Collector specifics

**frames (PresentMon, PM 10).** Command (argv list, never a shell; PID validated `0 < pid <= 0xFFFFFFFF`,
because `0` or junk means *every process*):
`--process_id <PID> --output_stdout --no_console_stats --qpc_time --track_frame_type --track_hybrid_present
--session_name lagdoctor --stop_existing_session --terminate_on_proc_exit`. Never `--track_pc_latency`: it switches on
the latency-ping code inside games built with NVIDIA's PC Latency markers, for data lag-doctor does not keep
(`docs/research/overhead.md`, section 5.1; DECISIONS 2026-11-09).
- Parse by header name, never position; decode per PM 10 *Parser rules* (latin-1 on a pipe; BOM-sniff
  otherwise); rebuild the column map on every header line; count malformed and rejoined rows.
- Map: `TimeInQPC`→`t`, `MsBetweenPresents`→`frame_ms`, `MsCPUBusy`→`cpu_busy_ms`, `MsCPUWait`→`cpu_wait_ms`,
  `MsGPULatency`, `MsGPUBusy`, `MsGPUWait`, `MsBetweenDisplayChange`→`display_ms`,
  `MsCPUBusy + MsUntilDisplayed`→`display_latency_ms`, `MsAllInputToPhotonLatency`→`input_latency_ms`,
  `MsAnimationError`→`anim_error_ms`, `PresentMode`, `PresentRuntime`, `SyncInterval`, `AllowsTearing`,
  `SwapChainAddress` (as `"0x…"` text), `FrameType`, `HybridPresent`. `displayed` = 0 when `MsUntilDisplayed`
  is NA, else 1. Store `None` for NA, and for the zeros PresentMon writes in place of missing values
  (`MsCPUBusy`, `MsCPUWait`, `MsBetweenAppStart`; `MsGPUBusy` and all CPU columns on frames whose `FrameType`
  is not `Application`).
- Only the pinned 2.6.0 bytes ever run: before every launch (the clean-up helper too) the exe's SHA-256 is
  checked through a handle that refuses writers, held until the process has started, and the launch uses that
  handle's final path (GetFinalPathNameByHandleW), so a folder junction re-pointed after the check cannot
  redirect it.
- Which copy: the one lag-doctor's installer put beside the code first (`setup.bundled()`: `PresentMon\` next to
  the `lagdoctor` package, `C:\Program Files\lag-doctor\PresentMon` in an install), else the per-user download
  (`%LOCALAPPDATA%\lag-doctor\presentmon\2.6.0`, made by `lagdoctor setup`). `ensure_presentmon`, `watch` and a
  `PresentMonSource` given no exe all follow that order. An installer's copy that fails its check raises
  `BrokenInstall`: setup says to install lag-doctor again and offers no download, which would route around a damaged
  install.
- Stop (PM 7.4): `CTRL_BREAK_EVENT` to the `CREATE_NEW_PROCESS_GROUP` child when we share a console; else, or
  if it has not exited in 10 s, a second PresentMon `--terminate_existing_session --session_name lagdoctor`
  (exit 0 stopped, 7 none); only then `kill()` plus the same cleanup. Never `terminate()` first: it leaks the
  ETW session. Keep draining both pipes until EOF.
- Start failure: exit code 6 is ambiguous (PM verify log); classify by stderr text ("access denied" →
  `unavailable` "needs admin rights or Performance Log Users"; "already running" / "error code 183" → retry
  once after `--terminate_existing_session`). A crash exit (outside 0–7) gets the same session clean-up as a
  kill.
- Watch the game ourselves (`target.is_alive`; without an `is_alive`, the game's PID still being in
  `ntquery.pids()`), because `--terminate_on_proc_exit` cannot fire if anti-cheat strips PresentMon's handle
  (PM 8.1). PresentMon ending by itself with exit 0 while the game still runs
  (its session was stopped from outside) makes the source `partial`, with the time frames stopped.
- `etl_file=` runs `--etl_file <path>` instead of `--process_id` (no rights needed): used by tests against
  the gold captures in PresentMon's repo.

**system (WT 11).** One sampler thread at 4 Hz (the first tick is a baseline, so rows start about 0.25 s in;
about 16 ms and 5–6 % of one CPU per tick here):
- One `PdhQuery` with the WT 11.1 counter list plus `\GPU Process Memory(*)\Shared Usage` and
  `\PhysicalDisk(*)\Current Disk Queue Length`, which S needs. Never `% Processor Time`, `% Idle Time`,
  `\Process(*)`, `\Thread(*)`, `\System\*` or `\Network Interface(*)` (WT 11.3). Items with CStatus NEW_DATA
  count as valid.
- One `Snapshotter.snapshot(threads_for={game pid})` per tick. Per-process and per-thread CPU are the delta
  over the last tick (about 250 ms), stored sharp so a 150 ms hitch shows in the tick that holds it; clamp each
  thread to 100; key by (id, CreateTime). Thread times move in 15.625 ms steps (WT 3.5), so the analysis judges
  saturation over ≥ 1 s (the mean of 4 ticks), never from one tick. `game_top_thread_pct` is each tick's busiest
  thread, kept for lag events; of several threads about as busy it is whichever the clock ticks favoured, so four
  at 75 % read 86 %. `game_lead_thread_pct` is the share this tick of the thread that had the most CPU over the
  ticks of the previous second, picked before this tick is read (`sysmon._lead_thread`), and the bound judges it
  (`frames.busiest_column`); a capture saved before it has only the per-tick column, an upper bound.
- The `game_*` columns are the target process only. Every other process, the game's own child processes
  included, counts as "other" (a child that burns CPU is still competing with the game's render thread).
- GPU Engine: keep per-sample values unclamped, average over the trailing 1 s, clamp only the average
  (single samples reached 3,652 %, WT verify log). Game GPU % = the game's busiest engine type on its adapter.
- `cpu_total_pct` / `cpu_max_core_pct` from `% User Time + % Privileged Time` per CPU over 1 s;
  `cpu_perf_pct` from `% Processor Performance`, `cpu_perf_limit_pct` from `% Performance Limit` (_Total);
  `thermal_limit_pct` = lowest `% Passive Limit`; `dpc_pct` / `interrupt_pct` = busiest CPU. A PC with no ACPI
  thermal zone (its set lists no instance on every tick whose collect worked, or the set is not registered:
  `PDH_CSTATUS_NO_OBJECT`) keeps the thermal columns None and its status `ok` with a note (`sysmon.NO_ZONE`), which
  the Not measured list names once as the CPU's heat limit; a zone that read and then listed none, or fails another
  way, is a failed reading as before.
- `cpu_power_w`: the processor package's power over the tick, in W, from `\Energy Meter(*)\Power` (Windows' RAPL
  meters, "average power over each sampling interval in milliwatts", so each tick's own value, never a trailing
  mean): the sum of every `RAPL_Package<N>_PKG` instance (any N, any case: a PC with two sockets adds both), never
  `_Total` (its Power read 0 here and its Energy adds every meter, the package's parts twice), the cores (`PP0`),
  the graphics (`PP1`) or `DRAM` (which reads 0 on a laptop). Read through `(*)`: an explicit instance that does not
  exist is added without error and reads nothing. A package that failed, or a sum not over 0 and under
  `sysmon.CPU_MAX_W` (1,000 W), is None: a meter that was not read reads 0. The figure is the whole chip's: cores,
  the integrated GPU (which drives a hybrid laptop's panel) and the rest of it. Readable unelevated (measured
  2026-12-03 on this laptop, where the Power counter matched the package's Energy counter's own deltas to 0.06 W).
  A PC whose energy meter lists no processor package (none listed, only other meters, or the set not registered:
  `PDH_CSTATUS_NO_OBJECT`) is hardware it lacks, as the thermal zone is (`sysmon.HARDWARE_NOTES`): the column stays
  None, the status `ok` with a note (`sysmon.NO_POWER_METER`), and the Not measured list names the processor's
  power once; a package that read and then went is a failed reading. Other hardware, virtual machines and GitHub's
  runner are unmeasured.
- `game_focused` from `windows.foreground_pid() == game pid`.
- `game_pids` (reported for the network tracker) = the target plus any process whose `ppid` chain leads to
  it, `create_time` checked so a reused PID never joins.

**gpu (WT 4.4).** NVML via ctypes at 1 Hz, started only when the game's adapter is the NVIDIA GPU or still
unknown (do not wake a sleeping dGPU, WT 11.5.7). Where the adapters read at the start are a list naming no NVIDIA GPU,
the session records the source `off`, "Windows lists no NVIDIA GPU on this PC" (`session.NO_NVIDIA`; a failed adapters
read writes nothing), and the reports leave the NVIDIA charts out and say why once, in Not measured. NVML refreshes its values together every ~500 ms, so each row
is read just after a refresh (a rate between free-running reads is quantised). `nv_throttle_pct` =
Δ(cumulative sw_thermal + hw_thermal + hw_power_brake ns) / Δt, and `nv_power_cap_pct` the same for
sw_power_cap, which during GPU-bound play is the design limit, not throttling (LC 4.1, 4.2); a share over an
unaligned read is None. `nv_reasons` names the active reason bits; `nv_power_w` at or below 1 W is None.
Fallback when NVML is unavailable: `nvidia-smi --query-gpu=… -lms 1000` streaming (never one-shot calls), in a
kill-on-close job so it dies with lag-doctor; `status` says which ran. `nvmlDeviceGetDisplayActive` stays out
of the loop.

**fans (docs/research/asus-fans.md).** An ASUS laptop's CPU, GPU and middle fan speeds once a second, on a thread
of its own, in every recording on any PC. `winapi/atkacpi.py` opens the ASUS System Control Interface driver's
device (`\\.\ATKACPI`) with no access rights (enough, and no admin: measured) and sends one kind of call only,
DSTS (device status, a read) on a fan's id; the same device takes DEVS (set) on the same ids, which can pin a fan
at full speed, so `_call` refuses any buffer that is not a fan read before it reaches DeviceIoControl, and
`tests/test_fans.py` holds that nothing else in `lagdoctor/` names the device, its control code or the set
method. A status's high word must be 1 (present); the low word is hundreds of RPM. A fan the firmware says the
laptop lacks (no presence word, or the driver's ERROR_INVALID_FUNCTION, as a two-fan laptop answers for the middle
fan) is never read again and stays None; a failed reading is None for that second (`partial`, counted); 0 RPM is
a fan standing still. No device (any other PC, CI's runner): `unavailable`, "this PC has no ASUS System Control
Interface", and the reports leave the fan chart out and say why once, in Not measured
(`labels.sources_without_hardware`). A device that answers for no fan: `unavailable`, and no rows are kept.

**network (NE 1–3, 8).** One row per 0.5 s probe round: the gateway, the internet anchor (`1.1.1.1`,
configurable) and the game server (once `net_flows` reports one, or `--server`) are each pinged once per
round on their own worker (blocking `IcmpSendEcho2`, so use enough workers that a lost probe never delays the
next round). RTT `None` = no reply within 1000 ms; `probes`/`lost` count them, `from_t` says when probing a
target began, so "not probed" never reads as "lost". Wi-Fi quality, retries and channel and the NIC octets
(`GetIfEntry2`) are read every round; `best_route` every 5 s (a VPN egress is reported); ACM
`scan_complete` notifications are timestamped into `wifi_scans` (None when the notifications could not be
registered, so "no scan" is never claimed unmeasured). Steam `logs\content_log.txt` is tailed
for "Current download rate" lines (each placed at its own time stamp); `steam_log=` overrides where that log
is. Delivery Optimization is not read (it would mean a PowerShell spawn
during play). Location-gated calls are never made: the BSSID column holds per-session labels ("AP 1"), never
a MAC address, and only when the OS already allows location. `nic_rx_bps`/`nic_tx_bps` are bytes per second.

**net_flows (NE 4, 5).** One real-time session `lag-doctor-net` with Microsoft-Windows-Kernel-Network
(IPv4 + IPv6 keywords, level 4); orphan stopped by name at every start and in `finally`. Filter by the
payload PID (a PID scope filter does not work for kernel providers, NE 4.5), compute inter-arrival from
`EventHeader.TimeStamp` with a 2 s reorder buffer, classify the remote end against the local address set,
and pick the server flow and gaps per NE 4.6. Until an elevated self-test (one UDP and one TCP DNS query for
example.com to 1.1.1.1:53, sent once when the real session starts) proves which field is the remote address,
`layout` is "unverified" and the report says so. A VPN may let DNS reach only its own servers, so when 1.1.1.1 does
not answer both queries, the self-test asks in turn at most `MAX_FALLBACK_SERVERS` (2) of the DNS servers Windows
lists for the interface toward it (`route_dns_servers`: `iphlp.best_route`, then `iphlp.dns_servers`, read from
GetAdaptersAddresses' DNS server list), each off this PC (`selftest_fallbacks`: no loopback, link-local, site-local,
multicast, unspecified or reserved address, none of the PC's own). A server that answered both decides, its events
seen or not; one that did not is never waited on. Health's `selftest` keeps the deciding try in `traffic`, any before
it in `earlier`, why the fallback list could not be read in `fallback_error`, and the reason "no answer to its DNS
queries" (with how many servers it asked) when none answered.
- Only UDP flows of the game's PIDs are timed; TCP counts toward per-process bytes, retransmits to health.
- Gap kinds when several apply: local over delay over loss (local = our own send silence covers at least
  half of the receive gap). A packet delivered later than the reorder window cannot make a phantom gap: a gap
  whose span holds one is left out (and counted), and the status turns partial. A consumer that died before
  `stop()` keeps the final status partial, with when (`health.consumer_stopped_t`).
- At the end, a server whose last packet is older than its gap threshold while our own packets went on for at
  least 1 s more gets an "open" gap: the connection was lost. If our sending stopped too, the game left the
  match (no gap).

## The capture file (model.py)

`Capture.save` writes gzip-compressed JSON atomically (temp file + replace; a failed save leaves no temp
file). `Capture.load` checks the gzip magic, decompresses at most 2 GiB, and raises `CaptureError` (a
ValueError) with `.kind` = "foreign" (another schema family), "newer" (`lagdoctor.capture/N` above 1),
"damaged" or "too_large". Unknown keys from a newer build are dropped with a note in `capture.notes`, so an
older lag-doctor can still read a newer capture of the same format.

`note` (str or None, added after the format's first build) is the player's note from `watch --note`. A capture from
before it loads with None; one holding another type is "damaged", as any field of the wrong type is. Read back it goes
through `clean_note`, so text a file holds is shown only as printable characters, and a note longer than `NOTE_MAX`
(a newer build's) is cut to it, ending in "...", never refused.

`start_key` (dict or None, added after the format's first build, as `note` was) is watch's start key as it was used
(M5): `{key, registered, window_s, at}`, `at` the press that counted in seconds from t = 0, to the millisecond, or
None when none came; None for a recording without one. One of another type is "damaged"; a dict whose values do not
add up only measures nothing (`crop.key_part` says the record is damaged, and the whole recording is analysed).

`fans` (C columns, added after the format's first build, as `note` was) holds an ASUS laptop's fan speeds: `{}` on
another PC and in an older capture; one of another type is "damaged". The measured part and a moment's window cut it
like the other tables (`crop.TABLES`, `window.TABLES`).

`span` is not in the format: only a copy cut to part of the recording has one (analysis/crop.py), `save` refuses such a
copy, and a file holding a `span` key loads as the whole recording, the key named in the note above.

## Inventory keys (capture/inventory.py)

`collect(target=None, process_names=None, *, registry=None) -> dict`. `None` means unknown. Rules and the
report read exactly these keys, plus `errors` `{section: reason}` for each section that could not be read
(the session copies them into the capture's notes). `process_names` are the running image names from the
session's snapshot (for `oem.tools`; None without them). `registry` lets tests point every read at the sandbox.
`settings.game_mode` is True when AutoGameModeEnabled is absent (the Windows default, WT 8);
`background_recording` is None when HistoricalCaptureEnabled is absent.

```
os        {name, build, ubr, version}                    e.g. {"name": "Windows 11 Home", "build": 26200,
          "ubr": 4321, "version": "25H2"}: ubr (the update revision, CurrentVersion's UBR) names the cumulative
          update Windows Update last installed, version is DisplayVersion; each None when absent or of another type
cpu       {name, cores, threads, hybrid, p_threads, e_threads}   GetSystemCpuSetInformation EfficiencyClass
ram_gb    float                                          GiB to 0.1, GlobalMemoryStatusEx (winapi/memory.py)
laptop    bool|None                                      a system battery is present (GetSystemPowerStatus): False is
          a desktop, None when Windows did not know; the rules word laptop-only advice by it (rules._Env.laptop)
bios      {version, date}                                HKLM\HARDWARE\DESCRIPTION\System\BIOS's BIOSVersion and
          BIOSReleaseDate (month first) as "2021-04-07"; the firmware's own fields (SMBIOS type 0), read unelevated.
          Nothing else from that key (the system's and the board's names, the SKU); the version itself can carry the
          board's model code (an ASUS one does), as the CPU's and the GPUs' names name their parts. No serial number
          is read
lagdoctor {version, kind, commit}                        which build of lag-doctor made the recording
          (lagdoctor/build.py): kind "installer" (the install's lag-doctor-build.json, which CI's build writes),
          "checkout" (HEAD and its ref read from .git as files) or "other" (a wheel); commit the 40 hex digits, None
          when not known. Never a path or a branch name
adapters  [ … winapi.dxgi.list_adapters() … ]            software adapters dropped
displays  [ … winapi.display.list_displays() … ]
power     {scheme_guid, scheme_name, schemes: [[guid, name], …], slider, personality, effective_mode, on_battery,
           battery_pct, saver, plan}                     slider = slider_mode() for the current power source;
          personality = scheme_personality() of the active plan for that source: only "balanced" has the slider,
          so on the others slider is None and the report says the plan has no power mode (None = not read);
          plan = power.plan_settings() of the active plan: rules judge a plan by these, by its name only when
          a capture has none (an ASUS plan named "Silent" set the CPU exactly as Balanced does here)
power_end the same keys as power                         read again as the recording stops (inventory.read_power,
          from Session.run's stop, before any collector stops: what held while the game ran, not what a closed game
          leaves); a section it could not read is None inside it, its reason in errors as "power_end.<section>" and
          a note; absent in a capture saved before this read, or where the read failed (a note says so). tests/
          conftest.py stands in for session._read_power_end, so a test's made-up inventory never meets this PC's
          own settings (a session in a child process sets the same stand-in, as test_cli.py's CONSOLE_CHILD does)
settings  {game_mode, game_dvr, background_recording, hags, windowed_optimizations, vrr, memory_integrity}
          bools or None; hags = for the game's adapter (else any discrete adapter)
game      {exe, drive, media, free_gb, gpu_preference, monitor_device, launcher, exe_bytes, exe_modified, drop_ins,
           unreal}
          gpu_preference: 0 let Windows decide, 1 power saving, 2 high performance, None not set;
          launcher: "steam"/"epic"/"other"/None from the exe path;
          exe_bytes, exe_modified: the exe's size and modified time (ISO 8601 with this PC's offset), so a game
          update between two recordings shows;
          drop_ins = capture/gamefiles.drop_ins(): {folder (the exe's), files, more}: the DLLs beside the exe named
          as one Windows keeps in System32 (gamefiles.PROXY_DLLS, none on KnownDLLs), the .asi plugins there and in
          the loader's scripts, plugins and update folders (one subfolder deep), and their settings
          (gamefiles.LOADER_CONFIGS, <dll>.ini, <plugin>.ini, UE4SS's Mods\mods.txt beside its dwmapi.dll);
          unreal = gamefiles.unreal(): {found, project, looked_in, config, config_more, mods, mods_more}: found
          False when the exe is not in <project>\Binaries\Win64|WinGDK beside the project's Content\Paks or the
          install's Engine\Binaries; config: every .ini in Saved\Config\<WindowsNoEditor|Windows|WinGDK> of each
          looked_in folder (LOCALAPPDATA's and Documents\My Games' folder of the project's and the install folder's
          name, and the project folder); mods: the .pak, .utoc and .ucas files in Content\Paks\~mods (two
          subfolders deep);
          a file: {path, name (relative to its folder; the bare name for config), bytes, modified, sha256, why}:
          sha256 None with why "larger than 32 MB", "past the 256 MB read for one recording", "out of time" (5 s
          for the whole check, from its start), "kept online only, so it was not read" (a OneDrive placeholder,
          judged from the folder listing, never opened), "it changed while it was read" or "could not be read
          (...)"; *_more and more: files past the 100 listed. A folder that exists but cannot be listed, or the
          user's folders that cannot be found, leave drop_ins or unreal None with the reason in errors
          ("game.drop_ins", "game.unreal", "game.exe_file"); a folder that does not exist holds nothing. None of
          it opens the game's process.
oem       {tools: [names of running OEM utilities, e.g. "ArmouryCrate.Service.exe"]}
nvidia_profile {state, why, scope, own_profile, profile, global_profile, settings}   NVIDIA's driver settings that
          applied to the game (winapi/nvapi.read, read only), read on a thread of its own started as collect() begins
          and waited for by NVIDIA_PROFILE_TIMEOUT_S (5 s from its start; a whole read took about 0.3 s here). state
          "read", or "unavailable" with why ("no NVIDIA driver: ..." without nvapi64.dll, "the NVIDIA driver found no
          NVIDIA GPU"), a fact of the PC and never an errors entry (CI's runner has no NVIDIA driver). scope "game"
          (the target's exe, an absolute path, was looked up) or "global" (no exe known, as in `check`: only the global
          profile was read, and the reports say so); own_profile whether a profile of its own names the game, profile
          its name, global_profile the current global profile's. settings {max_fps, vsync, vsync_tear_control,
          prerender, power, shader_cache, shader_cache_size, gsync, optimus} (nvapi.SETTINGS, ids NVIDIA's header
          documents), each {game, from, global}: the value for the game (None in scope "global"), where it came from
          ("game": its own profile; "global": the global profile, also for a program without a profile of its own;
          "default": set in no profile, so the header's _DEFAULT value), and the global profile's value; a value that
          is not a number is None with from None. A read that fails or misses its deadline leaves it None, its reason
          in errors["nvidia_profile"]. A capture from before this read has no key.
network   {name, kind, band, channel}                    filled by the session from the network collector
fans      {fans: ["cpu", "gpu", "mid" the firmware has]}       filled by the session from the fans collector
nvidia    {name, clock_max_mhz, mem_total_mb, temp_target_c, power_default_w, driver}   from the gpu collector
          power_default_w: the GPU's default power limit (NVML), so a mode that lowered the enforced limit shows;
          driver: NVIDIA's own number for the driver ("591.86", nvmlSystemGetDriverVersion; None through nvidia-smi),
          the one NVIDIA driver the PC runs, which Windows calls 32.0.15.9186
```

## Target selection (capture/target.py)

```python
def find_target(name: str | None = None, pid: int | None = None, auto: bool = False,
                sample_s: float = 2.0) -> dict
# {pid, create_time, name, exe, window_title, monitor_device, adapter_luid, how: "pid"|"name"|"auto",
#  candidates: [{pid, name, gpu_pct, has_window}]}; raises TargetNotFound with the reason
def is_alive(pid: int, create_time: int) -> bool        # NtQuerySystemInformation snapshot, no handle;
                                                        # OSError when Windows cannot say (the session then
                                                        # keeps recording and asks again a second later)
def game_pids(pid: int, create_time: int) -> set[int]   # the target and its descendants
```
- by `pid`; by exe `name` (case-insensitive; several matches → the one with the most 3D-engine use); PID 4 and
  lag-doctor's own process are refused, and name/auto modes skip lag-doctor and its ancestors;
- `auto`: highest 3D-engine use over a `sample_s` PDH sample among processes that own a visible,
  uncloaked top-level window of non-zero area (console windows do not count: they name their client's PID)
  and are not on the ignore list (shell, terminals, browsers and web views, launchers, chat, capture and
  overlay tools, OEM utilities, the tool itself; python.exe stays allowed, LagLab is one). It needs at least
  2 % mean 3D use, and candidates within 1 point are tied (both inferred). A busy 3D engine alone is not a
  game: CUDA compute shows as `engtype_3D` (WT verify log). Ties go to the foreground window's process.

**Play's folder wait** (LAUNCHER-PLAN M6): a store starts the game, so lag-doctor waits for it by its install folder.

```python
def check_folder(folder) -> str                  # the folder in Windows' form; ValueError says why not
def folder_forms(folder) -> tuple[str, ...]      # it, plus its real path through a junction or subst drive; opens
                                                 # the folder (never on a network drive); the player's side only
def check_forms(folders) -> tuple[str, ...]      # 1 to 4 forms, each checked again
def program_reason(image: str | None, folders: tuple[str, ...]) -> str | None   # why a program is under none of
                                                 # them; None if it is under one. The folder rule's one test
def folder_reason(image, folder) -> str | None   # the same against one form; in_folder(image, folder) -> bool
def running_from(folders, procs=None) -> dict    # this session's processes from the folder, now (Play's
                                                 # pre-flight): {running: [{pid, create_time, name, exe}],
                                                 # unreadable: [{pid, create_time, name}]}
def wait_for_target(folder, *, folders=None, since=None, deadline_s=300.0, cancel=None, on_status=None, exclude=(),
                    pick=None, own=(), resolve=True, clock=time.monotonic, sleep=None) -> dict
# find_target's dict with how "folder", plus folder, folders (the forms matched) and judged_by ("3d" | "window");
# raises TargetNotFound (how far it got by the deadline, and what could not be measured), WaitCancelled (cancel set,
# or pick chose nothing), ValueError (an argument), OSError (processes or windows unreadable 3 rounds in a row)
def hold_target(found, *, hold_s=20.0, cancel=None, clock=time.monotonic, sleep=None) -> str | None
# Play's re-arm: None when the chosen process still runs and owns its window at the hold's end, never having stopped
# drawing; else why not (it exited, closed its window, stopped drawing). Raises as the wait does
def wait_for_game(folder, *, folders=None, since=None, deadline_s=300.0, own=(), resolve=True, hold_s=20.0,
                  aim=None, cancel=None, on_status=None, pick=None, clock=time.monotonic, sleep=None) -> dict
# the wait, the hold and aim, again until one holds and aim takes it, inside one deadline (watch --wait-folder)
def filetime_now() -> int                        # the system time in create-time units (100 ns since 1601)
```
- **The folder** comes from library files any local account can write, and the rule takes in every program under it,
  so `check_folder` takes only a plain local drive path below the root, outside the Windows folder, with no `.` or
  `..` part and no name Windows would change or refuse. A program is under it when its image path, slashes and case
  folded, starts with the folder and a separator (`Game 2` is not under `Game`). Windows names a program by the path
  it was opened through, junctions and subst drives resolved, so `folder_forms` adds the folder's real path. It
  opens the folder, and refuses one on a network drive before that (a sleeping server could hold the call), so it
  runs on the player's side before the UAC prompt; the prompt approves its forms and the relay never resolves a path
  the player can change. `program_reason` writes an 8.3 short name in the image's path out long first
  (`winapi.folders.long_path`), except with `resolve=False`, as the relay asks it: there it would read those folders
  with administrator rights, so the path is compared as Windows gave it. An image path Windows leaves in NT form (a
  volume no drive letter or folder names) or a share never matches, and says so. The Windows folder `check_folder`
  refuses is Windows' own answer (`GetSystemWindowsDirectoryW`), never the SystemRoot variable.
- **The wait** opens no process. Each process created after `since` (default: 2 s before the call; Play passes the
  relay's create time) has its image path read once, through `ntquery.image_path`; a failed read is tried again, up
  to 3 times, and then counted. A process counts when `program_reason` puts it under one of the forms, it runs in
  lag-doctor's Windows session, its name is not on the ignore list, and it is not in `exclude` (a launcher the caller
  already tried). The GPU is sampled (1 s) only while such a process owns a window that counts for auto mode, and
  the process must still own it after each sample. The game is the first to draw at least 2 % of a 3D engine on two
  samples in a row, so stubs, bootstrappers and store relaunches, which never draw or exit, are passed over for as
  long as they run. A sample with no reading changes no count, and still takes a sample's time when it fails at
  once; three in a row make a window that stays for two rounds enough, and `on_status("windows-only", {why})` says
  so. Several at once go to `pick` (default: the busiest, ties to the foreground). The other stages are heard once
  each: `waiting`, `started` and `window`, with the first process's pid and name. The deadline's reason names only
  the programs that reached its stage, and counts what could not be measured: unreadable paths, paths with no drive
  letter, paths in 8.3 short names compared as written, samples with no reading. With the relay (watch
  --wait-folder) it judges as the relay will (a test runs both on one made-up machine and pins that they agree):
  `own` passes over every process in lag-doctor's own trees (the recorder's and the relay's, `RelayLink.own`), never
  reading their paths, and `resolve=False` compares a path as Windows gave it. With `expand_short` (only in a
  window without administrator rights) a path in 8.3 short names is still written out long, for this alone: a
  program of this session that is then from the folder is told once (`short-name`, pid and name) and counted,
  since it may be the game the relay would refuse. `running_from(resolve=)` follows the same rule.
- **The re-arm** (`wait_for_game`, the recorder's): a launcher in the folder that draws can win the wait, so the
  process chosen is held for `target.REARM_HOLD_S` (30 s from its choice, the owner's feel number) by `hold_target`, which
  samples the GPU as the wait does: it fails when the process exits (or its number now names another process), owns
  no window that counts, or draws under 2 % on two samples in a row (a sample with no reading changes no count, and
  once the wait judged by windows alone, so does the hold). A failed hold waits again without leaving the process out,
  so a game that blocks its drawing while it loads, or makes its window again, stays findable; a launcher that draws
  on and off is only chosen again. Then `aim(found)` (watch: `RelayLink.aim`) returns None to take it or (why, retry)
  to refuse it, which waits again and leaves it out only when `retry` is False; aim raises TargetNotFound when no more
  games may be named, said after why the last one before was not taken. One deadline covers it all: each wait gets what
  is left of `deadline_s` (a `pick`'s time included) and none starts once it is spent; a hold begun before it still
  runs out. `since` is taken once, before the first wait, and the forms are worked out once, so a game that starts
  while a launcher is held is found by the next wait. `on_status` also hears `holding` {pid, name, seconds}, `rearm`
  {pid, name, why} and `refused` {pid, name, why, retry} each time, and each wait's `waiting` again.
- **`accept_target`'s folder mode**: `accept_target(procs, pid, create_time, session=, folders=, since=, image=,
  own=, resolve=)` takes a process that runs as that exact process in `session`, is in none of the trees of `own`
  (lag-doctor's own processes, as (pid, create_time)), started after `since` (the relay's own create time) and runs a
  program `program_reason` puts under one of `folders`; `image` is its path, which each side reads for itself.
  Exactly one of `approved=` (M3's running game) and `folders=` is given, and `own=` and `resolve=` go with the
  second. Given the wait's own `folders`, it takes the game the wait found (a test pins that). The relay judges a
  proposed game through `check_proposed` (the relay section above), which reads the path between two snapshots and
  calls it with `resolve=False`; the recorder asks it first, with the same arguments.

## Analysis

All pure functions over a `Capture`; thresholds from LC 2–5, NE 2 and 4.6 (they are starting points
tagged *inferred* there and are tuned against LagLab, never silently).

```python
# analysis/frames.py
def main_chain(cap, chain=None) -> dict[str, list]  # F columns of the swap chain with the most displayed frames, and
                                                    # HIDDEN beside them (time behind another window, below); of
                                                    # `chain` instead when the capture has it (the app draws the chain
                                                    # its diagnosis used: a part can run on another)
def frame_stats(fr, duration_s) -> dict             # the frame keys of Diagnosis.stats
def bound(cap, fr, events) -> dict                  # LC 3.4, steady windows only (event frames excluded):
# {verdict: "gpu"|"cpu_main"|"cpu_all"|"waiting"|"vsync"|"capped"|"mixed"|"unknown", r, ft_ms, gpu_ms,
#  busiest_thread, cpu_share (the game's CPU over every logical CPU), cap_fps, refresh_hz, vsync: bool|None,
#  vrr: bool|None, confidence, notes: [str], steady_fps, headroom (below) | None,
#  gpu_probable: {seconds, share, windows, marks, marks_busy, holds} | None (no frame timing, verdict unknown)}
def headroom(b, shared) -> dict | None              # how far the other sides are from their limits (Headroom):
# {steady_fps, gpu_fps, cpu_fps: [low, high] | None, cpu_from: "thread"|"all_cores", display_fps,
#  steps_fps: [refresh / k ...] | None, limit: "gpu"|"cpu"|None, next: "cpu"|"gpu"|"display"|"cpu_or_display"|None,
#  speedup: [low, high] | None}
# analysis/events.py
def find_events(cap, fr, stats) -> list[LagEvent]
# analysis/attribute.py
def attribute(cap, fr, events, bound) -> dict       # fills ev.causes (best first) and ev.detail["why"];
                                                    # returns {cause: {a, n, share, lift, label}} (LC 5.2)
def nvidia_depth(cap, keep=None) -> dict | None     # {readings, clock_mhz, clock_max_mhz, power_w, power_limit_w}:
                                                    # medians over the readings not naming gpu_idle that keep() takes
# analysis/rules.py
@dataclass
class Rule:  cause: str; family: str; needs: tuple[str, ...]; gate: str | None; fn: Callable
RULES: list[Rule]
def run_rules(cap, ctx: dict) -> tuple[list[Finding], dict[str, str], dict[str, str]]  # findings, cleared, unchecked
# analysis/diagnose.py
def diagnose(cap) -> Diagnosis
# analysis/crop.py (M5: the measured part, below)
def check_span(cap, t0, t1) -> tuple[float, float]  # the span crop cuts; ValueError (one clause) for anything else
def crop(cap, t0, t1, how="set") -> Capture         # `cap` cut to [t0, t1] for diagnose(); how: "key" or "set"
```
`ctx` = `{"frames": main chain, "stats", "bound", "events", "event_causes": attribute()'s summary}`.

### The measured part (analysis/crop.py)
A recording starts when the game is found, so it holds the game starting up (shader preparation, menus, loading).
`crop(cap, t0, t1)` returns a new Capture holding only what happened from t0 to t1, and the unchanged `diagnose()`
runs on it (`docs/LAUNCHER-PLAN.md`, "Measuring the right part"; DECISIONS 2026-11-09).
- **Times stay the recording's own** (seconds from its t = 0), so a cropped diagnosis's events, marks and moments land
  on the whole recording's charts as they are, and a time a report shows is the one the status line showed.
  `duration_s` becomes the span's length; the Capture's `span` is `{from_s, to_s, recorded_s, how}`, which diagnose
  copies into `stats["span"]`. Code that reads `duration_s` reads a length, never an end: the rules count "from the
  start" from `_Env.start` (shader_compile's first third), and their words name `_Env.part`, "the capture" until it
  is cut and "the measured part" after. `tests/test_crop.py` scans every string rules.py and diagnose.py can show
  (each f-string whole) for "in", "of", "during", "over", "through", "throughout", "across" or "for" the capture, the
  recording or the session, and checks a cut diagnosis's shown texts, its headline among them.
- **The cut**: the five tables, the other programs' samples and the lag-key presses keep their rows with
  t0 <= t <= t1, every column kept even where its cut is empty (`analysis.window`); a part that runs to the
  recording's end keeps a press up to 1 s past it, as the recording does. A frame whose own interval began before t0
  is left out (`crop.frames_inside`): any row whose MsBetweenPresents reaches back past t0, and each chain's first
  shown row whose MsBetweenDisplayChange does (it counts from the frame shown before, so after a load whose first
  present was never shown, the next one carries the wait); later rows cannot reach that far. A start set at the end of
  a loading screen would otherwise make the wait a frame of the part. From the recording's own start every row is
  kept, as the whole recording's analysis keeps PresentMon's first. The HTML frame chart counts the part's frames
  through the same function. Each frame row keeps the whole recording's judgement of time behind another window
  (`frames.row_covers`, every chain as `main_chain` judges its own, carried as `Capture.covers` and never saved),
  which the part's `main_chain` takes wherever the part itself can tell (display tracking and a foreground reading),
  so a cover the part's edge cuts is judged as the whole recording judged it, never again on what is left; a
  frozen screen (`FRONT`) that began before t0 is left out, as `frames_inside` leaves such frames out. A table
  source with rows, but none in the span, becomes `unavailable`, "it recorded
  nothing in the measured part", and the rules' "needs X" reasons then say it "recorded nothing in the measured part"
  rather than "was not recorded"; a source that failed keeps its own reason.
- **net_flows** (`crop.NET_FLOWS`, one decision per key the collectors write, which a test holds to
  `session.NETWORK_FLOW_KEYS` and `FLOW_KEYS`): the lists of times are cut (`lost`, `wifi_scans`, `downloads`,
  `server_rx`); each server gap is clipped to the span and one wholly outside it is gone, a gap that began before
  the span keeping when it began as a fourth field, which events.py reads as `detail["since"]` (so the headline says
  the server "had stopped answering before the measured part, at 1m", never the part's start); the server flow keeps
  its record with its four packet and byte totals None and its first and last packet clipped, and when the flow
  recorded (the server for the most seconds) came wholly outside the span, the span's own packet bins say when packets
  came; with none of those and no server gap in the span, `in_part` is False, and `server_lag` says "the game
  server's packets all came outside the measured part" instead of guessing a TCP-only game; `probes` are counted
  again (lost, the lost-probe times in the span; sent, those
  plus the span's rows that hold that target's round trip: exact, since the network collector counts a probe as sent
  only when it was answered or lost), None for a capture without the lost-probe times; the per-program and
  per-program byte totals (`talkers`) become None, since they cannot be split by time, and `bandwidth_hog` then says
  so (or that counting stopped with the ETW consumer); of the game's own whole-recording counts (`game_wire_bytes`)
  only those of exactly 0 stay, as 0, since a count of 0 is 0 in any part, and the others become None (all None:
  the key is None), which is what tells an offline game in a part (below); a key this version does not know
  becomes None. None stays None (not recorded) and a
  list whose cut is empty stays a list (recorded, nothing in the span).
- **Refused** (`check_span`; `analyze --from/--to` checks through it, as the app's trim handles would have, had
  the owner not dropped them): ends that are not numbers (an integer too large for a float included), a start before 0 or at or
  after the recording's end, an end not after the start, a part shorter than `MIN_SPAN_S` (11 s, to the millisecond:
  a second past frames.BOUND_MIN_S, since a part's steady frames sum to a little under its length and a part of
  exactly 10 s never got a verdict on what limits the game; a refused length is rounded down), and a
  capture that is a part already (its `duration_s` is the part's length); an end past the recording is its end.
- **Never saved**: `Capture.save` refuses a capture whose `span` is set, `span` is not part of the file format
  (`to_json` and `from_json` leave it out; a file holding one loads as the whole recording with a note), and the
  capture file always stays whole. Everything else (the inventory, the target, the notes, `started_at`,
  `clock_origin`) stays as recorded.
- **The start key's part** (`crop.key_part(cap) -> ((t0, t1) | None, why)`, M5's second part): from the press the
  capture's `start_key` kept, for its window, ending at the recording's end at the latest, through `check_span`; how
  "key". With no part, `why` says why ("the start key Ctrl+Alt+S was not pressed in time", "... could not be registered",
  "... was pressed only 6.2 s before the recording ended, and a part needs at least 11 s", a window too short, a
  damaged record) and the whole recording is analysed, both reports and the app's Results saying so, the reports with
  how to pick a part when one can be picked (`labels.unmeasured_note`, `crop.part_pickable`: the length is known and
  longer than a part; the app, which has no command to give, passes `pickable=False`); a
  recording without a start key gets ("" and) no word of one. The end of a watch and a
  later `analyze CAPTURE` both find the part here, so they measure the same one.

### Frames and stats
- Series for stutter detection: `display_ms` over displayed frames (fallback `frame_ms` when display
  tracking is missing; `stats["frames_source"]` says which), LC 2.4. Bound and pacing use app frames only
  (`frame_type` "Application" or None).
- A stall is a jump in `t` between consecutive rows of the chain that the row's own frame time covers less than
  half of (PresentMon can leave only such a gap when several chains exist, PM 10 rule 7). One helper,
  `frames.stall_gaps`, feeds both the events and the stats: each stall is one interval of the series behind
  `avg_fps`, the lows, the worst frame, the hitch/severe/freeze counts and `time_beyond_50_ms`.
- **Time behind another window** (`frames.HIDDEN`, `FRONT`, `hidden_rows`): while another window covers the game's,
  Windows shows almost none of its frames, and PresentMon holds each frame it did not show behind the next shown one,
  whose display change then spans the whole stretch (PM 2.4): the e2e run of 2026-11-09 read a covered LagLab
  drawing 120 FPS as "2 stutters (worst 9483 ms) and low frame rate (13 FPS average)". `main_chain` marks a stretch
  where frames go unshown for `HIDDEN_MIN_S` (1 s) and every foreground reading from a tick after its start to a tick
  before its end (`HIDDEN_PAD_S`) says another window, two at least and none more than `HIDDEN_READ_GAP_S` (1 s)
  apart. The readings nearer its ends are never asked: an Alt+Tab covers the game as it takes the foreground, so the
  reading just before reads "in front". Readings "in front" (or unknown) only at a run's start or only at its end cut
  it there: the game froze in front and then went behind, or came back to the front before a frame was shown. That
  part is `FRONT`, judged as one frozen screen (`stall_gaps`), from the last frame to the last reading "in front", or
  from the first one to the frame that ends it; a reading "in front" in a run's middle leaves the whole run judged. A
  shorter unshown run within a tick of a stretch (`HIDDEN_JOIN_S`), every reading between them "another window", is
  part of it, and two stretches are one when every reading between says another window (read at least once a second)
  and at most half the frames between were shown (`HIDDEN_SHOWN_MAX`: a covered window's frames show in bursts of
  1-12, a visible one shows nearly all); a gap of a second with no frame in it counts as a run (a game that stops
  drawing behind another window). Its frames, and the shown frames ending its runs, are left out of everything the
  frames judge: the display series (so the stats, the stutters, the refresh holds, pacing and the bound's VSync test),
  stalls, the FPS-drop grid (a 1 s window reaching into it is no reading: it never sets the target and ends a drop),
  the cap and VSync verdict behind the FPS-drop target, pacing episodes (none spans one), `dropped_pct`, and the
  steady windows of the bound and the rules (`frames.not_steady_spans`). Nobody saw those frames, and many games slow
  themselves down behind other windows, so they are not judged by when the game presented them either. `hidden_s` is
  the stretches' own time (rows PresentMon lost inside one count), less any `FRONT` part, and the edges' (`EDGES`,
  `frames.hidden_spans` joins them): PresentMon writes no row for a window covered from the start and loses the
  frames after the last one shown, so the time from the capture's start to the chain's first row, and from its last
  row to the last foreground reading, is judged as a run by the same rule, open at those rows (the frames judge
  them) and ended by any frame the game showed on another swap chain. Not after the last row when the recording
  ended because the game exited (`frames.edge_bounds`): a game closing its window first reads another window in
  front until its process ends. A part takes its ends from the whole recording's judgement of that time too.
  Stutters a minute
  count the capture less `hidden_s`; the headline says how much was left out, and with every frame in it frame timing
  reads not measured, with that reason (`rules.no_frames_why`, naming the part). Attribution's quiet baseline leaves
  the same time out (`attribute._quiet_grid`), and so does `background_hogs`' usual CPU figure. Without display
  tracking or foreground readings nothing is hidden: a frozen screen while the game is in front looks the same,
  and is lag.
- `low1_fps` / `low01_fps` = FPS of the average of exactly `ceil(p·n)` slowest frames (never "all frames ≥ the
  quantile", which sweeps in ties, LC 2.5); `p1_fps` = 1000 / P99 frame time, reported separately and labelled.
  Below 1,000 frames the 1% figures are `None` ("not enough frames"), below 10,000 the 0.1% figure (LC 2.6).
  `hitch_rate_bound` (rule of three, 3/n) exists only with zero hitches and no stall.
- Every value read from a capture is bounded (`frames._num_col`, `_bounded`: magnitudes past 1e7 in seconds, ms
  or % are missing), so a damaged capture degrades instead of producing infinite evidence.

`Diagnosis.stats` keys (missing or None = not measured; the report shows "-"):

```
frames, duration_s                         int, float      frames analysed (main chain), capture seconds
avg_fps, low1_fps, low01_fps, p1_fps       float
median_frame_ms, p99_frame_ms, worst_frame_ms   float
stutters, stutters_per_min                 int, float      stutter events (any class); None without frames
hitches, severe_hitches, freezes           int             frames >= 50 / 150 / 500 ms (LC 2.4 classes, nested)
time_beyond_50_ms                          float           sum of (D - 50) over D > 50
hitch_rate_bound                           float | None    3/n when zero hitches and no stall in n > 30 frames
dropped_pct                                float           % of frames never displayed (outside time behind another window)
frames_source                              str             "display" or "present"
hidden_s                                   float           seconds behind another window with almost none of the game's
                                                           frames shown, left out of every frame figure (before the
                                                           first row and after the last too); None without display
                                                           tracking or foreground readings
bound, bound_r, gpu_busy_pct               str, float, float   verdict; r; 100 x median GPU busy / median frame time
steady_fps                                 float           the frame rate outside stutters and FPS drops (bound)
bound_gpu_ms, bound_frame_ms               float           G and FT of r: median GPU busy less the HAGS margin, median
                                                           app frame time, over the steady frames
busiest_thread_pct                         float           the busiest game thread, % of one logical CPU (bound)
gpu_ceiling_fps                            float           headroom: what the GPU's own work allows (Headroom)
cpu_ceiling_low_fps, cpu_ceiling_high_fps  float           headroom: what the CPU could feed, as a range
cpu_ceiling_from                           str             "thread" or "all_cores": which figure set it
display_steps_fps                          list | None     refresh / k down to 20 FPS, where frames sit on whole
                                                           refreshes
next_limit, speedup_low, speedup_high      str, float, float   for a GPU or CPU verdict: the next limit, and how many
                                                           times faster the limiting part must get for it to take over
headroom, headroom_note                    str | None      the sentence and labels.HEADROOM_NOTE, each only when a
                                                           gpu_limit or cpu_limit finding carries it (headroom_line)
gpu_clock_mhz, gpu_clock_max_mhz           float           NVIDIA: median clock, readings not naming gpu_idle; top
gpu_power_w, gpu_power_limit_w             float           NVIDIA: median power drawn, enforced limit, same readings
gpu_heat_pct, gpu_held_by                  float, str      NVIDIA: the share of the time heat or the HW power brake
                                                           held it down (attribute.heat_share, gpu_throttle's own
                                                           figure), and attribute.held_by's words for which; each None
                                                           without readings
fan_cpu_rpm, fan_gpu_rpm                   float | None    ASUS: each fan's median speed (attribute.fan_stats), None
                                                           without readings
cpu_power_w                                float | None    the processor package's median power over the capture or
                                                           part (attribute.cpu_power_stats); None without readings
heat_gpu_w, heat_cpu_w, heat_temp_c        float | None    NVIDIA: what the GPU and the processor gave off, and the
                                                           GPU's temperature, at the heat limit with the CPU and GPU
                                                           fans at full speed (attribute.heat_watts, Headroom); None
                                                           without 60 such readings or a fan verdict of "full"
                                                           (heat_cpu_w, heat_temp_c also without their own
                                                           readings)
refresh_hz, present_mode, runtime          float, str, str     the game's display; most common mode and runtime
swap_chains, main_chain                    int, str        chains seen; the address the analysis used (the
                                                           HTML frame chart draws only that chain)
ping_gw_ms, ping_inet_ms, ping_server_ms   float           medians
jitter_ms, loss_pct                        float           internet anchor: mean consecutive difference; lost / sent
marks                                      list            [{t, events: [ids], causes: [every signal that moved, best
                                                           first]}], one per lag-key press
span                                       dict            {from_s, to_s, recorded_s, how}: the measured part analysed
                                                           (analysis/crop.py); absent for the whole recording
```

### The bound verdict (LC 3.4)
`bound()` judges steady stretches only (frames outside stutters, FPS drops and time behind another window, at
least 10 s and 300 app frames), in order: VSync (displayed intervals quantised on whole refresh periods, SyncInterval not 0 and
AllowsTearing not 1; with k = round(FT/P) >= 2 the hardware is tested against one period: GPU busy past
(k-1)·P gives `gpu`; a busiest thread that is saturated, or whose own CPU time a frame (its share times FT, on the
lead thread only: a capture saved before it says this could not be told when its per-tick figure passes)
passes (k-1)·P, gives `cpu_main`, since a thread VSync holds waits for the refresh and is never saturated; never
`MsCPUBusy`, which counts the game's waits outside `Present()` (PM 3.2); with a note that VSync rounds the rate
down to refresh/k), a frame cap (a regular present cadence: robust CoV, (IQR/1.349)/median per 5 s window, under
3 %, away from k·P, with r < 0.75 and an unsaturated thread), `gpu` (r >= 0.90, or r above 0.75 with FT − G <= 1 ms;
G minus 0.5 ms when HAGS is on for the game's adapter), `cpu_main` (r <= 0.75 and busiest thread, the lead
thread where recorded, >= 0.85 of a
CPU over >= 1 s), `cpu_all`, `waiting`, else `mixed`. A stretch too short for a verdict says what fell short, its
seconds rounded down (`frames._too_short_note`: a 10 s part summed 9.96–9.99 s of steady frames, which read
"10.0 s" beside the 10 s a verdict needs, so a measured part is at least 11 s: crop.MIN_SPAN_S). Without enough steady frames (or none), a 3D engine at >= 95 %
(median of 1 s windows) gives a probable `gpu` with no r, which the rules never count as frame-timing evidence
(`rules._engine_fallback`); otherwise the verdict stays `unknown` and `gpu_probable` (`frames.probable_gpu`)
reads the same fallback per second: the 1 s windows with the engine at >= 95 %, and the marks whose span touches
one. It `holds` with >= 10 % of the windows and >= 10 s, or at half the marks or more; the first real capture's
median was 71 % while the GPU was pegged in its last minutes and at every mark. While other programs keep the
game's GPU >= 10 % busy (`frames.gpu_shared`, LC 4.6), a `capped` or
`waiting` verdict becomes `unknown`: a shared GPU paces a game as evenly as a cap. `bound` also returns
`steady_fps`, the rate outside stutters and drops.

### Headroom (frames.headroom)
The bound verdict names one limit; `headroom` says how close the other sides are to theirs, from the same steady
frames (none with fewer than 300 of them or 10 s), and so roughly how much a faster or cooler part would help:
- **GPU**: `gpu_fps` = 1000 / G (G as r uses it). None while other programs share the game's GPU (`gpu_shared`): G
  leaves their work out (PM 3.2).
- **CPU**: `cpu_fps` = `steady_fps` × [max(1, 0.85 / u), 1 / u], u the busiest game thread's share of one logical
  CPU, or the game's share of every logical CPU (`cpu_share`) where that is busier (`cpu_from`). From 0.85 a thread
  counts as saturated (LC 3.2), at 1 it is. Never `MsCPUBusy`: it runs from one `Present()` to the next, so time the
  game waits for the GPU outside `Present()` counts, and in a GPU-bound game it fills the frame (PM 3.2, LC 0 item 3,
  learnings).
- **Display**: the refresh rate; where 90 % or more of the displayed frames sit on whole refreshes (a fixed-refresh
  screen, under VSync or composition), `steps_fps`: refresh / k down to 20 FPS, the rates at which the pace is even.
- **Next limit**: for a GPU or CPU verdict, the lowest other ceiling (`cpu_or_display` when the CPU's range spans
  the refresh rate) and `speedup` = [next low / limit high, next high / limit low], never under 1, the limit's own
  range running from `steady_fps` to its ceiling (its ceiling alone under a VSync lock, which rounds `steady_fps`
  down). A GPU busy no longer than the HAGS margin (G = 0) has no ceiling to give but is never the next limit: the
  screen is. None where the other side was not measured, or where a CPU verdict did not come from saturated threads
  (VSync's verdict on a thread whose own time a frame passes k - 1 refreshes, and the rules then give no sentence).

The rules say it in one sentence (`rules.headroom_text`), second in the evidence of `gpu_limit` and `cpu_limit`
after their first supporting line, with the screen's even steps after it (`rules._steps_text`) and `labels.HEADROOM_NOTE`
last: "At these settings the CPU could feed about 66-78 FPS, so a GPU about 1.1-1.3x faster would make the CPU the
limit". A GPU that heat alone held down at least 30 % of the time, whose top clock is at least the speedup's high
end above its held clock, adds "heat held this one at 37% of its top clock, so keeping it cooler may be enough" (the
frame rate rises less than the clock, hence "may"). The lines are added after scoring, so they never move a cause's
score. Where the other side was not measured the sentence says the gain is unknown, and why, without the note.

What the estimate cannot see, said by the note ("a rough estimate for this game at these settings ... not a
benchmark") and here: the busiest-thread figure is the lead thread's (`game_lead_thread_pct`, picked on the second
before each tick), but in a capture saved before that column it is the mean of per-tick maxima over all the
game's threads, so several busy threads read as one busier one, more so as thread time moves in 15.625 ms steps
(WT 3.5, about 6 % of a 250 ms tick); and work a game does per second rather than per frame does not grow with the
frame rate. Both make the CPU's figure lean low, as does a game that spins while it waits for the GPU; work that
moves from one thread to another every few seconds can read low, since the lead keeps reading the old thread for
about half a second after each move and the verdict takes the median of 1 s windows (for a thread at 87.5 %, by
where the moves fall against the sampler's ticks and those windows: 44–66 % moving every 1.5 s, 33–88 % every
2 s, 66–88 % every 3 or 4 s, the truth every 5 s or less often), which leans it high. It holds for this game at these
settings only: the real check is a second recording with lighter graphics, read in Compare.

For an NVIDIA GPU held down by heat or power, `gpu_throttle` says how deep, second in its evidence: its median
clock against its top clock and the power it drew against its limit (`attribute.nvidia_depth` over the readings
that named what held it, never the idle ones; "so heat held it back, not its power limit" under 95 % of the limit),
and `gpu_limit`'s heat line adds the median clock. `Diagnosis.stats` keeps the same medians over every reading that
is not idle. When heat held it down and an ASUS laptop's fans were read, a third line says what they did meanwhile
(`rules._fans_text`, `attribute.fans_while`): each fan's median over the NVIDIA readings that named heat and were not
idle, each matched to the fan's nearest reading within `FAN_NEAR_S` (1 s), and its fastest in the part
(`attribute.fan_fastest`: its fastest reading once its `FAN_STRAY_READINGS`, 2, fastest are left out, so a stray
reading or two sets nothing, and never under that median); a reading past `FAN_MAX_RPM` (12,000, G-Helper's own
bound) is corrupt and left out. Where heat alone held the GPU (`attribute.held_by`), a second sentence judges them
(`attribute.fan_verdict`, from the same medians and fastest); where the power brake was named, or NVIDIA's HW
slowdown, which may be either, more cooling may not lift it, and the line stays as it was. No read-only firmware
call gives a fan's top speed or the fan mode in force (`docs/research/asus-fans.md` section 10), so each fan is
judged by its median against its fastest, and the CPU and GPU fans also against `FAN_TOP_MIN_RPM` (5,500 RPM, the
slowest top speed in G-Helper's per-model table; a middle fan tops out at 5,800 to 9,200, so that floor skips it):
- **held**: a fan stood still (a fan curve, the firmware or a faulty fan likely stopped it), ran under
  `FAN_SLOW_RPM` (4,000), or ran under `FAN_SLOWED_SHARE` (3/4) of its fastest (a quiet mode or a fan curve likely
  held it back);
- **full**: every fan held `FAN_STEADY_SHARE` (90 %) of its fastest and the CPU and GPU fans read at least 5,500
  RPM: they were likely at full speed, and the cooler itself likely the limit. A middle fan is never said to be at
  full speed: the sentence says it is not judged;
- **unknown**: else, the speeds alone cannot tell.

The fan line's last sentence also gives the watts given off at the heat limit with the fans at full speed
(`attribute.heat_watts`, `rules._heat_watts_text`), so the console, which shows a finding's first three lines, shows
them: "from 4 minutes after heat first held it, with the CPU and GPU fans at full speed, the GPU gave off a median
62 W at 87 °C and the processor 27 W". They are taken over the NVIDIA readings that named heat (`heat_named`, as the
fan line's medians) and not `gpu_idle`, that came `HEAT_SOAK_S` (240 s) or more after the part's first such reading
(in real recordings a heat hold's first minutes read 5 to 10 W high, so a short recording would look like a better
cooler), that drew a power, and whose CPU and GPU fans both read at full speed by the verdict's own measure, each at
its nearest reading within `FAN_NEAR_S`: `FAN_STEADY_SHARE` of that fan's fastest and `FAN_TOP_MIN_RPM` or more. With
fewer than `HEAT_MIN_READINGS` (60) such readings there is no figure, nor is there one unless the fan verdict is
"full" (which needs heat alone to have held the GPU): where the power brake or NVIDIA's HW slowdown was named, or the
fans were held back or cannot be told, the watts would not measure the cooler at its limit, so the fan line, the
stats, the summary and Compare give none. The GPU's watts and temperature are the medians
over them; the processor's, where `cpu_power_w` was read, the median of each reading's mean over the system rows in
(t - 1 s, t] (`CPU_JOIN_S`, NVML's period). The figure says how much heat the cooling carried at its limit; it never
scores, and it proves nothing about a cleaning or a cooling pad by itself (unmeasured).

The verdict leads the advice (`rules._heat_fixes`): cleaning the vents and fans after full speed, the maker's own
fan mode after a fan held back, then air, plugging in and a frame cap in both; air first otherwise. It never scores,
so the finding ranks as before. A GPU at a lowered power cap gets no fan line and no verdict.

### Lag events (LC 2.4; NE 2.2, 4.6)
- **stutter**: `D ≥ 2.5 × M` and `D − M ≥ 8 ms`, where `M` = median of the previous
  `clamp(round(10·√median_ms), 20, 120)` frames. On a quantised display (refresh known, ≥ 90 % of D on whole
  periods) the excess is measured against the longest hold the regular cadence produces:
  `D − max(M, E) ≥ 8 ms` with `E = ceil(Mp/P − 0.005) × P`, Mp the trailing median MsBetweenPresents and P the
  refresh period (DECISIONS 2026-11-04; the 0.005 slack only absorbs measured jitter). Events closer than
  250 ms merge; stalls are stutters too. `severity` = worst frame ms; `detail` = `{worst_t, worst_ms,
  baseline_ms, frames, class: "stutter"|"hitch"|"severe"|"freeze", stall, source}` (hitch ≥ 50 ms and ≥ 2 M,
  severe ≥ 150 ms, freeze ≥ 500 ms). The span is `[t − max(frame_ms, D)/1000, t]` of its frames, never before
  the chain's first row.
- **fps_drop**: 1 s rolling displayed FPS below 80 % of the target for ≥ 2 s; target = the cap if one is
  detected, else the refresh rate (refresh/k) if VSync-locked, else the run's p90 FPS, and never above the
  refresh rate on a fixed-refresh display. `severity` = % below target; `detail` `{target_fps, target_from, fps,
  min_fps}`. A 1 s window reaching into time behind another window is no reading: it never sets the target, and it
  ends a drop, so none spans that time.
- **pacing**: over 2 s, more than 10 % of `|D_i − D_(i−1)| ≥ 4 ms`, or p95 `|anim_error_ms|` > 2 ms, with frames
  inside stutter and stall spans left out (a hitch must not create the pacing that outranks it).
  `detail["criterion"]` = "swing" / "anim" / "both"; `severity` = the median swing ≥ 4 ms, or the animation-error
  p95 when only that fired; `detail` also `{swing_pct, anim_p95_ms, present_swing_pct, quantised_pct, frames}`.
- **net_spike**: internet (or server) RTT ≥ 30 ms above its rolling 120 s minimum and ≥ 2× the median, on at
  least 2 of 3 consecutive probe rounds, or one reply ≥ 100 ms over the minimum (NE 2.2's levels are 15 s window
  figures; one slow ICMP reply is often just deprioritised, NE 2.4).
- **net_loss**: at least 2 lost probes and ≥ 1 % in a 15 s window; "burst" = at least 2 consecutive lost rounds.
  A game server or router that answered none of its probes has no loss events (`events.SILENT_UNMEASURED`): many
  ignore pings (NE 2.4, NE 7 row 9), so its loss was not measured; one that answered and then stopped, within the
  part analysed, still has them, and so does an internet anchor that never answered (an outage).
- **net_gap**: each `net_flows` gap ≥ 100 ms, spanning `[t, t + ms]` (t = the last packet before the silence),
  with its kind.
- **mark**: each hotkey press; its window is `[mark − 3 s, mark + 0.5 s]` (LC 2.4); `detail` `{frame_events
  (stutter and fps_drop ids), pacing_events, net_events, visible_in_frames}`.

### Attribution (LC 5.2)
For each stutter/fps_drop event, the slowest *presented* frame in its span says which side was slow (CPU busy
vs GPU busy vs waiting). When no presented frame holds at least half of the lost time (a stall, or the screen
stopping while the game kept presenting), the side is None: the bound verdict never stands in for it, except
for a slow frame that simply has no GPU timing (`detail["side_source"]` = "verdict", which rules do not count
as frame-timing evidence). Each 4 Hz signal is then "active" when its busiest 1 s mean in
`[t_start − 0.5 s, t_end + 0.25 s]` clears both a robust z-score (≥ 3.5 against the median/MAD of quiet 1 s
windows with no event within 2 s and none in time behind another window, a tick padded, where no event can be
found; the guard relaxes to 1 s, then 0.5 s, when fewer than 8 quiet windows exist; with too few even then, a
signal that was read says there was too little quiet time to tell its usual level, never that it was not measured,
and no stutter is the GPU's own work or the game waiting on itself, since whether anything else moved is unknown)
and an absolute floor. Where more than half the quiet windows share one value the MAD is 0, and the mean absolute
deviation × √(π/2) is the spread instead; only a baseline that never moves leaves the floor alone to decide (the
first real capture's disk reads were 0 in 54 % of its quiet seconds, and every read of 1 MiB/s counted). Lift
test: a cause *supports* when `a ≥ 3`, `a/n ≥ 0.30` and `lift ≥ 2` (n ≥ 5 events), with `b` the chance that a quiet
stretch as long as each event's window (judged, like the event, on its busiest 1 s) holds an active second,
averaged over the events (`attribute._expected`; a length too few quiet stretches reach is taken at the longest
that 8 do): a mark's 4.25 s window once met a plain 1 s share, 0.36 where its own length gave 0.64.
A cause is *blind* (`blind: true`, never "contradicts") when every measured part's quiet level is already at its
floor or past it, and that level plus the floor is past the most its signal ever read outside time behind another
window: no moment could rise. A game behind another window in most quiet seconds has its "behind" signal at 1.0,
so "only 0 of 12 coincided with another window being in front" would be false; a signal that never moved off
nothing is not blind. Where time was hidden, `not_focused`'s lift never counts against it: no moment is ever found
behind a covered window, and its own cost test (`rules._not_focused`) judges it.
A move that something else explains does not count: the CPU's clock (`cpu_perf_pct`) falling while it stays at or
above base speed, at a moment the whole machine's CPU use (`cpu_total_pct` times the logical CPUs, the game's
included) rose by background_cpu's floor for all programs and its z test, is turbo, which runs slower the more cores
work (LC 4.5 compares speeds "at a similar load"; on the 2026-11-11 e2e hog run this laptop ran at about 137-156 % of
base with its CPUs nearly idle and at 100-105 % with all of them busy, its % Performance Limit at 100 throughout, and
every FPS drop had named `cpu_throttle` first). The event's why-lines say so, last, and the moment leaves that cause's
lift test (`left_out`, `left_out_why`; `n` is then the rest), as a rubric drops what had no chance to show; so does a
quiet window where the clock moved only that way, from the baseline share. A fall below base speed, or one at the
usual load, still counts. The run's falls bottomed out at 100.6-102.9 %, close to base: a hotter run under the same
load that fell below it would name `cpu_throttle` again, as it should.
Another program's disk use (`background_disk`, whose one part names what the game would wait on, `_Part.waits`) is
ruled out the same way at a stutter whose longest frozen frame the game's busiest thread worked through
(`_hold_reading`, the residual's own tick test below, reading "worked"): a thread that ran through the frame was not
waiting on a disk. On the second 2026-11-11 e2e run another program read 32-521 MB/s over three of hitch's busy waits,
and its z, past the cap off a near-zero normal, put it first over the busy wait's 5 to 9, which the ticks showed
running 105-137 ms more than usual in those 160 ms frames. Only a stutter of one frozen frame and no stall is judged
so: a merged episode's reading judges its longest frame alone, and another of its frames may have waited. A frame read
as waiting or in between, one too short or noisy to tell, and an FPS drop keep the disk; quiet windows have no frozen
frame and keep counting it in the baseline share; a program hogging the CPU still counts there, since it competes for
the core while the thread works. Where a move was ruled out and nothing else counted, the residual's line starts
"nothing else that moved explains it", never "nothing else moved" above the move its last line names, and the rules'
count lines for `game_cpu_spike`, `gpu_spike` and `game_stall` say nothing else "explained" those stutters, not that
nothing moved.
Each event is then attributed to its single best cause (explaining away), first in `ev.causes`; when nothing
moved, the residual (`attribute._residual`), in order: `gpu_spike` on the GPU side; no cause of the game's when the
screen held while the game kept presenting (`_screen_hold`: at least half the frames its usual rate gives over the
stutter, at least two of them never shown, a share 25 points over its usual one away from time behind another window,
and at least one of those with a whole refresh before the game's next present, since composition drops a frame
replaced sooner by design, as the burst a game catches up with after a stall of its own): Windows' composition or
the display held it, and the e2e smooth control's 36 ms stutter (8 of 17 frames unshown while LagLab drew on time)
had read "the game waited on itself" (its side line then names the slowest frame the game presented, never a slow
side); `game_cpu_spike` for a busiest thread saturated over 1 s, or for a stutter's
long frozen frame it worked through; else `game_stall`. A stutter's frozen frame (its worst hold; an FPS drop holds
none) is judged by the thread's extra CPU time in the 4 Hz ticks that cover it (`_work_during`; a tick reads the delta
since the one before, and a missing tick there leaves the frame unjudged), against the midpoint of working through it
(about the hold times one minus the thread's usual share) and waiting (minus the hold times that share), where 2
spreads of those ticks' noise fit in half the distance and two 15.625 ms accounting ticks too: a 1 s mean dilutes a
150 ms busy wait to a few points, so on the e2e hitch run 5 of 8 had read `game_stall`. Working through it also
needs a rise past that bar, since for a thread usually past half a CPU the midpoint is below nothing. One tick's
spread is the larger of twice the 1 s means' and the quiet ticks' own (each guess fell short of the real spread on
some e2e capture). A frame too short to tell keeps the 1 s reading; a reading nearer working through it but within
the bar names no cause and says neither answer was measured. A lift test that reads "contradicts" for
`game_cpu_spike` reads "neutral" where counting the frames the ticks showed worked through (`worked`) ends the
contradiction, and the rule counts every stutter the residual named for it on a line of its own, weighed only by the
frames worked through (a thread saturated all along says nothing of the moment). Above the refresh rate a held screen
cannot clear (the game's frames are under one refresh apart), and in composed GPU-bound play most dropped frames pass
the refresh test, so there the share decides. No cause at all when the sampler did not measure that moment.

A stall's memory (`attribute._memory`, `_memory_test`): at the stalls the residual names `game_stall`, the game's own
memory says what it was doing, when it moved there more often than chance. Two signals, judged as the causes' are (a
robust z of 3.5 over the quiet windows, and a floor): the game's page faults, soft and hard together
(`game_page_faults_ps`), 5,000 a second over their quiet level, or its private memory (`game_private_mb`) up 32 MB
within a second (`_rise` over 1 s). They are no cause of their own: on the owner's recordings both moved at 56 % of
the stutters another cause explained (those the game read from disk among them), so a cause would take moments from
the causes that made the game take in memory, and the game's page faults burst in about 15 % of quiet seconds too, so
one burst at one stall says nothing alone. The lift test over the stalls, against the quiet windows at each stall's own
window length, decides (n >= 5, a >= 3, a / n >= 0.30, lift >= 2). A stall longer than `MIN_BASE_WINDOWS` quiet
stretches reach is left out (`left_out`), never judged at the longest length they do reach as the causes' `_expected`
does: with bursts that common in quiet time, a shorter length understates the chance (a review's simulation passed
coincidence in 12 of 15 tries with 25 s stalls between short quiet stretches). Only then does each judged stall where
memory moved gain "; meanwhile ..., as when a game loads data" on its line and its reading in `detail["memory"]`, and
the `game_stall` finding a line with the count and the quiet stretches' share (never the lift as a ratio: a quiet share
under `LIFT_B_FLOOR` would read as "50 times as often"), in `frame_timing`, so its score and coverage stay as they
were; a tail on its summary; and "The game was taking in memory at N of them" in place of "Nothing on this PC moved at
those moments" as its first advice, with "At the other M it paused on its own" keeping the old advice for the rest.
`summary["game_stall"]["memory"]` holds `{a, n, b, lift, label, left_out}` whatever the verdict. Replayed
over the owner's 15 recordings on 2026-11-28 it named the memory at 131 of their 272 stalls, in 9 of them, and at none
of LagLab's end-to-end runs, whose wait hitch takes no memory; nothing else in any of the 49 analyses changed.

The moments' causes and the findings (`diagnose.cause_checks`, DECISIONS 2026-11-28): a moment's best cause is what
moved at that moment, while the findings judge each cause over all of the analysis, so the two can part. Where no
finding claims a stutter or FPS drop, the rule that judges its best cause (`rules.cause_rule`: `background_hogs` for
the three background causes, `ram_pressure` for `memory_paging`, else the cause's own) says what it found, on the
moment's last line, its own words quoted (a gate's reason is about the frame rate's limit: "The CPU is not what limits
the frame rate: ..."): 'overall this cause was checked and ruled out: "<its reason>"', 'overall this cause could not
be checked: "<its reason>"', or "overall too little pointed at this cause to count it among the findings"; a finding
of that cause that claims other moments adds nothing. The user's marks are left alone: their lists say "meanwhile"
what moved, naming no cause, and nothing shows a mark's lines. `detail["cause_check"]` (`ruled_out`, `unchecked`, `weak`) tags the cause
wherever a moment's causes are listed (`labels.moment_causes`: the app's list of moments, a moment's own page and the
HTML report's worst moments, as "ruled out overall", "not checked overall" or "too little overall to report"). The
cause itself stays, and no verdict moves: replayed over the owner's 15 recordings, 165 moments gained the line (98
too little to report, 63 ruled out, among them the 27 of the GPU's own work while the CPU limited the game, and 4 not
checked, the user's marks left out), and nothing else changed.

| side | signal that moved | cause id |
|---|---|---|
| CPU | game's busiest thread up | `game_cpu_spike` (the game's own work: loading, shader compiles, logic) |
| CPU | game reads up that the disks' own reads match (the game's counter also counts what the file cache served from memory, so each tick is capped at `disk_read_bps`), or disk busy or read latency up | `asset_streaming` |
| CPU | hard page faults up, RAM low | `memory_paging` |
| CPU | another process's CPU up (or machine-wide CPU beyond the game) | `background_cpu` |
| any | another process's disk (never at a frozen frame the game's thread worked through) or GPU up | `background_disk` / `background_gpu` |
| any | DPC/interrupt time up on the busiest CPU | `driver_dpc` (capped at "possible": PDH cannot name the driver) |
| CPU | `cpu_perf_pct` or `cpu_perf_limit_pct` down | `cpu_throttle` |
| GPU | GPU busy long and `nv_throttle_pct` up | `gpu_throttle` |
| GPU | VRAM near full and `game_shared_mb` rising (within 5 s, not a plateau over the median) | `vram_overflow` |
| GPU | GPU busy long, nothing else moved | `gpu_spike` |
| none | game not focused (`game_focused` = 0) | `not_focused` |
| none | nothing moved, the game kept presenting and Windows left its frames off the screen | none (the screen held) |
| none | nothing moved, the thread worked through a long frozen frame | `game_cpu_spike` |
| none | nothing moved, thread idle | `game_stall` (the game waited on itself) |
| none | nothing moved, thread idle, the game's page faults or memory up at more stalls than chance | `game_stall`, its line saying what the memory did |

Blame for the background causes names the processes whose own rise clears the cause's floor (CPU: 25 % of a
CPU; disk and GPU: the cause floors), ordered by rise (`detail["process_rises"]`), never by PID. Every process
has a role (`detail["process_role"]`): lag-doctor's own processes (`target["tool_pids"]`, PresentMon by its exe,
nvidia-smi) are never named; the game's own children (`target["pids"]`) are named as the game's helpers, never
with "pause or close" advice. `background_gpu` blames by each process's GPU on the game's adapter (others field 7)
when the capture has it.

### Session rules (analysis/rules.py, LC 4, NE 7)
Each rule is a pure function `fn(cap, ctx) -> Finding | Cleared | Unchecked | None` (None: measured, no
evidence either way, silent), declares the sources it `needs`, its family and category, and for side-specific
causes a `gate` on the bound verdict (`gpu`: "gpu" or "mixed"; `cpu`: "cpu_main", "cpu_all", "mixed" or
"unknown", LC 5.1; `gpu_event`: anything but CPU-bound). A gate failure turns a Finding into Cleared (a definite
verdict) or Unchecked (verdict unknown, or for a CPU-side cause the 3D engine's "gpu" with no r,
`rules._gpu_by_engine`, which says nothing of the CPU). At the display's rate a `cpu`-gated Finding clears under every
verdict the gate lets through and under the engine's "gpu": the display sets the pace, as `cpu_limit` clears itself
there (`rules._display_paces`). Without frame timing, a `gpu`-gated Finding still
passes where
`bound.gpu_probable` holds, with that reading as its last evidence line (`rules._probable_gpu`); when it does not
hold, the Unchecked reason gives the seconds and marks. A rule whose source was not measured is `unchecked` with
the reason.
Some clearances are held open (`_holds_open`): `gpu_limit` while other programs share the game's GPU, and
`cpu_limit` while the busiest thread is in LC 3.2's grey zone (0.6–0.85 of a CPU), is saturated under VSync at one
refresh a frame (which never tests the thread), or, in an older capture, passed VSync's work edge on its per-tick
figure, never at the display's rate (`rules._cpu_not_ruled_out`, which the cpu gate, `not_focused` and
`cpu_throttle`'s thread line read too, so no CPU-side rule clears what `cpu_limit` holds open); and pacing causes stay open
while pacing events that no finding claims cover ≥ 10 % of the capture.

The 36 rules: `wrong_gpu`, `hybrid_copy`, `gpu_limit`, `cpu_limit`, `gpu_contention`, `gpu_throttle`,
`cpu_throttle`, `vram_overflow`, `ram_pressure`, `power_plan`, `refresh_rate`, `vsync_judder`, `dropped_frames`,
`uneven_pacing`, `frame_cap`, `windowed_composition`, `game_dvr`, `game_mode_off`, `not_focused`,
`background_hogs`, `hdd_streaming`, `shader_compile`, the stutter causes `game_cpu_spike`, `asset_streaming`,
`driver_dpc`, `gpu_spike`, `game_stall` (from the lift test), and the network rules `wifi_weak`, `wifi_roaming`,
`wifi_scan_spikes`, `bufferbloat`, `isp_latency`, `server_lag`, `packet_loss`, `vpn_route`, `bandwidth_hog`.
- `wrong_gpu`: the game rendered (by its 3D engine's LUID) on an integrated adapter while a discrete one
  exists; likely, unless frame timing names another limit (a cap, VSync, the CPU, waiting) or the game reaches the
  display's rate, where it is possible. That rate is 90 % of the refresh or more under a `gpu` or `mixed` verdict,
  where `gpu_limit` clears itself (`rules._gpu_reaches_display`, one predicate for both rules, `hybrid_copy` and
  the headline); there it says the integrated GPU costs no frames seen yet, the discrete one only headroom. Under
  another limit (`rules._other_limit`) it says the integrated GPU is not the limit at the moment; under `mixed` that
  it shares the limit with the CPU. Without frame timing it says the integrated GPU probably holds the frame rate
  down when the 3D engine named the GPU, and probably held it down at times when the engine was busy long enough
  (`rules._probable_gpu`, the GPU gate's own reading); else, and under `unknown`, that it could not be judged.
- `hybrid_copy`: the game rendered on one adapter while its window is on a display driven by the other
  (`HybridPresent = 1` is strong evidence, 0 is not evidence). At the display's rate its summary says the copy costs
  no frames seen, only delay; its rank stays. Its advice follows the direction and the kind of PC: a game on the
  integrated GPU while the discrete one drives the screen is told to run on that GPU (in words: `wrong_gpu` offers the
  setting); otherwise a laptop is told of its MUX, a desktop to plug the monitor into the card, and an unknown kind
  both.
- Laptop-only advice is worded by `inventory.laptop` (`rules._Env.laptop`, read as a strict bool): True keeps the
  laptop's words, False (a desktop) gets the case's airflow and the CPU cooler instead of "give the laptop more air"
  and "plug in", and None gets words that fit both (`_heat_fixes`, `cpu_throttle`, the power cap's line, "the PC ran
  on battery").
- `gpu_contention`: other programs keep the game's GPU ≥ 10 % busy (median of steady 1 s windows); stronger when
  the game looks starved; names the top other GPU user on the game's adapter.
- `gpu_throttle`: `nv_throttle_pct` (heat and power brake only); the power cap is context, the power-limit
  variant only when the enforced limit is below `inventory.nvidia.power_default_w`. A capture from before the
  split (no `nv_power_cap_pct` column) counts the share only with a thermal or brake reason active. The text
  says "heat" when the readings named heat and never the brake or HW slowdown (`attribute.held_by`), else
  "heat or its power brake". Readings that name `gpu_idle` are left out of the heat share and of the per-event
  signal (`attribute.throttle_readings`: NVML's counters kept growing at idle, 99-100 % with no heat named), and
  a GPU idle in every reading is unchecked. The power-cap share counts a reading only where its reasons named
  `sw_power_cap` (`attribute.power_cap_readings`: on driver 591.86 the counter read 42 % over 169 readings that
  never named it), and the text says so when the counter moved without the reason. Its second line says how deep:
  the median clock against the top clock and the power against its limit (Headroom); a third, with an ASUS
  laptop's fans read, how fast they ran meanwhile and their fastest, and with 60 readings at the heat limit with
  the fans at full speed, the watts the GPU and the processor gave off then (Headroom). Its lift test only supports
  (LC 4.2's event-linked variant): throttling is a steady cause, and a GPU held down 97 % of the time cannot rise
  at a stutter, so LC 5.2's "contradicts", meant for stutter causes, never counts against it. The same holds for
  `cpu_throttle`.
- `gpu_limit`, `cpu_limit`: the headroom sentence second, the screen's even steps third, its note last (Headroom).
- `cpu_throttle`: `% Performance Limit` under 100 on >= 25 % of samples, a passive thermal limit, a drop of
  >= 20 % from the first two minutes, or the level itself: a median `% Processor Performance` at or below 80 % of
  the base clock (a quiet mode set outside Windows held it at 70 % with no limit reported). A CPU held only by the
  level is titled "ran below its base clock", and "checked and fine" says the limit and the level measured, never
  "full speed". Its line on a busiest thread under 70 % of a CPU (LC 4.5), the share rounded down, is left out
  under the CPU verdicts (every core busy is CPU-bound too) and an older capture past VSync's work edge, and where
  the CPU is not ruled out it says the thread is under the 70 % at which CPU speed starts to matter, never that CPU
  speed is not what holds it back. Its event-linked line, shown when the lift test supports, counts only the moments
  the load did not explain (Attribution: turbo) and says how many it left out; each of those moments' own why-lines
  says the load explained it.
- `ram_pressure`: free RAM under 10 % (5 % or 64 MB critical), hard faults, the commit charge over 80 / 90 %. A
  commit charge over 90 % while RAM stays free is the page file running short: free RAM is no evidence against it
  then (nor hard faults for it, being file reads, nor the paging lift test, which counts paging only while RAM is
  nearly full), and the finding is titled for the page file.
- `power_plan`: battery, battery saver, a low power mode, or a plan whose own settings (`inventory.power.plan`)
  cap the CPU below 100 % (the performance cores too, on a hybrid CPU), turn boost off, or cool passively while
  plugged in; by its name (whole words of `QUIET_PLAN_WORDS`) only in a capture without those settings. And the
  maker's quiet mode: Armoury Crate switches the Windows plan to one named for its mode (163 switches in this
  laptop's System log), so a quiet-named plan while Armoury Crate runs is that mode ("Armoury Crate's quiet mode is
  holding the laptop back"), with the GPU's power limit held below its default as evidence and Armoury's own
  setting as the advice; never on a desktop (`inventory.laptop` False), where the plan switching was never read.
  G-Helper keeps the plan Balanced and pairs its Silent mode with Windows' Best power efficiency by default, so where
  the power mode was set to save power and a G-Helper process runs (`inventory.oem.tools`, matched by the `ghelper`
  prefix), the advice leads with "Switch G-Helper to Balanced or Turbo" before the Windows setting. GPU heat is never
  its evidence (that is `gpu_throttle`'s); the switch to Balanced is
  offered only for a plan whose own settings hold the PC back. Where the capture holds the settings read again at the
  stop (`inventory.power_end`), the problems are compared by the setting each is about (`_power_group`: the power
  source, battery saver with Windows' effective mode under it, the power mode, the maker's quiet mode, and the plan,
  whose own settings and name are one setting). A read that could not judge what the other read showed leaves it to
  that read (`_unread_power_kinds`: its source None there; the plan judged by settings at one read and by name at the
  other; passive cooling on battery, Windows' own default there; Windows' effective mode while a game or a headset has
  the PC, except on a High performance type plan, which lowers it only under battery saver, its own flag). A setting
  both reads show is judged as before: "read when the recording started and again when it stopped" said of the words
  both reads share, each read's own words where they share none (another battery level, another plan), and its fixes
  as the stop's read found it. What one read alone could judge is said as before, on its word. Power saving at both
  reads by other settings held throughout, each read's words said, fixed as the stop's read found it. What one read
  alone shows where the other could judge it is "Power saving was on only part of the time", at the lowest static
  weight (`W_STATIC`, so never more than worth checking, and never lifted by the CPU's limits), since when it changed
  was not recorded, with the fixes of the read that showed it ("the CPU" alone where only a plan's settings changed);
  beside a problem that held it is a note. The cleared text says when the stop's read found the same, or what it found
  otherwise. The throttle rules' power hint (`_quiet_power_hint`) takes what held, on either read's word. `gpu_throttle` takes the same problems as a hint,
  but never a CPU-only plan setting (a cap, boost off). The power mode (the slider) is cited and advised only where
  the plan has one: never on a High performance or Power saver type plan (`inventory.power.personality`;
  `labels.plan_has_power_mode`), whatever slider position the capture holds.
- `vsync_judder` (real VSync judder) and `dropped_frames` (the game presents faster than a fixed refresh and
  frames are dropped, `rules._dropped_judder`); `uneven_pacing`: pacing events with uneven *presents*
  (present_swing_pct > 10 %) covering ≥ 10 % of the capture, weighed as a steady metric, its text never quoting the
  events' severity (the displayed frames' swing) as the game's own. `vsync_judder` judges the displayed holds in
  whole refreshes (`rules._refresh_holds`) between the two adjacent counts k and k + 1 that hold the most frames, at
  any k: one and two above half the refresh rate, two and three for 58 FPS on 144 Hz; frames on the pair's side of
  the usual hold ≥ 10 % is judder when at least half of them sit on the pair's other count, or, around a usual hold
  of two or more, that count holds 10 % of all frames itself (a light stretch alternating two and three beside a
  heavier one held four and five); frames held four refreshes around a usual two, with a lone frame at three, are
  no alternation of two and three. One count only (72 FPS on 144 Hz) is no judder, holds that slip both ways (10 %
  or more off the usual hold, under 10 % on the pair's side) are neither and the rule stays silent, and the cap it
  offers is refresh / (k + 1). Uneven presents leave it to `uneven_pacing`, except where the screen shapes them
  (`rules._vsync_shaped`, one predicate for both: no cap, frames quantised, VRR not seen, the usual hold 2 or more,
  ≥ 90 % of the holds on the two counts, judder found, and no shared GPU under an unknown verdict, where
  vsync_judder is unchecked): then they are VSync's judder and `uneven_pacing` stays silent. A real recording held 92 % of its
  frames on two or three refreshes and was reported as the game's own uneven pacing. Where most frames take one
  refresh, uneven presents stay `uneven_pacing`'s, as before. Where the screen showed the game evenly
  (`rules._evenly_shown`, one predicate for three rules: frames quantised, VRR not seen, under 10 % of the displayed
  frames held another number of refreshes than the usual one, and that one two or more; for a rule speaking of
  uneven stretches, the frames inside those stretches too, so an even majority never clears a stretch that juddered),
  the game's swinging presents never reached it: `vsync_judder` finds no judder there instead of leaving them to
  `uneven_pacing`, `uneven_pacing` clears, and A11's note on pacing no finding claims says the screen was even and
  names the animation error of the events it flagged. A real recording at 120 Hz held 95 % of its frames two
  refreshes, looked smoother to its player than the same game's at 144 Hz, and read "frame times keep swinging".
  `vsync_judder` offers first the refresh rate the game's steady frame rate divides (`rules._even_mode`: the highest
  rate the display lists at or below its maximum, never the one it runs at, with rate / k within 2 % of the game's
  rate, k whole and 2 or more), through the `refresh_rate` fix: 120 Hz for 60 FPS on a 144 Hz screen. A report then
  offers one rate (`rules._one_rate`): `refresh_rate`'s finding goes where `vsync_judder` offers one. On a screen that
  shows the game evenly, `refresh_rate` clears where its maximum could not show the game as fast evenly, judged from the
  game's own rate (`rules._own_fps`: its cap, else the lower of the GPU's and the CPU's ceilings in the headroom), so it
  never offers back the 144 Hz that juddered; where VSync only rounded a slower game down (30 FPS at 60 Hz from a GPU
  that could make 45), and where that rate was not measured, it offers the maximum as before. A check-up has no frames,
  so it offers the maximum whatever rate a game was set up for.
- `game_dvr`: where the capture recorded video encoding (`other_encode_pct` and the others' `encode`, since
  2026-11-30), the encoder decides and its key family is `gpu_engine` (`_Case.family`), every reading of the part
  counting. No other program at `rules.ENCODE_PCT` (0.5 %, a 1 s mean) in any reading clears it, whatever the settings
  say ("No other program used a GPU's video encoder during the capture"). A program counts once a reading however
  many of its processes the row lists, never the game's own processes or lag-doctor's, and a process whose services
  one reading could not read takes those another reading read (by its PID and create time). The one that encoded in the
  most readings leads, Game Bar's own service (`GAME_BAR_SERVICE`, named through the others' `services`) on a tie, and
  up to `ENCODERS_SHOWN` (3) others are named beside it ("also used"); each is direct evidence where it encoded in
  `ENCODE_SHARE` (10 %) of the part or more, weak below. Game Bar leading is "Game Bar recorded the screen while you
  played": its background recording, or a recording the player started with it (Windows key + Alt + R), which the
  encoder cannot tell apart. `game_dvr_off` is offered, unless the setting already reads off: then the advice is to
  stop that recording or restart the game, since a recording Game Bar began goes on until the game closes (measured
  2026-11-30: the setting went off mid-game and the encoder stayed busy until the game exited). Another program on a
  VideoEncode engine leads its own finding ("Another program encoded video while you played"), with Game Bar's fix only
  where Game Bar encoded too; an `svchost.exe` whose services were not read is "A Windows service host encoded video",
  with `game_dvr_off` where background recording reads on, Game Bar's one fix where its service encoded too, advice to
  stop a Game Bar recording or restart the game where the setting reads off, and to check the setting where it was
  not read; one whose services were read, and are not Game Bar's, is "A Windows service encoded video while you
  played: <its services>" (Remote Desktop, screen mirroring, casting); one read as running none is named as any other
  program. The setting supports only Game Bar's finding and the unread service host's. A codec engine alone, encoding no program the table lists reached,
  or a part with a reading missing and no encoding leaves it to the settings, as on a capture without the column, with
  a note saying why (the key family back to `static`): background recording known off concludes against; unknown is
  advice only (no auto-fix); `game_dvr_off` is offered only when background recording is known on. A reading missing
  stays strict: in the owner's 51 recordings no 1 s GPU reading was ever missing (two had one failed 0.25 s sample).
- `not_focused`: behind another window for >= 10 % of the part, a cost it measured. The game's own frame rate there
  (its app frames' count over their summed MsBetweenPresents, shown or not: a median of frame times that alternate
  between two values lands on one of them; a frame takes the side of the next foreground reading) at least 10 %
  under its rate with its own window in front supports it, on the CPU side; a smaller drop clears it ("cost it no
  frames"), and so does a rate behind it within 10 % of the display's (0.9 x refresh or more: "cost nothing you could
  see"), judged on the rate behind, never the part's average. Without 100 frames and 2 s on each side, its CPU use behind at 90 % or more of its use in front (eight
  readings a side) clears it ("did not get less CPU time"); a lower one is no cost by itself (a game may slow itself
  down behind a window) and leaves it unchecked, saying so. With nothing compared it is unchecked on the CPU side and
  silent on the GPU side. The time behind is no cost by itself: the e2e runs' LagLab kept its frame rate there, yet
  the share alone named "the game got less CPU time" at medium. Or the lift test, which never counts against it when
  it is blind (`attribute._blind`: behind another window in most quiet seconds, the signal sits at its top, so no
  moment can rise above it). "The active window most of the time" counts against only when the lag
  moments did not come while the game was behind more often than that share says; with too few of them for the lift test it is unchecked, with the counts
  (2 of the first real capture's 3 marks fell in its one stretch behind other windows).
- With marks standing in for the frames, the marks are the events the rules judge (`_Env.judged`): a stutter
  cause they named first is unchecked with fewer than 5 ("only 3 marked moments"), and one they support is titled
  "Lag you marked ...", never "Stutters".
- `background_hogs`: processes named with their rise; `background_priority` is offered only for a (pid, name)
  pair whose create time is unambiguous, never for a process with the game's image name, with the game's PIDs in
  `exclude`, and only for a program the title names (its first three). Windows' own processes
  (`rules.WINDOWS_ITSELF`: System, the idle count, Registry, Memory Compression, Secure System, matched by exact name
  without case) stay in the evidence, but here and in `gpu_contention` they never get a priority fix or "pause or
  close" advice: titles name them "Windows itself (System)", a lag only they explain is titled "Windows itself got
  busy", and the advice says what their work means (System: a driver's work; Memory Compression: RAM running short).
  The same goes for Windows' other own programs (`rules._windows_own`): a `WINDOWS_PARTS` name, by what it normally
  is. Where the others row says where a process runs (fields 7 and 8), a `WINDOWS_PARTS` name counts only in session
  0 or from System32 (`explorer.exe`, Windows' shell: from the Windows folder itself, `rules.WINDOWS_FOLDER_PARTS`,
  judged so only where `target["windows_folder"]` says the recorder checked that folder; an older capture's False said
  only "not System32", so there its name decides), so one in the player's session from another folder is a look-alike, said so ("named like a
  part of Windows, but not where Windows runs it") and kept closable and lowerable, apart from the real ones of its
  name; a program on no list never counts by where it runs (a backup service's robocopy.exe stays closable). Defender's
  scanner (`MpCmdRun.exe`), an older capture and an unread path decide by name. No priority fix goes to a session-0
  process either: `fixes/priority.py` refuses those, and `gpu_contention` offers no other GPU for Windows' own work.
  The programs of the store app that started the game (`rules._store_of`) are treated the same in both: said to be
  part of it, which the game may need (`rules._store_advice`), never told to pause or close, never lowered, and given
  no other GPU. Where Memory Compression is named in a capture whose table holds memory, the advice after what it is
  names the other programs that held the most RAM around the stutters it rose at (`rules._compression_holders`, each
  window reaching `MEMORY_NEAR_S` further to meet the nearest memory reading; Memory Compression itself left out), as
  `ram_pressure` does; an older capture keeps its old advice alone.
- The advice to close other heavy programs names them (`rules._heavy`, `_disk_advice`, `_cpu_advice`,
  `_net_advice`). `asset_streaming` and `hdd_streaming` name the other programs whose reads and writes averaged
  `attribute.OTHERS_DISK_BPS` (20 MB/s) or more over the windows attribution looked at around the finding's own
  stutters (`hdd_streaming` with none: over the whole part); `cpu_limit` those that averaged `HOG_MIN_CPU_PCT` (25 % of
  a CPU) or more over the part; `bufferbloat` those with a `net_flows` talker that moved `TALKER_MIN_BPS` (1 MB/s) or
  more on average on its own, as `bandwidth_hog` counts them. A mean sums each image name's readings in the others table and divides by the table's ticks there, so a
  tick it was not listed on counts as 0 and the figure is a lower bound ("at least"). At most three are named, biggest
  first, then by name, never by PID; the game, its helpers, lag-doctor's own processes and the game's image name never
  are. Windows' own (`WINDOWS_ITSELF`, and `rules._windows_own`: Defender, Windows Update, Search, `svchost.exe`,
  `csrss.exe`, `audiodg.exe`, `dwm.exe` and `explorer.exe`, by where they run when the capture says it, else by name) are said to
  be Windows, never told to close: Memory Compression as RAM running short,
  System on the CPU as a driver's work, the others by what the name normally is; a name's look-alikes are counted
  apart and named as such. Under the floor the disk advice says the most any program did (a Windows one said to be
  Windows, a figure that rounds up to the floor "just under" it), and, in an older capture, that the table lists the
  8 processes busiest on the CPU, so a disk user with little CPU can be missing; with no I/O reading there it says
  that was not measured. `cpu_limit` and `bufferbloat` keep their old line when none passed
  (a part has no talkers); talkers through the relay (`talkers_scope` "session") say only that session was seen. The names go only into the advice, so no score moves.
  `ram_pressure` and `vram_overflow` name the other programs that held the most (`rules._held_advice`): RAM
  (`ram_mb`) while free RAM was under the warning floor, memory reserved (`commit_mb`) in the page-file branch while
  committed memory was over 80 %, and video memory on the game's GPU (`vram_mb`) while it was 90 % full, each at the
  system rows' own ticks reaching half a second to either side (`rules._when`, `MEMORY_NEAR_S`: the nearest memory
  reading), else over the whole part; from `MEM_MIN_MB` (500 MB) and `VRAM_MIN_MB` (250
  MB) on average, under which they say the most any program held ("just under" the floor when it rounds to it) and that
  the table lists the 4 biggest holders at each moment, so a program split into many processes can hold more; a finding
  the commit charge made with the RAM size unknown reads `commit_mb`. An older capture, whose table holds no memory,
  keeps the old line word for word. In every advice `rules._heavy` writes, the programs of the store app the game was
  started through (`inventory` game.launcher "steam" or "epic": `rules.STORE_APPS`) are said to be part of it, which the
  game may need, and never told to close; `vmmem` and `VmmemWSL` (a virtual machine's memory) are `WINDOWS_PARTS`.
  `gpu_contention`'s busiest GPU user is judged over the rows that read memory alone in a table that lists them.
- `packet_loss`: loss events, and a steady overall loss ≥ 1 % from at least 2 lost probes; never "no ping was
  lost" when some were. `server_lag`: argued only when a server flow covers most of the capture; no server flow
  is unchecked (a TCP-only or offline game); an "open" gap is a lost connection; "local" gaps are the game
  pausing its own sending. `bandwidth_hog`: checked only from a source that sees all traffic (ETW talkers, or the
  NIC counters); talkers that cover only the player's Windows session (`talkers_scope` "session", through the
  relay) can name a program but rule out only together with the NIC counters, since services run outside it: what
  the adapter moved less the game's own bytes over the network (`game_wire_bytes`) must stay under 1 MB/s.

### A game that played offline (analysis/events.py)
A game that received nothing over the network meets no network lag: a ping spike, a lost probe or a weak Wi-Fi
signal while it ran is the PC's, not the game's (the owner's offline games, DECISIONS 2026-11-28).
`events.game_offline(cap)` is the one predicate: the Kernel-Network trace (`net_flows`) read "ok", which a lost or
undecoded event, a late packet or a consumer that stopped by itself makes "partial"; its address layout was
proven by the self-test (`layout` "verified"); the target names the game's process, whose tree the tracker read
every time (`pid_errors` 0); ETW lost no event or buffer (`health` `lost`, `buffers_lost`, `consumer_stopped_t`),
nor did the recorder before the trace began or the relay (`early_dropped`, `relay.events_lost`, each absent where
there is no relay); no packet of the game's had ends that could not be told apart, neither UDP (`unknown_endpoints`)
nor any protocol (`wire_unplaced`, which `FlowTable.count_wire` counts, and which brings the address re-read
forward as `unknown_endpoints` does: an address set that is stale or could not be read leaves a TCP game's packets
uncounted, never an online game reading as offline); the relay passed on whole every program of the game's that
received anything (`game_unrelayed_rx`, the relay's own totals of the programs the recorder knew as the game's:
the capture service passes on whole only those in the game's folder; None, which fails, when the relay's list
reached its 64 programs and may have left one out); and the game's bytes received over the
network (`game_wire_bytes[0]`, whole recording) are exactly the integer 0. Bytes it sent do not count: in one of
the owner's recordings the game sent 6,500 bytes and received none. Anything else is not offline, a capture made
before `wire_unplaced` was counted among them, whatever its other counts say. Then:
- `find_events` leaves out the network's lag events (`net_spike`, `net_loss`, `net_gap`), so they are neither lag
  moments, nor in a mark's events, nor network lag in the lag type or the headline;
- `run_rule` clears every rule of category "network" (the nine network rules) before its sources are asked for,
  with one reason, `rules.offline_text`, which names `_Env.part`;
- the HTML report and the app list causes cleared for the very same reason on one line (`labels.group_cleared`),
  so the nine say it once. The console names only the topics.
The ping table and the stats read from it (`ping_*_ms`, `jitter_ms`, `loss_pct`) stay: they measure the PC.
`game_wire_bytes` counts every program that was ever the game's (`FlowTable.was_game`: a child whose parent exited
leaves the game's tree, not its bytes) and, through the relay, every whole event that is not the recorder's own,
since the relay passes on whole only the game's and the recorder's: a game process the recorder has not listed yet
is still the game's. Known limits: a game whose network traffic goes through another program it did not start
reads as offline, and so would one whose only received bytes reached a child outside the game's folder in its
last second, which the relay counts as `unattributed_bytes` once the child has gone.

### Scoring (LC 5)
- Evidence families: frame timing, GPU telemetry, GPU engine/memory, CPU threads, CPU frequency/limits,
  memory, disk, interrupts, background processes, static configuration, network path, Wi-Fi, foreground. Per
  family only the strongest supporting and the strongest contradicting item count. Weights: 1 a setting that
  only makes a cause likelier, 2 a steady metric past threshold, 3 event-linked with lift ≥ 4, 4 a direct
  readout (a throttle counter, `FrameType`, a static readout that is itself the cause). Static configuration adds
  at most +2 and never makes a cause likely on its own.
- Labels → `Finding.confidence`: `high` = likely (S ≥ 4, key family measured and supporting), `medium` =
  possible (2 ≤ S < 4), `low` = worth checking. "Checked and fine" (S ≤ −2 with coverage) → `Diagnosis.cleared`;
  "not enough data" or not measured → `Diagnosis.unchecked`; inconclusive stays silent.
- Rank by label, then S, then explained share of events, then whether an auto-fix exists.

### Lag type and headline (analysis/diagnose.py)
- Lag time per category: **stutter** = stutter spans; **low FPS** = fps_drop spans, plus the steady time when the
  steady rate (`bound.steady_fps`, so freezes never lower it) is under 80 % of the target (the refresh rate up to
  60 Hz, and 60 above it or when unknown: under 48 FPS on any screen of 60 Hz or more, the owner's base, DECISIONS
  2026-11-30) for every verdict except `capped` and `vsync`, whose own cap or lock is the target; fps_drop spans stay
  judged against the game's own rate; **pacing** =
  pacing claimed by a confident pacing finding or dropped-frame judder, minus stutter and fps_drop spans;
  **network** = network events without router-only losses (unless an internet, server or non-local gap overlaps)
  and without "local" gaps, named only with ≥ 2 events or ≥ max(1 s, 1 % of the capture).
- Lag type = the category with the most lag time, "mixed" when the runner-up has ≥ 50 % of it, "none" with
  frames measured and no lag, "unknown" without frames.
- The headline names, in one sentence, the finding that best explains the lag (`diagnose._lead`): the best-ranked
  finding that claims the lag's own events, unless the steady low-FPS time is longer than the time of the events it
  claims; then the best confident finding of the part the bound verdict names leads (`diagnose.STEADY_LEADS`: for
  `gpu` the GPU's limit, throttling, wrong GPU, copy between GPUs or another program on it; for `cpu_main` and
  `cpu_all` the CPU's limit or throttling). With both, the other is a side note ("; likely: ..."), so a mixed lag
  names the cause of each part, and the claimer the headline used to name is never dropped from it. A finding claims
  (`Finding.event_ids`) the moments whose best cause (`ev.causes[0]`) is its own: each rule that links a cause to the
  moments passes them (`rules._first_cause_ids`, or `background_hogs`' moments a program was blamed at), and since
  2026-11-28 so do `cpu_throttle`, `gpu_throttle`, `vram_overflow` and `ram_pressure` (`memory_paging`): 27 of the
  owner's moments read "with VRAM full" while the "Video memory is full" finding claimed none of them. A claimer of a
  mixed lag's FPS drops can outrank the claimer of its pacing, which then goes unnamed: preferring the other part's
  claimer was tried and undone, since in LagLab's hog scenario the drops' claimer (background programs) is the cause
  and the pacing (VSync judder) only follows from the low rate. Without either,
  one of the lag's category, else the top finding as a side note. A finding whose own text says it costs no frames
  now (`rules.costs_no_frames`: at the display's rate the wrong GPU and the copy between GPUs, `PACED_BY_DISPLAY`;
  under a cap, VSync, the CPU or waiting the wrong GPU) neither holds the steady rate nor stands for the lag's
  category: the next one does, or it stays a side note. A GPU-bound recording at 58 FPS on a 144 Hz screen once led
  with the background programs that claimed 4 of its 6 FPS drops. Whenever the lag type is not stutter and there were
  severe hitches or freezes it adds "; also N severe hitches, worst X ms"; an open gap reads "the game server
  stopped answering at 13m 22s"; with zero hitches it says "no hitches ≥ 50 ms in N frames (at most 3/N at 95 %)";
  without frames it opens "Frame timing was not measured (why), so stutter and frame rate could not be checked",
  the why being the reason's first clause (`labels.short_reason`): never a path or a command, which the Not
  measured list gives once in full.

## Fixes (fixes/)

`Fix` subclasses implement `target`, `read`, `write`, `wanted` (and `readback`/`describe` when the effective
state is read differently from the written one) on top of `fixes/base.py`: plan → journal first → write →
read back → `applied`, or `failed` with the original restored; `undo` restores the journaled value and reads
it back; `heal` resolves `pending` entries left by a crash. Backends are injectable so tests never touch real
settings (`reg_sandbox` for the registry, fakes for power/display/process).

Two front ends apply them, both through `fixes/flow.py`: `lagdoctor fix` and `undo` in a terminal (CLI), and Apply
and Undo in lag-doctor's window (The app, Apply and Undo). The flow holds what the two must agree on: which offers a
report makes (`offers`: never one in `NEVER_OFFERED`, `game_setting` and `ghelper_mode`, never one whose id is not text
or whose params are not an object, since any program of the player's can write a report), the errors a plan raises for a refusal (`PLAN_ERRORS`), an apply
or an undo whose journal another lag-doctor holds, or a disk refuses, said as an outcome rather than raised
(`apply`'s `busy` and `unsure`, `undo`'s `unsure`, and `unknown` for a fix a newer lag-doctor journaled), and
`settle`, the journal's settling at a start. It also holds which offers the window applies from which recording
(`applies`, `offerable`, `why_not_offered`): a fix's `stands_alone(params)` says whether its params still mean what
they meant however long ago a report wrote them (no unless the fix says so: power plans, the registry fixes and a
refresh rate with its monitor do). Two kinds do not, and are "dated": a refresh rate's without its
monitor, since a display name belongs to whichever monitor Windows lists first, and a background program's priority,
since that program may be the game by now; the window applies those from the last recording made only. `FixResult.why` names the case each undo met (`restored`, `already`,
`ended`, `not_connected`, `changed`, `unreadable`, `write_failed`, `no_readback`), so that each front end words it
itself: the fixes' own messages name internal values, which the terminal prints and the window keeps to its log.

| fix id | params | what it changes | readback | needs restart |
|---|---|---|---|---|
| `power_plan` | `{"scheme": guid}` | active power scheme (`PowerSetActiveScheme`, allowed for standard users, WT 7.5) | `active_scheme()` | no |
| `refresh_rate` | `{"device": "\\.\DISPLAY1", "hz": int, "monitor": path}` (`monitor`, the monitor's stable path, from the inventory's display; plan(), read() and write() follow it to the name Windows gives that monitor now, so an undo after a dock still reaches it, and plan() adds the one the name shows now to a report from before monitors were named) | display refresh at the current resolution: `CDS_TEST` first, then `CDS_UPDATEREGISTRY`; journals `{width, height, hz}` | `current_mode()`, `list_displays()` hz, and the stored mode equal to the screen | no |
| `gpu_preference` | `{"exe": path, "preference": 2}` | `HKCU\Software\Microsoft\DirectX\UserGpuPreferences\<exe>` field `GpuPreference=N;`, other fields kept | registry, then the game's LUID next run | game |
| `game_dvr_off` | `{}` | `HKCU\System\GameConfigStore\GameDVR_Enabled` = 0 and `HKCU\…\GameDVR\HistoricalCaptureEnabled` = 0 | registry | game |
| `game_mode_on` | `{}` | `HKCU\Software\Microsoft\GameBar\AutoGameModeEnabled` = 1 | registry; `effective_mode()` = game_mode while playing | no |
| `windowed_optimizations_on` | `{}` | `DirectXUserGlobalSettings` field `SwapEffectUpgradeEnable=1;`, other fields kept | registry | game |
| `background_priority` | `{"pid": int, "create_time": int, "class": "below_normal", "exclude": [pids], "name": str, "game_name": str \| None}` | priority class of one of the user's own non-game processes, for this session only | `priority_class()` | no |
| `game_setting` | `{"file": ini path, "section": str, "key": str, "value": str, "game": exe name}` | one value in a game's own settings file, only for a settings sweep (below); refused while a process with the game's image name runs | the file read again | game |
| `ghelper_mode` | `{"mode": 0-4, "source": 1 plugged in, 0 on battery}` | G-Helper's mode kept for that power source, through its own mode key (`winapi/modekeys.py`), only on that source, while its keys are its defaults, while a G-Helper runs that reads this settings file (none beside its program, unless that is this file), while the user's desktop has the input and G-Helper holds the key; only for a game's Play in (The app) | G-Helper's settings file (`performance_<source>`, else `performance_mode`, read with every share mode so G-Helper's own save never fails on it), polled until it shows the mode for up to 10 s, since G-Helper writes it about 2 s after a change; once a key went out and the file never showed it, the original's key is pressed too and the file then settles it (reverted, applied or a conflict), since G-Helper may have switched all the same | no |

- Registry value semantics marked *unverified* in WT 8 are community-sourced; each such fix says so in its
  description and plan notes. The string-field fixes journal and restore only their own `key=value;` field.
  `game_mode_on` writes 1 even when the value is absent (absent reportedly means on, unverified).
- `background_priority` refuses the game and its children (`exclude`, required and non-empty), a process whose
  image name is the game's (`game_name`), a live (pid, create_time) whose image name is not `name` (checked
  without a handle), services, protected processes and other users' processes; `class` is `below_normal` or
  `idle`. Undo restores the journaled class if the same (pid, create_time) still runs; a session-only change
  whose process has ended is settled as undone.
- A change that is not session-only and whose subject is gone at undo (an unplugged display) is left in the
  journal, `applied`, with "left alone; run undo again when it is connected" (ok False). A refresh rate that
  Windows stored for after a restart (`DISP_CHANGE_RESTART`) is put back in the profile and confirmed, or the
  entry stays `applied` so undo can act. `conflict` entries (neither the original nor lag-doctor's value) are
  listed by `undo` and restored only with `--force`, with a readback.
- The journal keeps unknown entry keys in `extra` (a newer build's fields survive); an unreadable journal is
  copied aside once and fixes pause with a plain message.
- Advice only (never automated): hardware GPU scheduling, Memory Integrity / VBS (information only), the MUX
  / "Ultimate" GPU mode and the OEM fan/power mode (Armoury Crate), drivers, in-game settings, frame caps,
  cooling, Wi-Fi band and placement, pausing downloads, closing apps, the Wi-Fi background-scan setting.
  The one exception, which the owner asked for (DECISIONS 2026-11-09): a settings sweep writes the in-game settings
  it tries into the game's settings file through `game_setting`, for the sweep's length only, and puts the
  originals back at its end. No report suggests `game_setting`, so `fix` never offers it; `undo` and the start-up
  heal treat its entries as any other's. The second, which the owner asked for too (DECISIONS 2026-12-01): a game's
  Play in setting has G-Helper switch to the mode the player picked for it, as Play or Record when it starts begins
  the game, and back once the game has closed, through `ghelper_mode` and G-Helper's own keys: lag-doctor never sets
  the laptop's mode itself. No report suggests `ghelper_mode` either (`flow.NEVER_OFFERED`); the window's Undo and Undo
  all treat its entries as any other's, and only `game_setting`'s are left to the terminal (`flow.SWEEP_OWN`).
- Never offered: disabling security features, killing or suspending processes, HKLM or policy changes,
  anything that touches the game process (including its priority: that needs a handle, WT 9.2).

## Report

- **Console**: the headline, key stats ("limited by" the bound verdict), the headroom under them ("Headroom: " and
  `Diagnosis.stats` "headroom" with its note, shown there once and so left out of the findings' lines), up to three
  findings with their top evidence lines and fixes, the moments the user marked with the lag key (how many matched a
  lag event, which showed nothing in what was measured), then "checked and fine" (neutral topic names: "Game Mode",
  never "Game Mode off"), "not measured" and "could not check", grouped by the missing source. Fits one terminal
  screen; a fix command and the report's path are never wrapped (the path on a line of its own), no line breaks at a
  hyphen or inside a word; control characters from capture strings never reach the terminal. `check` prints a
  settings check-up instead (no verdict line, one line for what needs a recording).
- **Both reports** list the same "not measured" sources (`labels.not_measured`: the capture's own source list,
  a source whose state is "ok" but that the analysis had nothing of (`Diagnosis.measured`: "it ran but recorded
  nothing"), then the standard sources it never recorded), each named in words (`labels.SOURCES`: "the game's own
  network traffic (ETW)", never `net_flows`) with its reason, never opening with words that repeat the name
  ("frame timing was skipped:"). A cause a missing source blocked says "needs <source>, which was not recorded
  (see Not measured)" (`labels.needs_source`), grouped as "these need ..." for several. Both name the game by its
  window title, the exe beside it, and give times into the recording as "13m 22s", never "13:22" beside a
  start time (`charts.fmt_elapsed`); topics sort whatever their case. Text a player reads never carries the
  research notes' citations (`WT 8`, `LC 4.9`, `CC-5`): they stay in comments. A fix's `detail` never repeats
  the restart note the HTML report adds for `needs_restart`, nor its undo note, and no finding's title is one
  of its own evidence lines (checked by `tests/test_user_text.py` and the diagnosis tests). The HTML shows a
  `command` in backticks as code, "frame timing not recorded" instead of "0 frames" ("no frame timing in the
  measured part" for a part with none of its own, and "every frame came while another window was in front" for frames
  that were recorded yet none judged, `labels.no_frames_text`, in the app's Results too), and "No lag
  events were
  found" only where frame timing or the network ran to look for them.
- **HTML** (`report/html.py`): one self-contained file (inline CSS + SVG, no script, no URL), light/dark via
  `prefers-color-scheme`: the player's note under the header when the capture has one ("Your note: ...", through
  `e()`, never as prose), verdict, stat tiles, frame-time chart (main swap chain only) with stutters and marks,
  CPU/GPU chart, fan chart (an ASUS laptop's fans in RPM; left out on a PC with no ASUS device, "Not measured" with
  the reason where the reader failed), VRAM chart,
  ping chart (lost pings from the collector's own record), marks on every time chart,
  finding cards, marked moments, worst moments, checked-and-fine, system snapshot, not measured. Each section
  falls back to a note on odd values instead of failing the page. The system snapshot (This PC) has an "NVIDIA
  driver settings" row when the capture read them (`labels.nvidia_profile_text`): whether the game has a profile of
  its own, each setting not at the driver's default for the game with where it came from, the global profile's, or
  "Only the global profile was read: the game's program was not known."; each side then names the settings whose
  value was not read ("not read: Max Frame Rate"), never counted as at the driver's default; "not read" with the
  reason otherwise.
- **A measured part** (a diagnosis whose `stats["span"]` is set, `labels.measured_part`): both reports still draw the
  whole recording, every time a time into it. The header adds "10m analysed" and one sentence (`labels.part_note`:
  "Analysed 10m, from 3m 12s to 13m 12s of the recording (the part you chose); the rest is not counted, nor the 2
  lag-key presses in it."), the length being the difference of the two ends as shown (`labels.part_length`), so
  they always add up. On the HTML page every time chart shades what was left out (class `skip`, its own neutral
  colour in both themes) and draws the presses outside the part apart ("not analysed"); the frame chart's scale and
  its "cut off at the top" note come from the frames the analysis counted (`crop.frames_inside`), so a loading
  screen's long frame is drawn clamped and never named the worst, and a part without frames of its own takes the
  whole recording's scale and no such note. The footer's command makes the same analysis again (`html.rerun_args`):
  a part the player set with `--from 192 --to 792` (`html.part_args`, to the millisecond, as `--from` and `--to` are
  read), nothing for the start key's part (`analyze` finds it itself), and `--from 0` for the whole of a recording
  that measured one. summary.json's `frames_measured` for a part is the diagnosis's (PresentMon may have recorded only
  outside it). Without a part the reports are as before, except that a recording whose start key measured nothing
  says why once in each header (`labels.unmeasured_note`, from `crop.key_part`): "The start key Ctrl+Alt+S was not
  pressed in time, so the whole recording was analysed, startup included." and, when a part can be picked
  (`crop.part_pickable`), how to pick one. Chart dots outside the
  chart's range are left out, as its lines, bands and vertical lines are.
- **The HTML never shows the Windows user name**: it is meant to be shared. `html.e()`, which every string on the
  page passes through (the footer, the game's exe in This PC, a reason quoting PresentMon's path, evidence),
  shows a folder under a user's profile by the variable that names it (`html.user_neutral`):
  `%LOCALAPPDATA%\lag-doctor\sessions\...`, `%APPDATA%\...`, `%USERPROFILE%\Games\...`. This PC's
  `LOCALAPPDATA`, `APPDATA` and `USERPROFILE` come first, the deepest folder winning and only as whole folders;
  then any `<drive>:\Users\<name>` (a capture from another PC, an 8.3 short name), but never the shared Public and
  Default profiles. Any case, `/` and a repr's doubled `\` count too. A path outside the profile (a custom
  `LAGDOCTOR_HOME`) is shown as it is. The footer's command is for Windows PowerShell (`html.powershell_path`):
  `lagdoctor analyze "$env:LOCALAPPDATA\lag-doctor\sessions\...\capture.ldcap.json.gz"`, with `${env:NAME}` before
  a character PowerShell would read as part of the name (`?`, `:`) and a backtick before `$`, a backtick and quotes
  in the rest. The console summary and the capture keep the real paths: the summary is the user's own terminal,
  where the commands around it print the same paths and its report path is pasted into a browser, which does not
  expand `%LOCALAPPDATA%`; the capture needs the game's exe for the GPU-preference fix.

## CLI

```
lagdoctor watch [--game NAME | --pid PID | --auto | --wait-folder FOLDER [--wait-s S] [--setup-only]] [--duration S]
                [--server IP]
                [--no-network] [--elevate | --no-elevate] [--out DIR] [--hotkey KEY | --hotkey none] [--note TEXT]
                [--start-key KEY | --start-key none] [--window S] [--start-by S] [--no-sound]
lagdoctor analyze CAPTURE [--from TIME] [--to TIME]   re-run the analysis on a saved capture, or on part of it
lagdoctor check                      settings check-up without a game running
lagdoctor fix [ID ...] [--list]      apply fixes suggested by the last report (asks first)
lagdoctor undo [ID | --all]          restore from the journal
lagdoctor setup                      fetch + verify PresentMon, explain how to get ETW rights
lagdoctor app                        lag-doctor's window: recorded games and their results (see The app)
lagdoctor sweep --game NAME --settings FILE --try KEY=VALUE [--try ...] [--runs N] [--window S] [--no-warm-up]
                [--start-key KEY]    try settings run by run and compare them (see The settings sweep)
lagdoctor sweep --resume [FOLDER]    go on with an unfinished sweep; a finished one shows its results
```

- Each `watch` writes `capture.ldcap.json.gz`, `diagnosis.json`, `report.html` and `summary.json` into a new folder under
  `paths.sessions_dir()` and remembers it (absolute) in `last-session.txt`; `check` writes its diagnosis into a
  `<stamp>-check-up` folder and remembers it in `last-checkup.txt`. `fix` offers what the last watch and the
  last check-up suggested, newest report per fix id, saying where each offer comes from; a remembered folder
  that is gone is reported, never replaced by another session's.
- `--note TEXT` is the player's own words about this recording ("installed FrameFix", "shadows to low"), for what the
  game-folder check cannot see (an in-game setting kept in the registry or a save file). It is cleaned as the capture
  keeps it (`model.clean_note`: each character that is not printable becomes a space, each run of spaces one, an empty
  note is none) and refused by the parser past `model.NOTE_MAX` (200) characters as kept, before anything starts,
  never cut. `_record` sets it on the capture once the session returns; the relay is never given it.
- **The start key** (M5, DECISIONS 2026-11-09; on by default, the owner's choice): `--start-key KEY` (default
  `cli.DEFAULT_START_KEY`, Ctrl+Alt+S, held with Ctrl, Alt or Win, never the lag key's combination however written;
  each key is kept in one spelling, `winapi.hotkey.hotkey_name`, each modifier once in a fixed order; `none` records
  the whole session as before), `--window S` (default 600, 11 to 3600) and `--start-by S` (default 1200). Once the
  key is ready (said, with a short chime), the player presses it at the spot: only the window after the press is
  analysed, and the recording stops 3 s after it; with no press within `--start-by`, it stops and all of it is
  analysed, and so is a recording the key could not measure (not registered, not pressed before Ctrl+C or the
  game's exit, or under 11 s left), each report saying why. `--duration` stays the whole recording's limit, and the
  lines say so when it comes first. The "Recording." line says when to press it and what it measures; the press and
  the end are said on lines of their own between status lines; a key Windows will not give is said at once. A
  console `watch` (`_watch_here`) plays chimes through `cli.console_sound` (app/sounds.py's tones, written before
  the recording; `cli.CONSOLE_SOUNDS` names them all): one note when the key is ready, rising at the press that
  counts, three notes when the measuring has run (its window, or the set length first), a low one for a problem
  (frame timing lost, a start key not given, no press in time), a blip per lag-key press; `--no-sound` turns them off,
  and one that cannot play is said once after the recording. `cmd_watch(sound=None)` is silent: the app plays its own
  from the channel, and a sweep from its own events; `cmd_watch(start_advice=False)` (a sweep run) leaves out watch's
  own words about the start key, the "Recording." line's included.
- **`--wait-folder FOLDER`** (Play's folder wait from the console, M6e; `--wait-s S`, default 300, at most 3600 with
  three decimals, the relay's own grammar, refused without it): Play's order. First the folder's forms
  (`target.folder_forms`, refused in one line before any prompt when it leads off the local disks) and a pre-flight
  (`running_from`): a program already running from the folder with a window refuses, naming `--pid`, since a store
  starts nothing for a running game and the wait sees only programs started after it. Then frame timing's choice and
  the relay's prompt for the forms (`client.launch(None, folders=, wait_s=)`), then `waiting` and the wait
  (`target.wait_for_game`), then `Watching ...` and `target`. With the relay the wait ends where the relay's does less
  its slack, looks from the relay's start, passes over `RelayLink.own`, compares paths as written and names each game
  that holds through `aim`; a program from the folder that started between the pre-flight and the relay (while the
  prompt was up), which the relay would never take, ends it at once naming `--pid` when it owns a window, and is
  said and waited past when it does not (a stub, whose game may start after the relay). A refusal waits again and never
  reads as the relay failing; once the relay takes no more games (8, or past `aim_by`) the wait ends as one that
  found none (exit 2, with the last refusal's reason); a relay that ends while it waits ends the wait (its end
  is looked at every round, beside the cancel), and a link that ended is `_relay_failure(play=True)`, whose exit 3 text
  (a game that exited while the prompt was up) never applies to Play. Without the relay (a Performance Log Users
  member, an administrator window, `--no-elevate`, a declined prompt) it looks from the pre-flight and names no game,
  and writes a short name out long only in a window known to run without administrator rights. A wait that finds
  nothing exits 2 with its reason, a cancel 130, an unreadable process list 1; the relay is let go on every path. The
  lines it says (`cli._PlayStatus`): each program's start and window once, every hold, re-arm and refusal.
- **`--setup-only`** (with `--wait-folder`, refused in one line without it; DECISIONS 2026-12-08, the setup saves):
  the wait above, then the game's setup saved, and nothing recorded. It refuses, in one line naming the option, each
  option a save has no use for (`cli.SETUP_REFUSED`: `--note`, `--duration`, `--server`, `--no-network`, `--elevate`,
  `--no-elevate`; exit 2), and skips the start key and lag key's clash check, since it registers neither. It holds the
  capture lock (one at a time), and skips PresentMon's check, `_elevation` (no relay, capture service or UAC prompt)
  and the trace lock; it registers no key, plays no sound and starts no collector (`cli._setup_only`). `_play_forms`
  and `_play_wait` run as Play's with no relay (`launch`, `waiting`, an already running game refused as
  `already_running`, a cancel honoured in the wait and once the game is found), in a save's words (`setup`: "Not
  saved: ... Close it and run this again.", never `watch --pid`), then `Watching ...` and `target`; then `_save_setup`
  sends `saving` `{frames: 0}`, reads the inventory as a recording's start does (`session._collect_inventory(target)`,
  process names included) with NVIDIA's own driver number read once in place of the GPU source's (`cli._nvidia_of`:
  `gpumon.device_once`, NVML read-only and shut down after, the game's NVIDIA GPU by `pick_device`; none for a game on
  another vendor's GPU or a PC listing no NVIDIA GPU, and none, never a failure, when NVML fails), builds a Capture as
  `check` does (now, no tables, no sources, never saved) and writes only `summary.json` (`report/summary.setup`, kind
  `setup`)
  into `session_dir(--out or sessions_dir(), target)`, through a temporary file moved over its place. Whatever fails,
  the folder it made is removed with what it wrote (`_discard_setup`), and it exits 1 with a plain reason; saved, it
  sends `saved` `{session}`, says "Saved this PC's setup for <game> (<folder>)." and exits 0, which the control
  channel's `done_reason` gives as `completed` (a save sends `saving` and no `recording`).
- `analyze` writes into a fresh session folder (with `analyzed-capture.txt` naming its source), never beside
  the capture, and never changes what `fix` uses. A damaged, foreign or newer-format file gets one plain line. The
  capture's note comes with it into the new report and summary.
- `analyze --from TIME --to TIME` analyses only that part of the recording (M5, "The measured part" under Analysis):
  times into the recording as the report and the status line show them (`192`, `3:12`, `1:03:12`, `3m12s`,
  `cli._time_into`, which keeps them to the millisecond and refuses anything else, past 32 characters included,
  before the capture is read). A missing end is the recording's own, an end past it is its end, and a part covering
  the whole recording is the whole recording, however short. `crop.check_span`
  refuses the rest in one line, "That part of <path> cannot be analysed: <why>." (exit 2, no folder): a start
  before 0 or at the end, an end not after the start, a part under `crop.MIN_SPAN_S` (11 s). The capture file is
  never changed. `cli.analyze_and_report(cap, ..., span=(t0, t1, how))` crops before the diagnosis and hands the
  writers the whole recording. Without `--from` or `--to`, a recording measured from its start key analyses that
  part again (`crop.key_part`, how "key"), as the watch did; `--from 0` analyses all of it.
- The relay (see The relay) writes no file; the window that started the recording saves, analyses and reports it.
  `watch` exit codes: 2 bad arguments, the game not found, or a game the relay would refuse (in another Windows
  session), 3 the game exited during the UAC prompt, 4 another recording is running, 5 its files would land in
  another app's private copy (any command that saves; see Where files go), 6 frame timing was wanted but
  PresentMon is missing or failed its check (here or in the relay), 1 the relay could not record for another
  reason (said in plain words), 130 stopped, or cancelled before the recording began (the app's Cancel).
- The live status line shows `-` for a value not in yet and `off` for a source this recording does not run
  (frame timing off, `--no-network`). It fits the console's width now (`session.console_width`): readouts drop
  from its end and it is padded, so `\r` rewrites one row (a 95-character line in a 71-column window scrolled a
  row a second); the keys are only in the "Recording." line before it. With frame timing on, one line on its
  own says "Frame timing is not working" as soon as PresentMon fails or its run ends mid-recording in anything
  but "ok" (a crash or a trace session stopped from outside settles "partial"; the game's own exit settles "ok"),
  or once the game window was in front for `session.NO_FRAMES_WARN_S` (10 s) without a first frame; time behind
  other windows does not count (a minimised game draws nothing). Frames that stop while PresentMon still runs are a frozen game, not a fault.
  Once PresentMon has ended the frame rate shows `-`, never its last value. `--no-network` records the network and
  net_flows sources as "turned off for this recording (--no-network)".
- Stopping: the first Ctrl+C stops the recording and saves it ("Stopping and saving the capture..."); later
  presses during the stop and the save are only counted. Ctrl+Break stops and saves too. Closing the window
  stops, ends the `lag-doctor-net` session at once, and waits up to 4.5 s for the save (Windows gives a closing
  console 5 s). Signing out is not covered (a process that loads user32 never gets CTRL_LOGOFF).
- For a caller other than the console (M4: the app's control channel), `cli.cmd_watch(args, *, stop=None,
  say=None, interactive=None, observers=None, launcher=None)`, each defaulting to the console's own behaviour:
  `stop` stops the recording when set through `session.request_stop` (its reason becomes `target["stop_reason"]`);
  `say` takes every line watch says, the summary too (each function on the path takes it, and defaults to `cli.say`
  as it is when that function runs, which tests replace), and must not raise: like `cli.say` for a console that went
  away, it drops a line it cannot deliver; `interactive` None asks the [Y/n] question only when
  stdin is a terminal (never without a stdin, as under pythonw), True asks anyway, and False never asks, draws no
  status line and installs no console handling; `observers` is a `session.Observers` (see Who follows a recording);
  `launcher` starts the relay elevated (default `elevation.launch_elevated`, through `relay/client.launch`);
  `cancel`, set before the recording begins, ends watch with nothing recorded (exit 130, `EXIT_CANCELLED`; see The
  control channel); `tool_alone` and `tool_roots` go to `SessionOptions` (the app's window and its WebView2
  processes); `remember` False leaves `last-session.txt` alone, so `fix` keeps acting on the last ordinary watch,
  while summary.json still says `watch`, and `show_summary` False leaves the analysis' console summary out (both for
  a settings sweep's runs); `sound` plays the chimes, None (the default) being silent. `watch --control stdio` is all
  of these, driven by the app (The control channel).
- `fix` applies only offered fixes, with the offered params, after showing the plan and its notes; it refuses
  to run elevated. A plan-time refusal is reported, never a traceback, and so are a journal another lag-doctor holds
  (`fix` and `undo` change nothing then) and a report naming a fix this lag-doctor does not know. `watch`, `fix`,
  `undo`, `check` and `sweep` first settle journal entries a crash left `pending` (`fixes/flow.settle`, through
  `cli._settle_journal`), and mark session-only changes whose process has ended as undone (checked without opening
  the process); `watch --control stdio` does the same with its lines sent to the window, and so does the window's
  own list of changes (The app, Apply and Undo).

## Play's store launch (lagdoctor/stores/)

Play (LAUNCHER-PLAN M6) starts a game only through its store's link, which Explorer opens (the owner's choice,
DECISIONS 2026-11-09), so the store creates the game and lag-doctor holds no handle to it.

```python
def steam_link(appid: str) -> str                 # steam://rungameid/<appid>, digits only (1 to 4294967295)
def epic_link(namespace: str, item: str, app: str) -> str   # Epic's documented three-part form, each id letters
                                                  # and digits with dashes, underscores and dots inside (RFC 3986's
                                                  # unreserved set; Fortnite's namespace is "fn", the engine "UE_5.4")
def store_of(link) -> "steam" | "epic" | None     # only for a link those two built, matched whole
def play(link: str) -> dict                       # winapi/launch.py's dict plus "store"; ValueError for any other
                                                  # link, PermissionError when lag-doctor runs elevated
```
- The fields come from library files every local account can write, so each link is built from a fixed template
  and only after its fields pass the grammar; Steam's carries no arguments, so Steam shows no prompt for it.
- `play` hands the link to `winapi.launch.open_through_explorer` and nothing else: when Explorer's desktop cannot
  be reached it fails, and the link is never opened another way.

## Play's library readers (lagdoctor/stores/)

Play lists the games the player's stores have installed (LAUNCHER-PLAN M6), read from the stores' own files, without
starting a store or a game. Where each store keeps its list, and the other readers whose rules these follow, is the
research note desktop-app.md, section 15.

```python
@dataclass(frozen=True)
class Game: store, id, title, folder, link    # id: Steam's app id, or Epic's "<namespace>:<catalog item>:<app name>";
                                              # folder in target.check_folder's form, existing when read;
                                              # link: launch.steam_link's or launch.epic_link's
@dataclass
class Library: games, problems                # problems: plain words (Problems, below)
class Problems(source)                        # .add(text), .lines(): the first 20 a source names, each one line of
                                              # at most 1,000 characters (plain), then "N more problem(s) with the
                                              # files of <source>, not listed here"
def shown(value) -> str                       # a refused value as a problem quotes it: "missing", "true", "a list",
                                              # "a block", else its repr, cut to 60 characters
def name(value) -> str | None                 # a store's name for a game: model.clean_note at 200 characters
def title(value, fallback) -> str             # name(value), else name(fallback) (its folder's), else "Unnamed game"
def scandir(path), stat(path), is_folder(path), exists(path)   # the readers' only file access: each asks
def read_text(path, max_bytes) -> str         # target.local_problem first and raises NotLocal (an OSError) when it
                                              # objects; read_text also refuses past the cap (by the stat, then by a
                                              # read one byte past it), bytes that are not UTF-8, and drops one BOM
def target.local_problem(path) -> str | None  # why a path leads off the local disks (below), or None
def keyvalues.parse(text) -> dict             # Valve's KeyValues text, read strictly (below)
def steam.find_steam_folder() -> str | None
def steam.read(steam_folder=None) -> Library  # find_steam_folder's when None
def epic.read(manifests=None, installations=None) -> Library   # by default under %ProgramData% and %LOCALAPPDATA%
```
- **Untrusted files.** Every local account can write Steam's folder, its HKLM keys and the legacy Epic launcher's
  manifests, and any program the player runs can write the Preview's journal, which the Preview then adopts. So each
  reader takes only what its store writes: every size and count capped, every field checked (the ids by the store
  launch's own grammar, the folder by `target.check_folder`), and what fails is skipped and named in `problems`. One
  bad entry never hides the others in its file; a file that cannot be read as a whole (a `libraryfolders.vdf` that is
  not KeyValues as Steam writes it, a journal without its header) is named, and none of its entries is taken. Nothing
  reads an Epic game's command line, where an Epic launch carries a sign-in code.
- **No network, no download.** The readers look at files and folders only through stores' file access
  (`tests/test_stores.py` scans every module of `lagdoctor/stores` but `__init__.py` for any other way, aliases,
  `ntpath` and the raw seams included), so `target.local_problem` sees every path first: the path's drive or volume
  must be a local fixed or removable disk (a drive with nothing connected is named as such), and each part of the path is looked at in turn without
  following it (an lstat). A junction or symbolic link is read (readlink), never opened, and the walk goes on at its
  target, which must be on such a disk too; at most 8 links. A part kept online only is refused (opening it would
  download it). A folder on a network share, or reached through a link to one, is never opened: a sleeping server
  holds a call for its whole timeout. `target.folder_forms` asks the same function, so the folder wait opens nothing
  there either.
- **Steam**: the folder from HKCU's SteamPath, else HKLM's InstallPath (the 32-bit view first), spelled as the
  InstallPath has it when both name it (Steam writes SteamPath lower-cased); the libraries in
  `steamapps\libraryfolders.vdf`, in its 2021 and its older format, after Steam's own folder, a duplicate dropped
  after folding case and slashes and one whose "mounted" is "0" skipped; in each, every `appmanifest_<appid>.acf`
  whose StateFlags has FullyInstalled (the value 4) and whose `steamapps\common\<installdir>` is a folder. Games are
  listed by library in that order, by app id within each. Soundtracks and Steam's own tools (`steam.NOT_GAMES`: the
  redistributables, the Steam Linux Runtimes and the Proton versions a library shared with Linux can hold) are passed
  over. Caps: the library file 1 MB, a manifest 256 KB, 64 libraries, 4,096 manifests, 20,000 entries a `steamapps`
  folder.
- **Epic**: the legacy launcher's `.item` manifests, by file name, and the Preview's `installations.jsonl`, replayed
  in file order (the last record of an installationId wins, a tombstone removes it, a blank line is nothing, a
  half-written last line is the launcher still writing). An add-on is told by its AppCategories ("addons" and not
  "addons/launchable", Playnite's rule), and only in a manifest without AppCategories by a MainGameAppName that names
  another app: today's launcher writes "" there for a base game, and Fortnite's own manifest names its editor there.
  Unfinished installs, a manifest whose AppCategories holds no "games", and Unreal Engine itself are passed over. A
  game the Preview has a record of is taken as the Preview has it. The Preview's games come first, in the order of
  their last lines, then the legacy launcher's; its problems come first too. A Preview game's title is its catalog
  cache's (`cache\prod\catalog-cache.json` beside the journal, `{"items": {<catalog item id>: {"item": {"title"}}}}`,
  read once, when the first record of a game comes to its title), else the legacy manifest's DisplayName, else the
  folder's name. Each legacy manifest is judged as soon as it is read and then let go, so no more than one is held
  (another account's folder of small JSON objects would otherwise take gigabytes). The JSON
  is read strictly (no NaN or Infinity, no key twice). Caps: 16,384 entries and 4,096 manifests in the folder, 1 MB a
  manifest and 64 MB together, the journal 8 MB and 100,000 lines, the catalog cache 16 MB and 100,000 items.
- **KeyValues** (`keyvalues.parse`): quoted tokens, braces, whitespace and `//` comments, and the escapes `\\`, `\"`,
  `\n` and `\t` (any other is refused: Valve's own reader turns it into a NUL that cuts the text short); no
  conditionals and no top-level key that starts with `#` (Valve's reader takes `#include` and `#base` there as
  directives); a quoted brace is text. Keys fold case and the first of two equal keys wins, as in Valve's lookup.
  Caps: 4,096 characters a token (Valve's own limit is 4,096 bytes), 16 levels, 100,000 keys. A byte order mark is
  `read_text`'s to drop.

## The app (lagdoctor/app)

`lagdoctor app` opens lag-doctor's own window (`docs/LAUNCHER-PLAN.md`): the recorded games and their results (M1),
a recording of the game that is running (M4), Play, which starts an installed store game and records it (M6), and
Add a game, whose page records a game the player starts themselves (screen 6). The window code is ported from M0's
spike, which passed the owner's run.

- **Start order** (`main.run`): the AppUserModel ID (`app.APP_ID`, also on the MSI's shortcut); per-monitor DPI
  awareness; one instance per lag-doctor home (the named mutex `Local\lag-doctor-app-<tag>`, the window class
  `LagDoctorApp-<tag>`, the tag 12 hex digits of the SHA-256 of the home's resolved path, so a second start brings the
  first window forward, or with `--play` hands it its game, and a test's home never meets the owner's app); the refusals, said through `main.tell` (in the
  console that started it, else in a message box, as pythonw has no console): started elevated, no WebView2 Runtime, a
  runtime before build 1661 (CreateSharedBuffer) or one without the export. Another app's private copy of AppData is
  refused earlier, by `cli.main` (exit 5). Then faulthandler into `app.log` under the home (the previous run's kept as
  `app-previous.log`), STA COM, the window and the environment. If the view cannot be made, `App.on_failed` says why
  and opens the last watch's `report.html` instead.
- **The window** (`window.py`): every handler guarded and kept referenced; the settings in `window.SETTINGS`, each read
  back; the options object (exclusive data folder, crash dumps kept on the PC); WebView2's five variables set only
  around the environment's creation (`HARDENED_ENV`) and put back; each refusing handler (navigation, frame
  navigation, new window, permission, download, external scheme, script dialog) refuses first and counts what it
  refused in `refused`. The page's folder `lagdoctor/app/assets` is mapped to `https://app.lagdoctor.example` with
  access DENY; WebView2's data folder is `webview` under the home. A second host, `https://art.lagdoctor.example`
  (`bridge.ART_HOST`), has no folder: its image requests (`AddWebResourceRequestedFilter`, the image context only)
  reach `on_web_resource`, which answers 404 first and then, for a request naming one game id exactly
  (`bridge.art_id`), the cover the app holds for it (`App.art_for`, a lookup only), from a stream over its bytes
  (`SHCreateMemStream`) with its type and `nosniff`; anything else stays the 404, counted in `refused["art"]`. A render process that exits gets the entry page
  again; a browser process that exits drops the view, and BrowserProcessExited (the data folder free) brings a new
  environment with a new options object. Two worker threads (at most 32 requests waiting) post their results through
  the window's own queue (`WM_APP + 1`), never to the thread.
- **The bridge** (`bridge.py`): `origin_ok`, `navigation_allowed` and `parse` are pure. A request is
  `{type: "request", id, kind, ...}` with exactly its fields: `library`; `game` (a game id); `results` and
  `open_report` (a session id); `moment` (a session id and an event id); `compare` (`a`, `b`); `settings`,
  `open_folder`, `test_sound`; `record`, `stop_recording`, `cancel_recording` and `recording` (M4, below); `play` and
  `wait` (a game id, M6, below); `make_shortcut` (a game id, a game's desktop icon, below); `pick_game`, `add_game` (a draft's token and a name), `remove_game` and `rename_game`
  (screen 6, below); `play_in` (a game id and a mode, one of `bridge.PLAY_MODES`, below); `delete_recordings` (a game id and its sessions, below); `plan_fix` (a session id and a fix's
  place on its Results), `apply_fix` (a plan's token), `changes` and `undo_change` (a journal entry's id and `force`,
  a strict bool), `undo_all` (1 to `MAX_UNDO_ALL` journal entry ids, none twice) (M7, below). Notices:
  `ready`, `frames_done` (`token`). The answer is `{type: "reply", id, ok, data | error}`; a failure the app did not
  expect is logged with its traceback and answered with one sentence naming the log. The app sends two messages
  unasked: `{type: "push", kind: "recording", data}`, the running screen's newest view, and `{type: "push", kind:
  "shortcut", data}`, what a desktop icon started (`{recording}`) or why not (`{error}`), below.
- **Recording** (`recording.py`, M4, its start key since M5c): `record` starts the recorder, the window's own child:
  `recording.python()` (pythonw.exe beside the base interpreter, as `relay/client.relay_python`) with
  `recording.RECORDER_HEAD`, the start key's `--start-key` `START_KEY` (Ctrl+Alt+S), `--window` `WINDOW_S` (600) and
  `--start-by` `START_BY_S` (1200), and `--duration` `LENGTH_S` (1860: `START_BY_S + WINDOW_S + 60`, so it ends a
  recording only when Windows did not give the key; `App(start_key=None)` records the whole session for `WINDOW_S`, as
  M4 did), run from `recording.ROOT` (the folder holding `lagdoctor/`) with `LAGDOCTOR_HOME` set
  to the app's home and stderr in `recorder.log` there (the previous one kept as `recorder-previous.log`). A recorder
  that cannot start leaves Record free for the next press. A reader thread checks each line with
  `control.from_recorder` and posts it to the window's thread, with three messages of the app's own: `prompt {how}`
  (approved, declined, refused, failed, withdrawn), `fault {why}` and `exited {code}`. The first `hello` must name the
  child's pid, and a second one is a fault too: the app sends `cancel` and never raises the prompt for it. One
  `elevate` a recording gets a prompt; a second is answered `elevate_refused` at once. On it, a thread of its own checks
  the command with `recording.relay_problem` (argv[0] is `python()`, then `RELAY_HEAD`, the folder is `ROOT`,
  `relay.server.parse_args` takes the rest, its recorder is the child's pid and create time from a snapshot, its SID
  the app's, and it names a running game, or for Play the folder the window chose, below) and answers
  `elevate_refused` when it fails. A Stop or Cancel sent before the prompt (or a
  recorder that
  has ended) means no prompt; one sent while Windows asks lets the relay go (its handle closed, `elevate_failed`).
  Otherwise it raises the prompt (`launch_elevated` with the window's HWND, STA COM on that thread) and answers
  `declined`, `elevate_failed`, or `elevated` once `ElevatedChild.hand_over` has put the relay's handle into the child
  (Popen's own handle to it). Every answer is cut to the protocol's length, so the recorder always hears one.
  `RecordingState.apply` turns each message into the running screen's state (phases `starting`, `waiting`, `asking`,
  `preparing` once the prompt is answered, `recording`, `stopping`, `saving`, `analysing`, `done`; nothing after
  `done` changes it; a failure after `saved` ends as `analysis_failed`, its session kept; with `keyed`, the start key
  the recorder said (`key`, `key_on`, `window_s`, `start_by_s`) and its press (`measure_at`, `measure_until` and
  `measuring_since`, taken only while recording, since a stop can overtake it), and names the sounds it calls for;
  `views.recording_view` makes the screen (Cancel until `recording`, Stop while it runs, what is off: frame timing,
  the game-server check, the lag key, the start key; every `control.REASONS` in words of its own, and for a keyed
  recording a stage, `stage` and the page's `data-stage`: `setup` until the recorder says the key, never asking for a
  press before Windows has given it, `startup` with when to press and what it measures, `measuring` with the clock
  counting the window from the press, "07:12 of 10:00", in the recorder's milliseconds, then the stop and the end by
  their `stopping` reason, `views.KEY_STOPPING` and `KEY_ENDS`, for a window that ran and no press in time; when it
  failed, what the recorder said, less its console-only lines (`views.CONSOLE_ONLY`), and, when it ended without
  saying why (`RecordingState.unexplained`), the log's path), numbered by `seq`. Sounds (`sounds.py`): ask, ready,
  start, mark, measured, problem and done, 16-bit mono WAV files written once under the home's `sounds` folder and
  played with SND_FILENAME, SND_ASYNC and SND_NODEFAULT; one that cannot play is logged and left out. A keyed
  recording plays ready when the key is live, start (rising) at the press and not when it starts, measured (falling)
  when its window ends, problem when the key was refused or no press came, and done when it is analysed. While
  the state is `recording`, `AppWindow.update_view` hides the view (`put_IsVisible` false, then `TrySuspend`) unless
  the window is shown (its last WM_ACTIVATE active, and not minimized): the window then draws one still line of its own
  (WM_PAINT, `HIDDEN_TEXT`, drawn again on every resize), its title reads `RECORDING_TITLE`, nothing is posted to the
  hidden page, and a view something woke is suspended again. It shows the view again (resumed) when the window is
  shown, and the app pushes
  the newest screen. A WebView2 call that fails there is logged, and the caller goes on. When the prompt is raised, or
  the recording ends, while another window is in front (`GetForegroundWindow`), the "ask" sound plays (for the prompt)
  and `want_attention` flashes the taskbar button (FLASHW_TRAY | FLASHW_TIMERNOFG) only while
  `SHQueryUserNotificationState` answers QUNS_ACCEPTS_NOTIFICATIONS: the heartbeat asks again, stops the flash
  (FLASHW_STOP) on any other answer and starts it on that one, until the window comes to the front. An answered
  prompt drops its wish (`drop_attention`). The window is never brought forward.
- **Play** (M6, `App.do_play`): the Library also lists the games Steam and the Epic launchers have installed
  (`library.installed_games`, the readers of "Play's library readers"), each a `library.Installed` with its folder's
  forms (`target.folder_forms`, else the folder as its store wrote it). They come only through `App(installed=)`,
  which only `run()` passes, so no test lists the PC's own library: the window tests give it `tests/app_demo.py`'s
  made-up `INSTALLED`. Each recording whose `summary.json` `exe` is under one of an installed game's forms
  (`target.in_folder`) shows under that installed game's id (`g-` and the hash of `store:<store>:<id>`) and title
  (`library.joined`). An installed game whose folder holds another listed game's folder, or is a Program Files folder
  (`library.shared_roots`), takes no recording, since any local account can write the store files that name it; so
  two that hold one share its folder, and the first by key is taken. A recording with no summary (no exe) follows the
  newest recording of its game (its exe's stem) that joined one; the rest stay with their recorded game. The Library's
  filters are All, Installed and Recorded, and its Recent row holds recorded games only, when there are any. An
  installed game's page offers Play with lag-doctor and what it measures (`views.play_words`); any other game's says
  why it has none (`views.PLAY_NOTE`). `play {game}` resolves the id against the listing (`views.installed_of`) and
  starts the recorder with `recording.recorder_argv(folder=)`, which adds `--wait-folder` and `--wait-s` `WAIT_S`
  (300, `cli.WAIT_DEFAULT_S`, which a test holds it equal to). `Recorder(folder=)` works the folder's forms out again
  with the player's own rights when the relay is asked for, and `relay_problem(folders=)` takes only the relay for
  those forms (folded, in order) waiting no longer than `WAIT_S`: without Play it refuses a relay for a folder, and
  for Play one for a running game. The store link stays with App (`rec_link`): the page names the game only by its
  id. On the recorder's `launch` (Play's order, The control channel), App has the link opened once a recording
  (`App._launch`, on a thread of its own, through `stores/launch.play`, which hands it to Explorer), never for a
  recording that was stopped or that is not a Play. Right before ShellExecute, after the calls into Explorer that can
  be slow, `open_through_explorer` asks App's `should_go()` again, so a Stop or Cancel meanwhile opens nothing
  (`launch.Withdrawn`). App answers itself with `launched {ok, why}`, and the first answer is the one kept: opened,
  the window minimizes (`AppWindow.minimize`, only for a recording not stopped since) to make way for the store and
  the game; not opened, or not within `LAUNCH_SLOW_S` (15 s), the running screen asks the player to start the game
  themselves while the recorder waits on, a note it keeps only while the game is awaited. The running screen says Play's steps in words of
  its own (`views.PLAY_TITLES`, `PLAY_DETAILS` and `PLAY_ENDS`: the `launching` phase, "Waiting for the game", and "The
  game did not start" for `no_game`), offers Cancel until the recording begins, and its Try again plays the same game.
  A game whose "When it starts" is "Save the setup only" (below) starts a setup save's recorder instead, with the same
  link, wait and switch.
- **When it starts: a setup save** (`setup_only {game, on}`, `App.do_setup_only`; `setup {session}`, `App.do_setup`;
  DECISIONS 2026-12-08, the setup saves): under Play or Record when it starts, a game's page offers "When it starts:"
  "Record it" (as before) or "Save the setup only" (`#setup-only`, `views.setup_only_view`: the card's words, and the
  wait's button, "Save the setup when it starts", follow the choice). A choice is kept as it is picked, in
  `setup-only.json` under the home (`app/setup_only.py`: `{version: 1, games: [game ids]}`, at most 500 games and
  64 KB, read and written as `play-in.json` is: a home off the local disks refused, an unread file moved aside, a new
  one written beside it and moved over it), and only for a game Play or Record when it starts can start (as Play in,
  with no G-Helper gate). A file that could not be read whole (too large, locked, a link off the local disks, not JSON,
  another version: `setup_only.load` gives None in place of the ids) leaves every game recorded, as if never set, and
  the picker says so (`setup_only_view`'s `note`, "lag-doctor could not read the When it starts choices, so Play
  records the game; choose again to save it."); the next choice writes the file anew, the unread one moved aside. While
  a choice is being saved the card's start button is off, and while Play or Record when it starts is being asked for
  the picker is off, each put back as it was. With it on, `do_play` and `do_wait` start `App(setup_recorder=)` (default
  `recording.setup_argv(folder)`: `watch --control stdio --setup-only --wait-folder <folder> --wait-s` `WAIT_S`, no
  `--elevate` and no key) with `play["setup"]`, so a desktop icon follows the choice with no change to its arguments
  or the hand-over. The recorder (`watch --setup-only`, CLI) opens no relay: a setup save's `Recorder(setup=True)`
  refuses a prompt it is asked for without raising one. The store link, Play in's switch, the minimize and the wait
  are Play's own; once the game runs, its setup is saved and nothing recorded. The running screen words it as a save
  (`views.SETUP_TITLES`, `SETUP_DETAILS`: "Getting ready", then the launch and wait of Play or of Record when it
  starts, the latter in a save's words, `SETUP_SELF_DETAILS`, then "Saving the setup"), and its end "Setup saved" /
  "Saved the setup of <game>." (`SETUP_ENDS`, which also says a save kept when the recorder failed after it) with
  **See what changed** (`#rec-setup`), to the save's own page, and Play again (Save the setup again under Record when
  it starts, `views.again_label`). A game that did not start, or already ran, ends as a save in the words of what
  started it (`SETUP_PLAY_ENDS`, `SETUP_SELF_ENDS`: "The game did not start" and "Not saved", nothing saved, and the
  button to press again); every other end without its folder is titled "Not saved", its detail in a recording's words, and a cancel says "Nothing was saved." A start whose choices could not be read is recorded, and its running screen says why (`SETUP_ONLY_UNREAD_RUNNING`), since a desktop icon's start skips the game's page. The page's bar says "Saving the setup", then
  "Setup saved" or "Setup not saved" (`recording_view`'s `bar`), and what waits for this window's recorder while a save
  runs says that a game's setup is being saved (`App._running_refusal`: Play and Record when it starts, Delete, Apply
  and Undo), a recording's words staying as they were. Play in's mode is then held until the game closes, as after a
  recording (`ModeSwitch.ended` with `exited` False). A save's page (`SCREENS.setup`, `views.setup_view`) shows when
  it was saved, its setup as the rows Compare shows of it (one side: the power plan and mode, the refresh rate, the
  game's files, the PC's rows with NVIDIA's settings; not the note, frames timed or length), and what changed since
  the game's recording or setup save before it (`views.previous_kept`, in Results' `#since` markup), or that no recording or
  save of its program came before it (`views.SINCE_FIRST`).
- **Cover art** (M6, `lagdoctor/stores/art.py`): a Steam game's portrait cover from Steam's own cache
  (`appcache\librarycache\<appid>\library_600x900.jpg`, then each content-hash subfolder's, then the old flat
  `<appid>_library_600x900.jpg`), read through `stores`' file access (`stores.read_bytes`, local_problem first), its
  type told from its bytes (JPEG, PNG or WebP; some `.jpg` files hold PNG data), at most 4 MB each and 96 MB in all,
  and only when its header declares at most 4,096 pixels a side and 4 million in all (`art.image_size`: a small file
  can declare a huge image, which the page would decode whole).
  Epic keeps no image on the PC, so an Epic game shows its program's icon instead (Program icons, below), else its
  generated tile. `App(covers=)` reads them once a run, on a
  worker thread at the listing (`App.read_art`), only when run() gives it `art.covers`, so no test reads this PC's
  Steam cache (the window tests give it `tests/app_demo.py`'s made-up cover). A tile names its cover's URL
  (`views.tile`'s `art`, `bridge.art_url`) only when the app holds one; the page loads it through an image outside
  the page and only then draws it over the initials, so a cover that cannot load leaves the tile as it was, and no
  `<img>` joins the page. The page's CSP takes images from its own host and the art host alone.
- **Add a game** (screen 6, `App.do_pick_game`): Add a game in the Library opens Windows' Open dialog
  (`winapi/dialogs.pick_program`: GetOpenFileNameW, modal to the window and run on its thread from `App.answer`,
  programs only, the file must exist, the working folder and the recent list left alone). It comes only through
  `App(picker=)`, which only `run()` passes: the real one waits for a person, and `tests/conftest.py`'s
  `_no_real_dialog` fails a test that reaches it. The program's path must end in `.exe` and its folder pass
  `target.check_folder` (no drive's root, nothing in the Windows folder) and be no Program Files folder itself; the
  program must be on the local disks (`target.local_problem`). Its name and icon come from its own file
  (`stores/exe.read`, through `stores.open_file`, which reads parts of it within a budget of 4 MB: the version
  resource's ProductName, else its FileDescription, else the file's name; the first group icon's largest image whose
  own header declares at most 256 a side, handed to the page as an icon file of that one image, `image/x-icon`,
  through the art host as a cover is, and drawn in the tile's middle on its colour). The page shows the program, its
  folder, its icon and the name, which the player may change, as a draft the page names only by a token (`d-` and 16
  hex digits); `add_game {draft, name}` keeps it. A program the Library has already is met as that game's page
  (`library.clash`): the same program, a folder that is a store game's or an added game's or under one; a folder
  holding another listed game's folder is refused, since the wait could not tell the two apart. The games added by
  hand are kept in `added-games.json` under the home (`app/added.py`: version 1, at most 200 games and 256 KB, each
  entry checked as the store readers check theirs; a file that could not be read whole is moved aside as
  `added-games.unread-<time>.json` before a new list replaces it, and a new list is written beside it and moved over
  it). Each joins recordings by its program's folder as an installed game does (`library.joined`'s `added`, with the
  same broad-folder rule), unless a store lists that folder or one holding it (`library.listed_added`: the store's
  entry shows the game, with Play). Its page has no Play, since lag-doctor never starts a program itself, but **Record
  when it starts** (`wait {game}`, `App.do_wait`): the recorder Play starts (`--wait-folder` for the program's folder),
  with no link to open, so on `launch` the running screen says "Start the game now" (`views.SELF_TITLES`,
  `SELF_DETAILS`, `SELF_ENDS`, with "do not start the game yet" until then) and the window stays where it is. A
  recorded game no store lists and nobody added has it too, on the folder of its newest recording's program, when that
  folder is no shared root and neither holds a listed game's folder nor is (or holds) another recorded game's
  (`library.wait_folders`); a folder that is gone is said when the button is pressed. Its "When it starts" choice
  (above) makes it a setup save, the button then saying "Save the setup when it starts". Remove from the Library (a
  second click does it) takes an added game out of the list; its recordings stay, under their recorded game.
  **Rename** (`rename_game {game, name}`, `App.do_rename_game`) changes the name an added game shows by, in place of
  its page's heading (Enter saves, Escape keeps the old one): its program, its id and its recordings stay, and the
  list is saved as Add saves it (an unread file moved aside first).
- **Play in** (`play_in {game, mode}`, `App.do_play_in`; `app/mode_switch.py`; DECISIONS 2026-12-01): under Play or
  Record when it starts (and so for a setup save too, whose setup then names the mode the game ran in), a game's page
  offers the G-Helper mode the game is played in, where G-Helper's settings file
  is found (`App(ghelper=)`, `fixes/ghelper.GHelper`): "Leave it as it is", Silent, Balanced, Turbo and each custom
  mode G-Helper has with a key (its 3 and 4), by the player's own name for it (`ghelper.offered`). Its keys changed in
  G-Helper's settings (moved, turned off, another key on them, modes kept by charger: `ghelper.keys_changed`) or a file
  it cannot read turn the picker off, with why. A choice is kept as it is picked, in `play-in.json` under the home
  (`app/play_in.py`: `{version: 1, games: {game id: mode name}}`, at most 500 games and 64 KB, read and written as
  `added-games.json` is), so the file holds no path. When that recording's `launch` comes (`App.on_recorder`: once,
  only for a recording not stopped), the switch runs before the store link opens, on the link's thread, or on a thread
  of its own for Record when it starts: `ModeSwitch.switch` journals `ghelper_mode` for the power source now (Fixes)
  through `flow.apply`, under the window's `fix_lock` but past `change_refusal`, the one change made while a recording
  runs, and only once G-Helper holds the mode's key. The mode is then held while this window records and while every
  game recorded since that was still running when its recording ended stays running (by pid, image name and creation
  time from handle-free snapshots, `mode_switch.processes`; `App(processes=)`), because an app recording ends with the
  start key's window, usually before its game: only then is the change undone through the fix's undo, which leaves a
  mode the player chose since as it is. One hold per power source, since G-Helper keeps a mode for each and a key sets
  the one in use: a game started meanwhile joins its source's hold when it asks for the same mode, and leaves the mode
  as it is otherwise. Each outcome is a line on that recording's screen
  (`RecordingState.mode_notes`, `views.PLAY_IN_*`). A window closed while a mode is held leaves the change in the
  journal, where Settings lists it with an Undo; the next switch on that power source builds on it (to the same mode
  it takes it over, to another the two are undone newest first), so the mode before either comes back. A game already
  in its mode is left as it is, with nothing to put back. The undo waits while any recording runs (this window's, or
  another holding the capture lock: `App.mode_waits`), and while it cannot reach G-Helper on the switch's own source
  (the PC on the other source, G-Helper not running or not holding its keys, the sign-in screen or a prompt in front:
  `GHelper.why_not`, or Windows taking none of its key), which it says once for each reason, and is made once it
  can; one that goes out of reach midway waits the same way. A recording's start waits out Play in's own change, a switch or an undo (`ModeSwitch.idle`,
  clear from before it asks for `fix_lock` until it lets go). Known gap: a charger change while a mode is held makes G-Helper keep that mode for the other
  source too when it kept none there before, and no undo can reach that source's kept mode from this one.
- **Program icons** (`views.icon_programs`, `App.read_icons`): a game whose tile holds no cover shows the icon of the
  first of its programs that has one: an added game's own, an installed game's as its launcher names it
  (`stores.Game.exe`: Epic's `LaunchExecutable` or `launchExecutable`, relative to the install folder, kept by
  `epic.program` only as a file ending in `.exe` inside that folder with no `.` or `..` part, else None, quietly, and
  the game listed all the same; Steam's manifests name none), then the program of its newest recording that names one
  (`summary.json`'s `exe`). Each goes through `added.check_program` first (a recording's summary is as writable as any
  of the player's files) and is read once a run (`stores/exe.read`, so never off the local disks or online only,
  and only a regular file), within the art's 96 MB; a cover from the store's cache wins, and is never read past.
- **A game's desktop icon** (`make_shortcut {game}`, `App.do_make_shortcut`; `app/shortcuts.py` over
  `winapi/shelllink.py`; DECISIONS 2026-12-07): under Play, or an added game's Record when it starts, **Make a desktop
  icon** writes `<game> (lag-doctor).lnk` on the player's Desktop (`folders.desktop`, wherever OneDrive moved it): a
  shell link to pythonw.exe beside the program running the window (`shortcuts.window_program`), its working folder that
  program's, its arguments `-m lagdoctor app --play <game id>`, an AppUserModel ID of its own
  (`LagDoctor.Play.<16 hex>`, so a pinned icon stands for its game alone), and the picture of the game's first program
  that `added.check_program` takes and is there (`views.icon_programs`' order; a local disk only, as Explorer reads an
  icon's file each time it draws the desktop), else lag-doctor's own. Offered only for a game a store lists or the
  player added (`views.shortcut_of`): a game known only from its recordings gets a new id once a store lists it or it
  is added. The file name is the game's name with what a file name cannot hold made a space, cut to 80 characters
  (`shortcuts.file_name`). A file of that name is replaced only when it is a link whose arguments are this game's;
  anything else there is left and said (`shortcuts.Taken`). A Windows device name before the first dot (`Aux. Rally`)
  gets a space for that dot, and for the next while one is still there, and a picture whose path a link cannot hold (over 259 characters) gives way to
  lag-doctor's icon. The link is written on a worker (`shelllink` opens COM for each call, so a slow Desktop never
  holds up the window) and read back through the shell: one that reads otherwise is removed.
  A double-click starts the app with `--play` (`cli.cmd_app` checks the id's form, else says so and exits 2). A first
  start keeps the game until the page says ready, then starts it once (`App.pending_game`: a page loaded again after
  its own crash starts nothing). A second start finds the first window by its class and hands it the game through
  WM_COPYDATA (`main.hand_over`, waiting up to `HAND_OVER_WAIT_S` for a window still being made, then bringing it
  forward): `bridge.HAND_OVER`'s number and the id's 18 ASCII bytes, nothing else (`window.take_hand_over` reads the
  bytes only at that length, checks them with `bridge.hand_over_game`, and never raises). Any program of the player's
  could run the icon's command, so the hand-off gives it nothing more; Windows keeps the message from lower-integrity
  programs, and the window never lets it through. The game is then resolved against the Library only
  (`App.play_from_shortcut`): Play for a store game, Record when it starts for an added one, exactly as their buttons,
  each following the game's "When it starts" as it is at the double-click (the icon's description, written once,
  says only that it starts the game through lag-doctor, `shortcuts.DESCRIPTION`),
  and the page shows the running screen (push `shortcut {recording}`), or the Library with why not (`shortcut
  {error}`, as when the game was uninstalled). While a recording runs, the refusal is said on its running screen,
  where the page goes if it is elsewhere; one icon is made at a time (`Shortcuts.lock`, as the window's two workers
  could otherwise check, write and read back two of the same name at once); a game handed over while the page loads again is kept until it is ready; nothing is pushed while the view
  is hidden.
- **Delete** (`delete_recordings {game, sessions}`, `App.do_delete_recordings` and `App.delete`): on a game's page the
  recordings and setup saves ticked for Compare (`views.game_entries` lists both; at most `bridge.MAX_DELETE`, 100, at once, none twice) go with a second click to
  Windows' Recycle Bin, where Windows can put them back. Each id must be a recording listed under the game the page
  names (never a folder the page names; `bridge.SESSION_ID` takes no name ending in a dot, which Windows would drop
  and so name another folder), and nothing is deleted while a recording runs: this window's own (`rec_state`), or any
  other in this Windows session (a terminal's `watch`, or a recorder an earlier window left running), whose
  `capture.session.CaptureLock` each holds until its analysis ends (`App(capture_lock=)`, which only `run()` passes:
  looked at and let go at once). Both are looked at on the UI thread right before the first move; a recording that
  starts after makes a folder of its own. Each folder goes on the UI thread, by its full path (`os.path.abspath`),
  only when
  `target.local_problem` finds it on this PC's own disks, through `App(trash=)`, which only `run()` passes
  (`winapi/recycle.to_recycle_bin`: SHFileOperationW with FO_DELETE and FOF_ALLOWUNDO, no progress, confirmation or
  error dialog, but FOF_WANTNUKEWARNING, so Windows asks, owned by the window, before deleting anything for good
  rather than recycling it; only a drive letter's full path within MAX_PATH with no `.` or `..` part and no wildcard
  is handed over, since a name without a full path is deleted for good even with FOF_ALLOWUNDO; a 0 with
  `fAnyOperationsAborted` set is a cancel, `recycle.Cancelled`, which ends the delete: the rest would only ask
  again; one delete at a time, since that question runs a message loop that answers the page meanwhile). Each folder is checked gone afterwards. The page says the recordings were deleted, and are in the Recycle
  Bin unless Windows asked to delete them for good (when the player said yes there, lag-doctor cannot tell); what was
  not deleted is said by the recording's time (else its folder's name) and why (`views.deleted_view`); the last
  recording read is let go; and the page is drawn again with what was said, or the Library when a recorded game went
  with its last recording (a listing that fails then still answers, as listed). `tests/conftest.py`'s
  `_no_real_recycle_bin` fails a test that reaches the real call (its own test stubs `recycle._SHFileOperationW`
  under the seam), and `tests/test_recycle_live.py` moves a made-up folder for real on GitHub's runner only, finds it
  in that drive's Recycle Bin by the `$I` record naming its path, and takes it out again. `lagdoctor fix` says so when
  the recording it acts on is gone (`cli.remembered_report`), and the fix journal is kept apart (`fix-journal.json`).
- **Apply and Undo** (M7: `plan_fix`, `apply_fix`, `changes`, `undo_change`, `undo_all`; `App.do_plan_fix` and the
  rest, through `fixes/flow.py`, and `views.plan_view`, `applied_view`, `undone_view`, `undone_all_view` and
  `changes_view`): each fix Results lists has **Apply this fix** when the window applies it from that recording
  (`flow.applies` over `App(fixes=)`'s `known()`: never `game_setting` or `ghelper_mode`, never a fix this lag-doctor
  does not know,
  never params of another shape). That is any recording when the fix's params still mean what they meant
  (`Fix.stands_alone`), and only the last recording made (`last-session.txt`, the one `lagdoctor fix` acts on) when they
  name the PC as it was then: a refresh rate a report made before monitors were named (2026-11-26), whose display name
  may belong to another monitor now, and a background program's priority, whose program may be the game by now. An
  older recording's such fixes show without Apply, and Results says why (`views.LAST_ONLY_FIX`); a newer recording
  made between such a plan and its second click stops the change (`views.NOT_LAST`).
  The page names the fix only by its place on that page, and the app reads the fix and its params from the
  recording's own diagnosis. The first click plans it, reading the PC then, and shows where, the change, its
  notes and when it takes effect, as `lagdoctor fix` prints them; the app keeps that plan under a one-shot token
  (`bridge.PLAN_ID`, one plan at a time, a newer one replacing it), and the second click makes exactly that change: a
  setting that moved since is left alone (`base.apply`'s `stale`). Its Undo,
  and Settings' list of the changes still in place (newest first, once the journal is settled as a start settles it,
  `flow.settle`, its lines to the log), put each back as `lagdoctor undo` does; one changed since is left alone, and
  **Put it back anyway** (`force`) takes a second click; a settings sweep's change is left to the terminal, and one a
  newer lag-doctor made to that version. **Undo all**, there for two changes or more and on a second click, puts
  back each change the list gave an Undo, by the ids the list named (`changes_view`'s `all`, at most
  `bridge.MAX_UNDO_ALL`), newest first as `lagdoctor undo --all` goes, so that two changes of one setting come back in
  turn; it never puts back anyway: one changed since is left alone, and its row then offers Put it back anyway. A
  journal that turns unreadable, or one that could not write an undo down (`unsure`), stops it there, with what it did
  said. Nothing changes while a recording runs (this window's, or any other that
  holds the capture lock, as for Delete; Play in's switch, made as its own recording's game starts, is the one
  exception), as administrator or when that cannot be told (`Fixes.elevated()` None), or
  during another change (`App.fix_lock`, which a recording's start waits out too); an unreadable journal pauses all of
  it (`JournalCorrupt.plain()`), and one another lag-doctor holds changes nothing. Every outcome is said in the
  window's own words (`FixResult.state` and `why`): the fixes' own messages go to the log only. `App(fixes=)` is
  `flow.Fixes(home)` (the catalogue's real fixes, the home's journal) only from `run()`; tests use
  `tests/fake_fixes.py`'s stand-ins, and `tests/conftest.py`'s `_no_real_fixes` fails a test that reaches a real one.
- **The library** (`library.py`): one Entry per session folder named as `session_dir` names them, from its
  `summary.json`, else from the folder's name (stamp and game stem). A recording is a `watch` folder holding its
  capture; check-ups and `analyze` folders are left out. A setup save (`Entry.is_setup`) is a folder holding a
  `summary.json` of kind `setup` read back and no capture: `library.joined` joins it to a store or added game exactly
  as a recording, and `views._games` lists it under the game its recording would show under (`_Game.saves`), leaving
  the tiles' order, counts and dates to the recordings (a game known only from its saves is listed with the games
  not recorded yet: its tile names the store its newest save names, and its page, which Play and Record when it
  starts cannot start, says so without "record it again", `PLAY_NOTE_SAVES`). `App.entry(session, saves=True)` takes
  one for Compare and its own page; Results, its moments and Open report never do. Delete takes a game's recordings and
  setup saves from `views.game_entries`, never through `App.entry`, and words what it moved by kind
  (`views.deleted_view`'s `saves`: recordings alone as they always were). A game's key is `paths.folder_stem` of its exe name, case
  folded; the page knows it only as `g-` and 16 hex digits of its SHA-256. A session id resolves only against the
  listing. `last-session.txt` marks the recording `lagdoctor fix` acts on, tagged on its game's page; the window
  applies a fix that names the PC as it was then from that one only (Apply and Undo).
- **summary.json** (`report/summary.py`, schema `lagdoctor.summary/1`, at most 64 KB), written by
  `cli.analyze_and_report`: `kind` (`watch` or `analyze`, `summary.build`'s, which refuses any other; or `setup`, a
  setup save's, written by `watch --setup-only` through `summary.setup` with the same fields from the target and the
  inventory alone, its `refresh_hz` the game's screen's (`frames.refresh_hz`, which needs no frame table), and every
  frame, stat and verdict field None, `frames_measured` False (`summary.SETUP_BLANK`); `read` takes all three,
  `summary.KINDS`, and reads each of `SETUP_BLANK` back as None from a file of kind `setup`, whatever it says, so a
  save never shows a figure or a better side), `tool_version`, `capture_tool_version`, `game`, `exe`,
  `exe_name`, `started_at`, `duration_s`, `lag_type`, `headline`, `frames`, `avg_fps`, `low1_fps`, `stutters_per_min`,
  `worst_frame_ms`, `top_cause`, `frames_source`, `frames_measured`, `refresh_hz`, `power_plan`, `power_mode`,
  `launcher`; since M5 `duration_s` is the length the numbers cover (the measured part's when one was analysed), and the
  optional `recorded_s` (the whole recording's), `measured_from_s`, `measured_to_s` and `measured_how` (the part
  analysed, all None for the whole recording, and read back only when they make a part of it); and what lay beside
  the game (`summary.game_files`, from the inventory's `game`): `game_exe`
  `{state, why, bytes, modified}`, `drop_ins` and `unreal_config` `{state, why, files: [[name, sha (16 hex digits or
  null), bytes, modified], ...] (at most 30), more}`, with `state` `checked`, `not_checked` (the reason in `why`) or,
  for `unreal_config`, `not_unreal`; an Unreal game's `~mods` paks are among `drop_ins`; and `note`, the capture's
  note through `model.clean_note`; and what limited the frame rate with how close the other parts were
  (`summary.headroom_fields`): `bound`, `next_limit` and `gpu_held_by` (each only as one of its own words),
  `steady_fps`, `bound_gpu_ms`, `bound_frame_ms`, `busiest_thread_pct`, `gpu_ceiling_fps`, `cpu_ceiling_low_fps`,
  `cpu_ceiling_high_fps`, `speedup_low`, `speedup_high`, `gpu_clock_mhz`, `gpu_clock_max_mhz`, `gpu_power_w`,
  `gpu_power_limit_w`, `gpu_heat_pct` and `headroom`, the sentence (Headroom); and `fan_cpu_rpm` and `fan_gpu_rpm` (`FAN_NUMBERS`,
  an ASUS laptop's fans); and `cpu_power_w`, `heat_gpu_w`, `heat_cpu_w` and `heat_temp_c` (`WATT_NUMBERS`: the
  processor's median power, and the watts at the heat limit with the fans at full speed); and `pc`, what the PC ran (`summary.pc_facts`, from the inventory): `windows`,
  `windows_version`, `build` ("26200.4321", the build with its update revision, None without one), `bios`,
  `bios_date`, `gpus` `[{name, driver, date, nvidia}, ...]` (at most 8; NVIDIA's own number on NVIDIA GPUs alone),
  and the settings `hags` (Windows' GPU scheduling setting: on when any GPU runs it, off when every GPU listed says
  it does not; `settings.hags` is the game's GPU's alone), `memory_integrity`, `game_mode` and `vrr`, and
  `nvidia_settings` `{scope, values: {setting: number}}`, NVIDIA's driver settings that applied to the game (the
  inventory's `nvidia_profile`: the game's values, or with scope "global" the global profile's; each value a 32-bit
  number or None; None when not read or unavailable), and the build
  of lag-doctor that made the recording, `tool_version`, `tool_kind` and `tool_commit`, each part None when the
  capture did not record
  it (a capture from before these reads keeps its Windows name, its GPUs without drivers and its settings), built
  through the same checks that read it back. These keys came after the schema's first build and are
  optional in it: a summary without them, or a capture from before the folder check or the note, reads back with
  each None. Read back field by field: one of the wrong type reads as None, and the note through `clean_note` again.
  A failed write is said and the analysis goes on.
- **The views** (`views.py`), plain dicts: `library_view`, `game_view`, `results_view` (the saved diagnosis through
  `Diagnosis.from_json`, analysed again only when it cannot be read, for the part `crop.key_part` finds when its start
  key measured one; a diagnosis of a part says which in `part`, `labels.part_note` plus "It is shaded on the charts."
  when something is; `frames.rest`, what the part leaves out (`labels.rest_spans`, the HTML report's too, to the last
  sample), shaded on every time chart, `frames.outside`, the presses there, drawn dashed, and `frames.top`, the frame
  chart's top by the HTML report's rule (`html.frame_scale`); a keyed recording analysed whole says why,
  `labels.unmeasured_note` without the terminal's command), `moment_view` (shading the same rest, the presses outside
  the part apart)
  (`analysis.window` 5 s either side
  of an event, at most 120 s of it), `compare_view` (a setup save on either side reads "Setup saved" for its verdict
  and "-" for every number, so no side is better there, and its `what` says what the two are, `COMPARE_WHAT`, and
  its `conditions_text` the conditions' line, `COMPARE_CONDITIONS`; a save's "Frames timed" is "-", never a
  difference; the
  numbers with the better side marked, then what limited the
  frame rate: the FPS outside lag moments (higher is better), "Limited by", GPU busy per frame ("16.1 of 16.9 ms"),
  the busiest game thread, the NVIDIA GPU clock ("780 of 2,100 MHz"), how long it was held down ("97% of the time, by
  heat", `gpu_heat_pct` in `gpu_held_by`'s words), the fans' medians ("CPU 3,500 RPM, GPU 5,800
  RPM"), "Power drawn (median)" ("processor 27 W, NVIDIA GPU 62 W" from `cpu_power_w` and `gpu_power_w`, naming only
  the parts read), "Watts at the heat limit (fans full)" ("GPU 62 W at 87 °C + processor 27 W", from `heat_gpu_w`,
  `heat_temp_c` and `heat_cpu_w`; "-" without the GPU's figure) and the headroom sentence, "-" in a summary from
  before them, with `labels.HEADROOM_NOTE` in the note when either side has a sentence; beside the conditions:
  first "Your note", each recording's note or "-", differing only when both have one and they differ; then
  power plan and mode, refresh rate, how frames were timed, measured length, and what changed in the game itself:
  the exe by size and date, the drop-in files and the Unreal settings files by name, a name both sides hold in
  another copy (another SHA-256, else another size or date) marked "(different copy)"; a row differs only when both
  sides were read, and a summary from before the folder check shows "-"; last, what the PC ran (`pc_rows`):
  Windows with its update, the BIOS, each GPU's driver (one row a GPU name, so two GPUs of one name share one;
  NVIDIA's own number first when NVML gave it), then GPU scheduling, memory integrity, Game Mode and Windows'
  variable refresh rate setting, then "NVIDIA driver settings" (`views.nvidia_row`): each side's settings not at the
  driver's default in words ("Max Frame Rate 40, Vertical sync forced on", `labels.nvidia_changed`; "(the global
  profile's)" after a side that read only the global profile), "-" when none is or none was read; it differs when
  both sides read the same scope and a setting both read differs, and its `changes` name each such setting for
  Results ("NVIDIA Max Frame Rate: off → 40"), and last "lag-doctor", the build that made each ("0.1.0, built from commit
  979ed5b8a1c2"; another version differs, and another commit when both are known). A row differs only when both
  sides read it, and a date only when both read it: a
  driver by its Windows version and date (by NVIDIA's own number where a side lacks Windows' form), so one recording
  read with NVML and one without differ in nothing; a GPU one side lists and the other's list lacks reads "not listed
  by Windows" (a GPU switched off is not listed either) and differs; a summary from before them shows "-" with
  `OLDER_PC_NOTE`), `settings_view`, `readiness_view`. The readiness strip says recordings go through the capture
  service with no prompt when `App(service=)` finds it ready (`relay.client.service_ready`: installed, startable by
  this account and not disabled, asked of the SCM without starting it, which only `run()` passes; False while
  `LAGDOCTOR_NO_SERVICE` is set), else that each recording asks Windows once, and when Windows would not say, that it
  could not tell.
  Results says what changed since the game's previous recording (`previous_recording`: the next recording, a
  capture on disk, in the library's newest-first list with its game key, as Compare accepts; `since_view`): the 1%
  low and average FPS of both, and where both read the NVIDIA GPU's clock, "NVIDIA GPU clock 990 → 780 MHz", with
  "(held down by heat 95% → 97% of the time)" where both read that share (`_clock_moved`; "heat or its power brake"
  unless both readings named heat alone): a laptop at its heat limit in both runs as fast as its cooling lets it, so
  the clock is what moves; then every condition Compare marks as differing but the note, the measured length and
  how frames were timed, "old → new" (a row that names its own changes, NVIDIA's driver settings, by them: one line
  a setting); `SINCE_NOTHING` when none does and both recordings hold their record of the PC,
  `SINCE_OLDER` when the previous one holds none (older, or its summary lost) and `SINCE_UNREAD` when this one's
  cannot be read. It names the changes beside the numbers and blames none of them. Results' previous one is a
  recording only, the one with frame rates to set beside its own; a setup save's page sets the save beside the
  game's recording or setup save before it (`previous_kept`), and `since_view` words each side by what it is: "Since
  the game's previous setup save (...)" after a save, `SINCE_NOTHING_SAVED`, `SINCE_OLDER_SAVE` and
  `SINCE_UNREAD_SAVE` where a save is involved, and every recording's words byte for byte where both are recordings.
  `game_view`'s sessions hold a game's setup saves among its recordings, newest first (`_save_row`: `setup` true,
  its when and note, "-" figures); its `last` stays the last recording, and `game_entries` (Delete) takes both. With
  no recording, its `no_recordings` (`views.no_recordings`) is the page's line by the When it starts choice
  (`{record, setup}`, which the page follows as the choice changes): its setup saves below when it has any, else the
  button that makes one (Play or Record when it starts, worded for a recording or a save), else nothing to press.
  The note also shows on a game's recordings (`game_view`'s sessions, from the summary) and on Results (from the
  capture), each through `el()` as text.
  Chart series are named through `labels.COLUMNS`.
- **Frame times** reach the page in a read-only shared buffer (`ICoreWebView2Environment12::CreateSharedBuffer`,
  `ICoreWebView2_17::PostSharedBufferToScript`): little-endian doubles, the main chain's times then its frame times
  (NaN for none), at most 4,000,000 frames, with `{kind, session, count, request, token}` as the event's data. The page
  copies them, releases the buffer and sends `frames_done`, and the window closes it.
- **The page** (`assets/`): a CSP meta tag (`default-src 'none'`, scripts and styles from the app's own host only, no
  connections, workers or frames); text goes on the page through `el()`, which makes text nodes; uPlot 1.6.32 (MIT)
  vendored with its LICENSE and pinned by SHA-256.
- **The MSI's shortcut**: one Start-menu shortcut, `lag-doctor`, in every account's Start menu (ProgramMenuFolder under
  ALLUSERS=1), starting `[INSTALLFOLDER]pythonw.exe -m lagdoctor app` in the install folder with lag-doctor's icon
  (the Icon table, from the payload's `lagdoctor\app\lag-doctor.ico`) and `System.AppUserModel.ID` = `app.APP_ID`
  through ShortcutProperty. Its component is keyed by `HKCU\Software\lag-doctor\StartMenuShortcut` (DWORD 1).
  `msi_check`'s `registry` and `shortcut` verdicts read both back after the install (the .lnk through IShellLinkW and
  its own property store), and `gone` requires the .lnk, its icon file and the value gone, and the key as it was.

```python
# analysis/window.py
def window(cap, t0, t1, frames=None) -> dict      # {t0, t1, frames, system, gpu, network, fans, others, marks}: each
                                                  # table's rows with t0 <= t <= t1, columns kept aligned; frames is
                                                  # the table to cut (the main chain; default the capture's own);
                                                  # ValueError unless t0 and t1 are finite and in order
```

## The settings sweep (lagdoctor/sweep/)

`lagdoctor sweep` tries a game's settings one after another and compares them, the assisted sweep the owner chose
(DECISIONS 2026-11-09; research in `docs/research/settings-sweeps.md`). lag-doctor writes each setting into the game's
settings file while the game is closed; the player starts the game, loads a save, goes to a spot and plays each run;
each run is an ordinary recording measured over a fixed window from a key the player presses at the spot. Nothing is
typed on the player's PC, and the game is never started, stopped or opened by lag-doctor.

- **What it may change** (`fixes/game_setting.py` over `sweep/inifile.py`): values the settings file already has, in
  a plain `.ini` on a local disk (a drive letter, no stream name, not a link or a file with other names), one
  `Key=Value` line each, written as `inifile.VALUE` allows (letters, digits, `.`, `_`, `+`, `-`). Only the value's
  characters change; comments, line order, spacing, line endings, the byte-order mark and the encoding stay byte for
  byte (UTF-8 read with surrogateescape, UTF-16 by its mark), and the new file replaces the old one whole (a move
  refused by OneDrive or a scanner is tried again for 10 s). Names match as ASCII only (`.Key` and `+Key` lines never),
  a section is its header's text as written, and a key set twice in its section, a header with anything after its
  `]`, a file over 1 MB, one OneDrive keeps online only (never opened), one marked read-only, and one in a folder whose
  new files land in another app's private copy are all refused. Every write goes through the journal (`game_setting`),
  refused while a process with the game's image name runs. A value the game writes back in its own spelling (75.000000
  for 75, True for true: `inifile.same_value`) is the same value everywhere: lag-doctor's own (`also_ours`), the
  original, the file's other values. The one line it adds is an original the game dropped, and only an undo adds it.
- **The journal is the record of what is in the file** (`runner.outstanding`: the `game_setting` entries for that file
  that are pending, applied or in conflict), not the sweep's state: an edit that reached the file just before a crash
  is put back like any other. A new sweep refuses while one is outstanding for its file (it would take it for the file
  as it was), and every lag-doctor start says when one is (`cli._settle_journal`), naming `lagdoctor sweep --resume`
  and `lagdoctor undo game_setting` (undo by fix id, which leaves other fixes alone). A pending one under a minute old
  is left alone at start: a sweep in another window may be making it. One sweep of a file at a time: a named mutex
  after the file's normalised path (`command.SweepLock`).
- **The plan** (`sweep/plan.py`, saved as `sweep.json` under `paths.sweeps_dir()`, apart from the sessions, with a
  byte copy of the file as it was): A is the file as it was, B onwards one `--try` each (at most 5, each changing at
  most 4 values); a warm-up block in a seeded shuffled order, not counted (`--no-warm-up` leaves it out); then
  `--runs` counted blocks (default 3, 2 to 10) that rotate one seeded order by one place each (a Latin square), so
  every setting takes every place equally often. The file's other values are kept with it (`others`). The state is
  written whole after every step; a stopped or killed sweep goes on with `--resume`. States: running, stopped (can go
  on), finished, ended (cannot go on: `why_ended`).
- **A run** (`sweep/runner.py`): wait for the game to have closed; undo every outstanding edit; check the file holds
  its originals (a value changed since the sweep began ends it) and its other values as the runs so far had them (a
  change is said, and the player decides whether runs count with the file as it is, which `notes` records); write the
  setting's values and read every one back; check the start key (Ctrl+Alt+S by default, `cli.DEFAULT_START_KEY`;
  `--start-key` needs Ctrl, Alt or Win: `runner.check_start_key` registers it), so a key another program holds is
  found before the player starts the game, and hold it while the game starts, so a program that registers it then
  cannot have it; the player starts the game, goes to the spot and presses Enter (and, back in the game and after the
  short chime, stays there 2 minutes 30 s before the start key, `results.ADVISE_S` through `runner.press_advice`:
  past the 2 minutes checked, since the first reading comes about a second after the chime and a wait by feel runs
  short; watch says only that the key is ready, its own "press it at the spot" being left to `start_advice`); the
  sweep lets go of the key, and
  `watch` records (`--game`, `--no-network`, `--hotkey none`, `--start-key` with `--window` and `--start-by` 300,
  `--elevate` unless `can_trace`, `--out` the sweep's `runs` folder, a note naming the run; through `cmd_watch` with
  `remember`, `show_summary` and `start_advice` False and no sound of watch's own). watch's start key measures the
  run (one listener for the key at a time): its `start_key` event plays a short chime when the key is live, its
  `measuring` event (the first press after `recording` and before `stopping`) the rising chime, `--window` seconds
  are measured (default 60, 30 to 600), and watch stops the
  recording 3 s later (`TAIL_S`, watch's `WINDOW_TAIL_S`, for PresentMon's late rows), its `stopping` reason
  `session.WINDOW_ENDED` playing the closing chime. A run saved is judged whatever watch's exit code or error after
  the save (its report failing, a Ctrl+C during the analysis); one that saved nothing fails (exit 1, 2, 3) or stops
  the sweep (4, 5, 6). No press within 5 minutes (watch's `NO_START`, the low chime), frame timing off (the prompt
  declined) or a start key another program took after the check fail it. The run's own report and summary cover the
  same window (the start key's part), its edges cut as `crop` cuts them. Once the game has closed, the file is read
  again: a value the game put back, or a line it dropped, ends the sweep, since what the run used cannot be told.
  Sounds that cannot play are said after the run.
- **What counts** (`sweep/results.py`): the window `[press, press + window]` of the main swap chain, cut exactly
  (`clipped_frames`: the frame across each edge counts only its part inside, timed from the frame shown before it, and
  so does a frozen screen in front, `FRONT`, which is the window's first frame where no frame before it in the window
  can judge it as a stall; time behind another window, as the whole recording judged it, is never a frame of it, and
  without display tracking the time between presents is the series), through `frames.frame_stats`, so a run's
  average FPS and 1 % low are the report's own. A run counts (else it is offered again, or skipped) only when
  frame timing ran, the recording lasted the window, the window holds 1,000 frames or more and its frames come within
  1 s of both ends, the game was in front in every sample but those within 0.5 s of the ends, the key was not
  pressed into the frozen screen of the game coming back to the front (DECISIONS 2026-11-20), the game had been in
  front for 2 minutes before the press (`SETTLE_S`, `front_before`: counted back from the press over the samples that
  read it in front, a sample behind starting it again, none read before the press said as not read; a GPU that has
  not heated up yet runs about twice as fast on the owner's laptop, DECISIONS 2026-11-21), and other programs took
  10 % or more of the game's GPU in at most 5 % of
  the samples; and only when the power plan, Windows' power mode, mains power and the refresh rate match the first
  good run's. The NVIDIA clock and power limit are recorded, not held: at its heat limit the clock swings about 25 %
  for good (a rule on its spread kept out nearly every run there), a lighter setting can run it faster, Dynamic Boost
  moves the limit by itself, and the laptop's own mode shows as a plan change. What could
  not be read is listed as not checked. An exe of another size or date than that run's ends the sweep: an update.
- **The comparison**: settings in order of average FPS, each with its counted good runs' average FPS and 1 % low and
  their 95 % t intervals; B onwards compared with A by Welch's interval in % of A's mean, widened for the number of
  settings compared (Bonferroni), so that all the comparisons hold together 95 % of the time: "faster" or "slower" only
  when the interval excludes 0, else "no measurable difference"; no spread at all is said as "in every run". The last
  lines say A's run-to-run spread and the difference the sweep could see 80 % of the time ((t + t at 80 %) x sd x
  sqrt(2/n)). Picture quality is left to the player.
- **Ending**: when the sweep finishes or stops (Ctrl+C, q, the end of input, a problem, an error nobody expected), it
  waits for the game to close and undoes every outstanding edit, each tried even when another stays, then says what
  the file holds, read back. A value the game wrote in place of lag-doctor's (or a line it dropped) is put back only
  when the player says so. The sweep's Ctrl+C guard (`runner.Interrupts`, also Ctrl+Break) raises only the first
  press; once the sweep is stopping, presses are counted, and a press during the wait for the game leaves the edits
  for `--resume` or `lagdoctor undo game_setting`. `--resume` puts outstanding edits back first, whatever the sweep's
  state, before anything else. Closing the console window puts them back at once when the game is closed
  (`command.CloseCleanup`, one write at a time with the runner through `runner.WRITE_LOCK`).
- **Not built**: a sweep screen in the app; an unattended sweep (DECISIONS backlog); settings kept outside an ini
  (the registry, binary saves); mods set aside and put back; a check of processes other than the game's image name
  (a launcher of another name that writes the settings). Since M5's second part a run uses watch's start key, and
  `runner._record` follows watch's events for it; the sweep's own numbers still clip the frame at each edge
  (`results.clipped_frames`) where the run's report leaves it out (DECISIONS backlog: one edge rule for both).

## Testing

- **Unit**: pure functions on literal sample points; parsers against fixture text taken from real tool output
  (PresentMon CSV from replays of the gold ETL captures in PresentMon's repo); rules on synthetic captures
  built through `SeriesBuilder`.
- **Live, read-only**: ctypes wrappers run against this machine and are compared with an independent readout
  (psutil on our own process and its PID list, adapter addresses and RAM size, typeperf, `powercfg`,
  `nvidia-smi`, `Get-NetRoute`).
- **ETW without rights**: a private in-process session (allowed for standard users) proves the consumer
  path (NE 5.6); PresentMon's `--etl_file` replay proves the frames path.
- **The settings sweep**: whole sweeps in `tests/test_sweep_runner.py` through a stand-in world
  (`tests/sweep_world.py`): a settings file under the test's own folder, a game process that is only a flag, the
  player's answers, a stand-in start key, the events watch's start key tells (its own rules are tested in
  `tests/test_session.py`), and captures built at a set frame rate; one test drives the real `cmd_watch` seam with
  quick collectors and a stand-in key. No test edits a real game's file.
- **No test registers a real key or makes a sound**: `watch` measures from a start key by default, so
  `tests/conftest.py`'s `_no_real_keys_or_sounds` (autouse) catches a real registration of any key but the two the
  hotkey tests use (Ctrl+Alt+Shift+F23 and F24) and any real sound, and fails the test at its end (the code under test
  swallows both by design; `tests/test_hotkey.py` shows it catching both); a console `watch` gets a stand-in player
  that counts the players made (`players`, which control mode and a sweep run keep at 0) and what it was asked to play
  (`played`). A test that runs `watch` in a child process, out of its reach, passes `--hotkey none --start-key none`
  (and `--no-sound` for a console watch): the lag key is a real key too.
- **No test reads this PC's NVIDIA driver settings** but those marked `needs("nvidia")` (`tests/test_nvapi_live.py`):
  the inventory reads them for every recording, so `tests/conftest.py`'s `_no_real_nvidia_driver` (autouse) answers
  `winapi/nvapi.dll_path` with a library that is not there (a PC without the driver) and fails a test that reached it;
  `tests/test_nvapi.py` drives it. The inventory's fake machine stands in for `nvapi.read`, and its live collects
  point `nvapi.dll_path` at a missing file, so they read as CI's runner does (unavailable, no error).
- **No test presses G-Helper's keys or reads the owner's G-Helper**: Play in's keys would switch this laptop's own mode
  (its fans, its power limits, Windows' power mode), and G-Helper would keep it. `tests/conftest.py`'s
  `_no_real_ghelper` (autouse) replaces `winapi/modekeys`' two seams (asking Windows whether a program holds a key
  reads as none holding it, so nothing is sent; a send reads as no key taken) and `fixes/ghelper._default_path`, and
  fails a test that reached any of them, and `fixes/ghelper._program_folder` (which G-Helper runs, read from the
  PC's own process list) and `modekeys._desktop_name` (which desktop has the input); `tests/test_modekeys.py` drives it with Windows' own calls stubbed below it.
  A test's G-Helper is `tests/fake_ghelper.py`: the real settings reader over a file of the test's own, and stand-in
  keys that change that file as G-Helper does. An App a test builds has no Play in unless it passes one
  (`App(ghelper=)`); the window's harness, a child process out of the guard's reach, passes that stand-in and makes the
  real seams raise itself.
- **The app's recording**: `tests/test_app_recording.py`, with `tests/fake_recorder.py` in the recorder's place (the
  recorder's side of the real control channel, through `control.Channel`, recording nothing) and a harmless process
  of the test's own in the relay's (`fake_recorder.stand_in_prompt`, handed over as the real one is); no test can reach
  the real UAC prompt. The window's own run (below) records through the same stand-ins.
- **The app**: the bridge, the library, the summary, the views and `analysis.window` in plain pytest; the window
  itself in `tests/test_app_page.py`, behind the declared `webview2` capability (CI's runner has it): a child process
  (`tests/app_harness.py`) opens the real window without the focus on a demo library of made-up games
  (`tests/app_demo.py`) and drives the page through the host's own script hook, `ExecuteScript` (WebDriver for
  WebView2 is broken since runtime 133): the library, a game named like markup shown as text, Results with every
  frame of the shared buffer drawn, a lag moment, Compare, Settings, a navigation, a new window and malformed
  messages refused; a recording through the stand-ins above, its game named like markup, with the view hidden and
  suspended (WebView2's own IsVisible and IsSuspended, read back) while the window is told it is not the active one
  and back when it is (the harness calls the window's WM_ACTIVATE branch itself, so the focus never moves); then a
  render process crashed (DevTools' `Page.crash`) and the browser process ended, each recovered.
- **WebView2's vtables**: `python -m tests.downloads fetch-webview2-idl` takes `WebView2.idl` out of
  Microsoft.Web.WebView2 1.0.4314.35's nupkg, opened only after its SHA-256 matches the pin and read by its exact name;
  the IDL has its own pin, checked on every use. `tests/webview2_idl.py` reads it, and `tests/test_webview2_idl.py`
  pins every vtable slot and IID `lagdoctor/winapi/webview2.py` names. The reader is proven offline on a literal IDL
  and against the spike's numbers counted from `WebView2.h`. The IDL's tests have their own line in the download
  tally, so the PresentMon count is unchanged.
- **Downloaded test data** (`tests/downloads.py`): the PresentMon release and its gold captures are not in the
  repo. `lagdoctor setup` and `python -m tests.downloads fetch-gold` fetch them; the fixtures check the exe
  against the tests' own pin, independent of `setup.py`'s. Without them those tests skip, except where
  `LAGDOCTOR_REQUIRE` names them (CI, which fetches and caches both): there they fail.
- **Red first**: every guard is sabotaged once and must turn its test red (`scripts/redfirst.py`). The runner
  copies the tree to a temp folder and mutates only the copy, so a killed run can never leave a sabotaged guard
  in the working tree; a test that reads the real repo by absolute path is reported UNISOLATED, and one that
  writes into its own tree stops the run. A test that hangs is ended after a timeout with every process it started
  (pytest runs in a job object of its own) and reported TIMEOUT, which is not a catch; the run goes on.
- **No handles**: `tests/test_no_handles.py` fails if `psutil.Process`, `process_iter` or `pid_exists` is
  used outside the allow-list, and if `OpenProcess` appears outside `winapi/process.py`.
- **Standard library only**: `tests/test_stdlib_only.py` fails if a module under `lagdoctor/` imports anything
  but lagdoctor itself and the modules python.org's embeddable runtime imports (psutil named, with the reason, and
  a module that runtime leaves out or cannot import said to be one), in any form: inside a function or a try
  block, through `__import__` or `importlib.import_module`, or by a module name it cannot read. What that runtime
  imports is its own answer, `scripts/runtime_modules.json`: `scripts/runtime_modules.py` unpacks the pinned ZIP,
  has its `python.exe` look up and import every name on its standard-library list, checks the answer against the
  ZIP's listing and writes it; CI's msi job asks again and fails unless the JSON is the answer, byte for byte. The
  interpreter running the tests has the modules the runtime leaves out, so its `sys.stdlib_module_names` cannot be
  the check.
- **End to end**: `scripts/e2e.py` runs each LagLab mode with a real capture and judges the diagnosis against
  LagLab's ground-truth log (`scripts/e2e_truth.py`). It needs ETW rights, so it runs on demand: without them
  it relaunches itself once through a UAC prompt and prints the verdicts back in the original window. The
  `smooth` run also exercises the real ping and Kernel-Network ETW paths. Every mode's first check is that LagLab's
  window was the foreground window for the whole capture (LagLab logs each change, `log["front"]`): Windows shows
  nothing of a covered window, and PresentMon's default metrics hold every frame that was not shown behind the last
  one that was, so a covered LagLab gives few rows or none (the analysis leaves such time out, `frames.HIDDEN`, but
  a mode judged on it would have nothing to judge); and a change of focus makes it hitch. The smooth control passes a
  stutter only where LagLab's own frame starts (`log["frames"]`, at least 10) span it and held no gap there as big as
  a stutter (LC 2.4: 2.5 times their usual and 8 ms over it), and the doctor named no cause of the game's for it
  (`GAME_CAUSES`; every other cause is in `NOT_GAME`, and a test holds the two equal to `attribute.CAUSE_ORDER`), and
  its verdict may then say "stutter" while nothing of another kind blamed on the game sits beside them (the pacing a
  120 FPS cap gives on a 144 Hz screen names no cause): Windows can hold a window's frames
  off the screen while LagLab draws on time (the owner's choice, 2026-11-11). A log without usable frame starts fails
  every stutter. Hog mode does a
  fixed amount of work per frame, measured in its warmup (`laglab.app.FixedWork`), because a timed busy-wait ends on
  time whatever else runs; its bursts are whole ones only, and the run gives it 40 s, so that at least
  `attribute.LIFT_MIN_EVENTS` bursts fall inside the capture (`tests/test_e2e_schedule.py`).
