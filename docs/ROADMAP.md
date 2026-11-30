# Roadmap: what to build next

This list comes from research done on 2026-11-28. It drew on five sources:

- what players ask on forums and in the tech press, 2024-2026;
- the rival tools;
- the causes in `docs/research/lag-causes.md` that no rule covers;
- a read of the code;
- a replay of today's analysis over the owner's recordings.

Items are ranked by how often players ask and what the work costs. How to use the list:

- Pick one item at a time.
- Re-check it against the code before starting, because the research's line numbers drift.
- Tick it when its pull request merges.
- Record a fork between designs in `docs/DECISIONS.md` as usual. Its Backlog holds rejected roads, not this list.

## Done

- [x] **What changed since it ran well**: each GPU's driver, the Windows update, the BIOS, four settings and
  lag-doctor's own build in every recording, lined up in Compare and in Results (PRs #84 and #85).
  Proving the offline check (PR #80) on a real recording still needs a game played offline, recorded from an
  install that has it (the owner's has since 2026-11-29).
- [x] **Explain "the game waited on itself" stalls** from the game's own page faults and memory growth (PR #81).
- [x] **Findings claim the moments they name**: the throttle, VRAM and RAM findings list their moments (PR #82).
- [x] **A moment says what the whole-recording check of its cause found**, when no finding claims it (PR #83).

## Next, ranked

- [ ] **Stutter on a schedule.** Check each recording's stutter times for a rhythm ("every 1.00 s, give or take
  0.02"), then test which program's CPU or DPC bursts lock to that rhythm.
  - *How:* reuse the method in `scripts/overhead/phase_lock.py`.
  - *Then:* name the tool and its polling interval. The advice is to slow its polling or close it, then record again.
  - *Tool names:* add monitoring and RGB tools to the OEM tool list, taking names from primary sources only.
  - *lag-doctor's own polling:* it goes through the same test, and the finding says so when it locks to the rhythm.
  - *Why:* "it stutters every few seconds" is among the most common complaints. Sensor-polling and RGB software are
    frequent causes, which players find only by closing programs one by one for days.
  - *Effort:* M, all on data already recorded.
  - *Watch out:* the sampler keeps only the 8 busiest programs by CPU (plus 4 by I/O) per tick, so a quiet poller
    drops out. Keep each listed tool's CPU every tick from the same snapshot.
  - *Re-checked 2026-11-29:*
    - The effort is L, not M. Keeping a tool every tick is a recorder change, which helps only new recordings,
      and 4 Hz ticks cannot tie a program to a period under 0.5 s.
    - A blind period search named a harmonic (P/2 to P/5) more often than the period, on LagLab's
      hitch-every-3 s captures and on trains planted in real recordings. Test the stutters at each listed
      program's own cadence instead; those cadences are sharp in the data.
    - DPC time belongs to no program, so tying it to a driver is the driver item's work.
    - On the owner's recordings no stutter rhythm was significant, and nothing locked to one, lag-doctor's own
      processes included.
    - G-Helper is not on the OEM tool list, which "PCs unlike the owner's" also widens.

- [ ] **PCs unlike the owner's.**
  - *Step 1 (M):*
    - Rules read `inventory["laptop"]`, which is recorded and never read. A desktop then gets case-airflow and cooler
      advice, not "give the laptop more air" and "plug in".
    - Say "this PC has no NVIDIA GPU" or "not an ASUS laptop", and hide the NVIDIA and fan charts whose source cannot
      exist.
    - A missing thermal-zone counter on a desktop counts as absent, not as a failure that leaves the sampler partial.
    - Cap the low-FPS target (0.80 x refresh, no ceiling today), so 180 FPS on a 240 Hz screen is not a "Low frame
      rate" headline. Pin it at 144, 240 and 360 Hz.
    - Widen the OEM quiet-mode check past Armoury Crate (G-Helper, Lenovo Vantage, MSI Center, OMEN Gaming Hub,
      Alienware), by process name only.
  - *Step 2 (L):* GPU heat, clocks and fan for every vendor, from `D3DKMTQueryAdapterInfo` on the adapter handle
    `dxgi.py` already opens. `gpu_throttle` can then judge without NVML.
  - *Why:* about 14% of Steam GPUs are AMD and 6% Intel, and most gaming PCs are desktops. Today those PCs see empty
    charts, advice that does not apply and a heat check that never runs, so the tool looks broken.
  - *Needs the owner:* the low-FPS cap is a feel number.
  - *Re-checked 2026-11-29:*
    - "Not an ASUS laptop" is said already: the fan reader's reason names the missing device.
    - The rest of Step 1 is open, and each part is S.
    - The quiet-mode check needs a quiet-named power plan and an Armoury Crate process together. Adding names
      alone cannot make it fire for G-Helper, which leaves the plan Balanced.
    - Step 2 is untried on AMD and Arc cards, so wait for a volunteer who has one.

- [ ] **Name the driver behind DPC/ISR stutters.** A private kernel trace session (DPC, ISR and image-load events),
  totalled in memory and never written as an .etl, lines each stutter up with the drivers that ran long. `driver_dpc`
  then names the driver in plain words and can rise above its "possible" cap.
  - *Why:* this is the strongest outside demand. Forum threads stall on LatencyMon lists that nothing ties to the
    stutter, and lag-doctor's own advice sends players to LatencyMon. Both paid and open-source rivals advertise it.
  - *Effort:* L.
  - *Needs the owner:* the LocalService capture service cannot start such a session. It works only on the UAC relay
    path, or after the service's rights change, which is the owner's call. Measure it on GitHub's runner first
    (`scripts/stage2`), and measure its own cost with `scripts/overhead/bench.py`.
  - *Re-checked 2026-11-29:*
    - A private session sees only its own process's events and cannot be real-time. This needs a real-time
      system logger session (`EVENT_TRACE_SYSTEM_LOGGER_MODE`), and Windows has only 8 system-logger slots.
    - Which accounts may start one is known from Microsoft's docs only: no experiment has measured it.
    - With the MSI installed, `watch` records through the capture service first, so a version that only the
      relay runs would never run on a service recording.
    - On the owner's recordings, `driver_dpc` is a finding on 10 of 15, each time only "worth checking" or
      "possible".

- [ ] **A short verdict, and a summary to paste in a forum post.**
  - Split the headline into a verdict of about 15 words and a details sentence.
  - Add a "First thing to try" card built from the first finding's first fix.
  - Add "Copy a summary for a forum post", a `lagdoctor share` command and a `summary.txt` in each session. Each
    comes as Reddit Markdown, a Discord version under 2,000 characters, and BBCode.
  - Everything goes through `html.user_neutral`.
  - *Why:* help forums want specs and numbers as text, and many helpers will not open a downloaded file. The rivals
    ship paste-ready output.
  - *Effort:* M.
  - *Re-checked 2026-11-29:*
    - The card must take the first fix of the finding the headline leads with (`diagnose._lead`), not of
      `findings[0]`: on about half the owner's recordings those differ.
    - Today's headlines run 27 to 66 words, and `summary.json` cuts one at 300 characters.
    - Keep `headline` and add the verdict beside it: tests and red-first specs quote the headline about 170
      times.
    - The CLI prints ASCII only, so a `share` command needs output of its own.

- [ ] **Small fixes, one batch.** The wording fixes shipped in PR #86: the readiness strip says when recordings go
  through the capture service (it asks the SCM whether the service may be started and is not disabled), Settings
  names what the library lists, and the README, `.github/SECURITY.md` and the repo's About text say Windows 11 and
  stop promising a UAC prompt where the service records. Two remain:
  - **Game Bar check:** it reads "could not be read, so check it" on every recording. Re-checked 2026-11-29:
    - The sampler parses each GPU engine's type every tick, but keeps only the busiest engine of any type per
      program, and only the game's busiest type reaches the capture. So no recording holds anyone's encoder use.
    - Intel graphics encode on the engines Windows labels VideoDecode (Intel's support article on Task Manager's
      encode graph). On an adapter with no VideoEncode engine those count as the codec, and use there cannot be told
      apart from video playback.
    - No primary Microsoft source says an absent `HistoricalCaptureEnabled` means off, and Windows' own settings API
      (`AppCaptureSettings`) is closed to apps Microsoft has not provisioned. An absent value must never clear it.
    - Plan: record each non-game program's VideoEncode (and codec) use once a second. Clear only when every
      encode-capable engine read 0 from other programs for the whole part, and otherwise name the program.
    - First, one positive control: Game Bar's "Record what happened" on while a game runs, to learn which process
      encodes and on which GPU of a hybrid laptop.
  - **Refresh-rate offer:** offer 120 Hz for a game held at 60 FPS on a 144 Hz screen whose modes list 120, through
    the existing `refresh_rate` fix. Re-checked 2026-11-29:
    - On the owner's recordings the game is held near 60 FPS, but the bound reads it as GPU-bound, not capped.
      `vsync_judder` fires on 11 of 14, offering only VRR, a 48 FPS cap or VSync off, and `refresh_rate` clears.
    - A candidate rule picks the highest listed mode `m` at or below the maximum, other than the current rate, with
      `k = round(m / fps)` of 2 or more, `m / k` within 2% of the held rate, steady FPS at least 0.95 of it, at least
      90% of frames on whole refreshes and no VRR. It picks 120 Hz on 9 of those 14 and nothing on the rest. Allowing
      `k = 1` would pick a 59.94 Hz mode, or flip-flop with a 120 FPS cap.
    - `refresh_rate` must stand down on the same check, or it offers 144 Hz back after the switch: simulated at 120 Hz,
      it did so on every recording.
    - A model of the holds predicts 6-21% of frames still held three or more refreshes at 120 Hz, against 40-49%
      measured at 144. One recording at 120 Hz settles it more cheaply than tuning the bands.
    - Settled by the owner's recording at 120 Hz (the same game at the same 59 FPS): 95% of shown frames stayed two
      refreshes and 3.4% three or more, against 40-44% three or more on the three 144 Hz recordings before it. How
      long a frame stayed on screen changed by 0.6 ms from one frame to the next on average, against 5.4 ms. Worth
      building.
    - What else that recording showed, for the design:
      - The game asked for SyncInterval 2 there (1 at 144 Hz), so it held every frame for two refreshes itself.
      - The time from a frame's start to the screen rose from about 32 ms to 54 ms (median), so the offer's text
        names the added delay.
      - `refresh_rate` offered 144 Hz back on it, as simulated.
      - `uneven_pacing` fired on the game's own present intervals swinging (9-26 ms, p5-p95) while the screen showed
        frames evenly. Animation error's median stayed at about 3 ms, and its p95 rose from 6-9 ms to 10 ms.

- [ ] **A first answer in minutes.**
  - A first-run card in the Library with "Check this PC now" (`lagdoctor check`'s path, no game, no admin).
  - A table of what this PC can measure, and three numbered steps.
  - A length choice on Play and Record: 3 minutes, 10 minutes, or until I quit.
  - Later, a 30-60 s smoothness test with no game.
  - *Why:* a stranger gets nothing from the app until a 10-minute recording ends, 12 to 15 minutes after install.
  - *Effort:* M.
  - *Needs the owner:* the default length is a feel number.
  - *Re-checked 2026-11-29:*
    - `watch --window` already takes 11 to 3600 s: only the app's fixed 600 s is left to change.
    - Most of the owner's recent recordings had no start-key press and were analysed whole. So a length
      choice helps only if it also ends a recording that has no press.
    - A check-up alone finds a few settings, so the card must never read as "this PC is fine".

- [ ] **The front door for a stranger.**
  - The README opens with a one-line pitch and a direct download link, a 4-step quick start, a picture of Results
    and a "works best on" box.
  - Running from a checkout and the MSI's internals move to a developer doc.
  - The release notes get the same quick start.
  - Add issue forms ("My game still lags", "lag-doctor got it wrong") and a scrubbed ZIP the user uploads themselves.
  - Submit the winget manifest that `docs/INSTALLER-PLAN.md` Stage 5 already plans.
  - *Why:* reports from PCs unlike the owner's are the only free way to test other hardware.
  - *Effort:* S for the text, M with the forms, the bundle and winget.
  - *Watch out:* README.md goes through a pull request, since the build reads it.
  - *Re-checked 2026-11-29:*
    - v0.1.0 is a pre-release, so `/releases/latest` answers 404 and a link must name a version.
    - v0.1.0 also predates PR #78 onward, so the text pays off only after a new release.
    - `scripts/release.py` links `README.md#install` in every release's notes, so keep that heading.
    - report.html can be attached to an issue as it is.

## Weaker, or later

- [ ] **Shader-cache evidence.** List, never read, the driver's shader-cache folders and Steam's per-game cache,
  then link stutters to cache growth. `shader_compile` today has one static item, so it can say "worth checking" at
  most, and it gave no verdict on any of the owner's recordings with frame timing.
  - *Weaker because:* some of the outside sources turned out to be about Linux, and the AMD and Intel paths are
    unverified.
- [ ] **"It gets worse the longer I play."** Compare a recording's first and last steady stretches, and name what
  trended with a drop:
  - the game's memory or VRAM climbing (a leak);
  - clocks falling while temperatures rise (heat soak);
  - a program that started;
  - a battery draining while plugged in.

  It also means saving the thermal-zone temperature and Performance Limit Flags, which the sampler already reads
  every tick.
  - *Weaker because:* it needs long recordings, which the app's limit and the 10-minute measured part cut short.
- [ ] **"Did it help?"** Give a helped, hurt or can't-tell verdict on one recording before and one after, with
  confidence intervals from the sweep's statistics. Add a per-game history chart. Re-analyse recordings with today's
  code before comparing them.
  - *Weaker because:* players never ask for it outright. It is inferred from the long placebo debates.
- [ ] **The PC's own setup.**
  - RAM running single-channel or at base speed, read from SMBIOS type 17's speed, size and slot fields only.
  - A GPU on a narrow PCIe link.
  - Core placement on X3D and hybrid CPUs.
  - *Weaker because:* the X3D and hybrid cases cannot be tested on the owner's laptop, and XMP's state cannot be
    proven ("runs at the base speed", never "XMP is off").
- [ ] **Input lag and frame generation.** Report the input-to-photon latency already recorded, and judge frame
  generation by its base rate.
  - *Weaker because:* PresentMon times only keyboard and mouse input. On the owner's recordings it was filled on at
    most 0.5% of frames, and no frame was generated.
- [ ] **The rest of the display picture.**
  - Read each monitor's VRR range from its EDID, read-only, never storing the raw EDID, which holds a serial number.
    The VRR advice can then say whether the screen supports it over this cable.
  - Flag a second screen at another refresh rate.
  - Track the present mode frame by frame to catch flip-flops.
- [ ] **Overlays that really loaded into the game.** Turn on Kernel-Process image-load events in the relay's or the
  service's existing session, and pass back only names on a fixed list.
  - *Needs the owner:* it avoids a handle on the game the way PresentMon does, but sits close to "never touch the
    game process", so the owner should rule on it first.
- [ ] **Network evidence a player can act on.**
  - The game's own TCP resends, which the tracker already sees, timed per second.
  - Wi-Fi interference told apart from a weak signal, using the retries and link rates already recorded. The 5 GHz
    advice is given only on 2.4 GHz.
  - The first hop outside the home, found once, splitting the path into home, modem, provider and beyond.

## Dropped

| Idea | Why it was dropped |
|---|---|
| Mouse polling rate | Thin evidence, and it would need a global raw-input sink. |
| SSD nearly full | The weakest demand. `free_gb` can later be one evidence line elsewhere. |
| Memory integrity (VBS) as a finding | Any hint to turn it off sits next to a banned fix. |
| HAGS and MPO switches as fixes | Both are HKLM, so report only: HAGS joins the ledger, MPO the display advice. |
| An automatic "Best performance" power-mode fix | Unverified unelevated, and whether it counts as a policy tweak is the owner's call. |
| Anti-cheat programs as suspects | lag-doctor never touches them, so there is nothing to build. |

## The field in 2026

Several tools appeared in 2026 that try to explain stutter: Arbiter (paid, on Steam), Stuttometer (open source,
built from source), stutterscope, FrameScope, stutter-test and CLU'D IN. Between them they offer:

- naming the DPC driver;
- spotting periodic interference;
- paste-ready output;
- hardware checks.

lag-doctor's lead lies elsewhere:

- the network side;
- fixes with undo;
- the settings sweep;
- Play;
- saying what could not be checked;
- a one-click installer with no overlay.

So far its first answer only comes after a 10-minute game session.
