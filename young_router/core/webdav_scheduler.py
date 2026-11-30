"""Run the WebDAV sync on its own interval while its switch is on.

The settings pane offers an enable switch and a number of minutes, so something
has to read them: without a loop of its own the interval would be a value
nothing acts on, and the pane's "last sync" would only ever move when a reader
pressed the button.

One long wait per interval is deliberate.  The proxy's idle-timer patches exist
because frequent wakeups keep a laptop out of its deep idle states, so this
thread computes the next due time, sleeps that long in a single ``Event`` wait,
and is woken early only by a settings change (or by its own bound, which keeps a
missed wake harmless).  A run that fails or is skipped still counts as an
attempt, so an unreachable server is retried once per interval instead of in a
tight loop; the failure itself lands in the sync status file the pane reads.
"""

from __future__ import annotations

import threading
import time
from math import isfinite, log2
from typing import Any, Callable, Mapping

from .protocol import is_error_code
from .scheduled_tasks import WEBDAV_SYNC, ScheduledTasks, TaskFacts, task_exception_detail

INITIAL_DELAY_SECONDS = 120.0
"""Grace period before a machine that has never synced runs its first one."""

MAX_SLEEP_SECONDS = 300.0
"""Longest single wait, so a changed setting is noticed even without a kick."""

SETTLE_SECONDS = 30.0
"""Quiet time after a Core action before an automatic sync may start.

A sync holds the store for its whole round trip.  Starting one while the reader
is typing would make the window they are looking at wait, so an automatic run
waits for a moment of quiet — the manual button never does.
"""

SETTLE_GRACE_SECONDS = 120.0
"""How long that courtesy outlasts a busy Core.

Waiting for quiet is a courtesy, and it must not become the reason nothing ever
syncs: a pane that dispatches on a poll keeps a Core busy forever, so after this
long the loop runs anyway.
"""

CONFLICT_CODE = "webdav_sync_conflict"
"""The failure that means a person has to choose, not try again later.

Both ends moved and the merge could not combine them -- one row's field changed
on both sides, an edit against a removal -- so no unattended run can settle it:
the pane shows the two sides and waits.  Everything the merge *can* settle is
settled in the run itself, which is why this code is now rare rather than the
answer to every pair of moved sides.  Retrying it on the interval is what
turned a conflict on lv into a proxy reload every two minutes overnight.
"""

UNSAVED_CODE = "webdav_sync_unsaved"
"""The run stood aside for a pane's unsaved edits, which is not a failure."""

BLOCKED_CODE = "webdav_temporarily_blocked"
"""The server asked this account to stop for hours, not retry on the interval.

The client's request layer already refuses to send anything until the block
ends; this code is how the loop knows not to keep waking it every interval and
counting a server's deliberate silence as an ordinary failure.
"""

MAX_BACKOFF_FACTOR = 8.0
"""How far an ordinary failure may stretch the interval before it is retried.

A server that is down overnight is worth asking again; asking it every two
minutes for a night is not.  The wait doubles per failure and stops here, so a
short interval still becomes a quiet one."""


