"""Keep the generated client model lists current with no window open.

The Codex catalog and Claude Code's picker are both generated from the
router's public model names.  Claude Desktop's own picker is not: it discovers
the alias view ``/v1/models`` publishes for the desktop app's own request.

One list serves both Claude apps, because the picker names the id the client
sends -- the alias, which the desktop Code tab sends too -- so a route that was
added, removed or renamed has to reach that file whether the user works in the
terminal or in the desktop app.

Three things can make a generated file out of date, and each has its own
trigger:

* **An edit in this app.** Core already decides whether a provider commit
  needs a proxy reload. A reload regenerates the lists, and a commit that
  leaves the served configuration alone does not change the lists.
* **An edit nobody told this process about.**  A document restored from a
  backup, a model toggled by another tool, a file replaced while the app was
  closed.  This loop covers it by watching the document's own timestamp, so the
  lists follow within a second rather than on a clock.
* **A row that says something else about the same route.**  Neither of the
  triggers above fires for this one, because no name moved and no document
  moved with it: a window the context registry re-measured, a ``behavesAs`` or
  ``label`` an older release wrote for the same route, an id spelling this
  release changed.  A reload announces a new roster, never a new reading of an
  old one.

That last case is why this loop also asks on its own clock: every pass compares
the file with what would be written now, so a release that only re-reads the
same routes heals without a reload, and a number that changed under a name the
picker already holds still reaches the picker.  A reload path could not cover
it -- reloads regenerate the lists, but nothing tells them a row went stale.

The refresh is idempotent -- every generator compares the document on disk with
what the router serves and writes only a difference -- so watching rather than
polling is safe: a pass that finds nothing new writes nothing.

Why a settle window: the router serves ``/v1/models`` from its *running* process,
and LiteLLM reloads its workers on its own schedule after the document changes.
A single read taken the instant the file moved would still answer the old list
and, finding no difference, never look again.  A detected change is therefore
followed by a short ladder of retries -- each one cheap, each one able to be the
pass that lands.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
import pathlib
import threading
import time
from typing import Any, Callable, Iterable

from .scheduled_tasks import CLIENT_MODEL_SYNC, ScheduledTasks, TaskFacts, task_exception_detail


#: How often the watched document is stat'ed.  This is a metadata read, not a
#: request, so it can be frequent without touching the proxy.
POLL_SECONDS = 1.0
#: Retry points after a change, in seconds.  The router reloads its workers on
#: its own clock; these are the passes that catch it.
SETTLE_SECONDS = (0.0, 2.0, 6.0, 15.0, 40.0)
#: A pass taken anyway, this often, so an installation whose document never
#: moves still reconciles a list an older release left behind.
FALLBACK_SECONDS = 300.0


def _signature(path: pathlib.Path) -> tuple[int, int] | None:
    """The watched document's identity, or ``None`` when it is not there."""

    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _contents(path: pathlib.Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


class ClientModelSyncScheduler:
    """A daemon thread that re-derives the client model lists when they can change."""

    def __init__(
        self,
        *,
        refresh: Callable[[], tuple[str, list[TaskFacts]]],
        watch_paths: Iterable[pathlib.Path | str] = (),
        poll_seconds: float = POLL_SECONDS,
        settle_seconds: Iterable[float] = SETTLE_SECONDS,
        fallback_seconds: float = FALLBACK_SECONDS,
        on_change: Callable[[], None] | None = None,
        change_scope: Callable[[], AbstractContextManager[Any]] = nullcontext,
        tasks: ScheduledTasks | None = None,
    ):
        self._refresh = refresh
        self._on_change = on_change
        self._change_scope = change_scope
        self._tasks = tasks
        self._paths = tuple(pathlib.Path(path).expanduser() for path in watch_paths)
        self._poll = max(0.05, float(poll_seconds))
        self._settle = tuple(float(value) for value in settle_seconds)
        self._fallback = max(0.0, float(fallback_seconds))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_signature: tuple[tuple[int, int] | None, ...] | None = None
        self._last_contents: list[bytes | None] = []

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="young-router-client-model-sync",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def note_local_write(self, path: pathlib.Path, *, is_current: Callable[[], bool]) -> None:
        """Acknowledge one document while Core still holds its writer."""

        baseline = self._last_signature
        if baseline is None or path not in self._paths:
            return
        index = self._paths.index(path)
        observed = _signature(path)
        # Read the identity first. If another writer replaces the file after
        # the check, the watcher will still see the newer identity.
        contents = _contents(path)
        if observed is not None and is_current():
            self._last_contents[index] = contents
            self._last_signature = (*baseline[:index], observed, *baseline[index + 1:])

    def _observe(self) -> tuple[tuple[int, int] | None, ...]:
        return tuple(_signature(path) for path in self._paths)

    def _run(self) -> None:
        # One pass at start: an installation whose document never moves still
        # reconciles a list an older release left behind, and a document that
        # moved while this process was not watching is adopted once.
        with self._change_scope():
            self._last_signature = self._observe()
            self._last_contents = [_contents(path) for path in self._paths]
        self._refresh_quietly(adopt=self._change_quietly)
        next_fallback = time.monotonic() + self._fallback
        pending: list[float] = []
        change_error = None
        self._plan(pending, next_fallback)
        while not self._stop.wait(self._poll):
            if self._paths and self._observe() != self._last_signature:
                # Wait for the writer only after detecting a move. A Core
                # transaction may still be deciding whether it owes a reload.
                with self._change_scope():
                    observed = self._observe()
                    if observed != self._last_signature:
                        # A restore or an atomic replacement can move the
                        # timestamp without changing either watched document.
                        contents = [_contents(path) for path in self._paths]
                        self._last_signature = observed
                        if contents != self._last_contents:
                            self._last_contents = contents
                            change_error = self._change_quietly()
                            now = time.monotonic()
                            pending = [now + offset for offset in self._settle]
            now = time.monotonic()
            due = [at for at in pending if at <= now]
            if due:
                pending = [at for at in pending if at > now]
                self._refresh_quietly(adopt=lambda: change_error)
                change_error = None
            elif self._fallback and now >= next_fallback:
                next_fallback = now + self._fallback
                self._refresh_quietly()
            self._plan(pending, next_fallback)
        self._plan([], None)

    def _plan(self, pending: list[float], fallback_at: float | None) -> None:
        if self._tasks is None:
            return
        times = pending + ([fallback_at] if self._fallback and fallback_at is not None else [])
        delay = max(0.0, min(times) - time.monotonic()) if times else None
        self._tasks.plan(CLIENT_MODEL_SYNC, interval_seconds=self._fallback or None, delay_seconds=delay)

    def _refresh_quietly(self, *, adopt: Callable[[], TaskFacts | None] | None = None) -> None:
        if self._tasks is not None:
            self._tasks.begin(CLIENT_MODEL_SYNC)
        change_error = adopt() if adopt is not None else None
        try:
            result, issues = self._refresh()
        except Exception as exc:
            # A refresh is bookkeeping about a client's file.  Whatever failed --
            # a proxy still starting, a document another process holds -- the
            # next pass tries again, and this process's health does not depend
            # on it.
            result = "failed"
            issues = [task_exception_detail(exc, phase="refresh_client_models")]
        if self._tasks is not None:
            if change_error is not None:
                result = "partial" if result in {"succeeded", "partial"} else "failed"
                issues = [change_error, *issues]
            self._tasks.finish(CLIENT_MODEL_SYNC, result, issues=issues)

    def _change_quietly(self) -> TaskFacts | None:
        if self._on_change is None:
            return None
        try:
            self._on_change()
        except Exception as exc:
            # An adoption is a request to reload, and the document is still on
            # disk if this pass could not make it: a later observed change or
            # the next launch adopts it again.
            return task_exception_detail(exc, phase="adopt_external_routes")
        return None


def attach(
    core: Any, watch_paths: Iterable[Any] = (), *,
    change_scope: Callable[[], AbstractContextManager[Any]] = nullcontext,
    tasks: ScheduledTasks | None = None,
) -> ClientModelSyncScheduler:
    """Wire the loop to one Core store and the documents its routes live in."""

    adopt = getattr(core, "adopt_external_route_change", None)

    def refresh() -> tuple[str, list[TaskFacts]]:
        # Codex, the shared Claude Code picker, and Antigravity's native list
        # or gateway default follow the running proxy's routes.
        return core.refresh_client_model_lists(include_claude=True)

    def change() -> None:
        # A change this process did not make is also invisible to the running
        # proxy: reloading is what makes ``/v1/models`` answer the new document,
        # and that reload regenerates the client lists by itself.
        if callable(adopt):
            adopt()

    return ClientModelSyncScheduler(refresh=refresh, on_change=change, watch_paths=watch_paths, change_scope=change_scope, tasks=tasks)


__all__ = [
    "FALLBACK_SECONDS",
    "POLL_SECONDS",
    "SETTLE_SECONDS",
    "ClientModelSyncScheduler",
    "attach",
]
