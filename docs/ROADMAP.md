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

- [x] **Explain "the game waited on itself" stalls** from the game's own page faults and memory growth (PR #81).
- [x] **Findings claim the moments they name**: the throttle, VRAM and RAM findings list their moments (PR #82).
- [x] **A moment says what the whole-recording check of its cause found**, when no finding claims it (PR #83).

## Next, ranked

- [ ] **What changed since it ran well.** Each recording keeps a small ledger:
  - every GPU's driver version and date, for every vendor;
  - the Windows build with its update revision (UBR) and DisplayVersion;
  - the BIOS version;
  - the HAGS, memory integrity, Game Mode and VRR flags already read;
  - the game's exe size and date;
  - lag-doctor's own build id, stamped at build time.

  Compare shows these as condition rows and marks what differs ("GPU driver 581.80 -> 581.94"). Results puts the
  change beside the measured difference and never blames an update outright.
  - *Why:* "it started after an update" is one of the most common reports. A 2025 Windows update halved frame rates
    in some games until an NVIDIA hotfix. Today the inventory keeps only the OS build number, and the driver version
    sits only in NVML's status string. Every build so far says version 0.1.0.
  - *Effort:* S to M. All reads are read-only (HKLM, SetupAPI, SMBIOS type 0, never type 1 serials).
  - *Needs the owner:* proving the offline check on a real recording needs a new release installed.
  - *Progress:* PR #84 records each GPU's driver, the Windows build with its update, the BIOS and the four settings.
    It shows them in Compare, in Results ("since the last recording of this game") and in the report's This PC table.
    lag-doctor's own build id is still to do.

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

- [ ] **Name the driver behind DPC/ISR stutters.** A private kernel trace session (DPC, ISR and image-load events),
  totalled in memory and never written as an .etl, lines each stutter up with the drivers that ran long. `driver_dpc`
  then names the driver in plain words and can rise above its "possible" cap.
  - *Why:* this is the strongest outside demand. Forum threads stall on LatencyMon lists that nothing ties to the
    stutter, and lag-doctor's own advice sends players to LatencyMon. Both paid and open-source rivals advertise it.
  - *Effort:* L.
  - *Needs the owner:* the LocalService capture service cannot start such a session. It works only on the UAC relay
    path, or after the service's rights change, which is the owner's call. Measure it on GitHub's runner first
    (`scripts/stage2`), and measure its own cost with `scripts/overhead/bench.py`.

- [ ] **A short verdict, and a summary to paste in a forum post.**
  - Split the headline into a verdict of about 15 words and a details sentence.
  - Add a "First thing to try" card built from the first finding's first fix.
  - Add "Copy a summary for a forum post", a `lagdoctor share` command and a `summary.txt` in each session. Each
    comes as Reddit Markdown, a Discord version under 2,000 characters, and BBCode.
  - Everything goes through `html.user_neutral`.
  - *Why:* help forums want specs and numbers as text, and many helpers will not open a downloaded file. The rivals
    ship paste-ready output.
  - *Effort:* M.

- [ ] **Small fixes, one batch.**
  - **Readiness strip:** under the capture service it says "each recording asks Windows once". Give it the service's
    read-only query (`views.readiness_view`).
  - **Game Bar check:** it reads "could not be read, so check it" on every recording. Keep the per-program VideoEncode
    share the sampler already parses. `game_dvr` can then clear itself, or name who encoded video. The fix's own
    caveat already promises that measurement.
  - **Refresh-rate offer:** offer 120 Hz for a game held at 60 FPS on a 144 Hz screen whose modes list 120, through
    the existing `refresh_rate` fix.
  - **Settings text:** Settings says Steam and Epic "come with Play", which has shipped.
  - **Windows 10 wording:** the repo's About text says Windows 10/11, while the release notes say Windows 10 is
    untried.

- [ ] **A first answer in minutes.**
  - A first-run card in the Library with "Check this PC now" (`lagdoctor check`'s path, no game, no admin).
  - A table of what this PC can measure, and three numbered steps.
  - A length choice on Play and Record: 3 minutes, 10 minutes, or until I quit.
  - Later, a 30-60 s smoothness test with no game.
  - *Why:* a stranger gets nothing from the app until a 10-minute recording ends, 12 to 15 minutes after install.
  - *Effort:* M.
  - *Needs the owner:* the default length is a feel number.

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
