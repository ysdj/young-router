from __future__ import annotations

import asyncio
import contextvars
import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import inspect
import json
import logging
import math
import os
import re
import threading
import time
import weakref
from urllib.parse import urlparse

from .. import browser_identity as _browser_identity
from ..lifecycle import app_quit_grace_seconds
from ..values import int_or_none as _int_or_none
# The frame limit is stated once, in the module the launcher can import without
# loading this runtime; a second copy here could only drift from it.
from .launcher_settings import (
    _WEBSOCKET_MAX_FRAME_BYTES_ENV,
    _WEBSOCKET_MAX_FRAME_DEFAULT_BYTES,
    _websocket_max_frame_bytes,
)
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Union
import litellm
from litellm.integrations.custom_logger import CustomLogger


_RouteOrder = Union[int, float]
_STREAM_FALLBACK_METADATA_KEY = "litellm_image_generation_streaming_fallback_attempted"
_IMAGE_GENERATION_TOOL_FALLBACK_ATTEMPTS_METADATA_KEY = (
    "image_generation_tool_runtime_fallback_attempts"
)
_STREAM_ERROR_FALLBACK_METADATA_KEY = "streaming_error_fallback_attempted"
_DSH_VISION_ROUTER_ATTEMPTED_METADATA_KEY = "dsh_vision_router_attempted"
_ROUTE_RECOVERY_POLL_METADATA_KEY = "route_recovery_poll_attempt"
_REQUEST_BODY_SIZE_REJECTED_METADATA_KEY = "request_body_size_rejected"
_ENCRYPTED_REPLAY_STRIPPED_METADATA_KEY = "encrypted_replay_stripped"
_AGENT_MESSAGE_ITEMS_BRIDGED_METADATA_KEY = "agent_message_items_bridged"
_REQUEST_BODY_SIZE_REJECTED_STATUS_CODE = 413
_STREAM_IDLE_TIMEOUT_METADATA_KEY = "stream_idle_timeout_triggered"
_STREAM_START_TIMEOUT_METADATA_KEY = "stream_start_timeout_triggered"
_RESPONSES_CHAT_BRIDGE_METADATA_KEY = "responses_chat_bridge_attempted"
_RESPONSES_CHAT_BRIDGE_EMPTY_RETRY_METADATA_KEY = (
    "responses_chat_bridge_empty_retry_attempted"
)
_RESPONSES_CHAT_BRIDGE_ORIGINAL_MODEL_GROUP_KEY = (
    "responses_chat_bridge_original_model_group"
)
_RESPONSES_CHAT_BRIDGE_FALLBACK_REASON_KEY = (
    "responses_chat_bridge_fallback_reason"
)
_STREAM_ERROR_FALLBACK_START_BUFFER_CHUNKS = 20

#: The keys a chat-completions delta may carry thinking under.  ``reasoning_content``
#: is the deepseek-style spelling this proxy's own bridge reads, ``reasoning`` is
#: what some relays send instead.
_CHAT_REASONING_DELTA_KEYS = ("reasoning_content", "reasoning")
_STALL_TIMEOUT_SECONDS_ENV = "YOUNG_ROUTER_STALL_TIMEOUT_SECONDS"
# Matches the settings document's 120, like the first-event budget below: the
# number the pane publishes has to be the number this process obeys.
_STALL_TIMEOUT_DEFAULT_SECONDS = 120.0
# How long an attempt may run before its failure stops being read as the
# request's own verdict.  A route that thinks for a minute and only then
# refuses answered about its own capacity, its own account, or its own link --
# not about the bytes it was sent, which every sibling would have judged in
# milliseconds.  Reading such a refusal as terminal ended turns that a sibling
# route could have served, so past this age every failure is recoverable.
_SLOW_FAILURE_RECOVERY_SECONDS_ENV = "YOUNG_ROUTER_SLOW_FAILURE_RECOVERY_SECONDS"
_SLOW_FAILURE_RECOVERY_DEFAULT_SECONDS = 60.0
_STREAM_KEEPALIVE_INTERVAL_SECONDS_ENV = (
    "YOUNG_ROUTER_STREAM_KEEPALIVE_INTERVAL_SECONDS"
)
_STREAM_KEEPALIVE_DEFAULT_INTERVAL_SECONDS = 15.0
# How long the *reader* may see nothing it can render before this proxy ends the
# turn itself.  Every inner budget (stream start, upstream idle) times one read
# of one iterator; observed live 2026-11-03, a turn whose chain had already
# recorded its route as successful delivered no frame for seventeen minutes
# while the keepalive heartbeat held the body open, and the reader sat on
# "waiting for the model" until a person pressed stop.  A turn that is actually
# thinking still produces visible summary frames on every client this gateway
# serves, so silence this long is a stalled chain, not a long answer.
_STREAM_NO_PROGRESS_SECONDS_ENV = "YOUNG_ROUTER_STREAM_NO_PROGRESS_SECONDS"
_STREAM_NO_PROGRESS_DEFAULT_SECONDS = 900.0
_SESSION_DEPLOYMENT_AFFINITY_ENV = "YOUNG_ROUTER_SESSION_DEPLOYMENT_AFFINITY"
_SESSION_DEPLOYMENT_AFFINITY_MAX_ENTRIES = 512
_SESSION_DEPLOYMENT_AFFINITY_TTL_SECONDS = 7 * 24 * 3600.0
_STREAM_START_TIMEOUT_SECONDS_ENV = "YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS"
# The schema document is the contract the settings pane shows, and it states
# 120: a route that accepted the socket and then sends no frame for two minutes
# is wedged, not thinking.  This default disagreed with it for long enough that
# the pane published a number no process ever used.
_STREAM_START_TIMEOUT_DEFAULT_SECONDS = 120.0
# Which phase a local "no first byte yet" timeout ended.  ``dispatch`` is the
# wait for the response head; ``first_frame`` is the first-event budget spent on
# a response object that already arrived.  ``head_hedge_lost`` is not a timeout
# at all: it is the failure charged to a primary route that had produced no head
# when a sibling's head won the race.  The cooldown reads these differently.
_STREAM_START_TIMEOUT_PHASE_ATTR = "stream_start_timeout_phase"
_STREAM_START_TIMEOUT_DISPATCH_PHASE = "dispatch"
_STREAM_START_TIMEOUT_FIRST_FRAME_PHASE = "first_frame"
_STREAM_START_TIMEOUT_HEDGE_LOSS_PHASE = "head_hedge_lost"
# The same missing head, but the reader left before any sibling answered.
# This is not a lost race: no route won it.  It is still strong evidence that
# the wait was already longer than the reader would accept, so it gets its own
# strike count (default one) instead of the ordinary two.
_STREAM_START_TIMEOUT_HEDGE_ABANDONED_PHASE = "head_hedge_abandoned"
# How long a dispatch waits for the response head before a sibling is raced.
# This is a *hedge trigger*, never a deadline: the primary keeps running, and
# the first head wins.  The base is widened by the body's upload/prefill
# allowance below, so a heavy replay is not chased by a sibling at 10 s, and it
# is capped by ``YOUNG_ROUTER_STREAM_HEDGE_DELAY_SECONDS`` (20 s by default),
# which is the ceiling the frame hedge already uses.  Measured 2026-11-20: a
# healthy wawapii gemini-3.8-flash route's first byte was 13.69 s away, and a
# hung sibling answered 524 only after 126 s; 10 s plus the upload allowance
# asks a sibling at about 11.5 s for that request, while the healthy route is
# never cut.
_HEAD_HEDGE_DELAY_DEFAULT_SECONDS = 10.0
#: Floor throughput for a request's upload/prefill allowance, which widens the
#: head-hedge trigger.  Prefill, not the link, dominates the wait for the head:
#: measured against the live relay on 2026-11-16, a megabyte of English prose
#: cost 8.8 s (about 110 KB/s) and a megabyte of Chinese 32 s (about 31 KB/s).
#: This floor sits below the slowest measurement.
_UPSTREAM_DISPATCH_FLOOR_BYTES_PER_SECOND = 16.0 * 1024.0
_HEAVY_REPLAY_STREAM_START_TIMEOUT_SECONDS_ENV = (
    "YOUNG_ROUTER_HEAVY_REPLAY_STREAM_START_TIMEOUT_SECONDS"
)
_HEAVY_REPLAY_STREAM_START_TIMEOUT_DEFAULT_SECONDS = 300.0
# How long a deployment stays out of rotation after it accepted the socket and
# sent no first byte for a heavy replay's whole budget.  A route that has not
# produced a byte in five minutes is not slow, it is dead for this request, and
# a five-minute cooldown puts it right back in front of the next turn: live
# 2026-11-19 two deployments of one group answered no request in ninety minutes
# while every selection cost the reader the full start budget and then a
# reconnect.
_STREAM_START_TIMEOUT_COOLDOWN_SECONDS_ENV = (
    "YOUNG_ROUTER_STREAM_START_TIMEOUT_COOLDOWN_SECONDS"
)
_STREAM_START_TIMEOUT_COOLDOWN_DEFAULT_SECONDS = 300.0
# Whether a streaming attempt that has not produced its first frame starts a
# second route in parallel and lets the first answer win.  This is a hedge, not
# a deadline: the first attempt is never abandoned because the delay passed, so
# a route that legitimately takes a minute to prefill (measured: this gateway's
# gpt-6.2-astra group p50 15 s, p90 46 s, p99 94 s) still answers.  What the
# hedge does is stop a *dead* route from holding the turn for its whole budget:
# live 2026-11-19 one turn spent 300 s on a route that never sent a byte, then
# 300 s on the next, and the client reconnected before either answered.
# ``0`` (or ``YOUNG_ROUTER_STREAM_HEDGE_ENABLED=0``) turns it off.
_STREAM_HEDGE_ENABLED_ENV = "YOUNG_ROUTER_STREAM_HEDGE_ENABLED"
_STREAM_HEDGE_DELAY_SECONDS_ENV = "YOUNG_ROUTER_STREAM_HEDGE_DELAY_SECONDS"
_STREAM_HEDGE_DELAY_DEFAULT_SECONDS = 20.0
# Marked on a request that was dispatched *as* a hedge.  The hedge is a real
# attempt through this proxy's own router, so without the mark each one would
# hedge again and one slow turn would fan out into a pool of prefills.
_HEAD_HEDGE_METADATA_KEY = "_young_router_head_hedge_attempt"
# Set on a request once one attempt has spent the heavy-replay first-event
# budget.  A turn earns that budget once: the delay it exists for is the same
# prefix on every route, so after one route has had its five minutes the next
# one gets the ordinary budget instead of another five.  Without this, a group
# whose dead routes sit on three orders spends fifteen minutes of silence
# before the reader is told anything.
# Whether an upstream that refuses the replay as too large -- a context 400 or
# a ``response.incomplete`` that says ``max_messages`` -- gets one more attempt
# with the oldest reasoning items elided.  Nothing is trimmed before a route
# says so: on this gateway the same 2,399-item thread served turns minutes
# before and after one ``max_messages`` at 311 s, so size is only ever inferred
# from the refusal itself, never guessed from the payload's age or byte count.
_REPLAY_REASONING_ELISION_ENABLED_ENV = "YOUNG_ROUTER_REPLAY_REASONING_ELISION_ENABLED"
_REPLAY_REASONING_ELISION_KEEP_ENV = "YOUNG_ROUTER_REPLAY_REASONING_ELISION_KEEP"
_REPLAY_REASONING_ELISION_KEEP_DEFAULT = 8
# Set on the retry so a second refusal ends the turn instead of eliding again:
# each elision makes the replay a history the model never actually had.
_REPLAY_REASONING_ELIDED_REQUEST_KEY = "_young_router_reasoning_elided"
# Marked on the exception ``_responses_incomplete_stream_exception`` builds when
# the upstream's own terminal said the input carried too many items.  It is not
# ``_is_context_size_error``: that verdict changes the client-facing code to a
# terminal ``context_length_exceeded`` and tells Codex to compact, while this one
# only means "resend a shorter history before giving up".
_UPSTREAM_INPUT_ITEM_LIMIT_ATTR = "upstream_input_item_limit"
_START_TIMEOUT_OBSERVED_KEY = "_young_router_start_timeout_observed"
_HEAVY_REPLAY_STREAM_START_THRESHOLD_BYTES_ENV = (
    "YOUNG_ROUTER_HEAVY_REPLAY_STREAM_START_THRESHOLD_BYTES"
)
_HEAVY_REPLAY_STREAM_START_DEFAULT_THRESHOLD_BYTES = 1024.0 * 1024.0
_WEBSOCKET_FRAME_LIMIT_PATCH_ATTR = "_young_router_websocket_frame_limit_patch"


