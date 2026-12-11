"""Keep a managed account's credit observation fresh without an open pane.

The proxy's balance gate reads ``account-credits.json``.  That document is
written by Core from a live account read, and every read used to belong to a
pane action: opening WorkBuddy, refreshing its catalog, or signing in.  A
gateway serves routes with nobody looking at that pane, so the document never
existed and the gate had no evidence -- a signed-in account stating a zero
credit stayed eligible for every priced route, and each turn paid its 402 before
falling to a sibling.

This loop is the missing reader.  It runs in the background, never on a request
or projection path, and refreshes less often than the pane's own 60-second
recheck window because its read is the expensive one: the worker re-reads both
regions' catalogs before it states the credit.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from .oplog import note

#: The shortest interval the loop accepts.  A caller that supplies a zero or a
#: tiny value must not turn this into a busy loop.
MIN_INTERVAL_SECONDS = 60.0


class ManagedAccountCreditRefresh:
    """Read a managed account's credit, wait out the window, read again."""

    def __init__(
        self,
        *,
        refresh: Callable[[], object],
        interval: Callable[[], float] | float = MIN_INTERVAL_SECONDS,
    ) -> None:
        self._refresh = refresh
        self._interval = interval
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="young-router-managed-account-credits",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def kick(self) -> None:
        """Read again now (a sign-in or an account edit just staged one)."""

        self._wake.set()

    def _delay(self) -> float:
        value = self._interval() if callable(self._interval) else self._interval
        try:
            return max(MIN_INTERVAL_SECONDS, float(value))
        except (TypeError, ValueError):
            return MIN_INTERVAL_SECONDS

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self._refresh()
            except Exception:
                # The gate is deliberately fail-open on a missing observation,
                # so a failed read must not stop the next one.  The next window
                # is what restores the evidence.
                note("managed account credits could not be read")
            if self._stop.is_set():
                break
            # A closed window is the next read, not the end of the loop: the
            # document this publishes is what the gate's freshness window
            # reads, so stopping here would let a zero-balance observation age
            # out while the account still says it cannot pay.
            self._wake.wait(self._delay())


__all__ = ["MIN_INTERVAL_SECONDS", "ManagedAccountCreditRefresh"]
