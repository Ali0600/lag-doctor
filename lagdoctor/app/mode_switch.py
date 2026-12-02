"""Play in (a game's page): the G-Helper mode a game is played in, switched to as Play or Record when it starts begins
the game, and put back once the game has closed (docs/DESIGN.md, "Play in"; docs/DECISIONS.md 2026-12-01).

The switch is a journaled change (fixes/ghelper.GHelperModeFix: the journal first, a readback, an undo that leaves alone
a mode someone set since), made once a recording's "launch" comes: the prompt is answered and every check that could
refuse has passed, so a game is about to start. It is held while a recording runs (this window's, or another holding the
capture lock: `active()`) and while every game recorded since is still running, because a recording here usually ends
before its game does (the start key's window): only then is it undone. A game is followed by its process id and
creation time from handle-free snapshots (`processes()`, winapi/ntquery: lag-doctor never opens the game).

G-Helper keeps one mode for each power source, and a key sets the one of the source in use, so there is one hold per
power source. An undo due while it cannot reach G-Helper on its own source (the PC on the other one, G-Helper not
running or not holding its keys, the sign-in screen or a prompt in front) waits, said once for each reason, and is made
once it can. A game started while its source's mode is held joins that hold when it asks for the same mode, and leaves
the mode as it is otherwise.

A window closed while a hold is on leaves its change in the journal, where Settings lists it with an Undo. The next
switch on that power source builds on it: to the same mode it takes the change over, and to another it is made on top,
the two undone newest first, so the mode in place before either comes back.

Everything here runs off the window's thread: `switch` on the launch's thread, the watch on a thread of its own. What
the player is told goes through `told(rec, text)`, which the window puts on the recording's screen. A change takes the
window's `fix_lock` first and only then looks at whether it should still be made, as Apply and Undo do; `idle` is clear
from before it asks for that lock until it lets go, so a recording's start waits Play in's own change out.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from lagdoctor.app import views
from lagdoctor.fixes import flow, ghelper
from lagdoctor.fixes.journal import JournalCorrupt

WATCH_S = 2.0                        # how often a held mode's games are looked for
LOCK_WAIT_S = 10.0                   # how long a switch or its undo waits for another change of a setting to end


@dataclass
class Hold:
    """A switch in place on one power source: its journal entries still to undo, newest first (one, or two when it was
    made over a change a closed window left), the mode G-Helper is in by them, the one put back and the source, the
    recording whose screen hears of it last, the games recorded since that were still running when their recording
    ended ([pid, image name, creation time or None until the watch first saw it]), whether any of its recordings found
    a game, and what the player was last told it waits for."""
    entries: list
    mode: int
    before: int
    source: int
    rec: Any
    games: list = field(default_factory=list)
    found: bool = False
    waiting: str | None = None


class ModeSwitch:
    """The window's Play in switches. `ghelper` (fixes/ghelper.GHelper), `fixes` (the window's: its journal),
    `fix_lock` (the window's one-change-at-a-time lock), `choice(game id)` (the game's Play in setting, or None),
    `active()` (whether a recording runs), `told(rec, text)`, `log(text)`, and `processes()` ({pid: (image name,
    creation time)}; None: no game is followed, so a switch is put back as its recording ends)."""

    def __init__(self, *, ghelper: Any, fixes: Any, fix_lock: Any, choice: Callable[[str], str | None],
                 active: Callable[[], bool], told: Callable[[Any, str], None], log: Callable[[str], None],
                 processes: Callable[[], dict[int, tuple[str, int]]] | None = None, watch_s: float = WATCH_S) -> None:
        self.ghelper = ghelper
        self.fixes = fixes
        self.fix_lock = fix_lock
        self.choice = choice
        self.active = active
        self.told = told
        self.log = log
        self.processes = processes
        self.watch_s = watch_s
        self.lock = threading.Lock()         # one switch or undo at a time
        self.held = threading.Lock()         # guards `holds`, `switching` and `early` (never held across a change)
        self.holds: dict[int, Hold] = {}     # by power source
        self.switching: Any = None           # the recording whose switch is being made now
        self.early: list = []                # its game, if the recording ended before the switch was made
        self.early_found = False             # and whether it found one
        self.idle = threading.Event()
        self.idle.set()
        self.wake = threading.Event()
        self.watcher: threading.Thread | None = None

    @property
    def hold(self) -> Hold | None:
        """One hold (the plugged-in one first), or None: for a single source's look."""
        with self.held:
            return self.holds.get(1) or next(iter(self.holds.values()), None)

    @hold.setter
    def hold(self, hold: Hold | None) -> None:
        with self.held:
            self.holds = {} if hold is None else {hold.source: hold}

    def fix(self) -> ghelper.GHelperModeFix:
        return ghelper.GHelperModeFix(self.ghelper)

    def name(self, mode: Any) -> str:
        try:
            settings = self.ghelper.settings()
        except (OSError, ValueError):
            settings = None
        return ghelper.mode_name(settings, mode)

    # ---------------------------------------------------------------- the switch, at the launch

    def begin(self, rec: Any) -> None:
        """A switch for `rec` is coming (on the window's thread, as its launch is taken): an end of `rec` that comes
        before the switch is made keeps its game for the hold."""
        with self.held:
            self.switching, self.early, self.early_found = rec, [], False

    def switch(self, rec: Any, game: str, should_go: Callable[[], bool]) -> None:
        """Switch G-Helper to the game's Play in mode, if it has one, unless `should_go()` says the recording was
        stopped meanwhile; the recording's screen hears how it went."""
        with self.held:
            if self.switching is not rec:
                self.switching, self.early, self.early_found = rec, [], False
        try:
            chosen = self.choice(game)
            if chosen not in ghelper.MODES:
                return
            with self.lock:
                note = self._switch(rec, ghelper.MODES[chosen], should_go)
        finally:
            with self.held:
                if self.switching is rec:
                    self.switching, self.early, self.early_found = None, [], False
        if note:
            self.log(f"Play in: {note}")
            self.told(rec, note)

    def _switch(self, rec: Any, mode: int, should_go: Callable[[], bool]) -> str | None:
        gh = self.ghelper
        try:
            settings = gh.settings()
        except (OSError, ValueError) as exc:
            return views.PLAY_IN_LEFT.format(why=f"lag-doctor could not read G-Helper's settings ({_words(exc)})")
        name = ghelper.mode_name(settings, mode)
        try:
            why = gh.why_not(mode, settings)
            if why is not None:
                return views.PLAY_IN_LEFT.format(why=why)
            source = gh.source()
            fix = self.fix()
            plan = fix.plan({"mode": mode, "source": source})
        except flow.PLAN_ERRORS as exc:
            return views.PLAY_IN_LEFT.format(why=_words(exc))
        with self.held:
            hold = self.holds.get(source)
        if hold is not None:
            if plan.noop:
                return views.PLAY_IN_JOINED.format(mode=name, before=ghelper.mode_name(settings, hold.before))
            return views.PLAY_IN_LEFT.format(why=views.PLAY_IN_KEEPING.format(
                mode=ghelper.mode_name(settings, hold.mode), before=ghelper.mode_name(settings, hold.before)))
        left = self._left_in_place(plan.before, source)
        if plan.noop:
            if left is None:
                return views.PLAY_IN_ALREADY.format(mode=name)
            self._hold(Hold([left.id], mode, left.before, source, rec))
            return views.PLAY_IN_SWITCHED.format(mode=name, before=ghelper.mode_name(settings, left.before))
        before = left.before if left is not None else plan.before
        self.idle.clear()
        try:
            if not self.fix_lock.acquire(timeout=LOCK_WAIT_S):
                return views.PLAY_IN_LEFT.format(why="lag-doctor was changing another setting")
            try:
                if not should_go():
                    return None              # stopped meanwhile: nothing changed, and nothing to say
                res = flow.apply(fix, plan, self.fixes.journal())
            except JournalCorrupt as exc:
                self.log(f"Play in: {exc.plain()}")
                return views.PLAY_IN_LEFT.format(why="lag-doctor cannot read its fix journal")
            finally:
                self.fix_lock.release()
        finally:
            self.idle.set()
        self.log(f"Play in: apply {plan.before} to {mode}: {res.state}: {res.message}")
        shown = ghelper.mode_name(settings, before)
        if res.state == "applied" and res.entry_id:
            self._hold(Hold([res.entry_id] + ([left.id] if left is not None else []), mode, before, source, rec))
            return views.PLAY_IN_SWITCHED.format(mode=name, before=shown)
        if res.state in views.PLAY_IN_UNSURE_WHY:
            return views.PLAY_IN_UNSURE.format(why=views.PLAY_IN_UNSURE_WHY[res.state], before=shown)
        return views.PLAY_IN_LEFT.format(why=views.PLAY_IN_APPLY_WHY.get(res.state, "G-Helper did not switch"))

    def _left_in_place(self, mode: Any, source: int) -> Any:
        """A G-Helper switch of this window's to the mode in place now, on this power source, still in the journal from
        before (a window closed while it held one): the newest such change, which the next switch builds on."""
        try:
            for e in self.fixes.journal().outstanding():
                if (e.fix_id == ghelper.GHelperModeFix.id and e.state == "applied" and isinstance(e.params, dict)
                        and e.params.get("source") == source and e.after == mode and e.before in ghelper.KEYS):
                    return e
        except (OSError, JournalCorrupt) as exc:
            self.log(f"Play in: reading the fix journal: {exc}")
        return None

    def _hold(self, hold: Hold) -> None:
        with self.held:
            hold.games.extend(self.early)        # its recording ended while the switch was being made
            hold.found = hold.found or self.early_found
            self.holds[hold.source] = hold
            if self.watcher is None:             # the watch ends only once it saw no hold, under this same lock
                self.watcher = threading.Thread(target=self._watch, name="lagdoctor-app-play-in", daemon=True)
                self.watcher.start()
        self.wake.set()

    # ---------------------------------------------------------------- the end of a recording, and the watch

    def ended(self, rec: Any, pid: int | None, name: str | None, exited: bool) -> None:
        """A recording of this window's ended (called before the window shows it ended): its game, still running unless
        `exited`, joins every hold, since none is undone while a game recorded since runs, and its screen hears of the
        undo."""
        game = [pid, name, None] if pid is not None and name and not exited else None
        with self.held:
            if self.switching is rec:            # the switch for it is being made: a hold it makes takes it on
                self.early_found = self.early_found or pid is not None
                if game is not None:
                    self.early.append(list(game))
            if not self.holds:
                return
            for hold in self.holds.values():
                hold.rec = rec
                hold.found = hold.found or pid is not None
                if game is not None:
                    hold.games.append(list(game))
        self.wake.set()

    def _watch(self) -> None:
        while True:
            self.wake.wait(self.watch_s)
            self.wake.clear()
            try:
                done = self.tick()
            except Exception as exc:  # noqa: BLE001 - logged; the change stays in the journal for Settings' Undo
                self.log(f"Play in: watching the game failed: {exc!r}")
                with self.held:
                    self.holds, self.watcher = {}, None
                return
            if done:
                with self.held:
                    if not self.holds:           # a switch made meanwhile is this watch's to follow
                        self.watcher = None
                        return

    def tick(self) -> bool:
        """One look at each hold: True once nothing is held any more."""
        with self.held:
            holds = list(self.holds.values())
        for hold in holds:
            with self.held:
                games = [list(g) for g in hold.games]
            running = self._running(games)
            with self.held:
                if self.holds.get(hold.source) is not hold:
                    continue
                if running or len(hold.games) != len(games):      # a game joined meanwhile: look again
                    hold.games = running + hold.games[len(games):]
                    continue
                seen = len(hold.games)
            self._back(hold, seen)
        with self.held:
            return not self.holds

    def _running(self, games: list) -> list:
        if not games or self.processes is None:
            return []
        try:
            now = self.processes()
        except OSError as exc:
            self.log(f"Play in: listing the running programs: {exc}")
            return games                     # cannot tell: look again later
        out = []
        for pid, name, made in games:
            seen = now.get(pid)
            if seen is not None and seen[0].casefold() == name.casefold() and made in (None, seen[1]):
                out.append([pid, name, seen[1]])
        return out

    def _back(self, hold: Hold, seen: int) -> None:
        """Undo the held switch once nothing holds it any more: never while a recording runs, while another change
        holds the lock, or when a game joined while this waited for them (`seen`: the games the look found)."""
        note = None
        with self.lock:
            self.idle.clear()
            try:
                if not self.fix_lock.acquire(timeout=LOCK_WAIT_S):
                    return                   # another change is being made: look again later
                try:
                    if self.active():
                        return               # a recording runs: the mode stays until it has ended
                    with self.held:
                        if len(hold.games) != seen or self.holds.get(hold.source) is not hold:
                            return           # a game joined while this waited: look again
                    note = self._undo(hold)
                finally:
                    self.fix_lock.release()
            finally:
                self.idle.set()
        if note:
            self.told(hold.rec, note)

    def _cannot(self, hold: Hold) -> str | None:
        """Why the hold's undo cannot reach G-Helper on its own source now, in words the waiting note takes, or None."""
        try:
            on = self.ghelper.source()
        except OSError:
            on = None                        # cannot tell: the undo's own write says
        if on is not None and on != hold.source:
            return f"the PC is {ghelper.SOURCES[hold.source]} again"
        try:
            why = self.ghelper.why_not(hold.before, self.ghelper.settings())
        except (OSError, ValueError) as exc:
            why = f"lag-doctor could not read G-Helper's settings ({_words(exc)})"
        return None if why is None else f"lag-doctor can reach it again ({why})"

    def _undo(self, hold: Hold) -> str | None:
        """Undo the hold's entries, newest first, with the window's lock held; the note to say, if any. The hold is kept
        (and the reason said once) while G-Helper cannot be reached on its source, and dropped once done."""
        when = self._cannot(hold)
        if when is not None:
            return self._waiting(hold, when)
        undone = False
        try:
            journal = self.fixes.journal()
            while hold.entries:
                entry = next((e for e in journal.outstanding() if e.id == hold.entries[0]), None)
                if entry is None:
                    hold.entries.pop(0)      # undone in Settings already
                    continue
                fix = self.fix()
                res = flow.undo(entry, lambda _id: fix, journal, force=False)
                self.log(f"Play in: undo: {res.why or res.state}: {res.message}")
                if res.ok:
                    hold.entries.pop(0)
                    hold.mode, undone = entry.before, True
                    continue
                if res.why == "write_failed":
                    when = self._cannot(hold)
                    if when is None and not fix._pressed:
                        when = views.PLAY_IN_REFUSED     # Windows took none of the key: nothing went out
                    if when is not None:             # out of reach as the undo was made: it waits, as above
                        return self._waiting(hold, when)
                self._drop(hold)
                return self._back_note(res, hold)
        except (OSError, JournalCorrupt) as exc:
            self.log(f"Play in: putting G-Helper's mode back: {exc}")
            self._drop(hold)
            return views.PLAY_IN_NOT_BACK.format(mode=self.name(hold.mode), before=self.name(hold.before),
                                                 why="lag-doctor could not read its fix journal")
        self._drop(hold)
        if not undone:
            return None                      # undone in Settings already
        return (views.PLAY_IN_BACK if hold.found else views.PLAY_IN_BACK_NO_GAME).format(before=self.name(hold.before))

    def _waiting(self, hold: Hold, when: str) -> str | None:
        """The hold waits `when` (kept, and looked at again on the next tick): the note to say, once a reason."""
        if hold.waiting == when:
            return None
        hold.waiting = when
        return views.PLAY_IN_WAITING.format(before=self.name(hold.before), mode=self.name(hold.mode), when=when)

    def _drop(self, hold: Hold) -> None:
        with self.held:
            if self.holds.get(hold.source) is hold:
                del self.holds[hold.source]

    def _back_note(self, res: Any, hold: Hold) -> str:
        mode, before = self.name(hold.mode), self.name(hold.before)
        if res.why == "changed":
            return views.PLAY_IN_CHANGED
        if res.why in views.PLAY_IN_MAYBE_WHY:
            return views.PLAY_IN_MAYBE_NOT_BACK.format(mode=mode, before=before, why=views.PLAY_IN_MAYBE_WHY[res.why])
        return views.PLAY_IN_NOT_BACK.format(mode=mode, before=before,
                                             why=views.PLAY_IN_UNDO_WHY.get(res.why, "G-Helper did not switch back"))


def _words(exc: BaseException) -> str:
    return (exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)) or type(exc).__name__


_snapshots: Any = None
_snapshots_lock = threading.Lock()


def processes() -> dict[int, tuple[str, int]]:
    """{pid: (image name, creation time)} of every running process, from one handle-free snapshot (winapi/ntquery:
    nothing is opened)."""
    global _snapshots
    from lagdoctor.winapi import ntquery
    with _snapshots_lock:
        if _snapshots is None:
            _snapshots = ntquery.Snapshotter()
        snap = _snapshots.snapshot()
    return {pid: (p.name, p.create_time) for pid, p in snap.items()}