_UVICORN_SHUTDOWN_PATCH_ATTR = "_young_router_shutdown_patch"

# ``asyncio.wait_for`` never runs its coroutine when the timeout is zero, so the
# patched timeout must stay above it for this patch to run at all.  The real
# quit grace is zero; this is only the floor that keeps the coroutine alive.
_MIN_SHUTDOWN_PATCH_GRACE_SECONDS = 0.001

# LiteLLM drains its own in-flight requests inside the lifespan shutdown, with
# its own bound (thirty seconds by default) read from this environment variable
# on every drain.  By then the shutdown patch below has already closed every
# open stream, so that drain finds nothing in flight; the variable is only
# cleared, so a value inherited from the host cannot change it.
_LITELLM_DRAIN_TIMEOUT_ENV = "GRACEFUL_SHUTDOWN_TIMEOUT"

# How long a worker that is shutting down stays alive so an open stream can
# write the terminal that ends its turn.  This is not a wait for the answer: it
# is the window in which the streaming task observes the shutdown marker and
# flushes the one event the client needs before the process goes away.
_APP_EXIT_TERMINAL_GRACE_SECONDS = 2.0


async def _await_open_stream_terminals(server: Any) -> None:
    """Let open ASGI tasks flush their terminal and final HTTP body frame."""

    pending = [task for task in server.server_state.tasks if not task.done()]
    if pending:
        await asyncio.wait(pending, timeout=_APP_EXIT_TERMINAL_GRACE_SECONDS)


async def _close_connections_after_terminals(server: Any) -> None:
    """Close every remaining connection once the terminals have been written.

    Uvicorn closes connections itself a few lines later, so this only has to
    make that close happen after the flush above rather than before it.
    """

    try:
        connections = list(server.server_state.connections)
    except Exception:  # pragma: no cover - uvicorn internals differ
        return
    for connection in connections:
        try:
            connection.shutdown()
        except Exception:  # pragma: no cover - a connection that is already gone
            continue
    await asyncio.sleep(0.05)


def _keep_litellm_drain_default() -> None:
    """Leave LiteLLM's own lifespan drain at its default bound.

    Nothing in this app sets the variable; a value the process inherited from
    its host must not shorten (or stretch) the drain behind this shutdown.
    """

    os.environ.pop(_LITELLM_DRAIN_TIMEOUT_ENV, None)


async def _retire_remaining_streams(server: Any) -> None:
    """Cancel whatever is still answering, and let it write its terminal.

    The drain gives every in-flight turn the whole window to finish on its own,
    so a stream that is producing keeps producing.  When the drain gives up,
    though, the process returns from ``serve`` and the event loop closes with
    those turns still suspended -- the socket dies mid-body, and the client
    reads a half-written SSE frame.  Cherry Studio reports that as ``Invalid
    response: the provider response could not be processed``; the user is told
    the model answered garbage when the router's own retirement cut the turn.

    Cancelling is how uvicorn ends tasks when its own graceful timeout expires,
    and a cancelled task whose turn has visible output writes the terminal that
    closes the answer (the wire wrappers turn this worker's own teardown into
    the retryable restart stop).  The window afterwards is the flush the client
    needs to read that frame before the loop goes away.
    """

    try:
        remaining = [
            task
            for task in list(server.server_state.tasks)
            if not task.done()
        ]
    except Exception:  # pragma: no cover - uvicorn internals differ
        return
    if not remaining:
        return
    # Stated on the host's own log, like the other background failures this
    # app writes: a retirement that had to cut a turn is exactly the event
    # nobody is watching when a client reports a broken answer.
    try:
        from ..core.oplog import note as _note

        _note("retiring this worker with %d turn(s) still open" % len(remaining))
    except Exception:  # pragma: no cover - logging must not stop a shutdown
        pass
    for task in remaining:
        try:
            task.cancel()
        except Exception:  # pragma: no cover - a task that is already gone
            continue
    deadline = time.monotonic() + _APP_EXIT_TERMINAL_GRACE_SECONDS
    while time.monotonic() < deadline:
        if all(task.done() for task in remaining):
            return
        await asyncio.sleep(0.02)


def _close_connections_without_a_request(server: Any) -> None:
    """Close every listened connection that is not mid-response.

    Uvicorn's shutdown marks each connection for closing and then waits for
    ``server_state.connections`` to empty.  A connection leaves that set only
    when its transport reports ``connection_lost``, and a keep-alive socket
    whose peer has gone away -- an editor, a probe, or the app's own panes
    after they let go -- can sit there for as long as the operating system
    keeps the socket, which is why a quit with nothing in flight still spent
    the whole drain budget on the last worker.

    A connection with no active request has nothing to drain, so its transport
    is closed outright: the response it would have carried is already sent, and
    the only thing left is the half-open socket.  A connection that *is*
    mid-response is left exactly as uvicorn left it, so an in-flight turn still
    finishes.  The force flag is what makes this observably different from a
    plain close for a transport that is already closing: without it the socket
    stays in the set until the peer cooperates.
    """

    try:
        connections = list(server.server_state.connections)
    except Exception:  # pragma: no cover - uvicorn internals differ
        return
    for connection in connections:
        # ``cycle`` is None before a request and after the response completed,
        # and ``response_complete`` is set once the bytes are out.  Either means
        # this socket holds no work for the drain to save.
        if getattr(connection, "cycle", None) is not None and not getattr(
            getattr(connection, "cycle", None), "response_complete", False
        ):
            continue
        transport = getattr(connection, "transport", None)
        if transport is None:
            continue
        try:
            transport.abort()
        except Exception:  # pragma: no cover - a transport that refuses to close
            continue


def _install_uvicorn_shutdown_marker_patch() -> None:
    """Record uvicorn's teardown so a stream it truncates is not read as upstream.

    Uvicorn stops accepting new connections, asks every connection to close, and
    then waits for the active responses up to ``timeout_graceful_shutdown``
    before it cancels their tasks.  This worker does not wait for them
    (``app_quit_grace_seconds`` is zero): the shutdown is marked first, each
    open stream is given the terminal-flush window to close its own turn as
    completed, and the connections are closed after that.  The bound uvicorn
    was started with is narrowed to that window for as long as this runs.
    """

    try:
        from uvicorn.server import Server
    except Exception:  # pragma: no cover - uvicorn is optional in tests
        return

    original_shutdown = getattr(Server, "shutdown", None)
    if original_shutdown is None:
        return
    if getattr(original_shutdown, _UVICORN_SHUTDOWN_PATCH_ATTR, False):
        return

    async def shutdown(self: Any, sockets: Any = None) -> None:
        original_wait = self._wait_tasks_to_complete
        had_instance_wait = "_wait_tasks_to_complete" in self.__dict__
        original_instance_wait = self.__dict__.get("_wait_tasks_to_complete")
        original_timeout = self.config.timeout_graceful_shutdown
        shutdown_marked = False
        _keep_litellm_drain_default()

        # Uvicorn's own shutdown closes every client connection before it gives
        # the in-flight work any grace at all, so a stream that is still
        # answering has already lost its socket by the time the wait below runs
        # -- which is why a quit with a turn streaming showed the client a bare
        # close.  The marker and the flush therefore have to happen first: an
        # open stream observes the marker, closes its own turn as completed
        # carrying the output that arrived, and only then is the connection
        # closed underneath it.
        if app_quit_grace_seconds() <= 0:
            _begin_proxy_shutdown()
            shutdown_marked = True
            await _await_open_stream_terminals(self)
            await _close_connections_after_terminals(self)

        async def wait_for_active_requests() -> None:
            nonlocal shutdown_marked
            # Uvicorn reaches this after it has marked every connection for
            # closing.
            _close_connections_without_a_request(self)
            # A turn still being written is not waited for: the app is being
            # replaced and both clients reconnect on their own.  Uvicorn's
            # graceful timeout is zero for this case, so it would cancel the
            # stream task the instant this returns and close the socket with no
            # terminal at all -- which is what the client renders as
            # ``upstream_route_failure``.  Marking the shutdown instead routes
            # the cut through the stream's own end-of-response path, so the
            # answer that did arrive is delivered and the client reconnects.
            if app_quit_grace_seconds() <= 0:
                return
            try:
                await original_wait()
            except asyncio.CancelledError:
                # Uvicorn cancels this waiter when its graceful timeout fires,
                # then cancels active ASGI tasks. Mark only that forced teardown
                # window; a real upstream failure during a healthy drain must
                # still be treated as an upstream failure.
                _begin_proxy_shutdown()
                shutdown_marked = True
                raise

        self._wait_tasks_to_complete = wait_for_active_requests
        # This is the worker's own shutdown, reached when the app is being
        # replaced.  Both clients the router serves reconnect on their own, so
        # the long drain a deliberate proxy replacement needs buys nothing here
        # and only postpones the replacement: a socket whose cycle has not
        # finished keeps the worker alive long past the point where anything
        # more can be written to it.  A turn cut by this bound is closed as a
        # completed response carrying the output that already arrived, so the
        # client keeps its partial answer rather than being shown an
        # interruption, and then reconnects for the rest.
        # ``asyncio.wait_for`` raises without running its coroutine when the
        # timeout is zero, so a zero here would disable this patch rather than
        # skip the wait.  Uvicorn also applies this value as the *outer* bound
        # on ``_wait_tasks_to_complete``: a bound shorter than the terminal
        # window inside would cancel the very tasks that window exists to let
        # finish, and the client would see the truncated socket this patch is
        # meant to prevent.  It therefore has to cover that window with room to
        # spare, and the real bound stays inside ``wait_for_active_requests``.
        self.config.timeout_graceful_shutdown = max(
            app_quit_grace_seconds(),
            _APP_EXIT_TERMINAL_GRACE_SECONDS + _MIN_SHUTDOWN_PATCH_GRACE_SECONDS,
        )
        try:
            await original_shutdown(self, sockets)
            if shutdown_marked:
                # The drain has given up on whatever is left: end those turns
                # here, with the frame each wire closes a turn with, instead of
                # letting the process exit truncate their bodies.
                await _retire_remaining_streams(self)
        finally:
            self.config.timeout_graceful_shutdown = original_timeout
            if had_instance_wait:
                self._wait_tasks_to_complete = original_instance_wait
            else:
                del self._wait_tasks_to_complete
            if shutdown_marked:
                _end_proxy_shutdown()

    setattr(shutdown, _UVICORN_SHUTDOWN_PATCH_ATTR, True)
    setattr(shutdown, "_original_shutdown", original_shutdown)
    Server.shutdown = shutdown  # type: ignore[method-assign]


