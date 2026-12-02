"""Play in (a game's page): the G-Helper mode a game is played in, switched to as Play or Record when it starts begins
the game, and put back once the game has closed (docs/DESIGN.md, "Play in"; docs/DECISIONS.md 2026-12-01).

The switch is a journaled change (fixes/ghelper.GHelperModeFix: the journal first, a readback, an undo that leaves alone
a mode someone set since), made once a recording's "launch" comes: the prompt is answered and every check that could
refuse has passed, so a game is about to start. It is held while this window records and while every game recorded
since is still running, because a recording here usually ends before its game does (the start key's window): only then
is it undone. A game is followed by its process id and creation time from handle-free snapshots (`processes()`,
winapi/ntquery: lag-doctor never opens the game). One hold at a time: a game started while one is held joins it when it
asks for the same mode, and leaves the mode as it is otherwise. A window closed while a hold is on leaves its change in
the journal, where Settings lists it with an Undo, and the next switch to the same mode takes it over as its own.

Everything here runs off the window's thread: `switch` on the launch's thread, the watch on a thread of its own. What
the player is told goes through `told(rec, text)`, which the window puts on the recording's screen.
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
    """A switch in place: its journal entry, the mode lag-doctor set and the one it puts back, the recording whose
    screen hears of it last, and the games recorded since that were still running when their recording ended
    ([pid, image name, creation time or None until the watch first saw it])."""
    entry: str
    mode: int
    before: int
    rec: Any
    games: list = field(default_factory=list)


class ModeSwitch:
    """The window's Play in switches. `ghelper` (fixes/ghelper.GHelper), `fixes` (the window's: its journal),
    `fix_lock` (the window's one-change-at-a-time lock), `choice(game id)` (the game's Play in setting, or None),
    `active()` (whether this window records now), `told(rec, text)`, `log(text)`, and `processes()` ({pid: (image name,
    creation time)}; None: no game is followed, so a switch is put back as its recording ends)."""

    def __init__(self, *, ghelper: Any, fixes: Any, fix_lock: threading.Lock, choice: Callable[[str], str | None],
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
        self.held = threading.Lock()         # guards `hold` and its games (never held across a change)
        self.hold: Hold | None = None
        self.switching: Any = None           # the recording whose switch is being made now
        self.early: list = []                # its game, if the recording ended before the switch was made
        self.wake = threading.Event()
        self.watcher: threading.Thread | None = None

    def fix(self) -> ghelper.GHelperModeFix:
        return ghelper.GHelperModeFix(self.ghelper)

    # ---------------------------------------------------------------- the switch, at the launch

    def begin(self, rec: Any) -> None:
        """A switch for `rec` is coming (on the window's thread, as its launch is taken): an end of `rec` that comes
        before the switch is made keeps its game for the hold."""
        with self.held:
            self.switching, self.early = rec, []

    def switch(self, rec: Any, game: str, should_go: Callable[[], bool]) -> None:
        """Switch G-Helper to the game's Play in mode, if it has one, unless `should_go()` says the recording was
        stopped meanwhile; the recording's screen hears how it went."""
        with self.held:
            if self.switching is not rec:
                self.switching, self.early = rec, []
        try:
            chosen = self.choice(game)
            if chosen not in ghelper.MODES:
                return
            with self.lock:
                note = self._switch(rec, ghelper.MODES[chosen], should_go)
        finally:
            with self.held:
                if self.switching is rec:
                    self.switching, self.early = None, []
        if note:
            self.log(f"Play in: {note}")
            self.told(rec, note)

    def _switch(self, rec: Any, mode: int, should_go: Callable[[], bool]) -> str | None:
        gh = self.ghelper
        try:
            settings = gh.settings()
        except (OSError, ValueError) as exc:
            return views.PLAY_IN_LEFT.format(why=f"lag-doctor could not read G-Helper's settings ({_words(exc)})")
        if settings is None:
            return views.PLAY_IN_LEFT.format(why="lag-doctor could not find G-Helper's settings")
        why = ghelper.keys_changed(settings)
        if why is not None:
            return views.PLAY_IN_LEFT.format(why=why)
        name = ghelper.mode_name(settings, mode)
        try:
            source = gh.source()
            if not gh.keys.held(ghelper.KEYS[mode]):
                return views.PLAY_IN_LEFT.format(why="G-Helper is not running")
            fix = self.fix()
            plan = fix.plan({"mode": mode, "source": source})
        except flow.PLAN_ERRORS as exc:
            return views.PLAY_IN_LEFT.format(why=_words(exc))
        with self.held:
            hold = self.hold
        if hold is not None:
            if plan.noop:
                return views.PLAY_IN_JOINED.format(mode=name, before=ghelper.mode_name(settings, hold.before))
            return views.PLAY_IN_LEFT.format(why=f"lag-doctor is keeping it in {ghelper.mode_name(settings, hold.mode)}"
                                                 " until the game it switched it for has closed")
        if plan.noop:
            kept = self._left_in_place(mode, source)
            if kept is None:
                return views.PLAY_IN_ALREADY.format(mode=name)
            self._hold(Hold(kept.id, mode, kept.before, rec))
            return views.PLAY_IN_SWITCHED.format(mode=name, before=ghelper.mode_name(settings, kept.before))
        if not should_go():
            return None                      # stopped meanwhile: nothing changed, and nothing to say
        if not self.fix_lock.acquire(timeout=LOCK_WAIT_S):
            return views.PLAY_IN_LEFT.format(why="lag-doctor was changing another setting")
        try:
            res = flow.apply(fix, plan, self.fixes.journal())
        except JournalCorrupt as exc:
            self.log(f"Play in: {exc.plain()}")
            return views.PLAY_IN_LEFT.format(why="lag-doctor cannot read its fix journal")
        finally:
            self.fix_lock.release()
        self.log(f"Play in: apply {plan.before} to {mode}: {res.state}: {res.message}")
        if res.state == "applied" and res.entry_id:
            self._hold(Hold(res.entry_id, mode, plan.before, rec))
            return views.PLAY_IN_SWITCHED.format(mode=name, before=ghelper.mode_name(settings, plan.before))
        return views.PLAY_IN_LEFT.format(why=views.PLAY_IN_APPLY_WHY.get(res.state, "G-Helper did not switch"))

    def _left_in_place(self, mode: int, source: int) -> Any:
        """A G-Helper switch of this window's to this mode, still in place from before (a window closed while it held
        one): the journal's newest such change, taken over so that it is put back too."""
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
            self.hold = hold
            if self.watcher is None:             # the watch ends only once it saw no hold, under this same lock
                self.watcher = threading.Thread(target=self._watch, name="lagdoctor-app-play-in", daemon=True)
                self.watcher.start()
        self.wake.set()

    # ---------------------------------------------------------------- the end of a recording, and the watch

    def ended(self, rec: Any, pid: int | None, name: str | None, exited: bool) -> None:
        """A recording of this window's ended (on the window's thread): while a mode is held, its game, still running
        unless `exited`, joins the games the mode is held for, and its screen hears of the undo."""
        game = [pid, name, None] if pid is not None and name and not exited else None
        with self.held:
            if self.hold is None:
                if self.switching is rec and game is not None:
                    self.early.append(game)      # the switch for it is being made: the hold takes it on
                return
            self.hold.rec = rec
            if game is not None:
                self.hold.games.append(game)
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
                    self.hold, self.watcher = None, None
                return
            if done:
                with self.held:
                    if self.hold is None:        # a switch made meanwhile is this watch's to follow
                        self.watcher = None
                        return

    def tick(self) -> bool:
        """One look: True once nothing is held any more (undone now, or before)."""
        if self.active():
            return False                     # this window records: its game joins at its end
        with self.held:
            hold = self.hold
            if hold is None:
                return True
            games = [list(g) for g in hold.games]
        running = self._running(games)
        with self.held:
            if self.hold is not hold:
                return self.hold is None
            if running or len(hold.games) != len(games):      # a game joined meanwhile: look again
                hold.games = running + hold.games[len(games):]
                return False
        return self._back(hold)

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

    def _back(self, hold: Hold) -> bool:
        """Undo the held switch (its fix's undo: a mode set since is left alone), and say how it went."""
        with self.lock:
            if self.active():
                return False                 # a recording began meanwhile: its game joins at its end
            if not self.fix_lock.acquire(timeout=LOCK_WAIT_S):
                return False                 # another change is being made: look again later
            try:
                journal = self.fixes.journal()
                entry = next((e for e in journal.outstanding() if e.id == hold.entry), None)
                res = None if entry is None else flow.undo(entry, lambda _id: self.fix(), journal, force=False)
            except (OSError, JournalCorrupt) as exc:
                self.log(f"Play in: putting G-Helper's mode back: {exc}")
                res = None
                note = views.PLAY_IN_NOT_BACK.format(mode=self._name(hold.mode), before=self._name(hold.before),
                                                     why="lag-doctor could not read its fix journal")
            else:
                note = None if res is None else self._back_note(res, hold)
            finally:
                self.fix_lock.release()
            with self.held:
                if self.hold is hold:
                    self.hold = None
        if res is not None:
            self.log(f"Play in: undo: {res.why or res.state}: {res.message}")
        if note:
            self.told(hold.rec, note)
        return True

    def _back_note(self, res: Any, hold: Hold) -> str | None:
        mode, before = self._name(hold.mode), self._name(hold.before)
        if res.ok:
            return views.PLAY_IN_BACK.format(before=before)
        if res.why == "changed":
            return views.PLAY_IN_CHANGED
        return views.PLAY_IN_NOT_BACK.format(mode=mode, before=before,
                                             why=views.PLAY_IN_UNDO_WHY.get(res.why, "G-Helper did not switch back"))

    def _name(self, mode: int) -> str:
        try:
            settings = self.ghelper.settings()
        except (OSError, ValueError):
            settings = None
        return ghelper.mode_name(settings, mode)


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