class WebDAVSyncScheduler:
    """Wait out the configured interval, then run the configured sync.

    ``snapshot`` reports what the saved settings say now (switch, interval, and
    the last sync stamp) and ``sync`` runs one sync.  Both are callables, so the
    Core keeps ownership of dispatch and locking while tests drive the loop with
    fakes and a fake clock.
    """

    def __init__(
        self,
        *,
        snapshot: Callable[[], Mapping[str, Any]],
        sync: Callable[[], str | None],
        settle_seconds: Callable[[], float] | None = None,
        tasks: ScheduledTasks | None = None,
        clock: Callable[[], float] = time.time,
        initial_delay: float = INITIAL_DELAY_SECONDS,
        max_sleep: float = MAX_SLEEP_SECONDS,
        settle: float = SETTLE_SECONDS,
        settle_grace: float = SETTLE_GRACE_SECONDS,
    ) -> None:
        self._snapshot = snapshot
        self._sync = sync
        self._settle_seconds = settle_seconds
        self._tasks = tasks
        self._clock = clock
        self._initial_delay = max(0.0, float(initial_delay))
        self._max_sleep = max(0.0, float(max_sleep))
        self._settle = max(0.0, float(settle))
        self._settle_grace = max(0.0, float(settle_grace))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._session_changed = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_attempt: float | None = None
        self._started_at: float | None = None
        self._due_since: float | None = None
        #: Failures since the last run that ended cleanly: the backoff ladder.
        self._failures = 0
        #: A conflict is a question for the reader; the loop stays quiet until
        #: something changes (a settings edit, a manual sync, a resolution).
        self._blocked = False
        #: When the sync host asked this account to stop; the request layer
        #: enforces the same window, this keeps the loop from spinning on it.
        self._blocked_until = 0.0

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="young-router-webdav-sync",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def kick(self) -> None:
        """Re-read the settings now — call this when they change.

        Whoever kicked it also just acted: a settings edit, the pane's own sync
        button, or the answer to a conflict.  Any of those is a reason to stop
        backing off and to ask again, so the two penalties are dropped here
        rather than left to expire on their own.
        """

        self._failures = 0
        self._blocked = False
        self._blocked_until = 0.0
        self._wake.set()

    # -- scheduling --------------------------------------------------------
    def session_changed(self) -> None:
        """An issued credential should travel on the next allowed sync."""
        self._session_changed.set()
        self._wake.set()

    def next_run(self) -> tuple[float | None, bool]:
        """Return ``(seconds_to_wait, fire_now)`` for the current settings.

        ``None`` as the delay means nothing is scheduled at all: the switch is
        off, the endpoint is unconfigured, or the interval is 0 ("only when I
        press the button").  The loop then sleeps until something changes.
        """

        state = self._read_state()
        interval = self._interval_seconds(state) if state is not None else None
        if self._blocked and interval is not None:
            # Nothing on a clock can answer this one.  The pane is holding the
            # two sides of a conflict and the next run is the reader's, not
            # the timer's.
            self._plan(interval, None, state="blocked")
            return (None, False)
        if state is None or interval is None:
            self._plan(None, None)
            return (None, False)
        due = 0.0 if self._session_changed.is_set() else self._due_in(interval, state.get("last_sync_at"))
        if self._blocked_until:
            remaining = self._blocked_until - self._clock()
            if remaining <= 0:
                self._blocked_until = 0.0
            else:
                due = max(due, remaining)
        if self._failures:
            # An ordinary failure keeps its own interval, stretched: doubling
            # per failure up to the cap.  A server that is down is worth asking
            # again, just not on the fast clock.
            due = max(due, self._backoff_seconds(interval) - (self._clock() - (self._last_attempt or 0.0)))
        if due > 0:
            self._due_since = None
            self._plan(interval, due)
            return (min(due, self._max_sleep), False)
        now = self._clock()
        if self._due_since is None:
            self._due_since = now
        settled = self._settled_in()
        settled = min(settled, self._settle_grace - (now - self._due_since))
        if settled > 0:
            self._plan(interval, settled)
            return (min(settled, self._max_sleep), False)
        self._plan(interval, 0.0)
        return (0.0, True)

    def _plan(self, interval: float | None, delay: float | None, *, state: str | None = None) -> None:
        if self._tasks is not None:
            self._tasks.plan(WEBDAV_SYNC, interval_seconds=interval, delay_seconds=delay, state=state)

    def _read_state(self) -> Mapping[str, Any] | None:
        try:
            state = self._snapshot()
        except Exception:
            # Unreadable settings are the pane's to report; this loop only has
            # to stay quiet until they are readable again.
            return None
        return state if isinstance(state, Mapping) else None

    def _interval_seconds(self, state: Mapping[str, Any]) -> float | None:
        if state.get("enabled") is not True or state.get("configured") is not True:
            return None
        minutes = state.get("sync_interval_minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
            return None
        if minutes <= 0 or not isfinite(minutes):
            return None
        return float(minutes) * 60.0

    def _due_in(self, interval: float, last_sync_at: object) -> float:
        from ..webdav import core as webdav_core

        now = self._clock()
        last = webdav_core.timestamp_epoch(last_sync_at)
        if self._last_attempt is not None and (last is None or self._last_attempt > last):
            # The previous attempt left no stamp (it failed, or it was skipped
            # while the reader had unsaved changes) — or there is no state file
            # at all.  Count the attempt, or a server that never answers would
            # be asked again on every pass.
            last = self._last_attempt
        if last is None:
            # Nothing recorded yet: sync shortly after the first look, not
            # instantly, so a launch does not race the window that asked for it.
            # The grace period has to expire against this clock, or every pass
            # would ask for the same delay and never fire.
            if self._started_at is None:
                self._started_at = now
            return self._initial_delay - (now - self._started_at)
        # A stamp in the future (a clock that moved back) must not park the loop
        # for longer than one interval.
        return min(interval, max(0.0, last + interval - now))

    def _settled_in(self) -> float:
        if self._settle <= 0 or self._settle_seconds is None:
            return 0.0
        try:
            quiet = float(self._settle_seconds())
        except Exception:
            return 0.0
        return max(0.0, self._settle - quiet)

    # -- loop --------------------------------------------------------------
    def _loop(self) -> None:
        while True:
            self._wake.clear()
            if self._stop.is_set():
                break
            delay, fire = self.next_run()
            if fire and not self._wake.is_set():
                self._run()
            else:
                self._wake.wait(delay)
        self._plan(None, None)

    def _backoff_seconds(self, interval: float) -> float:
        """How long to wait after ``self._failures`` consecutive failures."""

        factor = 2.0 ** min(self._failures, log2(MAX_BACKOFF_FACTOR))
        return interval * factor

    def _run(self) -> None:
        # Stamp the attempt before running so the next pass measures from here
        # whatever the sync does, then let the sync's own status file carry the
        # outcome.
        self._session_changed.clear()
        self._last_attempt = self._clock()
        self._due_since = None
        if self._tasks is not None:
            self._tasks.begin(WEBDAV_SYNC)
        detail: TaskFacts = {"phase": "sync"}
        retry_after = 0.0
        try:
            outcome = self._sync()
        except Exception as exc:
            retry_after = float(getattr(exc, "retry_after", 0.0) or 0.0)
            if retry_after > 0:
                self._blocked_until = self._clock() + retry_after
                outcome = BLOCKED_CODE
            else:
                code = getattr(exc, "code", None)
                outcome = code if is_error_code(code) else "webdav_sync_failed"
            detail = task_exception_detail(exc, phase="sync")
        self._observe(outcome)
        if self._tasks is not None:
            code = outcome if is_error_code(outcome) else "ok"
            result = "skipped" if code == UNSAVED_CODE else "succeeded" if code == "ok" else "failed"
            self._tasks.finish(
                WEBDAV_SYNC,
                result,
                detail={
                    **detail, "code": code, "blocked": self._blocked,
                    "blocked_until": self._blocked_until,
                    "consecutive_failures": self._failures,
                },
            )

    def _observe(self, outcome: object) -> None:
        """Turn one run's answer into how long the loop waits next.

        ``sync`` is allowed to answer nothing (a loop that never fails), a code
        string, or ``None``/True for a run that ended cleanly.
        """

        code = outcome if isinstance(outcome, str) else ""
        if not code or code == "ok":
            self._failures = 0
            return
        if code == UNSAVED_CODE:
            # A run that stood aside because a pane held unsaved edits is not a
            # failure of the server: it is this loop being polite, and it must
            # not stretch its own interval for it.
            return
        if code == CONFLICT_CODE:
            self._blocked = True
            self._failures = 0
            return
        if code == BLOCKED_CODE:
            # The wait is the server's own; a normal failure ladder would ask
            # again long before it is over.
            self._failures = 0
            return
        self._failures += 1