def _install_websocket_frame_limit_patch() -> None:
    """Raise uvicorn's default WebSocket frame limit for Responses turns.

    Only the default value is replaced: an explicit ``ws_max_size`` passed by
    the operator still wins, and ``YOUNG_ROUTER_WEBSOCKET_MAX_FRAME_BYTES``
    tunes the raised default.  Safe to call repeatedly.  ``install_all`` runs it
    when ``litellm.proxy.proxy_server`` is imported, which the LiteLLM CLI does
    before it builds a ``uvicorn.Config``; the POSIX launcher (``macos_proxy``)
    never loads this module and passes ``ws_max_size`` itself.
    """

    try:
        import uvicorn
    except Exception:
        return

    config_cls = uvicorn.Config
    original_init = config_cls.__init__
    if getattr(original_init, _WEBSOCKET_FRAME_LIMIT_PATCH_ATTR, False):
        return

    try:
        default_ws_max_size = int(
            inspect.signature(original_init).parameters["ws_max_size"].default
        )
    except Exception:
        default_ws_max_size = 16 * 1024 * 1024

    def patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        if kwargs.get("ws_max_size", default_ws_max_size) == default_ws_max_size:
            kwargs["ws_max_size"] = _websocket_max_frame_bytes()
        original_init(self, *args, **kwargs)

    setattr(patched_init, _WEBSOCKET_FRAME_LIMIT_PATCH_ATTR, True)
    setattr(patched_init, "_original_config_init", original_init)
    setattr(patched_init, "_default_ws_max_size", default_ws_max_size)
    config_cls.__init__ = patched_init


_CODEX_COMPACTION_STREAM_START_TIMEOUT_SECONDS_ENV = (
    "YOUNG_ROUTER_CODEX_COMPACTION_START_TIMEOUT_SECONDS"
)
_CODEX_COMPACTION_STREAM_START_TIMEOUT_DEFAULT_SECONDS = 300.0
_CODEX_COMPACTION_CAPABILITY_TTL_SECONDS_ENV = (
    "YOUNG_ROUTER_CODEX_COMPACTION_CAPABILITY_TTL_SECONDS"
)
_CODEX_COMPACTION_CAPABILITY_DEFAULT_TTL_SECONDS = 1800.0
_CODEX_COMPACTION_CAPABILITY_PROBE_METADATA_KEY = (
    "young_router_codex_compaction_capability_probe"
)
_CODEX_COMPACTION_CAPABILITY_UNSUPPORTED_ATTR = (
    "codex_compaction_capability_unsupported"
)
_CODEX_COMPACTION_CAPABILITY_LOCK = threading.Lock()
_CODEX_COMPACTION_CAPABILITIES: dict[str, dict[str, Any]] = {}
_REQUEST_TIMEOUT_SECONDS_ENV = "YOUNG_ROUTER_REQUEST_TIMEOUT_SECONDS"
_REQUEST_TIMEOUT_DEFAULT_SECONDS = 7200.0
_IMAGE_GENERATION_TOOL_UNSUPPORTED_TTL_SECONDS_ENV = (
    "YOUNG_ROUTER_IMAGE_TOOL_UNSUPPORTED_TTL_SECONDS"
)
_IMAGE_GENERATION_TOOL_UNSUPPORTED_DEFAULT_TTL_SECONDS = 600.0
_IMAGE_GENERATION_TOOL_CAPABILITY_UNSUPPORTED_ATTR = (
    "image_generation_tool_capability_unsupported"
)
_IMAGE_GENERATION_TOOL_ALL_UNSUPPORTED_ATTR = (
    "image_generation_all_deployments_unsupported"
)
_IMAGE_GENERATION_TOOL_ALL_UNSUPPORTED_METADATA_KEY = (
    "image_generation_tool_all_deployments_unsupported"
)
_IMAGE_GENERATION_TOOL_UNSUPPORTED_METADATA_KEY = (
    "image_generation_tool_unsupported_deployment_ids"
)
_IMAGE_GENERATION_TOOL_UNSUPPORTED_LOCK = threading.Lock()
_IMAGE_GENERATION_TOOL_UNSUPPORTED: dict[str, dict[str, Any]] = {}
_WEB_SEARCH_TOOL_UNSUPPORTED_TTL_SECONDS_ENV = (
    "YOUNG_ROUTER_WEB_SEARCH_UNSUPPORTED_TTL_SECONDS"
)
_WEB_SEARCH_TOOL_UNSUPPORTED_DEFAULT_TTL_SECONDS = 600.0
_WEB_SEARCH_TOOL_CAPABILITY_UNSUPPORTED_ATTR = (
    "web_search_tool_capability_unsupported"
)
_WEB_SEARCH_TOOL_UNSUPPORTED_METADATA_KEY = (
    "web_search_tool_unsupported"
)
_WEB_SEARCH_TOOL_UNSUPPORTED_CACHE_HIT_KEY = (
    "web_search_tool_unsupported_cache_hit"
)
_WEB_SEARCH_TOOL_UNSUPPORTED_LOCK = threading.Lock()
_WEB_SEARCH_TOOL_UNSUPPORTED: dict[str, dict[str, Any]] = {}
_REASONING_PARAMETERS_COMPAT_TTL_SECONDS_ENV = (
    "YOUNG_ROUTER_REASONING_COMPAT_TTL_SECONDS"
)
_REASONING_PARAMETERS_COMPAT_DEFAULT_TTL_SECONDS = 1800.0
_REASONING_PARAMETERS_COMPAT_RETRY_METADATA_KEY = (
    "young_router_reasoning_parameters_compat_retry"
)
_REASONING_PARAMETERS_COMPAT_LOCK = threading.Lock()
_REASONING_PARAMETERS_COMPAT: dict[str, dict[str, Any]] = {}
_STREAM_ROUTE_EXHAUSTION_RETRY_AFTER_MAX_SECONDS = 60.0
_SAME_DEPLOYMENT_RETRIES_ENV = "YOUNG_ROUTER_SAME_DEPLOYMENT_RETRIES"
_SAME_DEPLOYMENT_RETRIES_DEFAULT = 0
_DEPLOYMENT_COOLDOWN_FAILURES_ENV = "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FAILURES"
# A head-race abandonment is its own kind of evidence: the route had no head
# after the hedge trigger, and the reader gave up.  One such turn is enough to
# skip it next time; the ordinary cooldown threshold stays for every other
# failure shape.  The value is a count, not a duration: the ordinary cooldown
# duration still applies.
_HEAD_HEDGE_ABANDONED_FAILURES_ENV = "YOUNG_ROUTER_HEAD_HEDGE_ABANDONED_FAILURES"
_HEAD_HEDGE_ABANDONED_FAILURES_DEFAULT = 1
_DEPLOYMENT_COOLDOWN_SECONDS_ENV = "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_SECONDS"
_DEPLOYMENT_COOLDOWN_ORDINARY_ENABLED_ENV = (
    "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_ORDINARY_ENABLED"
)
_DEPLOYMENT_COOLDOWN_COMPACTION_ENABLED_ENV = (
    "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_COMPACTION_ENABLED"
)
_DEPLOYMENT_COOLDOWN_DEFAULT_FAILURES = 2
_DEPLOYMENT_COOLDOWN_DEFAULT_SECONDS = 300.0
_DEPLOYMENT_COOLDOWN_ORDINARY_DEFAULT_ENABLED = True
_DEPLOYMENT_COOLDOWN_COMPACTION_DEFAULT_ENABLED = False
_PROTOCOL_FALLBACK_TTL_SECONDS_ENV = (
    "YOUNG_ROUTER_PROTOCOL_FALLBACK_TTL_SECONDS"
)
_PROTOCOL_FALLBACK_DEFAULT_TTL_SECONDS = 600.0
# A route that gates on the client that called it refuses every later request
# the same way, so that verdict is remembered for the route and the client's own
# marks are sent with the next attempts.  Ten minutes is the same window this
# app already gives a route-level capability verdict.
_CLIENT_FINGERPRINT_TTL_SECONDS_ENV = "YOUNG_ROUTER_CLIENT_FINGERPRINT_TTL_SECONDS"
_CLIENT_FINGERPRINT_TTL_SECONDS_DEFAULT = 600.0
_DEPLOYMENT_COOLDOWN_FAILURE_RECORDED_ATTR = (
    "_deployment_cooldown_failure_recorded"
)
_RECOVERY_MAX_SECONDS_ENV = "YOUNG_ROUTER_RECOVERY_MAX_SECONDS"
_RECOVERY_MAX_DEFAULT_SECONDS = 14400.0
_RECOVERY_INTERVAL_SECONDS_ENV = "YOUNG_ROUTER_RECOVERY_INTERVAL_SECONDS"
_RECOVERY_INTERVAL_DEFAULT_SECONDS = 5.0
_RECOVERY_POLICY_ERROR = "error"
_RECOVERY_POLICY_RECOVERY = "recovery"
_RECOVERY_POLICY_COOLDOWN = "recovery_cooldown"
_RECOVERY_POLICY_VALUES = {
    _RECOVERY_POLICY_ERROR,
    _RECOVERY_POLICY_RECOVERY,
    _RECOVERY_POLICY_COOLDOWN,
}
_RECOVERY_POLICY_BALANCE_ENV = "YOUNG_ROUTER_RECOVERY_POLICY_BALANCE"
_RECOVERY_POLICY_RATE_LIMIT_ENV = "YOUNG_ROUTER_RECOVERY_POLICY_RATE_LIMIT"
_RECOVERY_POLICY_SERVER_ENV = "YOUNG_ROUTER_RECOVERY_POLICY_SERVER"
# Its own key, not a reuse of the network policy: the network policy answers for
# a route that dropped a live body (keep it, another attempt may resume), while
# this one answers for a host that was never reached at all (park it, the next
# request must not pay it again).  One key for both would force the two
# opposite decisions to share a default.
_RECOVERY_POLICY_UNREACHABLE_ENV = "YOUNG_ROUTER_RECOVERY_POLICY_UNREACHABLE"
_RECOVERY_POLICY_NETWORK_ENV = "YOUNG_ROUTER_RECOVERY_POLICY_NETWORK"
_RECOVERY_POLICY_STREAM_START_TIMEOUT_ENV = (
    "YOUNG_ROUTER_RECOVERY_POLICY_STREAM_START_TIMEOUT"
)
_RECOVERY_POLICY_STREAM_IDLE_TIMEOUT_ENV = (
    "YOUNG_ROUTER_RECOVERY_POLICY_STREAM_IDLE_TIMEOUT"
)
_RECOVERY_POLICY_REQUEST_ERROR_ENV = "YOUNG_ROUTER_RECOVERY_POLICY_REQUEST_ERROR"
# A rate-limit answer that names its own reset far enough ahead is not the
# transient burst the ``recovery`` default exists for: the route cannot answer
# anything until that window closes, so retrying it first on every request only
# buys a failed round trip.  This horizon is where the two stop being the same
# event, and it is a runtime setting because "far enough" depends on how long
# the user is willing to keep a route parked.  A reset inside the horizon stays
# ``recovery`` and is retried.
_QUOTA_RESET_COOLDOWN_HORIZON_SECONDS_ENV = (
    "YOUNG_ROUTER_QUOTA_RESET_COOLDOWN_HORIZON_SECONDS"
)
_QUOTA_RESET_COOLDOWN_HORIZON_DEFAULT_SECONDS = 60.0
# Vocabulary for a 429 that states its own reset rather than only refusing the
# moment.  Each marker is paired with an absolute reset time or a stated wait in
# the same text; a message that only says "rate limit" never matches these and
# keeps its ``recovery`` policy.  Both shapes appear in the wild — a station
# states a wall-clock window ("will reset at 2030-01-02 03:04:05 utc+8") and a
# gateway states a wait ("quota resets in 30 minutes") — so both are listed.
_UPSTREAM_QUOTA_RESET_MARKERS = (
    "reset at",
    "resets at",
    "will reset at",
    "reset on",
    "resets on",
    "reset time",
    "reset in",
    "resets in",
    "will reset in",
    "quota resets",
    "usage resets",
    "usage will reset",
    "limit resets",
    "limit will reset",
    "available again at",
    "available again in",
    "try again at",
    "try again in",
    "retry at",
    "available after",
)
# Hosts that get browser-shaped headers before they are asked, rather than
# after refusing once.  The entry is a reserved example domain (the tests'
# fixture host): a public repository names no real station, so in practice
# every host that needs these headers is served by the retry that follows a
# Cloudflare browser-signature block (``_should_retry_with_browser_compatible_headers``).
_BROWSER_COMPATIBLE_HEADER_HOSTS = {"headers.example"}
_BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY = (
    "_browser_compatible_headers_retry"
)
_RESPONSES_IMAGE_INPUT_SUPPORT_KEY = "supports_responses_image_input"
_UPSTREAM_PROTOCOL_MODE_KEY = "upstream_protocol_mode"
_UPSTREAM_PROTOCOL_MODE_FALLBACK = "fallback"
_UPSTREAM_PROTOCOL_MODE_FIXED = "fixed"
_UPSTREAM_URL_SURFACE_KEY = "upstream_url_surface"
_UPSTREAM_URL_SURFACE_OPENAI_RESPONSES = "openai/responses"
_UPSTREAM_URL_SURFACE_OPENAI_CHAT = "openai/chat"
_UPSTREAM_URL_SURFACE_ANTHROPIC = "anthropic"
_UPSTREAM_URL_SURFACE_CHAT_BRIDGE_VALUES = {
    _UPSTREAM_URL_SURFACE_OPENAI_CHAT,
    _UPSTREAM_URL_SURFACE_ANTHROPIC,
}
_CURRENT_UPSTREAM_URL_SURFACE_KEY = "_young_router_upstream_url_surface"
# Set on a deployment-call request when a Codex history carrying encrypted
# reasoning is about to be replayed to a Chat-shaped surface.  The adapter
# rewrites ``input`` into ``messages``, so the evidence is recorded before that
# rewrite and read back when the answer is handed to the client.
_RESTORED_REASONING_REPLAY_KEY = "_young_router_restored_reasoning_replay"
_ATTEMPTED_UPSTREAM_URL_SURFACES_KEY = "_young_router_attempted_upstream_url_surfaces"
_UPSTREAM_URL_SURFACE_DEPLOYMENT_ID_KEY = (
    "_young_router_upstream_url_surface_deployment_id"
)
_SURFACE_TARGET_DEPLOYMENT_ID_KEY = "_young_router_surface_target_deployment_id"
_PROTOCOL_FALLBACK_FROM_SURFACE_KEY = (
    "_young_router_protocol_fallback_from_surface"
)
_PROTOCOL_FALLBACK_CLIENT_SURFACE_KEY = (
    "_young_router_protocol_fallback_client_surface"
)
_PROTOCOL_FALLBACK_CACHE_HIT_KEY = (
    "_young_router_protocol_fallback_cache_hit"
)
_PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY = (
    "_young_router_protocol_fallback_relax_tool_choice"
)
_PROTOCOL_FALLBACK_FAILURE_RECORDED_ATTR = (
    "_protocol_fallback_failure_recorded"
)
_PROTOCOL_FALLBACK_FAILURE_RECORDED_KEY = (
    "_young_router_protocol_fallback_failure_recorded"
)
# Router state that rides on a request so a retry can tell which deployment was
# already tried.  LiteLLM forwards request kwargs to a provider largely as-is,
# and the Anthropic adapter validates its payload and refuses unknown fields,
# so a key left here is not ignored -- it fails the call with
# "_young_router_upstream_url_surface: extra inputs are not permitted" or
# "litellm_params: extra inputs are not permitted".
# ``_excluded_deployment_ids`` and ``_target_order`` were removed by hand at a
# few call sites; these were not, so the fallback path that carries them also
# carried that failure.  Strip every internal key at the last hook before the
# provider, so no route can leak one and no future key has to be remembered.
#
# ``litellm_params`` belongs on this list even though it looks like a provider
# parameter: this proxy builds it as a routing container, and whatever the route
# actually needs from it -- ``api_base``, ``model`` -- is already copied onto the
# request on its own.  The Images path strips it for the same reason.
_INTERNAL_REQUEST_KEY_PREFIXES = (
    "_young_router_",
    "_target_order",
    "_excluded_deployment_ids",
    "litellm_params",
)


