# Security policy

## Reporting a problem

Please report security problems privately: open this repository's **Security** tab and choose **Report a
vulnerability**. Do not open a public issue for them. There is no fixed response time.

## What counts

lag-doctor runs two parts of itself with more rights than yours, both only to run PresentMon and the Kernel-Network
trace for a recording; the recording itself stays in your own window and account. Where the MSI is installed, its
capture service (`lagdoctor.service`, as LocalService, which any interactive user may start) does it with no prompt,
judging each caller by its own token. Elsewhere, or when the service cannot record for that window, `watch` raises
one UAC prompt and runs them in lag-doctor's relay, an elevated background process with no window. A vulnerability is
anything that lets another program or user:

- ride on that prompt, or make the relay or the capture service run code or open files it should not;
- make the capture service record a game for, or pass frames or byte totals to, an account or Windows session other
  than its caller's, or act on an ask its caller did not send;
- read what a recording captures from another account;
- make lag-doctor run a PresentMon other than the pinned, hash-checked 2.6.0 release;
- make a fix change something other than what it showed you and journaled, or keep `undo` from restoring it.

Already documented, so not a new finding: a program that already runs as you can edit a git checkout's code before
you approve `--elevate`, `scripts/e2e.py` or `scripts/etw_access.py` (README, Limits).

## Supported versions

The latest commit on `main`, and the newest preview MSI on GitHub Releases. Older previews are not supported.