def _internal_request_keys(request_kwargs: Any) -> list:
    """The keys of *request_kwargs* that are this proxy's own bookkeeping."""

    if not isinstance(request_kwargs, dict):
        return []
    return [
        key
        for key in request_kwargs
        if isinstance(key, str) and key.startswith(_INTERNAL_REQUEST_KEY_PREFIXES)
    ]


def _without_internal_request_keys(request_kwargs: Any) -> Optional[dict]:
    """Return *request_kwargs* with this proxy's own keys removed.

    Returns ``None`` when there is nothing to remove, so a caller built around
    ``update_request`` can keep that contract: a step that changes nothing
    returns ``None``.  The caller's dict is never mutated.
    """

    keys = _internal_request_keys(request_kwargs)
    if not keys:
        return None
    stripped = dict(request_kwargs)
    for key in keys:
        stripped.pop(key, None)
    return stripped
_RESPONSES_CHAT_BRIDGE_PREEMPTIVE_METADATA_KEY = (
    "responses_chat_bridge_preemptive"
)
_RESPONSES_FUNCTION_TOOL_SCHEMA_RETRY_METADATA_KEY = (
    "responses_function_tool_schema_compat_retry"
)
# Every request the app makes on its own behalf, and every upstream call that
# has no client User-Agent to forward, presents the shared browser identity
# instead of an implementation fingerprint of its own.
_FALLBACK_BROWSER_USER_AGENT = _browser_identity.browser_user_agent()
_BROWSER_COMPATIBLE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}
_UPSTREAM_METADATA_FORWARD_FLAGS = (
    "forward_metadata_to_upstream",
    "pass_through_metadata",
    "supports_request_metadata",
)
_SUPPORTS_RESPONSES_HOSTED_TOOLS_KEY = "supports_responses_hosted_tools"
_SUPPORTS_RESPONSES_CLIENT_TOOLS_KEY = "supports_responses_client_tools"
_SUPPORTS_RESPONSES_FUNCTION_TOOLS_KEY = "supports_responses_function_tools"
_SUPPORTS_RESPONSES_WEB_SEARCH_KEY = "supports_responses_web_search"
_SUPPORTS_WEB_SEARCH_KEY = "supports_web_search"
_XHIGH_REASONING_EFFORT = "xhigh"
_CHAT_COMPAT_REASONING_EFFORT = "high"
_MAX_COMPAT_REASONING_EFFORT = "max"
_XHIGH_REASONING_COMPAT_RETRY_METADATA_KEY = (
    "xhigh_reasoning_compat_retry_attempted"
)
_GENERIC_HELPER_PATCH_ATTR = "_generic_deployment_failover_patch"
_CHAT_DISPATCH_BUDGET_PATCH_ATTR = "_young_router_chat_dispatch_budget_patch"
_ORDER_PEER_FAILOVER_PATCH_ATTR = "_order_peer_failover_patch"
_SELECTED_DEPLOYMENT_MARKER_PATCH_ATTR = "_selected_deployment_marker_patch"
_VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY = (
    "_young_router_verified_fallback_deployment_ids"
)
_SANITIZED_UPSTREAM_ROUTE_FAILURE_ATTR = "_sanitized_upstream_route_failure"
_SANITIZED_UPSTREAM_ROUTE_FAILURE_STATUS_CODE = 503
_SANITIZED_UPSTREAM_ROUTE_FAILURE_POLICY_ATTR = (
    "_sanitized_upstream_route_failure_recovery_policy"
)
# A sanitized stop is a *new* exception object, so the evidence that explained
# the original is gone unless it is copied.  The reason is what a reader sorts on
# (the request log writes it, the route trace names it), and the local marker is
# what keeps this proxy's own refusals -- a full concurrency pool, a rejected
# caller key -- from reading as an upstream answer the upstream never gave.
_SANITIZED_UPSTREAM_ROUTE_FAILURE_REASON_ATTR = (
    "_sanitized_upstream_route_failure_reason"
)
_SANITIZED_UPSTREAM_ROUTE_FAILURE_LOCAL_ATTR = (
    "_sanitized_upstream_route_failure_local"
)
# A stream that dies while this process is shutting down was not killed by the
# upstream.  ``uvicorn.Server.shutdown`` closes every accepted connection
# before it waits for the in-flight requests, so an event that was still being
# produced at that instant surfaces as a truncated response body whose nested
# cause reads like a network fault (``httpx.ReadError``, "peer closed
# connection", "not enough data to satisfy transfer length header").  Reading
# that as upstream evidence quarantines a healthy route and invites the client
# to retry a turn the user's own restart caused, so the teardown is recorded
# here and every classifier below consults it first.
#
# The flag belongs to the uvicorn ``Server`` class rather than to this module:
# that class is the one object the patch is installed on, so the wrapper that
# raises it and the classifier that reads it agree even when two module objects
# exist for this file (the interpreter-startup hook and a reloaded hook
# namespace are exactly that case).  A module global would let a stale wrapper
# write a counter no reader ever sees.
_PROXY_SHUTTING_DOWN_MARKER_ATTR = "_young_router_proxy_shutting_down"
_PROXY_SHUTDOWN_DEPTH_ATTR = "_young_router_shutdown_depth"
_PROXY_SHUTDOWN_LOCK_ATTR = "_young_router_shutdown_lock"
#: Per-event-loop wake-up for every open stream when this worker starts
#: retiring.  Waiting streams park on this event instead of discovering the
#: marker only when their next upstream read happens to fail, so each one can
#: write its terminal and finish the HTTP body before the process exits.
_PROXY_SHUTDOWN_EVENTS_ATTR = "_young_router_shutdown_events"
_PROXY_SHUTDOWN_SERVER_CLASS: Any = None


def _proxy_shutdown_owner() -> Any:
    """The uvicorn ``Server`` class the teardown flag lives on, or ``None``."""

    global _PROXY_SHUTDOWN_SERVER_CLASS
    owner = _PROXY_SHUTDOWN_SERVER_CLASS
    if owner is not None:
        return owner
    try:
        from uvicorn.server import Server
    except Exception:  # pragma: no cover - uvicorn is optional in tests
        return None
    _PROXY_SHUTDOWN_SERVER_CLASS = Server
    return Server


def _proxy_shutdown_lock(owner: Any) -> Any:
    lock = getattr(owner, _PROXY_SHUTDOWN_LOCK_ATTR, None)
    if lock is None:
        lock = threading.RLock()
        try:
            setattr(owner, _PROXY_SHUTDOWN_LOCK_ATTR, lock)
        except Exception:
            pass
    return lock


def _proxy_shutdown_in_progress() -> bool:
    """Whether this worker is tearing down and no longer listening."""

    owner = _proxy_shutdown_owner()
    if owner is None:
        return False
    return int(getattr(owner, _PROXY_SHUTDOWN_DEPTH_ATTR, 0) or 0) > 0


def _proxy_shutdown_events(owner: Any) -> "weakref.WeakKeyDictionary[Any, Any]":
    """The shutdown wake-up events kept per running event loop."""

    events = getattr(owner, _PROXY_SHUTDOWN_EVENTS_ATTR, None)
    if not isinstance(events, weakref.WeakKeyDictionary):
        events = weakref.WeakKeyDictionary()
        try:
            setattr(owner, _PROXY_SHUTDOWN_EVENTS_ATTR, events)
        except Exception:
            pass
    return events


def _proxy_shutdown_event() -> Optional[asyncio.Event]:
    """An event set as soon as this worker begins tearing down.

    A stream waiting on an upstream read has no natural reason to run while
    the worker drains, so the marker alone does not reach it: it only notices
    when the process cancels its task, by which point the HTTP body has
    already been cut in the middle of the stream.  Every event loop keeps one
    event on the uvicorn Server class (the same shared object the depth flag
    lives on), and the streaming wait wakes on it to close its turn normally.
    """

    owner = _proxy_shutdown_owner()
    if owner is None:  # pragma: no cover - the patch already requires uvicorn
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover - only awaited from a stream task
        return None
    with _proxy_shutdown_lock(owner):
        events = _proxy_shutdown_events(owner)
        event = events.get(loop)
        if event is None:
            event = asyncio.Event()
            try:
                events[loop] = event
            except Exception:
                return event
        if _proxy_shutdown_in_progress():
            event.set()
        return event


def _wake_proxy_shutdown_events(owner: Any, *, set_event: bool) -> None:
    try:
        events = getattr(owner, _PROXY_SHUTDOWN_EVENTS_ATTR, None)
        if not isinstance(events, weakref.WeakKeyDictionary):
            return
        for event in list(events.values()):
            try:
                if set_event:
                    event.set()
                else:
                    event.clear()
            except Exception:  # pragma: no cover - a loop that already closed
                pass
    except Exception:  # pragma: no cover - shutdown must not fail on wake-ups
        pass


def _begin_proxy_shutdown() -> None:
    owner = _proxy_shutdown_owner()
    if owner is None:  # pragma: no cover - the patch already requires uvicorn
        return
    with _proxy_shutdown_lock(owner):
        depth = int(getattr(owner, _PROXY_SHUTDOWN_DEPTH_ATTR, 0) or 0)
        try:
            setattr(owner, _PROXY_SHUTDOWN_DEPTH_ATTR, depth + 1)
        except Exception:
            pass
        _wake_proxy_shutdown_events(owner, set_event=True)


def _end_proxy_shutdown() -> None:
    owner = _proxy_shutdown_owner()
    if owner is None:  # pragma: no cover - the patch already requires uvicorn
        return
    with _proxy_shutdown_lock(owner):
        depth = int(getattr(owner, _PROXY_SHUTDOWN_DEPTH_ATTR, 0) or 0)
        next_depth = max(0, depth - 1)
        try:
            setattr(owner, _PROXY_SHUTDOWN_DEPTH_ATTR, next_depth)
        except Exception:
            pass
        if next_depth == 0:
            _wake_proxy_shutdown_events(owner, set_event=False)


def _mark_exception_as_local_shutdown(exception: Exception) -> None:
    """Stamp a failure that happened because this process is exiting.

    The marker also travels with the exception's cause chain, because the
    wrapper LiteLLM raises for a truncated stream and the transport error
    underneath it are classified separately.
    """

    pending = [exception]
    seen: set[int] = set()
    while pending:
        candidate = pending.pop()
        candidate_id = id(candidate)
        if candidate_id in seen:
            continue
        seen.add(candidate_id)
        try:
            setattr(candidate, _PROXY_SHUTTING_DOWN_MARKER_ATTR, True)
        except Exception:
            pass
        for attr in ("__cause__", "__context__", "original_exception"):
            nested = getattr(candidate, attr, None)
            if isinstance(nested, Exception) and id(nested) not in seen:
                pending.append(nested)


def _is_local_shutdown_exception(exception: Exception) -> bool:
    """Whether a failure is this worker's own teardown, not upstream evidence."""

    pending = [exception]
    seen: set[int] = set()
    while pending:
        candidate = pending.pop()
        candidate_id = id(candidate)
        if candidate_id in seen:
            continue
        seen.add(candidate_id)
        if bool(getattr(candidate, _PROXY_SHUTTING_DOWN_MARKER_ATTR, False)):
            return True
        for attr in ("__cause__", "__context__", "original_exception"):
            nested = getattr(candidate, attr, None)
            if isinstance(nested, Exception) and id(nested) not in seen:
                pending.append(nested)
    if _proxy_shutdown_in_progress():
        # The depth flag falls back to zero when the shutdown returns, but the
        # wrapper and the transport error under it are classified separately
        # and may be read after that.  Stamp the verdict while it is known.
        _mark_exception_as_local_shutdown(exception)
        return True
    return False


_ROUTE_FAILURE_POLICY_ATTR = "_young_router_route_failure_recovery_policy"
_TOOL_HISTORY_TERMINAL_ATTR = "_young_router_tool_history_terminal"
_SAME_DEPLOYMENT_RETRY_EXHAUSTED_ATTR = (
    "_young_router_same_deployment_retry_exhausted"
)
_ROUTING_CONSTRAINT_PATCH_ATTR = "_routing_constraint_patch"
_RESPONSES_COMPLETION_STREAM_PATCH_ATTR = "_responses_completion_stream_patch"
_RESPONSES_COMPLETION_STREAM_DEFAULT_DONE_PATCH_ATTR = (
    "_responses_completion_stream_default_done_patch"
)
_RESPONSES_COMPLETION_STREAM_COMPLETED_PATCH_ATTR = (
    "_responses_completion_stream_completed_patch"
)
#: The reasoning phase's own two patch points: LiteLLM decides to close the
#: thinking on a frame that carries no answer, and it delivers the frame that
#: closed it while no thinking item is open any more.
_RESPONSES_COMPLETION_STREAM_REASONING_END_PATCH_ATTR = (
    "_responses_completion_stream_reasoning_end_patch"
)
_RESPONSES_COMPLETION_STREAM_TRANSFORM_PATCH_ATTR = (
    "_responses_completion_stream_transform_patch"
)
_RESPONSES_TOOL_SEARCH_BRIDGE_PATCH_ATTR = "_responses_tool_search_bridge_patch"
# The chat-bridge input pass that keeps a thinking upstream's replay contract.
_RESPONSES_CHAT_BRIDGE_REASONING_PATCH_ATTR = (
    "_responses_chat_bridge_reasoning_replay_patch"
)
_RESPONSES_TOOL_ADAPTER_METADATA_KEY = (
    "responses_tool_adapter_attempted"
)
_RESPONSES_TOOL_ADAPTER_PREEMPTIVE_METADATA_KEY = (
    "responses_tool_adapter_preemptive"
)
_RESPONSES_TOOL_ADAPTER_FALLBACK_REASON_KEY = (
    "responses_tool_adapter_fallback_reason"
)
_RESPONSES_CONTEXT_TRUNCATION_FALLBACK_METADATA_KEY = (
    "responses_context_truncation_fallback_attempted"
)
_RESPONSES_NATIVE_CLIENT_TOOL_PASSTHROUGH_METADATA_KEY = (
    "responses_native_client_tool_passthrough"
)
_TOOL_SEARCH_BRIDGE_FUNCTION_NAME = "tool_search"
_RESPONSES_BRIDGE_NAMESPACE_KEY = "x-young-router-responses-namespace"
_RESPONSES_BRIDGE_CUSTOM_TOOL_KEY = "x-young-router-responses-custom-tool"
_HOSTED_WEB_SEARCH_UNSUPPORTED_BRIDGE_KEY = (
    "hosted_web_search_unsupported_bridge"
)
_HOSTED_TOOL_UNSUPPORTED_MESSAGE_KEY = "hosted_tool_unsupported_message"
_HOSTED_WEB_SEARCH_UNSUPPORTED_MESSAGE = (
    "web_search is unavailable for this route."
)
# The router runs no computer-use executor of its own.  A hosted ``computer``
# tool is only ever served by an upstream that supports it natively, so the
# client is told the truth instead of silently receiving an answer without
# computer use.
_HOSTED_COMPUTER_UNSUPPORTED_MESSAGE = (
    "hosted computer use is unavailable for this route."
)
_ROUTE_TRACE_PREVIEW_CHARS_ENV = "YOUNG_ROUTER_ROUTE_TRACE_PREVIEW_CHARS"
_ROUTE_TRACE_PREVIEW_DEFAULT_CHARS = 2000
_ROUTE_TRACE_PREVIEW_MAX_CHARS = 2000
_ROUTE_TRACE_LIST_SCAN_ITEMS = 40
# The one identifier that is stable for every attempt of one client turn: this
# proxy's own attempt marker, or the trace id LiteLLM stamps on the request.
# The attempt lease is keyed by the turn and the deployment, so the fallbacks
# of one turn take one slot rather than one slot per hop.
_ATTEMPT_LEASE_ID_KEY = "_young_router_attempt_lease_id"
_REQUEST_TURN_IDENTIFIER_KEYS = (
    "_young_router_attempt_lease_id",
    "litellm_trace_id",
    "litellm_call_id",
)
_DSH_VISION_ROUTER_CONFIG_ENV = "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"
_INTERNAL_CONTEXT_PREFIXES = (
    "another language model started to solve this problem",
    "<codex_internal_context",
    "<environment_context>",
    "<permissions instructions>",
    "<app-context>",
    "<collaboration_mode>",
    "<skills_instructions>",
    "<plugins_instructions>",
    "<skill>",
    "<subagent_notification>",
)
_SESSION_ID_KEY_FRAGMENTS = (
    "session_id",
    "thread_id",
    "conversation_id",
    "chat_id",
)
_SESSION_NAME_KEY_FRAGMENTS = (
    "session_name",
    "session_title",
    "thread_name",
    "thread_title",
    "conversation_name",
    "conversation_title",
    "chat_name",
    "chat_title",
)
_ROUTE_TRACE_LOGGER = logging.getLogger("young_router.route_trace")
_CURRENT_SELECTED_DEPLOYMENT = contextvars.ContextVar(
    "current_selected_deployment",
    default=None,
)
# Wall clock of the attempt in flight.  Set where a deployment becomes the one
# being called, read when its failure is classified, so the classification can
# weigh how long the route took to refuse instead of only what it said.
_CURRENT_ATTEMPT_STARTED_AT = contextvars.ContextVar(
    "current_attempt_started_at",
    default=None,
)
# Key on the selected-deployment box that names the turn a head hedge is
# dispatching for.  The hedge is the turn's second *route*, so the deployment
# its dispatch selects must be reserved for the turn until that dispatch
# settles; the box carries the identifiers because the selection hook sees the
# deployment and nothing else of the turn.  See
# ``streaming._LIVE_HEAD_HEDGE_ROUTES``.
_HEAD_HEDGE_TURN_NAMES_KEY = "head_hedge_turn_names"
_CURRENT_SELECTED_DEPLOYMENT_BOX = contextvars.ContextVar(
    "current_selected_deployment_box",
    default=None,
)
# The primary's log identity while the hedge dispatches, or an empty dict if
# its row is not known. The payload also carries
# ``_HEAD_HEDGE_METADATA_KEY``, but that marker is the router's to re-shape and
# on 2026-11-20 it did not reach the inner layers: one heavy Codex replay asked
# three siblings inside four seconds (each a full prefill), and each losing
# attempt left a request-log row saying 发送中.  A dispatch that runs inside a
# hedge is a hedge's child whatever shape its kwargs arrive in, so the guard is
# kept here as well as in the metadata.
_CURRENT_HEAD_HEDGE_ATTEMPT: contextvars.ContextVar[Optional[dict[str, str]]] = contextvars.ContextVar(
    "current_head_hedge_attempt",
    default=None,
)
_CURRENT_EXCLUDED_DEPLOYMENT_IDS = contextvars.ContextVar(
    "current_excluded_deployment_ids",
    default=None,
)
_CURRENT_VERIFIED_FALLBACK_DEPLOYMENT_IDS = contextvars.ContextVar(
    "current_verified_fallback_deployment_ids",
    default=None,
)
_CURRENT_ROUTING_REQUEST_KWARGS = contextvars.ContextVar(
    "current_routing_request_kwargs",
    default=None,
)
_CURRENT_SURFACE_TARGET_DEPLOYMENT_ID = contextvars.ContextVar(
    "current_surface_target_deployment_id",
    default=None,
)
_OMIT_RESPONSE_VALUE = object()
_DEPLOYMENT_COOLDOWN_LOCK = threading.Lock()
_DEPLOYMENT_COOLDOWNS: dict[str, dict[str, Any]] = {}
_SESSION_DEPLOYMENT_AFFINITY_LOCK = threading.Lock()
_SESSION_DEPLOYMENT_AFFINITY: dict[str, dict[str, Any]] = {}
_PROTOCOL_FALLBACK_LOCK = threading.Lock()
_PROTOCOL_FALLBACKS: dict[str, dict[str, Any]] = {}


def _exception_text(exception: Exception) -> str:
    """Flatten an exception and its nested detail into one lowercase text."""

    parts = [str(exception)]
    for attr in ("message", "body", "litellm_debug_info"):
        value = getattr(exception, attr, None)
        if value is not None:
            parts.append(str(value))
    response = getattr(exception, "response", None)
    response_text = getattr(response, "text", None)
    if isinstance(response_text, str):
        parts.append(response_text)
    return "\n".join(parts).lower()


def _value_has_encrypted_content(value: Any) -> bool:
    """Report whether a request value carries signed (encrypted) history."""

    if isinstance(value, dict):
        encrypted_content = value.get("encrypted_content")
        if isinstance(encrypted_content, str) and encrypted_content:
            return True
        return any(_value_has_encrypted_content(child) for child in value.values())
    if isinstance(value, list):
        return any(_value_has_encrypted_content(child) for child in value)
    return False


def _int_or_zero(value: Any) -> int:
    converted = _int_or_none(value)
    return converted if converted is not None else 0


def _object_get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _responses_usage_for_codex(
    usage: Any,
    *,
    input_token_upper_bound: Optional[int] = None,
    input_token_floor: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    if usage is None:
        return None
    input_tokens = _int_or_none(_object_get(usage, "input_tokens"))
    if input_tokens is None:
        input_tokens = _int_or_zero(_object_get(usage, "prompt_tokens"))
    output_tokens = _int_or_none(_object_get(usage, "output_tokens"))
    if output_tokens is None:
        output_tokens = _int_or_zero(_object_get(usage, "completion_tokens"))
    total_tokens = _int_or_none(_object_get(usage, "total_tokens"))
    if total_tokens is None:
        total_tokens = input_tokens + output_tokens

    input_details = _object_get(usage, "input_tokens_details")
    prompt_details = _object_get(usage, "prompt_tokens_details")
    if input_details is None:
        input_details = prompt_details
    output_details = _object_get(usage, "output_tokens_details")
    if output_details is None:
        output_details = _object_get(usage, "completion_tokens_details")

    # Every shape of "the prefix was reused" this app forwards, largest first.
    # A relay reports the same fact several ways at once and zeroes the ones it
    # does not mean: the DeepSeek route answers ``prompt_tokens_details
    # .cached_tokens: 29824`` *together with* ``cache_read_input_tokens: 0``,
    # and LiteLLM's own Anthropic mapping lets that zero overwrite the real
    # count, so the number Codex reads was 0 on a thread the upstream had
    # reused.  That zero is not harmless: Codex's turn meter and its compaction
    # both read it.  Taking the maximum is safe because every one of these keys
    # counts the same thing -- input tokens served from cache -- so a larger
    # value can only be a more complete report, never a different quantity.
    cached_tokens = max(
        _int_or_zero(_object_get(input_details, "cached_tokens")),
        _int_or_zero(_object_get(prompt_details, "cached_tokens")),
        _int_or_zero(_object_get(prompt_details, "cache_read_tokens")),
        _int_or_zero(_object_get(prompt_details, "cache_hit_tokens")),
        _int_or_zero(_object_get(usage, "cached_tokens")),
        _int_or_zero(_object_get(usage, "prompt_cache_hit_tokens")),
        _int_or_zero(_object_get(usage, "cache_read_input_tokens")),
    )
    # The same block carries the cache a turn *wrote*, and it is dropped here when
    # the two surfaces disagree.  This function rebuilds ``input_tokens_details``
    # for every streamed ``response.completed``, and the Anthropic routes had just
    # started writing 5-minute caches; a streamed turn that paid 1.25x for the
    # write reported no write at all (measured on the live gateway 2026-11-05:
    # non-streaming ``cache_write_tokens: 8216``, the same turn streamed -- with
    # no entry), while the non-streaming shape LiteLLM builds keeps it.  Reading
    # every spelling the providers use, as the cache-read count above does.
    cache_write_tokens = max(
        _int_or_zero(_object_get(input_details, "cache_write_tokens")),
        _int_or_zero(_object_get(input_details, "cache_creation_tokens")),
        _int_or_zero(_object_get(prompt_details, "cache_write_tokens")),
        _int_or_zero(_object_get(prompt_details, "cache_creation_tokens")),
        _int_or_zero(_object_get(usage, "cache_creation_input_tokens")),
        _int_or_zero(_object_get(usage, "cache_write_tokens")),
    )
    # The relays these models are served from count their own way, and a count
    # that is too low is not harmless: Codex shows it as context used and
    # compacts against it, so an undercounted thread runs until the router
    # refuses it.  The proxy already counted this exact request (the same count
    # the pre-call check compares to the window), so the floor is the client
    # seeing the truth rather than whatever the upstream felt like reporting.
    #
    # Raising the total alone invents a miss.  The client reads the uncached
    # remainder as ``input_tokens - cached_tokens``, so a floor applied to the
    # total while the cached count keeps the upstream's value turns the whole
    # difference into "tokens billed again".  Measured on a live Pi thread that
    # replayed three screenshots every turn: from 16:49:12 the reported total
    # sat a steady ~23k above what the upstream billed while ``cache_read``
    # kept climbing 180k -> 193k, so the client showed a 23k re-bill on every
    # turn of a thread whose prefix never changed.  Those tokens really were in
    # the request; the cache did not lose them, and the two numbers have to
    # grow together or the pair stops describing one request.
    floor_tokens = _int_or_none(input_token_floor)
    if floor_tokens is not None and floor_tokens > input_tokens:
        raised = floor_tokens - input_tokens
        input_tokens = floor_tokens
        # The prefix the upstream served is still served: the floor corrects
        # the size of the request, not which part of it was cached.
        cached_tokens += raised
        total_tokens = input_tokens + output_tokens
    bounded_input_tokens = _int_or_none(input_token_upper_bound)
    if bounded_input_tokens is not None and bounded_input_tokens >= 0:
        if input_tokens > bounded_input_tokens:
            input_tokens = bounded_input_tokens
            cached_tokens = min(cached_tokens, input_tokens)
            total_tokens = input_tokens + output_tokens

    cached_tokens = min(cached_tokens, input_tokens)
    cache_write_tokens = min(cache_write_tokens, input_tokens)

    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {
            "cached_tokens": cached_tokens,
            "cache_write_tokens": cache_write_tokens,
        },
        "output_tokens": output_tokens,
        "output_tokens_details": {
            "reasoning_tokens": _int_or_zero(_object_get(output_details, "reasoning_tokens")),
        },
        "total_tokens": total_tokens,
    }


def _normalize_response_completed_event_usage(
    event: Any,
    *,
    input_token_upper_bound: Optional[int] = None,
) -> Any:
    response = _object_get(event, "response")
    usage = _object_get(response, "usage")
    from . import context_window as _context_window_module

    normalized_usage = _responses_usage_for_codex(
        usage,
        input_token_upper_bound=input_token_upper_bound,
        input_token_floor=_context_window_module.measured_input_tokens(),
    )
    if normalized_usage is None:
        return event
    if isinstance(response, dict):
        response["usage"] = normalized_usage
    elif response is not None:
        try:
            setattr(response, "usage", normalized_usage)
        except Exception:
            pass
    return event


class _JSONStreamEvent(dict):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        _normalize_response_completed_event_usage(self)

    def __str__(self) -> str:
        return json.dumps(self, ensure_ascii=False)


class _RouteRecoveryStreamResponse:
    def __init__(self, request_data: dict, exception: Exception) -> None:
        self.request_data = request_data
        self.exception = exception
        self._iterator: Optional[AsyncIterator[Any]] = None

    def __aiter__(self) -> AsyncIterator[Any]:
        return self

    async def __anext__(self) -> Any:
        # Messages detects AsyncIterator before choosing its SSE response.
        # An AsyncIterable alone falls through to FastAPI's JSON encoder.
        if self._iterator is None:
            from . import streaming as streaming_module

            self._iterator = streaming_module._stream_route_recovery_poll(
                self.request_data, self.exception
            ).__aiter__()
        return await self._iterator.__anext__()

    async def aclose(self) -> None:
        if self._iterator is not None:
            await self._iterator.aclose()


class _TerminalFailedResponsesStreamResponse:
    def __init__(self, request_data: dict, exception: Exception) -> None:
        self.request_data = request_data
        self.exception = exception
        # Keep this marker across module reload boundaries.  The stream hook
        # must pass this already-terminal response through once; treating its
        # synthetic `response.failed` event as a fresh incomplete upstream
        # stream starts the same full-history fallback again.
        self._young_router_terminal_failed_stream = True

    async def __aiter__(self) -> AsyncIterator[Any]:
        from . import streaming as streaming_module

        yield streaming_module._synthesized_failed_response_event(self.request_data, self.exception)


_UPSTREAM_BALANCE_ERROR_MARKERS = (
    "insufficient_balance",
    "insufficient account balance",
    "insufficient balance",
    "account balance is insufficient",
    "not enough credits",
    "insufficient credits",
    "credit balance",
    "out of credits",
    "quota exceeded",
    "insufficient_quota",
    "insufficient_user_quota",
    "insufficient quota",
    "额度不足",
    "余额不足",
    # A station that states the failed pre-deduction and the remaining credit
    # ("预扣费额度失败, 用户剩余额度: ...") never says "额度不足", so its
    # out-of-credit route stayed classified as a request error and was never
    # cooled down: every request kept selecting it first and the group had no
    # candidate left when the fallback route was unavailable.
    "预扣费额度失败",
    "扣费额度失败",
    "用户剩余额度",
    "剩余额度不足",
    "无可用额度",
    "额度已用完",
)
_UPSTREAM_TEMPORARY_ERROR_MARKERS = (
    "high demand",
    "temporarily unavailable",
    "temporary unavailable",
    "overloaded",
    "selected model is at capacity",
    "model is at capacity",
    "server is at capacity",
    "service is at capacity",
    "capacity reached",
    "concurrency limit",
    "rate limit",
    "retry later",
    "try again later",
    "too many requests",
)
_UPSTREAM_HTML_BAD_REQUEST_MARKERS = (
    "<html",
    "400 bad request",
    "nginx",
)
# A gateway that refuses an over-large request body with HTTP 400 states the
# verdict in prose instead of the 413 status.  These are the sentences that say
# "these bytes cannot fit through me", as opposed to a context-window refusal
# that names a token count.  Chinese gates report it as 内容过长 ("the content is
# too long"), which reaches the trace as that exact phrase.
_REQUEST_BODY_SIZE_REJECTION_MARKERS = (
    "内容过长",
    "请求体过大",
    "请求过大",
    "报文过长",
    "内容过大",
    "request body too large",
    "request body is too large",
    "request entity too large",
    "payload too large",
    "body too large",
    "body is too large",
    "content too long",
    "content is too long",
    "request too large",
)
_LITELLM_MODEL_GROUP_FALLBACK_EXHAUSTED_MARKERS = (
    "received model group=",
    "available model group fallbacks=none",
)
# Relay-capacity rejections: the relay itself is reachable but its pool of
# upstream channels for the requested model is temporarily exhausted.  The
# failure must be attributed to the relay, not to the model named in the
# request.
_UPSTREAM_RELAY_CAPACITY_MARKERS = (
    "暂无可用渠道",
    "no available channel",
    "no channels available",
    "channel exhausted",
    "channels exhausted",
    "all channels are busy",
    "all available accounts exhausted",
    "all accounts exhausted",
    "no available accounts",
)
# An upstream that answers "this account is restricted" is refusing the
# account that pays for the route, not the bytes in the request.  Observed as a
# plain HTTP 400 (`账号存在异常行为，已被限制使用`, "abnormal account behavior, use
# restricted") relayed by a local worker: read as the request's own verdict it
# was terminal, so no route was cooled, every retry selected the same dead
# account first, and a turn ended on the unclassified-stop sentence while a
# sibling route was answering the same request.  The wording, not the status, is
# the evidence that a replay would be refused the same way.
# A local adapter wraps its own upstream refusal into an HTTP 400 that carries
# the upstream's status in prose ("请求被上游拒绝（http 401）", an APISIX
# "401 Authorization Required" page, or an OpenAI "invalid_api_key").  The
# route's credential, not the request, is what the upstream rejected, so this
# is parked like an account restriction and the turn advances to a sibling.
# Read only status/credential words: a 400 about parameters must stay the
# request's own verdict, and the station's channel envelope below is a
# different fact.
_UPSTREAM_SESSION_REJECTED_ERROR_MARKERS = (
    "http 401",
    "http 403",
    "401 authorization required",
    "403 forbidden",
    "invalid_api_key",
    "invalid api key",
)
# An upstream can refuse with a status that reads like a credential answer
# while its own body says the *model* is queued.  One gateway answers
# ``http 403`` with ``{"message":"{\"isqueued\":true,
# \"modelkey\":\"hmodel\",\"queuecount\":9031,\"retryafterseconds\":30,
# \"serviceavailable\":true}"}``: the account is fine, the model is behind a
# 9000-deep queue, and the upstream itself states when to come back.  Read by
# the 403 marker *below* this was a rejected session -- the route was parked as
# a logged-out account and every row of the turn said 上游会话被拒绝 while the
# client was only waiting (live 2026-11-25, Codex thread 01a211fa).
#
# The body arrives re-escaped inside LiteLLM's own exception sentence, so a
# marker spelled with quotes would never match; the key names survive.  The flag
# plus one field that only this envelope carries is a queue answer, never a
# credential refusal.
_UPSTREAM_QUEUE_WAIT_FLAG_MARKERS = ("isqueued",)
_UPSTREAM_QUEUE_WAIT_DETAIL_MARKERS = (
    "retryafterseconds",
    "queuecount",
    "queuetype",
)
# A spelling that states the queue on its own: this proxy's own worker
# sentence, which is what a retried envelope looks like once it has no body
# left.
_UPSTREAM_QUEUE_WAIT_EXPLICIT_MARKERS = (
    "upstream queued",
)
# The wait the same envelope states, in the spellings the upstream and the local
# adapters write it: ``retryAfterSeconds`` / ``retry_after_seconds`` in the body,
# ``retry-after: 30`` on a header, or the ``retry after 30 seconds`` sentence a
# relay writes in prose.
_UPSTREAM_QUEUE_WAIT_SECONDS_PATTERN = re.compile(
    r"retry[_\-\s]?after(?:[_\-\s]?seconds)?\\*\"?\s*[:=]?\s*\\*\"?(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
# The station's own envelope answers for the *channel* behind the route, not
# for this route's key: New API / sub2api spell it as
# ``{"type":"upstream_error","message":"Upstream access forbidden, please
# contact administrator"}`` ("Upstream authentication failed" is the same
# refusal), delivered mid-stream as an SSE ``error`` frame after the route has
# already generated.  The route's key was accepted -- the station picked a
# channel behind it that refused -- so a later attempt can reach a different
# channel.  Read as our credential this parked the only deployment of a
# single-route group, and every client retry then answered "no deployments
# available" without contacting an upstream at all (live 2026-11-12).
_UPSTREAM_CHANNEL_REFUSED_ERROR_MARKERS = (
    "upstream access forbidden",
    "upstream authentication failed",
)
# Some callers reach this proxy with a key that is not the configured master
# key, and LiteLLM answers that itself: the key is looked up as a virtual key,
# needs the database, and the auth handler rejects the call with a 400 whose
# type is ``no_db_connection``.  Nothing upstream was contacted, so this is not
# an upstream error however the status reads -- the log line and the tray both
# called it one until the type, not the status, named the branch.  Matched on
# LiteLLM's own ``ProxyErrorTypes`` values, never on the sentence: the same
# wording is also the answer a *provider* with a database problem gives, and
# that one is a route failure.
_LOCAL_GATEWAY_AUTH_REJECTION_TYPES = (
    "no_db_connection",
    "token_not_found_in_db",
    "expired_key",
    "auth_error",
    "key_model_access_denied",
    "team_model_access_denied",
    "user_model_access_denied",
    "org_model_access_denied",
    "project_model_access_denied",
    "agent_model_access_denied",
)


# A station can carry a model in its catalogue without having a price for it
# and then refuse every request for that model with a plain HTTP 400.  New API
# spells it in ``relay/helper/price.go``: the admin caller reads ``模型 <id> 的价格
# 未配置`` / ``Model <id> price not configured``, everyone else reads ``模型 <id>
# 的价格尚未由管理员配置，暂时无法使用`` / ``Model <id> has not been priced by the
# administrator yet``.  The refusal belongs to the *route's* own price table,
# not to the bytes: a sibling deployment of the same group answers the identical
# request, and this one answers nothing until an administrator prices the model.
# Read as the request's own verdict it ended the turn on the first route (and
# never parked it), so every turn paid the same refused round trip while a
# sibling could have answered.  The wording, not the status, is the evidence.
_UPSTREAM_MODEL_UNPRICED_ERROR_MARKERS = (
    "has not been priced by the administrator",
    "price not configured",
    "价格尚未由管理员配置",
    "的价格未配置",
)
_UPSTREAM_ACCOUNT_RESTRICTED_ERROR_MARKERS = (
    "账号存在异常行为",
    "账户存在异常行为",
    "账号已被限制",
    "账号被限制使用",
    "账户已被限制",
    "account has been restricted",
    "account is restricted",
    "account has been suspended",
    "account is suspended",
    "account has been banned",
    "account is banned",
    "account is disabled",
)
# A route that validates the replayed tool history more strictly than its peers
# refuses a conversation that was cut between a tool call and its output with
# `工具记录不完整，请新建任务` ("tool records incomplete, create a new task").
# Observed after a turn was interrupted mid-tool: the router ended the whole
# turn on that route with the unclassified-stop sentence, so the client retried
# the same history against the same route.  The refusal belongs to that route's
# tolerance of the replay -- a peer may accept it -- and the one action that
# changes it is starting a new task.
# A relay's channel answered with its own client being too old for the model chart
# it was asked to serve: ``Claude Code 2.1.63 does not support this model;
# version 2.1.280 or newer is required``.  The refusal is about the *route's*
# bundled client, never about this conversation: the same bytes answered on a
# sibling route of the same group (verified against the same station), and the
# route that said this kept being selected first because the status is a plain
# 400, which every status-only reading classified as the request's own verdict.
# Read the version sentence, not the status, and not the model name -- a real
# "model not supported" 400 is a different refusal with its own meaning.
_UPSTREAM_CLIENT_VERSION_REJECTION_MARKERS = (
    "or newer is required",
    "version is required",
    "update the claude desktop app",
    "update your claude",
    "client version is too old",
    "client is out of date",
)
# The same refusal states which client is stale and the version it needs, so a
# trace can name the cause instead of a bare 400.  Only the pairs below are
# recognised, because a version sentence without a client name says nothing
# about whose version is the problem.
_UPSTREAM_CLIENT_VERSION_REJECTION_PATTERN = (
    r"\b(?:claude code|claude-code|claude cli|claude desktop|codex)\b"
    r"[^\n]{0,80}\b(?:does not support|doesn't support|is too old|not supported)"
)
_UPSTREAM_TOOL_HISTORY_REJECTION_MARKERS = (
    "工具记录不完整",
    "工具调用记录不完整",
    "工具记录缺失",
    "tool records are incomplete",
    "tool call history is incomplete",
    "incomplete tool call history",
    # Tken states the same verdict in English; the words are what makes the
    # cause recognisable, the status (400) alone reads as the request's fault.
    "tool calls and tool results do not match",
    "tool_calls and tool_results do not match",
    # The pairing invariant, stated by each wire in its own vocabulary.  These
    # are the sentences a thread whose turn was cut actually receives, and
    # without them the refusal reached the reader as an unclassified stop that
    # invited the same broken history to be sent again.
    "orphaned tool_result",
    "orphaned tool_use",
    "unexpected `tool_use_id` found in `tool_result`",
    "unexpected tool_use_id found in tool_result",
    "each `tool_use` block must have a corresponding `tool_result` block",
    "each `tool_result` block must have a corresponding `tool_use` block",
    "no tool call found for function call output",
    "no tool output found for tool call",
    "no tool output found for function call",
    "no tool result found for tool call",
    "no tool result found for function call",
    "tool_use ids were found without tool_result blocks",
    "tool_result blocks were found without tool_use blocks",
    "duplicate tool_use id",
)
# A provider validator refusing a field it was sent by name.  This proxy builds
# several containers on purpose -- ``extra_body`` carries the Responses-only
# passthrough, ``litellm_params`` is a routing container, and
# ``_young_router_*`` keys are its own bookkeeping -- and every one of them is
# illegal input on a wire that validates its payload.  The refusal names the
# field, so the cause is readable and must not arrive as an unexplained stop.
_UPSTREAM_FIELD_REJECTION_MARKERS = (
    "extra inputs are not permitted",
    "extra_forbidden",
    "unexpected keyword",
    "unexpected argument",
    "unexpected field",
    "unknown field",
    "unrecognized field",
    "additional properties are not allowed",
    "additional_properties_not_allowed",
    "not permitted",
)
# One name carried by two tools.  Anthropic serves client functions and server
# tools from a single namespace, and LiteLLM names the tool it derives from
# ``web_search_options`` ``web_search`` -- so a bridge that also forwards a
# caller function of that name sends the name twice and the route refuses the
# whole body.  That refusal is a payload defect no resend changes; it is not a
# verdict on the conversation and not an unnameable stop.
_UPSTREAM_DUPLICATE_TOOL_NAME_MARKERS = (
    "tool names must be unique",
    "duplicate tool name",
)
# A deferred tool whose hosted ``tool_search`` declaration the compatibility
# bridge rewrote (or dropped).  ``defer_loading`` only means something next to
# ``{"type": "tool_search"}``, and a strict Responses validator says so itself:
# ``Invalid Value: 'tools.defer_loading'. Deferred tools require
# tools.tool_search.``  It names a field this side wrote -- the adapter rebuilt
# the whole tool list -- so the refusal is a payload-compatibility defect no
# resend changes, not an unexplained stop.  Measured live 2026-11-19 on
# ``gpt-6.2-astra``: a function *named* ``tool_search`` does not satisfy the
# check; only the hosted declaration does.
_UPSTREAM_DEFERRED_TOOL_LAYOUT_MARKERS = (
    "deferred tools require",
    "tools.defer_loading",
    "tools.tool_search",
)
_UPSTREAM_TEMPORARY_ERROR_CLASS_NAMES = {
    "APIConnectionError",
    "APIError",
    "APITimeoutError",
    "InternalServerError",
    "ServiceUnavailableError",
    "Timeout",
    "TimeoutError",
}
# A response body that ends mid-chunk is an upstream that closed the connection
# while it was still writing, and the transport reports it as a *read* error --
# never as a connectivity failure, because the connection was already
# established.  LiteLLM's aiohttp transport maps ``aiohttp.ClientPayloadError``
# onto ``httpx.ReadError`` (``litellm/llms/custom_httpx/aiohttp_transport.py``),
# and the text it carries is the truncated-body sentence below.  None of the
# connectivity markers match that text and no status code is attached, so
# without this check the failure reached the terminal branch as an unclassified
# stop: ``recovery_policy`` stayed ``error``, the route was never cooled down,
# and the next request selected the same upstream that had just cut a turn.
#
# A body that ends without the length its own headers promised is one family,
# however the transport words it.  The last two sentences are what HTTP/2 and
# HTTP/1.1 chunked transfers say, and neither was matched here: the stop arrived
# as the unclassified one, whose sentence Pi's retry classifier matches nothing
# in, so a turn the next attempt could have served ended instead of resending.
_UPSTREAM_TRUNCATED_STREAM_MARKERS = (
    "response payload is not completed",
    "not enough data to satisfy transfer length",
    "not enough data to satisfy content length",
    "transferencodingerror",
    "contentlengtherror",
    "incomplete chunked read",
    "peer closed connection without sending complete message body",
)

# The same failure with no sentence at all.  ``httpx.ReadError`` and
# ``asyncio.IncompleteReadError`` carry an empty message whenever the transport
# gave no detail, and both mean the one thing their names say: the request was
# accepted and reading its body failed.  That is never a verdict on the bytes
# (nothing validated them) and it is never a network outage the caller should
# wait out -- the router's poll has no deadline on that branch, so a route that
# cuts every long answer would hold the client's stream open forever.  It is a
# transport fault of that route, which is what a cooldown parks.
_UPSTREAM_BODY_READ_FAILURE_CLASS_NAMES = {
    "readerror",
    "remoteprotocolerror",
    "incompletereaderror",
    "incompleteread",
    "endofstream",
    "serverdisconnectederror",
    "clientpayloaderror",
}
_UPSTREAM_BODY_READ_FAILURE_MARKERS = (
    "peer closed connection",
    "incomplete read",
    "chunked encoding error",
)


def _is_upstream_body_read_failure(exception: Exception) -> bool:
    """Whether reading an accepted response's body failed at the transport.

    Narrower than the connectivity check on purpose: a connect failure reached
    no route at all and is waited out, while this one reached a route that then
    stopped writing.  ``__context__`` is not followed, for the reason
    :func:`_is_upstream_truncated_stream_error` states -- it holds an unrelated
    error that happened to be in flight.
    """

    pending = [exception]
    seen: set[int] = set()
    while pending:
        candidate = pending.pop()
        candidate_id = id(candidate)
        if candidate_id in seen:
            continue
        seen.add(candidate_id)
        if type(candidate).__name__.lower() in _UPSTREAM_BODY_READ_FAILURE_CLASS_NAMES:
            return True
        text = _exception_text(candidate)
        if text:
            lowered = text.lower()
            if any(marker in lowered for marker in _UPSTREAM_BODY_READ_FAILURE_MARKERS):
                return True
        for attr in ("__cause__", "original_exception"):
            nested = getattr(candidate, attr, None)
            if isinstance(nested, Exception) and id(nested) not in seen:
                pending.append(nested)
    return False


def _is_upstream_truncated_stream_error(exception: Exception) -> bool:
    """Whether the upstream closed a response body it had already started.

    The route answered and started writing, then stopped mid-body.  That is a
    route fault worth failing over from and cooling down, and it is not a
    request the client can repair by sending different bytes.

    Read before the connectivity check, because the two look alike in a trace
    and mean opposite things.  ``__context__`` is deliberately not followed: it
    holds whatever exception happened to be in flight when this one was raised,
    so an unrelated earlier transport error would make every later failure read
    as truncated.  Only the chain that actually caused this error counts.
    """

    pending = [exception]
    seen: set[int] = set()
    while pending:
        candidate = pending.pop()
        candidate_id = id(candidate)
        if candidate_id in seen:
            continue
        seen.add(candidate_id)
        text = _exception_text(candidate)
        if text and any(marker in text for marker in _UPSTREAM_TRUNCATED_STREAM_MARKERS):
            return True
        for attr in ("__cause__", "original_exception"):
            nested = getattr(candidate, attr, None)
            if isinstance(nested, Exception) and id(nested) not in seen:
                pending.append(nested)
    return False



_CHAT_TOOL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HOSTED_COMPUTER_TOOL_TYPES = {"computer"}
_BROWSER_COMPUTER_CLIENT_NAMESPACE_NAMES = {
    "browser",
    "browser_use",
    "chrome",
    "chrome_browser",
    "cua_repl",
    "mcp__browser",
    "mcp__browser_use",
    "mcp__chrome",
    "mcp__computer_use",
    # Codex Desktop's computer/browser use arrives as the unified-computer-use
    # plugin's repl namespaces; they are the client's own executor, so a request
    # that declares them must keep them across the chat bridge.
    "mcp__cua_repl",
    "mcp__node_repl",
    "node_repl",
}
_BROWSER_COMPUTER_CLIENT_FUNCTION_NAMES = {
    "click",
    "drag",
    "get_app_state",
    "list_apps",
    "perform_secondary_action",
    "press_key",
    "scroll",
    "select_text",
    "set_value",
    "turn_ended",
    "type_text",
}
_RESPONSES_STREAM_COMPLETED_TYPES = {"response.completed"}
_RESPONSES_STREAM_INCOMPLETE_TYPES = {
    "response.failed",
    "response.incomplete",
    "response.cancelled",
}
# A turn whose client-visible terminal is a failure this proxy built.  The
# upstream call it rode ended with an ordinary HTTP body close, so LiteLLM's own
# success callback reports a delivered answer -- success row, cleared cooldown,
# fresh affinity -- for a turn the reader was told failed.  The request carries
# the failure under this key so that callback can read the outcome instead of
# the transport: observed live 2026-11-19, a route that cut a Codex turn ended
# as a success row and had the cooldown it had just earned cleared 0.4 s later,
# so the next replay selected the same cutting route.
_TERMINAL_FAILURE_REQUEST_KEY = "_young_router_terminal_failure"
_RESPONSES_STREAM_INCOMPLETE_STATUSES = {"failed", "incomplete", "cancelled"}
# OpenAI's Hosted Responses tools use the first two wire types. OpenRouter's
# server-side web-search tool is provider-native but still participates in the
# same hosted-tool planning/fallback decisions; it is not a web-search-bridge
# function declaration.
_PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES = {
    "openrouter:web_search",
    "openrouter.web_search",
    "openrouter_web_search",
}
_HOSTED_WEB_SEARCH_TOOL_TYPES = {
    "web_search",
    "web_search_preview",
}
_WEB_SEARCH_NATIVE_EVENT_SEEN_METADATA_KEY = "native_web_search_event_seen"
# Set when a bridge declared the provider's own server-side search on a wire
# that cannot carry a Hosted tool.  The route then runs the search itself and
# the client sees `web_search_call` / citation items instead of nothing.
_WEB_SEARCH_PROVIDER_DECLARED_METADATA_KEY = "web_search_provider_declared"
# Set instead of the declaration when the caller already sends a tool the
# provider would name the same way.  The bridge then stays silent on purpose,
# and the trace says so rather than looking like a request that never asked.
_WEB_SEARCH_PROVIDER_DECLINED_METADATA_KEY = "web_search_provider_declined"


@dataclass(frozen=True)
class HostedToolPlan:
    hosted_web_search: bool = False
    hosted_web_search_preview: bool = False
    # A hosted ``computer`` tool asks the upstream to drive the user's machine.
    # No route this proxy fronts can do that, but the request must still be
    # recognised so it is never silently bridged into a chat request that drops
    # the tool.
    hosted_computer: bool = False
    client_namespaces: list[str] = field(default_factory=list)
    client_functions: list[str] = field(default_factory=list)
    passthrough_tools: list[dict] = field(default_factory=list)
