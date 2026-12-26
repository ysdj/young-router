from __future__ import annotations

import hashlib
# Only this module jitters: the model-concurrency queue polls a shared file, and
# sixteen workers waking in lockstep would turn a wait into the load.
import random
# Store transactions run on an already-open connection, so a busy store or a
# failed commit raises ``sqlite3.Error``; only reaching the connection is
# mapped to the ``OSError`` that means "this host has no shared state".
import sqlite3

from . import responses_output as _responses_output_module
from . import image_inputs as _image_inputs_module
from . import agent_message as _agent_message_module
from . import client_fingerprint as _client_fingerprint_module
from . import responses_request as _responses_request_module
from . import request_context as _request_context_module
from .. import api_base as _api_base_module
from . import responses_execution as _responses_execution_module
from . import responses_surfaces as _responses_surfaces_module
from . import state as _state_module
from . import streaming as _streaming_module
from . import tools as _tools_module
from . import concurrency as _concurrency_module
from . import trace as _trace_module
from . import relay_balance as _relay_balance_module
from .historical_reasoning_note import MissingAnswer as _HistoricalNotesWithoutAnswer


from .base import (
    Any,
    AsyncIterator,
    List,
    Mapping,
    _ATTEMPT_LEASE_ID_KEY,
    Optional,
    _AGENT_MESSAGE_ITEMS_BRIDGED_METADATA_KEY,
    _CHAT_TOOL_NAME_PATTERN,
    _ATTEMPTED_UPSTREAM_URL_SURFACES_KEY,
    _CODEX_COMPACTION_STREAM_START_TIMEOUT_DEFAULT_SECONDS,
    _CODEX_COMPACTION_STREAM_START_TIMEOUT_SECONDS_ENV,
    _CODEX_COMPACTION_CAPABILITIES,
    _CODEX_COMPACTION_CAPABILITY_DEFAULT_TTL_SECONDS,
    _CODEX_COMPACTION_CAPABILITY_LOCK,
    _CODEX_COMPACTION_CAPABILITY_PROBE_METADATA_KEY,
    _CODEX_COMPACTION_CAPABILITY_TTL_SECONDS_ENV,
    _CODEX_COMPACTION_CAPABILITY_UNSUPPORTED_ATTR,
    _CURRENT_EXCLUDED_DEPLOYMENT_IDS,
    _CURRENT_HEAD_HEDGE_ATTEMPT,
    _CURRENT_ATTEMPT_STARTED_AT,
    _CURRENT_UPSTREAM_URL_SURFACE_KEY,
    _CURRENT_SELECTED_DEPLOYMENT,
    _CURRENT_SELECTED_DEPLOYMENT_BOX,
    _HEAD_HEDGE_METADATA_KEY,
    _HEAD_HEDGE_TURN_NAMES_KEY,
    _DEPLOYMENT_COOLDOWNS,
    _REPLAY_REASONING_ELISION_ENABLED_ENV,
    _REPLAY_REASONING_ELISION_KEEP_ENV,
    _REPLAY_REASONING_ELISION_KEEP_DEFAULT,
    _UPSTREAM_INPUT_ITEM_LIMIT_ATTR,
    _REQUEST_TURN_IDENTIFIER_KEYS,
    _DEPLOYMENT_COOLDOWN_COMPACTION_DEFAULT_ENABLED,
    _DEPLOYMENT_COOLDOWN_COMPACTION_ENABLED_ENV,
    _DEPLOYMENT_COOLDOWN_DEFAULT_FAILURES,
    _DEPLOYMENT_COOLDOWN_DEFAULT_SECONDS,
    _DEPLOYMENT_COOLDOWN_FAILURES_ENV,
    _DEPLOYMENT_COOLDOWN_FAILURE_RECORDED_ATTR,
    _DEPLOYMENT_COOLDOWN_LOCK,
    _DEPLOYMENT_COOLDOWN_ORDINARY_DEFAULT_ENABLED,
    _DEPLOYMENT_COOLDOWN_ORDINARY_ENABLED_ENV,
    _DEPLOYMENT_COOLDOWN_SECONDS_ENV,
    _IMAGE_GENERATION_TOOL_ALL_UNSUPPORTED_ATTR,
    _IMAGE_GENERATION_TOOL_ALL_UNSUPPORTED_METADATA_KEY,
    _IMAGE_GENERATION_TOOL_CAPABILITY_UNSUPPORTED_ATTR,
    _IMAGE_GENERATION_TOOL_UNSUPPORTED,
    _IMAGE_GENERATION_TOOL_UNSUPPORTED_DEFAULT_TTL_SECONDS,
    _IMAGE_GENERATION_TOOL_UNSUPPORTED_LOCK,
    _IMAGE_GENERATION_TOOL_UNSUPPORTED_METADATA_KEY,
    _IMAGE_GENERATION_TOOL_UNSUPPORTED_TTL_SECONDS_ENV,
    _WEB_SEARCH_TOOL_UNSUPPORTED,
    _WEB_SEARCH_TOOL_CAPABILITY_UNSUPPORTED_ATTR,
    _WEB_SEARCH_TOOL_UNSUPPORTED_CACHE_HIT_KEY,
    _WEB_SEARCH_TOOL_UNSUPPORTED_DEFAULT_TTL_SECONDS,
    _WEB_SEARCH_TOOL_UNSUPPORTED_LOCK,
    _WEB_SEARCH_TOOL_UNSUPPORTED_METADATA_KEY,
    _WEB_SEARCH_TOOL_UNSUPPORTED_TTL_SECONDS_ENV,
    _HOSTED_WEB_SEARCH_TOOL_TYPES,
    _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES,
    _PROTOCOL_FALLBACK_CLIENT_SURFACE_KEY,
    _PROTOCOL_FALLBACK_CACHE_HIT_KEY,
    _PROTOCOL_FALLBACK_DEFAULT_TTL_SECONDS,
    _PROTOCOL_FALLBACK_FAILURE_RECORDED_ATTR,
    _PROTOCOL_FALLBACK_FAILURE_RECORDED_KEY,
    _PROTOCOL_FALLBACK_FROM_SURFACE_KEY,
    _PROTOCOL_FALLBACK_LOCK,
    _PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY,
    _PROTOCOL_FALLBACKS,
    _PROTOCOL_FALLBACK_TTL_SECONDS_ENV,
    _QUOTA_RESET_COOLDOWN_HORIZON_DEFAULT_SECONDS,
    _QUOTA_RESET_COOLDOWN_HORIZON_SECONDS_ENV,
    _UPSTREAM_QUOTA_RESET_MARKERS,
    _LITELLM_MODEL_GROUP_FALLBACK_EXHAUSTED_MARKERS,
    _RESPONSES_IMAGE_INPUT_SUPPORT_KEY,
    _UPSTREAM_PROTOCOL_MODE_FALLBACK,
    _UPSTREAM_PROTOCOL_MODE_FIXED,
    _UPSTREAM_PROTOCOL_MODE_KEY,
    _RECOVERY_INTERVAL_DEFAULT_SECONDS,
    _RECOVERY_INTERVAL_SECONDS_ENV,
    _RECOVERY_POLICY_BALANCE_ENV,
    _RECOVERY_POLICY_COOLDOWN,
    _RECOVERY_POLICY_ERROR,
    _RECOVERY_POLICY_NETWORK_ENV,
    _RECOVERY_POLICY_RATE_LIMIT_ENV,
    _RECOVERY_POLICY_REQUEST_ERROR_ENV,
    _RECOVERY_POLICY_SERVER_ENV,
    _RECOVERY_POLICY_STREAM_IDLE_TIMEOUT_ENV,
    _RECOVERY_POLICY_STREAM_START_TIMEOUT_ENV,
    _RECOVERY_POLICY_UNREACHABLE_ENV,
    _RECOVERY_POLICY_VALUES,
    _RECOVERY_POLICY_RECOVERY,
    _RECOVERY_MAX_DEFAULT_SECONDS,
    _RECOVERY_MAX_SECONDS_ENV,
    _REASONING_PARAMETERS_COMPAT_RETRY_METADATA_KEY,
    _REASONING_PARAMETERS_COMPAT,
    _REASONING_PARAMETERS_COMPAT_DEFAULT_TTL_SECONDS,
    _REASONING_PARAMETERS_COMPAT_LOCK,
    _REASONING_PARAMETERS_COMPAT_TTL_SECONDS_ENV,
    _REQUEST_TIMEOUT_DEFAULT_SECONDS,
    _REQUEST_TIMEOUT_SECONDS_ENV,
    _REQUEST_BODY_SIZE_REJECTED_METADATA_KEY,
    _ENCRYPTED_REPLAY_STRIPPED_METADATA_KEY,
    _REQUEST_BODY_SIZE_REJECTED_STATUS_CODE,
    _REQUEST_BODY_SIZE_REJECTION_MARKERS,
    _ROUTE_RECOVERY_POLL_METADATA_KEY,
    _ROUTE_FAILURE_POLICY_ATTR,
    _TOOL_HISTORY_TERMINAL_ATTR,
    _RouteOrder,
    _SAME_DEPLOYMENT_RETRY_EXHAUSTED_ATTR,
    _RouteRecoveryStreamResponse,
    _SANITIZED_UPSTREAM_ROUTE_FAILURE_ATTR,
    _SANITIZED_UPSTREAM_ROUTE_FAILURE_LOCAL_ATTR,
    _SANITIZED_UPSTREAM_ROUTE_FAILURE_POLICY_ATTR,
    _SANITIZED_UPSTREAM_ROUTE_FAILURE_REASON_ATTR,
    _SANITIZED_UPSTREAM_ROUTE_FAILURE_STATUS_CODE,
    _SAME_DEPLOYMENT_RETRIES_DEFAULT,
    _SAME_DEPLOYMENT_RETRIES_ENV,
    _SESSION_ID_KEY_FRAGMENTS,
    _SESSION_NAME_KEY_FRAGMENTS,
    _STALL_TIMEOUT_DEFAULT_SECONDS,
    _STALL_TIMEOUT_SECONDS_ENV,
    _SLOW_FAILURE_RECOVERY_SECONDS_ENV,
    _SLOW_FAILURE_RECOVERY_DEFAULT_SECONDS,
    _SESSION_DEPLOYMENT_AFFINITY,
    _SESSION_DEPLOYMENT_AFFINITY_ENV,
    _SESSION_DEPLOYMENT_AFFINITY_LOCK,
    _SESSION_DEPLOYMENT_AFFINITY_MAX_ENTRIES,
    _SESSION_DEPLOYMENT_AFFINITY_TTL_SECONDS,
    _STREAM_KEEPALIVE_DEFAULT_INTERVAL_SECONDS,
    _STREAM_KEEPALIVE_INTERVAL_SECONDS_ENV,
    _STREAM_NO_PROGRESS_DEFAULT_SECONDS,
    _STREAM_NO_PROGRESS_SECONDS_ENV,
    _STREAM_START_TIMEOUT_DEFAULT_SECONDS,
    _STREAM_START_TIMEOUT_DISPATCH_PHASE,
    _STREAM_START_TIMEOUT_HEDGE_ABANDONED_PHASE,
    _STREAM_START_TIMEOUT_HEDGE_LOSS_PHASE,
    _STREAM_START_TIMEOUT_PHASE_ATTR,
    _STREAM_START_TIMEOUT_SECONDS_ENV,
    _HEAD_HEDGE_ABANDONED_FAILURES_DEFAULT,
    _HEAD_HEDGE_ABANDONED_FAILURES_ENV,
    _HEAD_HEDGE_DELAY_DEFAULT_SECONDS,
    _UPSTREAM_DISPATCH_FLOOR_BYTES_PER_SECOND,
    _HEAVY_REPLAY_STREAM_START_TIMEOUT_DEFAULT_SECONDS,
    _HEAVY_REPLAY_STREAM_START_TIMEOUT_SECONDS_ENV,
    _HEAVY_REPLAY_STREAM_START_DEFAULT_THRESHOLD_BYTES,
    _HEAVY_REPLAY_STREAM_START_THRESHOLD_BYTES_ENV,
    _START_TIMEOUT_OBSERVED_KEY,
    _STREAM_HEDGE_DELAY_DEFAULT_SECONDS,
    _STREAM_HEDGE_DELAY_SECONDS_ENV,
    _STREAM_HEDGE_ENABLED_ENV,
    _STREAM_START_TIMEOUT_COOLDOWN_DEFAULT_SECONDS,
    _STREAM_START_TIMEOUT_COOLDOWN_SECONDS_ENV,
    _STREAM_ROUTE_EXHAUSTION_RETRY_AFTER_MAX_SECONDS,
    _SUPPORTS_RESPONSES_CLIENT_TOOLS_KEY,
    _SUPPORTS_RESPONSES_HOSTED_TOOLS_KEY,
    _SUPPORTS_RESPONSES_WEB_SEARCH_KEY,
    _SUPPORTS_WEB_SEARCH_KEY,
    _SURFACE_TARGET_DEPLOYMENT_ID_KEY,
    _TerminalFailedResponsesStreamResponse,
    _UPSTREAM_ACCOUNT_RESTRICTED_ERROR_MARKERS,
    _UPSTREAM_MODEL_UNPRICED_ERROR_MARKERS,
    _LOCAL_GATEWAY_AUTH_REJECTION_TYPES,
    _UPSTREAM_CLIENT_VERSION_REJECTION_MARKERS,
    _UPSTREAM_CLIENT_VERSION_REJECTION_PATTERN,
    _UPSTREAM_SESSION_REJECTED_ERROR_MARKERS,
    _UPSTREAM_QUEUE_WAIT_FLAG_MARKERS,
    _UPSTREAM_QUEUE_WAIT_DETAIL_MARKERS,
    _UPSTREAM_QUEUE_WAIT_EXPLICIT_MARKERS,
    _UPSTREAM_QUEUE_WAIT_SECONDS_PATTERN,
    _UPSTREAM_CHANNEL_REFUSED_ERROR_MARKERS,
    _UPSTREAM_BALANCE_ERROR_MARKERS,
    _UPSTREAM_HTML_BAD_REQUEST_MARKERS,
    _UPSTREAM_RELAY_CAPACITY_MARKERS,
    _UPSTREAM_TOOL_HISTORY_REJECTION_MARKERS,
    _UPSTREAM_DUPLICATE_TOOL_NAME_MARKERS,
    _UPSTREAM_DEFERRED_TOOL_LAYOUT_MARKERS,
    _UPSTREAM_FIELD_REJECTION_MARKERS,
    _UPSTREAM_TEMPORARY_ERROR_CLASS_NAMES,
    _UPSTREAM_TEMPORARY_ERROR_MARKERS,
    _is_upstream_truncated_stream_error,
    _is_upstream_body_read_failure,
    _value_has_encrypted_content,
    _UPSTREAM_URL_SURFACE_ANTHROPIC,
    _UPSTREAM_URL_SURFACE_DEPLOYMENT_ID_KEY,
    _UPSTREAM_URL_SURFACE_KEY,
    _UPSTREAM_URL_SURFACE_OPENAI_CHAT,
    _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES,
    _VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY,
    _XHIGH_REASONING_EFFORT,
    _exception_text,
    _is_local_shutdown_exception,
    # Read through this module by ``hook``'s stream teardown.
    _proxy_shutdown_in_progress,
    asyncio,
    contextvars,
    datetime,
    timedelta,
    litellm,
    math,
    os,
    re,
    time,
    threading,
    timezone,
)


_FIRST_STREAM_OUTPUT_TIME_KEY = "_young_router_first_stream_output_time"
_REQUEST_STARTED_TIME_KEY = "_young_router_request_started_time"
_FIRST_STREAM_OUTPUT_TIMES: dict[str, tuple[float, datetime]] = {}
_REQUEST_STARTED_TIMES: dict[str, tuple[float, datetime]] = {}
_FIRST_STREAM_OUTPUT_TIMES_LOCK = threading.Lock()
_FIRST_STREAM_OUTPUT_TIMES_MAX = 4096
_FIRST_STREAM_OUTPUT_TIMES_TTL_SECONDS = 600.0

# A completed Responses stream that requested client function tools but ended
# text-only, with the first output token arriving only after this much request
# time, matches the buffered-flush signature of a relay that finished the turn
# early without emitting any function call.  See the trace event
# ``responses_completed_text_only_after_buffered_stream``.
_TEXT_ONLY_COMPLETION_MIN_DURATION_MS = 4000
# What this process holds for each turn, so a turn's slots are given back by
# their exact keys instead of by scanning the shared file for them.  Another
# worker's leases are never this process's to release.
_HELD_CONCURRENCY_LEASES: dict[str, set[str]] = {}
_HELD_CONCURRENCY_LEASES_LOCK = threading.Lock()
# When each turn in this process first found its model's pool full.  The stamp
# is what the shared queue orders on, so it must survive every hop of the turn:
# a fresh stamp per attempt would put a turn that has been waiting for a minute
# behind one that just arrived.
_WAIT_TICKETS: dict[str, float] = {}
# Until when the attempt running in this task may stay queued for a slot.  Set
# by the route-recovery round -- the only place a wait is honest, because it is
# the only place the client is receiving keepalives -- and read by the candidate
# filter.  ``None`` means "no queue here": an ordinary attempt that meets a full
# pool refuses at once, and the recovery round that follows is what waits,
# carrying this turn's place in line with it.
_CURRENT_CONCURRENCY_WAIT_DEADLINE: contextvars.ContextVar[Optional[float]] = (
    contextvars.ContextVar(
        "young_router_concurrency_wait_deadline",
        default=None,
    )
)
_CONCURRENCY_STORE_UNAVAILABLE_TRACED = False
# Set on an exception this proxy raised because a route was already serving its
# whole concurrency cap.  It is not an upstream answer, so every classifier that
# reads status or wording must recognise it before them.
_MODEL_CONCURRENCY_REJECTION_ATTR = "_young_router_model_concurrency_rejection"
# Set by the deployment pre-call hook on the selected-deployment marker so the
# wrapper that carries that attempt's stream can refresh its request-log row.
_PENDING_REQUEST_LOG_ID_KEY = "_young_router_pending_request_log_id"
# The pre-call hook's join key, copied onto the request the client-facing stream
# reads.  LiteLLM hands that generator a rebuilt body that carries no
# ``litellm_call_id``, so every trace it emitted (a failover, a cooldown
# decision) had no request to belong to and the trace pane could only show it as
# a standalone request that failed.  The key is this proxy's own, never a name
# LiteLLM writes or reads.
_REQUEST_LOG_ID_KEY = "_young_router_request_log_id"
# One request reaches the success funnel from more than one path (the post-call
# hook, the protocol-fallback recorder, and stream completion each call it), so
# the route trace records the route that served the request once per request.
_TRACED_DEPLOYMENT_SUCCESSES: dict[str, float] = {}
_TRACED_DEPLOYMENT_SUCCESSES_LOCK = threading.Lock()
_TRACED_DEPLOYMENT_SUCCESSES_TTL_SECONDS = 600.0


class _SelectedDeploymentMarkerStream:
    """Carry the route selected before a streaming iterator is consumed."""

    def __init__(
        self,
        response: Any,
        marker: dict[str, Any],
    ) -> None:
        self._response = response
        self._iterator = response.__aiter__()
        self._young_router_selected_deployment_marker = marker
        # Every wrapper in this chain must keep the facts the response header
        # hook reads from the object LiteLLM holds.  Losing this one hides the
        # restored-reasoning marker from Codex, which then re-estimates the
        # reasoning it already replayed.
        for attribute in ("_young_router_restored_reasoning",):
            if getattr(response, attribute, None) is True:
                setattr(self, attribute, True)

    def __aiter__(self) -> AsyncIterator[Any]:
        return self

    async def __anext__(self) -> Any:
        chunk = await self._iterator.__anext__()
        # The pre-call hook pinned this attempt's request-log row on the same
        # marker object, so delivering chunks proves that row is still
        # progressing and must not look abandoned while a long response streams.
        _state_module._touch_recent_request(
            self._young_router_selected_deployment_marker.get(
                _PENDING_REQUEST_LOG_ID_KEY
            )
        )
        return chunk

    async def aclose(self) -> None:
        close = getattr(self._iterator, "aclose", None)
        if not callable(close):
            return
        result = close()
        if hasattr(result, "__await__"):
            await result


def _wrap_response_with_selected_deployment_marker(
    response: Any,
    marker: Any,
) -> Any:
    if not isinstance(marker, dict) or not callable(getattr(response, "__aiter__", None)):
        return response
    if isinstance(
        response,
        (_RouteRecoveryStreamResponse, _TerminalFailedResponsesStreamResponse),
    ):
        return response
    if _selected_deployment_marker_from_response(response) is not None:
        return response
    return _SelectedDeploymentMarkerStream(response, marker)


def _selected_deployment_marker_from_response(response: Any) -> Optional[dict[str, Any]]:
    marker = getattr(response, "_young_router_selected_deployment_marker", None)
    return marker if isinstance(marker, dict) else None


def _merge_request_routing_state_into_selected_deployment_marker(
    marker: Any,
    request_kwargs: Optional[dict],
) -> None:
    if not isinstance(marker, dict) or not isinstance(request_kwargs, dict):
        return
    excluded_ids = _responses_request_module._request_excluded_deployment_ids(marker)
    excluded_ids.update(
        _responses_request_module._request_excluded_deployment_ids(request_kwargs)
    )
    if excluded_ids:
        marker["_excluded_deployment_ids"] = sorted(excluded_ids)


def _remember_pending_request_log_id(request_id: Any) -> None:
    """Pin one attempt's request-log row to the selected route marker.

    ``async_pre_call_deployment_hook`` and the response wrapper that carries
    that attempt's stream share the same selected-deployment marker object,
    while LiteLLM itself rebuilds the callback kwargs and assigns a fresh
    ``litellm_call_id`` per deployment call.  Storing the pending row's join key
    on the marker is therefore the only exact link between the attempt's
    progress row and its stream.
    """

    if not isinstance(request_id, str) or not request_id.strip():
        return
    marker = _selected_deployment_marker_from_box()
    if isinstance(marker, dict):
        marker[_PENDING_REQUEST_LOG_ID_KEY] = request_id.strip()


def _pending_request_log_id_from_marker(marker: Any) -> Optional[str]:
    """The request-log row pinned on a selected-deployment marker.

    A sibling can have a different call id from the client turn whose kwargs
    it inherited. Only the marker knows the ID used for its progress row.
    """

    if not isinstance(marker, dict):
        return None
    value = marker.get(_PENDING_REQUEST_LOG_ID_KEY)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _settle_failed_attempt(
    request_data: Optional[dict],
    exception: BaseException,
    *,
    event: str = "request_log_closed_for_stream_failure",
    request_id: Optional[str] = None,
) -> bool:
    """Record an attempt that ended in an error, in the request log's own words.

    LiteLLM's streaming generators report a stream that fails through
    ``post_call_failure_hook`` -- the proxy's own callback list -- not through
    the logging callback that writes a request row.  On the Messages and Chat
    wires no ``async_log_failure_event`` follows, so nothing was written for a
    hop that died mid-stream: the row its pre-call hook published kept saying
    发送中 until the stale window renamed it 已中断, and a turn that recovered on
    the next route left no failure in 请求 at all while 路由跟踪 showed the hop.

    Two endings reach this: a hop this router abandons (a fallback, a cooldown
    move) and a turn whose client-facing stream ends in an error.  The in-flight
    row is the same join key for both, and the logging callback clears that same
    entry -- so a failure the callback already reported is never written twice:
    whichever side gets there first finds it.

    A local shutdown is not a route failure: the restart path closes those rows
    with its own reason (``worker_reload`` for a retired worker, ``service_restart``
    for leftovers a replaced process finds), so this leaves them alone.  Neither
    is the reader going away: a socket error while writing to the client says
    nothing about the route.
    """

    if not isinstance(request_data, dict) or not isinstance(exception, Exception):
        return False
    if _proxy_shutdown_in_progress() or _is_local_shutdown_exception(exception):
        return False
    if isinstance(exception, ConnectionError):
        # Writing to the client can fail after it stopped reading.  That is the
        # reader's ending, not the route's: the socket belongs to this process
        # and no upstream refused anything.
        return False
    _apply_current_selected_deployment_to_request(request_data)
    request_id = request_id or _trace_request_id(request_data)
    if not request_id:
        return False
    error = _request_log_error_summary({"exception": exception}, None)
    if not error:
        # A stop this router could not classify has no status or class to name;
        # the row still has to say the turn ended in an error rather than in an
        # interruption.
        error = {"reason": "stream_error"}
    if _hold_queued_recent_request_row(request_data, request_id, error, exception):
        return True
    if not _state_module._settle_failed_request(
        request_id,
        error,
        deployment_id=_deployment_id_from_request(request_data),
    ):
        return False
    _trace_module._request_route_trace(
        event,
        request_data,
        request=_trace_module._trace_request_summary(request_data),
        exception=_trace_exception(exception),
    )
    return True


def _remember_failed_hop(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> bool:
    """Keep this attempt's refusal until its row is closed."""

    if not isinstance(exception, Exception) or not isinstance(request_kwargs, dict):
        return False
    if _proxy_shutdown_in_progress() or _is_local_shutdown_exception(exception):
        return False
    request_id = _pending_request_log_id_from_marker(
        _selected_deployment_marker_from_box()
    )
    if request_id is None:
        if _CURRENT_HEAD_HEDGE_ATTEMPT.get() is not None:
            # A head-race sibling that never selected a route ("no deployments
            # available", a concurrency refusal) has no row of its own to
            # close.  Falling back to the request id would be the turn's row:
            # filing the sibling's refusal there closes the attempt the client
            # is still reading with an error that attempt never produced.
            return False
        request_id = _trace_request_id(request_kwargs)
    if not request_id:
        return False
    error = _request_log_error_summary({"exception": exception}, None)
    if not error:
        # A refusal this router could not classify still has to say the route
        # failed; the row must not fall through to "no terminal callback".
        error = {"reason": "route_failure"}
    return _state_module._remember_failed_attempt(
        request_id,
        error,
        deployment_id=_deployment_id_from_request(request_kwargs),
    )


def _hold_queued_recent_request_row(
    request_data: Optional[dict],
    request_id: str,
    error: Mapping[str, Any],
    exception: BaseException,
) -> bool:
    """Keep the row of an attempt the upstream queued in flight.

    Two endings write this attempt's terminal row -- ``_settle_failed_attempt``
    and LiteLLM's own failure callback -- and both must leave a queued answer
    alone: the turn is still alive through the wait the upstream stated, so a
    失败 row written now reports a turn that ended where it is only waiting
    (live 2026-11-25: Codex showed 正在思考 while every row of the turn said
    失败).  The row keeps its in-flight status, names the queue and its wait, and
    the watch the hold installs closes it as this refusal when the wait passes
    with no further attempt.
    """

    if not isinstance(exception, Exception) or not isinstance(request_id, str):
        return False
    if not request_id.strip() or not _is_upstream_queue_wait_error(exception):
        return False
    queue_wait = _upstream_queue_wait_seconds(exception)
    if queue_wait is None:
        # The answer named the queue but no delay: nothing states how long the
        # turn is meant to stay open, so the row keeps the ordinary terminal
        # path (which still reports the queue as its reason).
        return False
    held = _state_module._hold_recent_request_for_queue_wait(
        request_id.strip(),
        error,
        wait_seconds=min(queue_wait, _STREAM_ROUTE_EXHAUSTION_RETRY_AFTER_MAX_SECONDS),
    )
    if held is None:
        return False
    if held == "written":
        _trace_module._request_route_trace(
            "request_log_held_for_upstream_queue",
            request_data or {},
            retry_after_seconds=queue_wait,
            exception=_trace_exception(exception),
        )
    return True


def _hold_queued_request_row(
    request_kwargs: Optional[dict],
    response_obj: Any = None,
) -> bool:
    """The logging-callback entry point for the same hold.

    LiteLLM's failure callback writes a row of its own for an attempt that
    failed before any stream existed, and that is the path a pre-dispatch queue
    answer takes.  Routing it through the same hold keeps the two writers from
    disagreeing about whether a queued attempt is over.
    """

    if not isinstance(request_kwargs, dict):
        return False
    exception = _request_log_exception(request_kwargs, response_obj)
    if not isinstance(exception, Exception):
        return False
    request_id = _trace_request_id(request_kwargs)
    if not request_id:
        return False
    error = _request_log_error_summary({"exception": exception}, None)
    if not error:
        error = {"reason": "stream_error"}
    return _hold_queued_recent_request_row(
        request_kwargs,
        request_id,
        error,
        exception,
    )


def _remember_request_time(
    store: dict[str, tuple[float, datetime]],
    request_id: str,
    observed_at: datetime,
    *,
    replace: bool = True,
) -> None:
    now = time.monotonic()
    with _FIRST_STREAM_OUTPUT_TIMES_LOCK:
        stale_before = now - _FIRST_STREAM_OUTPUT_TIMES_TTL_SECONDS
        for key, (recorded_at, _) in list(store.items()):
            if recorded_at < stale_before:
                store.pop(key, None)
        if not replace and request_id in store:
            return
        if len(store) >= _FIRST_STREAM_OUTPUT_TIMES_MAX:
            oldest = min(store, key=lambda key: store[key][0])
            store.pop(oldest, None)
        store[request_id] = (now, observed_at)


def _claim_traced_deployment_success(request_id: str) -> bool:
    """Claim the one success trace a request is allowed to write.

    The same request can be recorded as served by one route from several
    success paths, so the claim is keyed by request id and expires with the
    other bounded request-correlation state.
    """

    key = request_id.strip()
    if not key:
        return True
    now = time.monotonic()
    with _TRACED_DEPLOYMENT_SUCCESSES_LOCK:
        for seen, claimed_at in list(_TRACED_DEPLOYMENT_SUCCESSES.items()):
            if claimed_at < now - _TRACED_DEPLOYMENT_SUCCESSES_TTL_SECONDS:
                _TRACED_DEPLOYMENT_SUCCESSES.pop(seen, None)
        if key in _TRACED_DEPLOYMENT_SUCCESSES:
            return False
        if len(_TRACED_DEPLOYMENT_SUCCESSES) >= _FIRST_STREAM_OUTPUT_TIMES_MAX:
            oldest = min(
                _TRACED_DEPLOYMENT_SUCCESSES,
                key=lambda seen: _TRACED_DEPLOYMENT_SUCCESSES[seen],
            )
            _TRACED_DEPLOYMENT_SUCCESSES.pop(oldest, None)
        _TRACED_DEPLOYMENT_SUCCESSES[key] = now
        return True


# Requests whose client history replays encrypted reasoning.  The surface
# adapter rewrites a Responses request into a Chat one before a deployment is
# called, which drops the reasoning items along with ``input``, so the evidence
# is recorded once on the client's own request and read back for every attempt.
_RESTORED_REASONING_REQUESTS: dict[str, float] = {}
_RESTORED_REASONING_REQUESTS_LOCK = threading.Lock()
_RESTORED_REASONING_REQUESTS_TTL_SECONDS = 3600.0


def _remember_restored_reasoning_replay(request_kwargs: Optional[dict], replayed: bool) -> None:
    if not isinstance(request_kwargs, dict):
        return
    request_id = _trace_request_id(request_kwargs)
    if not request_id:
        return
    now = time.monotonic()
    with _RESTORED_REASONING_REQUESTS_LOCK:
        for seen, remembered_at in list(_RESTORED_REASONING_REQUESTS.items()):
            if remembered_at < now - _RESTORED_REASONING_REQUESTS_TTL_SECONDS:
                _RESTORED_REASONING_REQUESTS.pop(seen, None)
        if replayed:
            if len(_RESTORED_REASONING_REQUESTS) >= _FIRST_STREAM_OUTPUT_TIMES_MAX:
                oldest = min(
                    _RESTORED_REASONING_REQUESTS,
                    key=lambda seen: _RESTORED_REASONING_REQUESTS[seen],
                )
                _RESTORED_REASONING_REQUESTS.pop(oldest, None)
            _RESTORED_REASONING_REQUESTS[request_id] = now
            return
        _RESTORED_REASONING_REQUESTS.pop(request_id, None)


def _request_replays_restored_reasoning(request_kwargs: Optional[dict]) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    request_id = _trace_request_id(request_kwargs)
    if not request_id:
        return False
    with _RESTORED_REASONING_REQUESTS_LOCK:
        remembered_at = _RESTORED_REASONING_REQUESTS.get(request_id)
    return remembered_at is not None and remembered_at >= time.monotonic() - _RESTORED_REASONING_REQUESTS_TTL_SECONDS


# The surface the deployment call of a request was adapted to.  ``make_call``
# receives its kwargs by value, so a marker written while the deployment is
# chosen never reaches it; the request id is the identity both sides share.
_ADAPTED_SURFACE_REQUESTS: dict[str, tuple[float, str]] = {}
_ADAPTED_SURFACE_REQUESTS_LOCK = threading.Lock()
_ADAPTED_SURFACE_REQUESTS_TTL_SECONDS = 3600.0


def _remember_request_adapted_surface(
    request_kwargs: Optional[dict],
    surface: Any,
) -> None:
    normalized = _normalized_request_surface(surface)
    if not isinstance(request_kwargs, dict) or not normalized:
        return
    request_id = _trace_request_id(request_kwargs)
    if not request_id:
        return
    now = time.monotonic()
    with _ADAPTED_SURFACE_REQUESTS_LOCK:
        for seen, (remembered_at, _surface) in list(_ADAPTED_SURFACE_REQUESTS.items()):
            if remembered_at < now - _ADAPTED_SURFACE_REQUESTS_TTL_SECONDS:
                _ADAPTED_SURFACE_REQUESTS.pop(seen, None)
        if len(_ADAPTED_SURFACE_REQUESTS) >= _FIRST_STREAM_OUTPUT_TIMES_MAX and request_id not in _ADAPTED_SURFACE_REQUESTS:
            oldest = min(
                _ADAPTED_SURFACE_REQUESTS,
                key=lambda seen: _ADAPTED_SURFACE_REQUESTS[seen][0],
            )
            _ADAPTED_SURFACE_REQUESTS.pop(oldest, None)
        _ADAPTED_SURFACE_REQUESTS[request_id] = (now, normalized)


def _request_adapted_surface(request_kwargs: Optional[dict]) -> str:
    if not isinstance(request_kwargs, dict):
        return ""
    request_id = _trace_request_id(request_kwargs)
    if not request_id:
        return ""
    with _ADAPTED_SURFACE_REQUESTS_LOCK:
        entry = _ADAPTED_SURFACE_REQUESTS.get(request_id)
    if entry is None:
        return ""
    remembered_at, surface = entry
    if remembered_at < time.monotonic() - _ADAPTED_SURFACE_REQUESTS_TTL_SECONDS:
        return ""
    return surface


def _record_request_started_time(request_kwargs: Optional[dict]) -> None:
    if not isinstance(request_kwargs, dict):
        return
    started_at = request_kwargs.get(_REQUEST_STARTED_TIME_KEY)
    if not isinstance(started_at, datetime):
        # Keep the timestamp in the bounded correlation store instead of
        # adding a datetime-valued private kwarg to LiteLLM's provider call.
        # Anthropic-compatible handlers serialize unknown kwargs directly and
        # reject that otherwise internal value before reaching the upstream.
        started_at = datetime.now(timezone.utc)
    request_id = _trace_request_id(request_kwargs)
    if request_id and isinstance(started_at, datetime):
        _remember_request_time(
            _REQUEST_STARTED_TIMES,
            request_id,
            started_at,
            replace=False,
        )


def _record_first_stream_output_time(
    request_kwargs: Optional[dict],
    observed_at: Optional[datetime] = None,
) -> None:
    if not isinstance(request_kwargs, dict):
        return
    if observed_at is None:
        observed_at = request_kwargs.get(_FIRST_STREAM_OUTPUT_TIME_KEY)
    if not isinstance(observed_at, datetime):
        return
    request_id = _pending_request_log_id_from_marker(
        _selected_deployment_marker_from_box()
    ) or _trace_request_id(request_kwargs)
    if request_id:
        _remember_request_time(_FIRST_STREAM_OUTPUT_TIMES, request_id, observed_at, replace=False)


def _correlated_request_time(
    request_kwargs: Optional[dict],
    key: str,
    store: dict[str, tuple[float, datetime]],
) -> Optional[datetime]:
    if not isinstance(request_kwargs, dict):
        return None
    direct = request_kwargs.get(key)
    if isinstance(direct, datetime):
        return direct
    request_id = _trace_request_id(request_kwargs)
    if not request_id:
        return None
    now = time.monotonic()
    with _FIRST_STREAM_OUTPUT_TIMES_LOCK:
        recorded = store.get(request_id)
        if recorded is None:
            return None
        recorded_at, observed_at = recorded
        if now - recorded_at > _FIRST_STREAM_OUTPUT_TIMES_TTL_SECONDS:
            store.pop(request_id, None)
            return None
        return observed_at


def _first_stream_output_time(request_kwargs: Optional[dict]) -> Optional[datetime]:
    return _correlated_request_time(
        request_kwargs,
        _FIRST_STREAM_OUTPUT_TIME_KEY,
        _FIRST_STREAM_OUTPUT_TIMES,
    )


def _request_started_time(request_kwargs: Optional[dict]) -> Optional[datetime]:
    return _correlated_request_time(
        request_kwargs,
        _REQUEST_STARTED_TIME_KEY,
        _REQUEST_STARTED_TIMES,
    )



def _local_wall_clock(value: datetime) -> datetime:
    """Attach the host's zone to a naive stamp LiteLLM handed over.

    Its callbacks mix aware UTC with a naive local wall clock, and the two are
    not interchangeable: reading the naive one as UTC reported every request
    that reached this path as eight hours slower than it was (measured on the
    gateway: 3,907 of 12,919 rows sat within two minutes of 28,800,000 ms, and
    a live turn showed ``time_to_first_token_ms: 28803314`` on a 7.6s turn).
    ``_event_time`` already reads the naive value as local; this keeps the
    arithmetic on the same footing instead of subtracting two zones apart.
    """

    if value.tzinfo is None:
        return value.astimezone()
    return value


def _event_time(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            # LiteLLM's callback can hand us a naive local wall-clock value.
            # Treating that as UTC makes every request look offset from the
            # user's actual completion time in the native log viewer.
            value = value.astimezone()
        return (
            value.astimezone(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
    return None


def _duration_ms(
    start_time: Any,
    end_time: Any,
    request_kwargs: Optional[dict] = None,
) -> Optional[int]:
    """How long the caller waited, measured from when the request arrived.

    LiteLLM's ``start_time`` is stamped later than the caller's arrival -- the
    pre-call work (pairing, the context-window pass, route selection) has
    already run by then -- so a duration taken from it under-reported every
    turn by exactly the wait before the upstream was called.  Measured on the
    gateway against wall clock: a turn that took 6,638 ms was logged as 4,698
    ms, and the missing 1,820 ms was the time to first token.  ``ttft`` already
    prefers the start this proxy recorded on arrival; the duration has to use
    the same one or the two columns describe different requests.
    """

    observed_request_start = _request_started_time(request_kwargs)
    if observed_request_start is not None:
        start_time = observed_request_start
    if isinstance(start_time, datetime) and isinstance(end_time, datetime):
        start_time = _local_wall_clock(start_time)
        end_time = _local_wall_clock(end_time)
        try:
            return max(0, int((end_time - start_time).total_seconds() * 1000))
        except Exception:
            return None
    return None


def _completion_start_time(
    request_kwargs: Optional[dict],
    end_time: Any = None,
) -> tuple[Optional[datetime], Optional[str]]:
    if not isinstance(request_kwargs, dict):
        return None, None
    raw_completion_start_time = _first_stream_output_time(request_kwargs)
    source = "stream_output_observed"
    if raw_completion_start_time is None:
        raw_completion_start_time = request_kwargs.get("completion_start_time")
        source = "litellm_completion_start_time"
    if raw_completion_start_time is None:
        standard = _as_dict(request_kwargs.get("standard_logging_object"))
        raw_completion_start_time = _first_not_none(
            standard.get("completionStartTime"),
            standard.get("completion_start_time"),
        )
        source = "litellm_standard_logging"
    completion_start_time = raw_completion_start_time
    if isinstance(completion_start_time, (int, float)):
        try:
            completion_start_time = datetime.fromtimestamp(
                float(completion_start_time),
                tz=timezone.utc,
            )
        except (OverflowError, OSError, ValueError):
            return None, None
    elif isinstance(completion_start_time, str):
        try:
            completion_start_time = datetime.fromisoformat(
                completion_start_time.replace("Z", "+00:00")
            )
        except ValueError:
            return None, None
    if not isinstance(completion_start_time, datetime):
        return None, None
    completion_start_time = _local_wall_clock(completion_start_time)
    normalized_end_time = end_time
    if isinstance(normalized_end_time, datetime):
        normalized_end_time = _local_wall_clock(normalized_end_time)
        if source != "stream_output_observed" and completion_start_time == normalized_end_time:
            # LiteLLM fills a missing completion_start_time with end_time. Keep
            # that distinguishable from an actually observed first token.
            return None, None
    return completion_start_time, source


def _time_to_first_token_ms(
    request_kwargs: Optional[dict],
    start_time: Any,
    end_time: Any = None,
    completion_start: Optional[tuple[Optional[datetime], Optional[str]]] = None,
) -> Optional[int]:
    if completion_start is not None:
        completion_start_time, source = completion_start
    else:
        completion_start_time, source = _completion_start_time(request_kwargs, end_time)
    if source is None or completion_start_time is None:
        return None
    observed_request_start = _request_started_time(request_kwargs)
    if observed_request_start is not None:
        start_time = observed_request_start
    if not isinstance(start_time, datetime):
        return None
    start_time = _local_wall_clock(start_time)
    try:
        return max(0, int((completion_start_time - start_time).total_seconds() * 1000))
    except Exception:
        return None


def _slow_failure_recovery_seconds() -> float:
    """Age past which a failure stops being read as the request's verdict.

    ``0`` disables the rule, which restores pure status-and-wording
    classification.
    """

    return _env_float_seconds(
        _SLOW_FAILURE_RECOVERY_SECONDS_ENV,
        _SLOW_FAILURE_RECOVERY_DEFAULT_SECONDS,
        minimum=0.0,
    )


def _mark_attempt_started() -> None:
    """Stamp the attempt that is about to call a deployment."""

    _CURRENT_ATTEMPT_STARTED_AT.set(time.monotonic())


def _current_attempt_elapsed_seconds() -> Optional[float]:
    """How long the attempt in flight has been running, if it was stamped.

    ``None`` when this task never stamped an attempt -- a classification that
    runs outside the request's own task cannot claim the failure was slow, and
    answering ``None`` keeps the status-and-wording verdict instead of
    inventing an age for it.
    """

    started_at = _CURRENT_ATTEMPT_STARTED_AT.get()
    if not isinstance(started_at, (int, float)):
        return None
    return max(0.0, time.monotonic() - float(started_at))


def _is_slow_failure(exception: Exception) -> bool:
    """Whether this route took long enough that the refusal is about the route."""

    threshold = _slow_failure_recovery_seconds()
    if threshold <= 0:
        return False
    elapsed = _current_attempt_elapsed_seconds()
    return elapsed is not None and elapsed >= threshold


def _stall_timeout_seconds() -> float:
    value = os.getenv(_STALL_TIMEOUT_SECONDS_ENV, "").strip()
    if not value:
        return _STALL_TIMEOUT_DEFAULT_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _STALL_TIMEOUT_DEFAULT_SECONDS
    return max(0.0, parsed)


def _stream_timeout_request_override(
    request_data: Optional[dict],
    key: str,
) -> Optional[float]:
    if not isinstance(request_data, dict):
        return None
    raw = request_data.get(key)
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _stream_no_progress_seconds_for_request(
    request_data: Optional[dict],
) -> float:
    """How long the reader may see nothing renderable before this proxy stops.

    Resolution order: request metadata override (``stream_no_progress_seconds``),
    then ``YOUNG_ROUTER_STREAM_NO_PROGRESS_SECONDS`` (``0`` disables the
    watchdog), then the raised local gap budgets for this request.  The default
    must not be shorter than the inner start/idle deadlines: a heavy replay, a
    compaction request, or a configured longer stall timeout would otherwise be
    cut here at the ordinary two-minute cap. Invalid values fall back to the
    default.
    """

    override = _request_metadata_positive_float(
        request_data,
        "stream_no_progress_seconds",
    )
    if override is not None:
        return override
    value = os.getenv(_STREAM_NO_PROGRESS_SECONDS_ENV, "").strip()
    if not value:
        idle_timeout = _stream_idle_timeout_seconds_for_request(request_data)
        idle_override = _stream_timeout_request_override(
            request_data, "stream_idle_timeout_seconds"
        )
        if idle_override is not None:
            idle_timeout = max(0.0, idle_override)
        start_timeout = _stream_start_timeout_seconds_for_request(request_data)
        start_override = _stream_timeout_request_override(
            request_data, "stream_start_timeout_seconds"
        )
        if start_override is not None:
            start_timeout = max(0.0, start_override)
        return max(
            _STREAM_NO_PROGRESS_DEFAULT_SECONDS,
            idle_timeout,
            start_timeout,
        )
    try:
        parsed = float(value)
    except ValueError:
        return _STREAM_NO_PROGRESS_DEFAULT_SECONDS
    return max(0.0, parsed)


def _stream_keepalive_interval_seconds_for_request(
    request_data: Optional[dict],
) -> float:
    """Downstream keepalive heartbeat interval for this streaming request.

    Resolution order: request metadata override
    (``stream_keepalive_interval_seconds``, positive values only), then the
    ``YOUNG_ROUTER_STREAM_KEEPALIVE_INTERVAL_SECONDS`` environment value
    (``0`` disables the heartbeat), then the default interval. Invalid
    environment values fall back to the default.
    """

    override = _request_metadata_positive_float(
        request_data,
        "stream_keepalive_interval_seconds",
    )
    if override is not None:
        return override
    value = os.getenv(_STREAM_KEEPALIVE_INTERVAL_SECONDS_ENV, "").strip()
    if not value:
        return _STREAM_KEEPALIVE_DEFAULT_INTERVAL_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _STREAM_KEEPALIVE_DEFAULT_INTERVAL_SECONDS
    return max(0.0, parsed)


def _request_timeout_seconds() -> float:
    value = os.getenv(_REQUEST_TIMEOUT_SECONDS_ENV, "").strip()
    if not value:
        return _REQUEST_TIMEOUT_DEFAULT_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _REQUEST_TIMEOUT_DEFAULT_SECONDS
    return max(0.0, parsed)


def _stream_start_timeout_seconds() -> float:
    return _env_float_seconds(
        _STREAM_START_TIMEOUT_SECONDS_ENV,
        _STREAM_START_TIMEOUT_DEFAULT_SECONDS,
        minimum=0.0,
    )


def _upstream_dispatch_budget_seconds(request_data: Optional[dict]) -> float:
    """How long one streaming dispatch may wait for the response head.

    The clock ends when the upstream writes the response head, and no upstream
    writes one before it has prefilled the prompt.  That wait is therefore a
    prefill wait, not a handshake: a relay that buffers its answer behind a
    queue writes no head for however long the queue takes, whatever the body
    weighs.  Live 2026-11-20 15:58: a healthy gemini-3.8-flash route answered
    with its first byte at 13.69 s (measured directly against ``wawapii.com``),
    while a 10 s connect allowance plus an upload allowance cut its dispatch at
    11.52 s -- so the turn ended with ``stream start timeout after 11.5236s``
    on a route that was about to answer.

    So a streaming request's dispatch budget *is* its first-event budget: both
    clocks end at the first evidence the route is producing anything.  A
    shorter deadline here is not a connect timeout, it is a prefill timeout,
    and one that cut routes this proxy's own first-event budget says are
    allowed 120 s (300 s for a heavy replay, on either wire).  A request that disabled
    every start budget (both ``YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS`` and
    ``YOUNG_ROUTER_REQUEST_TIMEOUT_SECONDS`` are 0) returns 0, which leaves the
    bound to the transport -- exactly what both zeros asked for.

    A silent route is handled by the head hedge, not by this deadline: see
    ``_head_hedge_delay_seconds``.
    """

    first_event = _stream_start_timeout_seconds_for_request(request_data)
    if first_event <= 0:
        return 0.0
    request_timeout = _request_timeout_seconds()
    if request_timeout > 0:
        return min(first_event, request_timeout)
    return first_event


def _head_hedge_delay_seconds(request_data: Optional[dict]) -> float:
    """How long a dispatch waits for the head before a sibling is raced.

    This is a trigger, not a deadline: the primary keeps running, and the
    first head wins.  It is the old connect allowance plus this body's upload
    allowance (10 s + weight/16 KBps: about 11.5 s for a 25 KB chat body, where
    the healthy route measured 13.69 s), capped by the frame hedge's own delay
    (20 s by default) so a heavy replay is not chased at 10 s.  A disabled
    frame hedge (delay 0, or ``YOUNG_ROUTER_STREAM_HEDGE_ENABLED=0``) also
    disables this one, and the first-event budget caps the trigger so it never
    fires after the attempt is already being judged.
    """

    ceiling = _stream_hedge_delay_seconds()
    if ceiling <= 0:
        return 0.0
    delay = _HEAD_HEDGE_DELAY_DEFAULT_SECONDS
    weight = 0
    try:
        weight = (
            _responses_request_module._request_replay_payload_bytes(request_data)
            or 0
        )
    except Exception:
        weight = 0
    delay += float(max(0, weight)) / _UPSTREAM_DISPATCH_FLOOR_BYTES_PER_SECOND
    delay = min(delay, ceiling)
    first_event = _stream_start_timeout_seconds_for_request(request_data)
    if first_event > 0:
        delay = min(delay, first_event)
    return max(0.0, delay)


def _heavy_replay_stream_start_timeout_seconds() -> float:
    return _env_float_seconds(
        _HEAVY_REPLAY_STREAM_START_TIMEOUT_SECONDS_ENV,
        _HEAVY_REPLAY_STREAM_START_TIMEOUT_DEFAULT_SECONDS,
        minimum=0.0,
    )


def _heavy_replay_stream_start_threshold_bytes() -> float:
    """Serialized replay weight at which the heavy first-event budget applies.

    A non-positive value disables heavy-replay scaling entirely.
    """

    value = os.getenv(_HEAVY_REPLAY_STREAM_START_THRESHOLD_BYTES_ENV, "").strip()
    if not value:
        return _HEAVY_REPLAY_STREAM_START_DEFAULT_THRESHOLD_BYTES
    try:
        parsed = float(value)
    except ValueError:
        return _HEAVY_REPLAY_STREAM_START_DEFAULT_THRESHOLD_BYTES
    return parsed


def _heavy_replay_stream_start_budget_for_request(
    request_data: Optional[dict],
) -> Optional[float]:
    """Larger first-event budget for a request replaying a heavy prefix.

    A multi-megabyte replay prefix -- a long Codex task history, image bytes
    inside signed items, or a chat history on its own wire -- legitimately
    delays the first upstream stream event well past the ordinary start
    budget, on every eligible deployment at once, because the delay comes from
    processing the same prefix.  Aborting at the ordinary budget only walks the
    whole route list and fails on each deployment for the same reason.  Scale
    the local start budget with the serialized replay weight instead; the
    request-wide timeout still caps the total wait.

    The weight is not wire-specific: ``_request_replay_payload_bytes`` counts a
    Chat body's ``messages``/``system``/``tools`` exactly as it counts a
    Responses ``input``.  Live 2026-12-07: a local Antigravity turn replayed
    313,000 tokens over ``/v1/chat/completions`` (16 MB of text and 23 inline
    images, one 8.2 MB block) and met the ordinary 120 s cap mid-prefill on
    wawapii, then again on sisct2, until the client gave up 4m51s in.  Gating
    this budget on the Responses shape is what kept that turn out of it.
    """

    threshold = _heavy_replay_stream_start_threshold_bytes()
    if threshold <= 0:
        return None
    if isinstance(request_data, dict) and request_data.get(
        _START_TIMEOUT_OBSERVED_KEY
    ):
        # This turn already spent the heavy budget on a route that sent
        # nothing.  The next routes get the ordinary budget: the delay the
        # heavy budget exists for is the same prefix everywhere, so a route
        # that did not use the five minutes at all is dead rather than slow.
        return None
    if not _request_is_heavy_replay(request_data):
        return None
    return _heavy_replay_stream_start_timeout_seconds()


def _request_is_heavy_replay(request_data: Optional[dict]) -> bool:
    """Whether this replay is large enough to earn the heavy start budget.

    The question the cooldown asks is what the *request* weighs, not how much
    of its budget a previous attempt already spent, so this reads the bytes
    only.  Weight is read on either wire -- a Responses ``input`` plus
    ``instructions`` or a Chat ``messages``/``system``/``tools`` body -- because
    a chat client replaying a 313k-token history pays the same prefill as a
    Codex replay.  It therefore earns the same raised start/idle gap, and the
    same one-strike park for a route that held that whole budget without a byte.
    """

    threshold = _heavy_replay_stream_start_threshold_bytes()
    if threshold <= 0:
        return False
    weight = _responses_request_module._request_replay_payload_bytes(request_data)
    if weight is not None and weight >= threshold:
        return True
    # Serialized bytes undervalue token-dense text.  A CJK or code-heavy
    # Antigravity Chat replay can carry 270k tokens in roughly 560k characters
    # while staying under the 1 MiB byte threshold.  Without this text floor it
    # received the ordinary 120 s idle cap and was cut while a buffered Chat
    # completion was still generating (99s+ for 18k completion tokens on the
    # same session).  The byte threshold stays authoritative; half its value in
    # characters catches the dense text that bytes alone miss.
    text_chars = _responses_request_module._request_replay_text_chars(request_data)
    return text_chars is not None and text_chars >= threshold / 2.0


def _codex_compaction_stream_start_timeout_seconds() -> float:
    return _env_float_seconds(
        _CODEX_COMPACTION_STREAM_START_TIMEOUT_SECONDS_ENV,
        _CODEX_COMPACTION_STREAM_START_TIMEOUT_DEFAULT_SECONDS,
        minimum=0.0,
    )


def _request_metadata_positive_float(
    request_data: Optional[dict],
    key: str,
) -> Optional[float]:
    if not isinstance(request_data, dict):
        return None
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_data,
            metadata_key,
        )
        if not isinstance(metadata, dict):
            continue
        parsed = _safe_float(metadata.get(key))
        if parsed is not None and parsed > 0:
            return parsed
    return None


def _stream_start_timeout_seconds_for_request(request_data: Optional[dict]) -> float:
    override = _request_metadata_positive_float(
        request_data,
        "route_recovery_attempt_timeout_seconds",
    )
    if override is not None:
        return override
    stream_start_timeout = _stream_start_timeout_seconds()
    request_timeout = _request_timeout_seconds()
    if _responses_request_module._request_has_structured_codex_compaction(
        request_data
    ):
        compaction_timeout = _codex_compaction_stream_start_timeout_seconds()
        if request_timeout <= 0:
            return compaction_timeout
        if compaction_timeout <= 0:
            return request_timeout
        return min(compaction_timeout, request_timeout)
    if stream_start_timeout > 0:
        heavy_budget = _heavy_replay_stream_start_budget_for_request(request_data)
        if heavy_budget is not None and heavy_budget > stream_start_timeout:
            stream_start_timeout = heavy_budget
    if stream_start_timeout <= 0:
        return request_timeout
    if request_timeout <= 0:
        return stream_start_timeout
    return min(stream_start_timeout, request_timeout)


def _stream_idle_timeout_seconds_for_request(request_data: Optional[dict]) -> float:
    """Return the local gap budget for the active streaming request.

    Structured Codex compaction emits a bookkeeping event before the upstream
    produces its opaque encrypted compaction item.  That gap can legitimately
    exceed the ordinary stream-idle cap, so use the compaction start budget for
    the post-first-event wait as well.  An explicit zero stall timeout keeps its
    existing meaning and disables the local idle cap.

    A heavy replay earns the same larger gap for the same reason it earns a
    larger first-event budget.  The start watchdog only covers a stream that
    has produced nothing, and LiteLLM announces ``response.created`` locally
    before the upstream has begun prefilling, so that announcement ends the
    start window and hands the same wait to this cap.  Observed live
    2026-11-18: a request replaying 261,000 tokens and 7 MB of signed image
    prefix announced at 13 s, the station then spent minutes prefilling, and
    the 120 s idle cap parked the route mid-prefill; every retry met the same
    cap on a different route.  The outer no-progress guard follows these raised
    budgets when no explicit ``YOUNG_ROUTER_STREAM_NO_PROGRESS_SECONDS`` or
    metadata cap is set, so it does not cut at the ordinary cap while this
    watchdog is still waiting.  A heavy replay keeps its larger post-first-event
    gap even after another route spent the raised first-event budget: that
    one-strike rule narrows the next first event, not the gap once the route has
    begun producing.
    """
    stall_timeout = _stall_timeout_seconds()
    if stall_timeout <= 0:
        return 0.0
    if _responses_request_module._request_has_structured_codex_compaction(
        request_data
    ):
        return max(stall_timeout, _stream_start_timeout_seconds_for_request(request_data))
    if _request_is_heavy_replay(request_data):
        heavy_budget = _heavy_replay_stream_start_timeout_seconds()
        if heavy_budget > stall_timeout:
            request_timeout = _request_timeout_seconds()
            if request_timeout > 0:
                heavy_budget = min(heavy_budget, request_timeout)
            return max(stall_timeout, heavy_budget)
    return stall_timeout


def _same_deployment_retries() -> int:
    value = os.getenv(_SAME_DEPLOYMENT_RETRIES_ENV, "").strip()
    if not value:
        return _SAME_DEPLOYMENT_RETRIES_DEFAULT
    try:
        return max(0, min(20, int(value)))
    except ValueError:
        return _SAME_DEPLOYMENT_RETRIES_DEFAULT


def _same_deployment_retry_budget(exception: Exception) -> int:
    """How many extra attempts this failure may spend on its own route."""

    if (
        _is_upstream_model_unavailable_error(exception)
        or _is_thinking_tool_choice_unsupported_error(exception)
        or _is_audio_input_unsupported_error(exception)
    ):
        return 0
    return _same_deployment_retries()


def _allow_the_failed_deployment_again(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> None:
    """Put the route this failure came from back in the candidate pool.

    A same-route retry is worthless once the failover marking has excluded that
    route: the retry reaches deployment selection, finds the only candidate
    excluded, and answers "no deployments available" without contacting an
    upstream at all.  Measured live on a single-route group: the retry ran
    (``final_route_retry``, 0.2 s later) and the very next attempt was filtered
    out, turning the extra attempt into a second failure.

    Only the deployment this failure named is returned; every other exclusion
    in the request is someone else's verdict and stays.
    """

    failed_id = _responses_execution_module._failed_deployment_id(exception)
    if not failed_id or not isinstance(request_kwargs, dict):
        return
    excluded_ids = _responses_request_module._request_excluded_deployment_ids(
        request_kwargs
    )
    if failed_id not in excluded_ids:
        return
    excluded_ids.discard(failed_id)
    if excluded_ids:
        request_kwargs["_excluded_deployment_ids"] = sorted(excluded_ids)
    else:
        request_kwargs.pop("_excluded_deployment_ids", None)
    metadata = request_kwargs.get("litellm_metadata")
    if isinstance(metadata, dict):
        updated_metadata = metadata.copy()
        if excluded_ids:
            updated_metadata["excluded_deployment_ids"] = sorted(excluded_ids)
        else:
            updated_metadata.pop("excluded_deployment_ids", None)
        request_kwargs["litellm_metadata"] = updated_metadata


def _allow_same_deployment_retry(exception: Exception) -> None:
    """Let the next attempt select the deployment this failure named.

    The fallback round marks the same-route budget exhausted when it gives up on
    a route, and that marker makes ``_mark_exception_for_deployment_failover``
    add the deployment to this request's exclusions again.  A class that is
    retried *on that route* (the station's channel refusal) must clear the
    marker first, or every recovery round is answered locally out of its own
    exclusion (live 2026-11-12: the poll reported ``no deployments available``
    with nothing upstream, three times in ten seconds).
    """

    try:
        delattr(exception, _SAME_DEPLOYMENT_RETRY_EXHAUSTED_ATTR)
    except AttributeError:
        pass
    except Exception:
        pass


def _same_deployment_retry_exhausted(exception: Exception) -> bool:
    return bool(getattr(exception, _SAME_DEPLOYMENT_RETRY_EXHAUSTED_ATTR, False))


def _mark_same_deployment_retry_exhausted(exception: Exception) -> None:
    try:
        setattr(exception, _SAME_DEPLOYMENT_RETRY_EXHAUSTED_ATTR, True)
    except Exception:
        pass


def _same_deployment_retry_pending(exception: Exception) -> bool:
    """Whether this failure may stay on its selected deployment.

    A class can be recoverable without being entitled to another attempt on
    the same route: the explicit same-route budget owns that decision. Once
    it is exhausted, all fallback paths must advance.
    """
    return (
        not _is_upstream_model_unavailable_error(exception)
        and _recovery_policy_for_exception(exception) != _RECOVERY_POLICY_ERROR
        and not _same_deployment_retry_exhausted(exception)
    )


def _stream_route_exhaustion_retry_delay_seconds() -> float:
    return _recovery_interval_seconds()


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def _env_float_seconds(name: str, default: float, *, minimum: float = 0.0) -> float:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        parsed = float(value)
    except ValueError:
        return default
    if parsed < minimum:
        return default
    return parsed


def _recovery_policy_setting(name: str, default: str) -> str:
    value = os.getenv(name, "").strip().lower()
    return value if value in _RECOVERY_POLICY_VALUES else default


def _recovery_policy_for_exception(exception: Exception) -> str:
    """Classify an exhausted route failure before deciding to wait or cool down.

    This deliberately does not use a failed deployment id as evidence that an
    error is transient. A deployment-specific 400 is still deterministic until
    a protocol/input compatibility bridge fixes it.
    """
    if _is_tool_history_terminal(exception):
        # A peer may accept an incomplete replay, but once every candidate has
        # refused it there is no route-recovery action left. Keep the final
        # verdict ahead of the per-route policy marker, otherwise the exhausted
        # request enters the recovery poll and replays the same missing output.
        return _RECOVERY_POLICY_ERROR
    if _is_audio_input_unsupported_error(exception):
        return _RECOVERY_POLICY_ERROR
    if _is_image_generation_all_deployments_unsupported_error(exception):
        return _RECOVERY_POLICY_ERROR
    if _is_thinking_tool_choice_unsupported_error(exception):
        # A rejected parameter combination does not make the route unhealthy,
        # even when the upstream takes a long time to return the error.
        return _RECOVERY_POLICY_ERROR
    if _is_reasoning_effort_unsupported_error(exception):
        # The same reading for the effort tier: the route has no step for it,
        # the replay without the reasoning fields is the compatible request, and
        # a route that still refuses after that replay is answering about this
        # body rather than about its own health.  Read as a server error (the
        # gateway's own 502) it parked a route that serves every other tier.
        return _recovery_policy_setting(
            _RECOVERY_POLICY_REQUEST_ERROR_ENV,
            _RECOVERY_POLICY_ERROR,
        )
    if _is_model_concurrency_rejection_error(exception):
        # A route at its cap is not broken and nothing upstream refused: it is
        # busy for as long as its requests run.  The attempt still advances (a
        # peer may have a free slot) and, with no peer, waits out the recovery
        # window rather than parking the route -- a cooldown here would remove
        # the only route of a single-route group from its own next request.
        return _RECOVERY_POLICY_RECOVERY

    # The station behind this route picked a channel, and that channel refused
    # the attempt mid-stream: the route's own key was accepted, no account of
    # ours is broken, and a cooldown would park a healthy route.  On a
    # single-route group that park is what emptied the only pool entry, so every
    # client retry was answered locally with "no deployments available" -- the
    # fast failures of 2026-11-12.  Another attempt can reach another channel,
    # so this is recovery; ``streaming_recovery`` bounds the same-route rounds
    # so a station that refuses every channel cannot hold the client for the
    # whole recovery window.
    if _is_upstream_channel_refused_error(exception):
        return _RECOVERY_POLICY_RECOVERY

    # The upstream said the model is queued and when to come back.  Its own
    # status for that is a 403, which the raw-status branch below parks as a
    # policy refusal: that cooldown removed a healthy route from every later
    # attempt for a wait the upstream had already bounded.  Nothing was refused
    # and nothing else about the route changed, so this is recovery.
    if _is_upstream_queue_wait_error(exception):
        return _RECOVERY_POLICY_RECOVERY

    if _is_no_deployments_available_error(exception):
        # The pool answered for *this request*: every candidate is either
        # excluded by this attempt or already cooling for its own recorded
        # failure.  Charging that answer to a route parks it for a failure no
        # upstream gave -- and on a single-route group it erases the only route
        # from the very next attempt (live 2026-11-12: the recovery poll's local
        # "no deployments available" round re-parked the route the poll was
        # about to retry, so every later round failed locally in milliseconds).
        #
        # Read before the preserved policy and before the slow-failure rule: the
        # wrapper is raised at the *end* of an attempt that may have run for
        # minutes, so the age rule charged it to the route even though this
        # answer named no upstream at all (the live trace labelled it
        # ``recovery_cooldown`` on 2026-11-12 for exactly that reason).
        return _RECOVERY_POLICY_RECOVERY

    preserved = getattr(exception, _SANITIZED_UPSTREAM_ROUTE_FAILURE_POLICY_ATTR, None)
    if preserved in _RECOVERY_POLICY_VALUES:
        return preserved
    preserved = getattr(exception, _ROUTE_FAILURE_POLICY_ATTR, None)
    if preserved in _RECOVERY_POLICY_VALUES:
        return preserved

    if _is_local_gateway_auth_rejection_error(exception):
        # No route was involved at all: this proxy refused the caller's key.
        # Cooling down or polling would blame a provider for an answer the
        # provider never gave, and the key is what has to change.
        return _RECOVERY_POLICY_ERROR

    if _is_local_stream_start_timeout_error(exception):
        if _is_heavy_replay_start_timeout_error(exception) and not (
            _stream_start_timeout_policy_is_configured()
        ):
            # A heavy replay's first-event budget is the request's own prefill
            # time: every candidate pays it for the same prefix, and the attempt
            # already moved on to a sibling at the ordinary budget.  Parking the
            # routes that spent it is what emptied the group -- live 2026-12-14
            # 14:19Z: two DeepSeek routes each waited their 300 s, were parked,
            # and the turn then sat in the recovery poll on ``no deployments
            # available`` while the client showed every route cooling down.  The
            # stop is this proxy's own verdict, so the turn states it instead of
            # waiting out a cooldown nothing about the request earned; an
            # operator who wants the park sets
            # ``YOUNG_ROUTER_RECOVERY_POLICY_STREAM_START_TIMEOUT``.
            return _RECOVERY_POLICY_ERROR
        return _recovery_policy_setting(
            _RECOVERY_POLICY_STREAM_START_TIMEOUT_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )
    if _is_local_stream_timeout_error(exception):
        return _recovery_policy_setting(
            _RECOVERY_POLICY_STREAM_IDLE_TIMEOUT_ENV,
            _RECOVERY_POLICY_RECOVERY,
        )
    if _is_local_shutdown_exception(exception):
        # This worker truncated the stream while it was exiting; the upstream
        # said nothing. No route can be quarantined, and no recovery wait can
        # outlast the process that owns it, so the failure is terminal here.
        return _RECOVERY_POLICY_ERROR

    if _is_upstream_unreachable_error(exception):
        # Nothing was ever exchanged with this host: the handshake, the name
        # lookup, or the response head never happened.  That is the one
        # connectivity shape a sibling route answers instead, and the one a
        # replay cannot disprove, so it outranks the generic network policy
        # (``recovery``, which deliberately keeps a route that dropped a live
        # body) and the slow-failure rule below -- an unreachable host is not
        # slow, it is absent, and the turn learns nothing by waiting longer.
        # Measured 2026-11-15: without this branch a dead route was selected
        # first on every turn of that group, and it was recorded as
        # ``recovery`` so no cooldown ever accrued.
        return _recovery_policy_setting(
            _RECOVERY_POLICY_UNREACHABLE_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )

    if _is_slow_failure(exception) and not (
        _is_context_size_error(exception)
        or _is_request_body_size_rejection_error(exception)
    ):
        # The route took longer than any request-level verdict is worth and
        # only then refused.  A replay that a sibling route judges in
        # milliseconds was not the problem; this route was, whether it ran out
        # of capacity, lost its account, or sat on a dead link.  Every such
        # refusal is recoverable for that reason alone -- reading the status
        # and the wording alone ended turns a sibling could have served, and
        # the turn had already paid the route's slow answer to learn nothing.
        #
        # Size refusals are the exception, and not for their status: they are
        # slow here for a reason that has nothing to do with the route -- a
        # payload that takes a minute to upload is the payload's own delay --
        # and every sibling would answer the same bytes the same way.  Cooling
        # them down in turn parks the whole group on one oversized request.
        return _recovery_policy_setting(
            _RECOVERY_POLICY_SERVER_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )

    status_code = _exception_status_code(exception)
    # A transport wrapper can hide a server's own answer behind its own class
    # name.  When the wrapped error names an upstream HTTP status, that status
    # is the evidence: the server answered, so the route's policy is decided by
    # what it said rather than by the wrapper's connectivity shape.
    if status_code is None:
        status_code = _nested_upstream_status_code(exception)
    text = _exception_text(exception)
    if status_code == 402 or any(
        marker in text for marker in _UPSTREAM_BALANCE_ERROR_MARKERS
    ):
        return _recovery_policy_setting(
            _RECOVERY_POLICY_BALANCE_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )
    if (
        _is_upstream_relay_capacity_error(exception)
        or _is_upstream_model_unavailable_error(exception)
    ):
        if _client_fingerprint_module.demands_client_identity(exception):
            # The route stated two things at once: nothing is free right now,
            # and this group only serves one client family.  The first is
            # capacity, but the second is what this route answers to *this*
            # caller -- and the next attempt on it carries that client's marks
            # (see ``client_fingerprint``).  Parking it would only delay the
            # attempt that can succeed, so the turn advances without a cooldown.
            return _RECOVERY_POLICY_RECOVERY
        return _recovery_policy_setting(
            _RECOVERY_POLICY_SERVER_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )
    # A server that refuses this route by policy or region answers the same way
    # to every replay, so the route is unusable until someone changes the
    # account, key, or region.  Waiting it out is not recovery; cooling it down
    # is what stops a dead route from being tried on every request.
    if status_code == 403:
        return _recovery_policy_setting(
            _RECOVERY_POLICY_REQUEST_ERROR_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )
    if (
        _is_context_size_error(exception)
        or _is_request_body_size_rejection_error(exception)
        or _is_terminal_prompt_or_policy_error(exception)
        or _is_ssl_verification_error(exception)
        or _is_responses_schema_unsupported_error(exception)
        or _is_upstream_gateway_bad_request_error(exception)
        or _is_image_parameter_or_capability_bad_request_error(exception)
        or _is_deployment_compatible_bad_request_error(exception)
        or _is_upstream_max_tokens_cap_error(exception)
    ):
        return _recovery_policy_setting(
            _RECOVERY_POLICY_REQUEST_ERROR_ENV,
            _RECOVERY_POLICY_ERROR,
        )

    # Read after the refusals above: a policy refusal keeps its own verdict even
    # when its wording mentions the account.  One route's own account being
    # restricted is a different fact -- no replay can change that answer, and a
    # sibling route can still serve the same bytes.  Leaving it to the request
    # error below kept the dead route first in every request and ended the turn
    # on it, so it is parked instead and the request advances to the sibling.
    if _is_upstream_session_rejected_error(exception):
        # The route's own credential is what the upstream refused, even though
        # the adapter reports it as a 400.  No replay changes that answer, and a
        # sibling deployment can still serve the same bytes, so the route is
        # parked and the turn advances.
        return _recovery_policy_setting(
            _RECOVERY_POLICY_REQUEST_ERROR_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )
    if _is_upstream_account_restricted_error(exception):
        return _recovery_policy_setting(
            _RECOVERY_POLICY_REQUEST_ERROR_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )
    if _is_upstream_client_version_rejected_error(exception):
        # The route's channel runs a client too old for the model it was asked
        # to serve.  No replay can change that: the same bytes were served by a
        # sibling route of the same group, and leaving this one in front made
        # every request pay the same refused round trip.  A cooldown is what
        # moves the turn to the sibling that can answer.
        return _recovery_policy_setting(
            _RECOVERY_POLICY_REQUEST_ERROR_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )
    if _is_upstream_model_unpriced_error(exception):
        # The station's own price table has no entry for this model, so it
        # answers every request for it with the same 400 until an administrator
        # prices it.  That is a fact about the route, not about the bytes: a
        # sibling deployment of the same group served the identical request.
        # Read as the request's own verdict this ended the turn on the first
        # route and never parked it, so every request paid the same refusal.
        return _recovery_policy_setting(
            _RECOVERY_POLICY_REQUEST_ERROR_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )
    if _is_upstream_tool_history_rejected_error(exception):
        # The route refused *this replay* because its tool calls and outputs no
        # longer pair up.  Another candidate may accept the same history, and
        # the route itself is not broken, so this attempt moves on instead of
        # ending the turn (the same reading as a refused thinking replay).
        return _RECOVERY_POLICY_RECOVERY
    if _is_upstream_request_field_rejected_error(exception):
        # The same reading, for the field layout this proxy builds: a route
        # whose validator refuses ``extra_body`` or ``litellm_params`` says
        # nothing about the bytes' meaning, and a sibling may accept them.
        return _RECOVERY_POLICY_RECOVERY
    if _is_thinking_replay_contract_error(exception):
        # The route that refused is not broken -- it refuses a history that
        # dropped its own out-of-band thinking, and another route can answer
        # the same history. It is read as a refusal of this attempt, so the
        # group keeps looking instead of ending the turn with
        # ``upstream_route_failure`` after every other route had already
        # refused for its own reason.
        return _RECOVERY_POLICY_RECOVERY
    if _is_encrypted_replay_refused_error(exception):
        # The history is what this route cannot read, not the request's bytes
        # and not the route's own health: another account serves the same
        # replay, while the refusing route keeps serving other traffic.  It is
        # therefore an ``error`` for *this* body -- the fallback hops through
        # the siblings inside the attempt, and once every candidate has said it
        # cannot decrypt, the turn ends with a named stop instead of replaying
        # the same ciphertext for the recovery window.
        return _RECOVERY_POLICY_ERROR
    if status_code in {400, 409, 422}:
        return _recovery_policy_setting(
            _RECOVERY_POLICY_REQUEST_ERROR_ENV,
            _RECOVERY_POLICY_ERROR,
        )

    if status_code is None and getattr(exception, "stream_incomplete", False):
        return _recovery_policy_setting(
            _RECOVERY_POLICY_SERVER_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )

    if _is_network_recovery_exception(exception):
        return _recovery_policy_setting(
            _RECOVERY_POLICY_NETWORK_ENV,
            _RECOVERY_POLICY_RECOVERY,
        )

    if _is_route_cut_stream_error(exception):
        # The route answered, started writing this stream, and then closed the
        # body before its own framing was complete, with no connectivity cause
        # anywhere in the chain.  The bytes the client already received cannot
        # be replayed, so this attempt is over -- but the route is the thing that
        # failed, and it will fail the same way on the next request.  A cooldown
        # is what makes the next attempt pick a different deployment instead of
        # the upstream that just cut a turn mid-answer.
        return _recovery_policy_setting(
            _RECOVERY_POLICY_SERVER_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )

    if _is_upstream_body_read_failure(exception):
        # The same fault as the branch above with the diagnosis missing: a read
        # of an already-accepted response failed and the transport said nothing
        # about framing.  Reading that as ``error`` -- the default for every
        # exception nothing else claims -- told the client a route it had just
        # been cut on was a refusal its own bytes had earned, and the client
        # ended the turn because the sentence named no cause it retries.  It is
        # not a connectivity outage either: that branch waits without a
        # deadline, so a route that cuts every long answer would hold the
        # client's stream open for as long as it kept failing.  The route is
        # parked instead, and the attempt ends as the transient stop it is.
        return _recovery_policy_setting(
            _RECOVERY_POLICY_SERVER_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )

    # A server-error status is the route's own answer, so it outranks every
    # sentence below.  ``_UPSTREAM_TEMPORARY_ERROR_MARKERS`` holds the wording a
    # rate-limiting upstream uses -- and the *same* wording a relay puts on a
    # dead channel: "service temporarily unavailable", "overloaded", "try again
    # later".  Read first, that sentence turned a 503 into "busy, retry" (live
    # 2026-11-04: one route answered 503 for an hour and was never parked, so
    # every turn paid it before a sibling answered), and it never counted a
    # failure against the route.  The number is the evidence a wrapper cannot
    # garble: every 5xx means this route failed, whether it says 500, 502, 503,
    # 504 or 599, and the configured server-error policy is what decides what to
    # do about that.  Wording still decides a failure whose status this proxy
    # could not read.
    if status_code != 429 and _is_upstream_http_route_error(exception):
        return _recovery_policy_setting(
            _RECOVERY_POLICY_SERVER_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )

    if status_code == 429 or any(
        marker in text for marker in _UPSTREAM_TEMPORARY_ERROR_MARKERS
    ):
        rate_limit_policy = _recovery_policy_setting(
            _RECOVERY_POLICY_RATE_LIMIT_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )
        # The default cools a rate-limited route down, because the alternative
        # was measured on the live gateway: one route answered 691 refusals in
        # 10.7 hours, recovered within five minutes four times (0.6%), and was
        # still tried first on every single request -- 113 minutes of the
        # window spent waiting for a route that was not going to answer.  Two
        # consecutive failures now park it for the ordinary window, so the
        # next request starts on the tier that can serve.
        #
        # An explicit policy is never overridden: a user who set ``error``
        # wants a terminal answer, and one who set ``recovery`` wants every 429
        # retried in place even when it repeats.  Only that ``recovery``
        # setting is refined, and only for an answer that named a reset beyond
        # the retry horizon -- the route cannot serve before then, so retrying
        # it first on every request buys only the same refusal.
        if rate_limit_policy == _RECOVERY_POLICY_RECOVERY and _is_quota_window_rate_limit_error(
            exception
        ):
            return _RECOVERY_POLICY_COOLDOWN
        return rate_limit_policy

    # A timeout-carrying class with no readable status is still a route that
    # failed to answer, so it keeps the server-error reading.
    if type(exception).__name__ in _UPSTREAM_TEMPORARY_ERROR_CLASS_NAMES:
        return _recovery_policy_setting(
            _RECOVERY_POLICY_SERVER_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )

    return _recovery_policy_setting(
        _RECOVERY_POLICY_REQUEST_ERROR_ENV,
        _RECOVERY_POLICY_ERROR,
    )


def _is_refusal_about_the_request_body(exception: Exception) -> bool:
    """Whether an upstream's refusal was a verdict on these bytes.

    A single-route group has nowhere to send a body the route rejected, so a
    verdict on the body ends the turn; anything else is the route being
    unavailable and is waited out.  Telling the two apart needs positive
    evidence that an upstream *read the body and refused it*, not the absence
    of evidence that it was available:

    * the route was at its concurrency cap -- measured live, one route serving
      16 requests refused a 17th with "already serving 16 request(s)", and
      that read as a body verdict, ending a turn whose bytes were never
      judged at all;
    * the route is unavailable, cooling down, or unreachable -- no upstream
      saw the body in that case either.

    What remains is a 4xx from a route that took the request.  That is the
    only shape that repeats identically on the same bytes.
    """

    if _is_model_concurrency_rejection_error(exception):
        return False
    if (
        _is_no_deployments_available_error(exception)
        or _is_upstream_model_unavailable_error(exception)
    ):
        return False
    status_code = _exception_status_code(exception)
    if status_code is None:
        status_code = _nested_upstream_status_code(exception)
    return status_code is not None and 400 <= status_code < 500


def _recovery_max_seconds() -> float:
    return _env_float_seconds(
        _RECOVERY_MAX_SECONDS_ENV,
        _RECOVERY_MAX_DEFAULT_SECONDS,
        minimum=0.0,
    )
def _recovery_max_seconds_for_request(request_data: Optional[dict]) -> float:
    override = _request_metadata_positive_float(
        request_data,
        "route_recovery_max_seconds",
    )
    configured_max_seconds = (
        override if override is not None else _recovery_max_seconds()
    )
    return configured_max_seconds


def _recovery_interval_seconds() -> float:
    return _env_float_seconds(
        _RECOVERY_INTERVAL_SECONDS_ENV,
        _RECOVERY_INTERVAL_DEFAULT_SECONDS,
        minimum=0.001,
    )


def _is_route_recovery_poll_payload(request_kwargs: Optional[dict]) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs,
            metadata_key,
        ) or {}
        if isinstance(metadata, dict) and metadata.get(_ROUTE_RECOVERY_POLL_METADATA_KEY) is True:
            return True
    litellm_params = request_kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        for metadata_key in ("litellm_metadata", "metadata"):
            metadata = litellm_params.get(metadata_key)
            if isinstance(metadata, dict) and metadata.get(_ROUTE_RECOVERY_POLL_METADATA_KEY) is True:
                return True
    return False


def _is_route_recovery_poll_error(exception: Exception) -> bool:
    # A reachable route gave a definite, unusable answer. The ordinary
    # failover may try a peer; polling the same history for hours cannot help.
    if isinstance(exception, _HistoricalNotesWithoutAnswer) or _is_upstream_model_not_found_error(exception):
        return False
    return _recovery_policy_for_exception(exception) != _RECOVERY_POLICY_ERROR


def _is_streaming_error_fallback_eligible(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> bool:
    """Whether a streaming fallback round can act on this failure at all.

    The one-shot fallback and the recovery poll dispatch through the same
    round, and that round only asks the router for another deployment for the
    failures this predicate names.  Anything else returns an empty round
    immediately -- the poll then records the unchanged exception as a failed
    attempt, waits five seconds, and does the same thing again.  A seed no
    round can dispatch must therefore end the turn here, not buy the recovery
    window: live 2026-11-18 one Codex thread spent seventeen minutes and 213
    rounds that way, each round failing in milliseconds, while the client sat
    behind keepalives with no answer.
    """

    return (
        _is_request_scoped_priority_deployment_failover_error(
            exception,
            request_kwargs,
        )
        or _is_no_deployments_available_error(exception)
        # A route whose thinking replay dropped its own out-of-band field is
        # retried by ``reasoning_replay`` on the same route; the round is the
        # hop that reaches it after the repair has marked the request.
        or _is_thinking_replay_contract_error(exception)
    )


def _should_return_route_recovery_stream(
    exception: Exception,
    request_kwargs: Optional[dict],
    router: Any = None,
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    if _is_route_recovery_poll_payload(request_kwargs):
        return False
    if request_kwargs.get("stream") is not True:
        return False
    # A body an upstream already refused by size will not fit any later: the
    # poll would replay identical bytes for the whole recovery window while the
    # client waits. Surface the explicit rejection instead.
    if _request_body_size_rejected(request_kwargs):
        return False
    # Route recovery is a routing decision.  The stream adapter selects the
    # wire method later, but the recovery/cooldown policy must not depend on
    # the client-facing protocol.
    if not _streaming_module._request_supports_streaming_error_fallback(
        request_kwargs
    ):
        return False
    if not _is_route_recovery_poll_error(exception):
        return False
    if not _is_streaming_error_fallback_eligible(exception, request_kwargs):
        # A recovery stream whose every round would be an empty replay is
        # keepalives with no attempt behind them.  Hand the failure back to the
        # ordinary path, where its terminal sentence is built.
        return False
    if _recovery_max_seconds_for_request(request_kwargs) <= 0:
        return False
    if (
        router is not None
        and not _is_thinking_replay_contract_error(exception)
        and _responses_execution_module._ordered_deployment_fallback_entry(router, exception, request_kwargs)
    ):
        return False
    return True


def _route_recovery_stream_response(
    request_data: dict,
    exception: Exception,
) -> AsyncIterator[Any]:
    return _RouteRecoveryStreamResponse(request_data, exception)


def _is_route_recovery_stream_response(response: Any) -> bool:
    return isinstance(response, _RouteRecoveryStreamResponse)


def _failed_responses_stream_response(
    request_data: dict,
    exception: Exception,
) -> AsyncIterator[Any]:
    return _TerminalFailedResponsesStreamResponse(request_data, exception)


def _is_failed_responses_stream_response(response: Any) -> bool:
    return isinstance(response, _TerminalFailedResponsesStreamResponse) or bool(
        getattr(response, "_young_router_terminal_failed_stream", False)
    )


def _is_sanitized_upstream_route_failure_error(exception: Exception) -> bool:
    return bool(getattr(exception, _SANITIZED_UPSTREAM_ROUTE_FAILURE_ATTR, False))


def _is_terminal_responses_stream_failure_error(exception: Exception) -> bool:
    if _is_sanitized_upstream_route_failure_error(exception):
        return True
    return _recovery_policy_for_exception(exception) == _RECOVERY_POLICY_ERROR


def _should_return_failed_responses_stream(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    if _is_route_recovery_poll_payload(request_kwargs):
        return False
    if request_kwargs.get("stream") is not True:
        return False
    if not _streaming_module._request_is_responses_stream(request_kwargs):
        return False
    # A worker replacement closes its accepted connection while the stream is
    # still being drained.  This is local lifecycle teardown, not a terminal
    # upstream response: returning a synthetic ``response.failed`` here makes
    # Pi render ``router_restarting`` and abort a turn the replacement can
    # reconnect.
    if _is_local_shutdown_exception(exception):
        return False
    return _is_terminal_responses_stream_failure_error(exception)


# How far back an item-cap cut still counts against a route.  The rule is two
# such cuts inside this window: a route that caps a long turn twice in five
# minutes cannot finish them, while a cap an hour old says nothing about now.
_ITEM_CAP_COOLDOWN_WINDOW_SECONDS = 300.0

# How far back a lost head race still counts against a route.  A lost race on
# its own is weak evidence -- this group's healthy turns prefill for 15-94 s and
# the hedge fires at 10-20 s, so a working route can lose one -- which is why it
# is charged to the configured threshold rather than parked outright.  But the
# tally cannot be cleared by a success, or "keeps losing" is never observable:
# live 2026-12-09, the order-0 relay was overtaken four times in one session and
# every success in between erased the count (``deployment_cooldown_cleared
# failures=1``), so it was never parked and every slow turn paid it first again.
# Two losses inside this window park it; an older loss says nothing about now.
_HEDGE_LOSS_COOLDOWN_WINDOW_SECONDS = 300.0

# How far apart two routes' cut bodies may be and still describe one fault on
# this machine's path to the network.  A body the upstream cut mid-stream is
# charged to the route on the first occurrence (a route that cuts a turn will
# cut the next one too), but that inference only holds while the route is the
# only thing that failed.  When two unrelated hosts cut a streaming body inside
# this window, the one thing they share is this machine's egress, not their
# channels: live 2026-12-10 00:16 (+08) sisct2 cut two Responses bodies at
# :01 and :06, youyangai cut three at :11-:14 and tken lost one at :39 -- four
# providers in 38 s while youyangai had answered a fresh turn at :04.  The
# youyangai route was then parked for 300 s off three failures that were one
# local transport outage, and every request in that window lost the route the
# user was actually using.  The window is shorter than the cooldown it
# suppresses: an outage that old cannot explain a cut now.
_TRANSPORT_CUT_CORRELATION_WINDOW_SECONDS = 120.0
# Evidence only needs to outlive the window above, not the whole process.
_TRANSPORT_CUT_STRIKES_MAX = 16


def _deployment_cooldown_failure_threshold() -> int:
    value = os.getenv(_DEPLOYMENT_COOLDOWN_FAILURES_ENV, "").strip()
    if not value:
        return _DEPLOYMENT_COOLDOWN_DEFAULT_FAILURES
    try:
        parsed = int(value)
    except ValueError:
        return _DEPLOYMENT_COOLDOWN_DEFAULT_FAILURES
    return max(0, parsed)


def _head_hedge_abandoned_cooldown_failure_threshold() -> int:
    """Strikes of parallel-route silence before the route is skipped.

    A client leaving before either route responds and a sibling winning the
    response-head race both show the original route stayed silent past the
    hedge trigger. The ordinary failure threshold applies elsewhere.
    """

    value = os.getenv(_HEAD_HEDGE_ABANDONED_FAILURES_ENV, "").strip()
    if not value:
        return _HEAD_HEDGE_ABANDONED_FAILURES_DEFAULT
    try:
        parsed = int(value)
    except ValueError:
        return _HEAD_HEDGE_ABANDONED_FAILURES_DEFAULT
    return max(0, parsed)


def _deployment_cooldown_seconds() -> float:
    value = os.getenv(_DEPLOYMENT_COOLDOWN_SECONDS_ENV, "").strip()
    if not value:
        return _DEPLOYMENT_COOLDOWN_DEFAULT_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _DEPLOYMENT_COOLDOWN_DEFAULT_SECONDS
    return max(0.0, parsed)


def _deployment_cooldown_enabled() -> bool:
    return _deployment_cooldown_failure_threshold() > 0 and _deployment_cooldown_seconds() > 0


def _replay_reasoning_elision_enabled() -> bool:
    """Whether a size refusal may be retried with older reasoning elided."""

    raw = os.environ.get(_REPLAY_REASONING_ELISION_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in {
        "0",
        "false",
        "off",
        "no",
        "disabled",
    }


def _replay_reasoning_elision_keep() -> int:
    """How many of the newest reasoning items a shortened replay keeps."""

    raw = os.environ.get(_REPLAY_REASONING_ELISION_KEEP_ENV)
    if raw is None or not str(raw).strip():
        return _REPLAY_REASONING_ELISION_KEEP_DEFAULT
    try:
        keep = int(str(raw).strip())
    except (TypeError, ValueError):
        return _REPLAY_REASONING_ELISION_KEEP_DEFAULT
    return keep if keep >= 0 else _REPLAY_REASONING_ELISION_KEEP_DEFAULT


def _is_upstream_input_item_limit_error(exception: Any) -> bool:
    """Whether the upstream refused this replay for carrying too many items.

    Deliberately not part of ``_is_context_size_error``: that classification is
    what tells Codex to compact and is not retryable, while this one is the
    router's cue to resend a shorter history first.
    """

    return bool(getattr(exception, _UPSTREAM_INPUT_ITEM_LIMIT_ATTR, False))


def _stream_hedge_delay_seconds() -> float:
    """How long the first frame is awaited before a sibling joins the race.

    ``0`` disables the hedge, and so does
    ``YOUNG_ROUTER_STREAM_HEDGE_ENABLED=0``.  The delay is not a deadline: the
    first attempt keeps running either way, so a route that legitimately
    prefills for a minute still answers.
    """

    enabled = os.getenv(_STREAM_HEDGE_ENABLED_ENV, "").strip().lower()
    if enabled in {"0", "false", "off", "no", "disabled"}:
        return 0.0
    value = os.getenv(_STREAM_HEDGE_DELAY_SECONDS_ENV, "").strip()
    if not value:
        return _STREAM_HEDGE_DELAY_DEFAULT_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _STREAM_HEDGE_DELAY_DEFAULT_SECONDS
    return max(0.0, parsed)


def _stream_start_timeout_cooldown_seconds() -> float:
    """How long a route that never sent a first byte stays out of rotation."""

    return _env_float_seconds(
        _STREAM_START_TIMEOUT_COOLDOWN_SECONDS_ENV,
        _STREAM_START_TIMEOUT_COOLDOWN_DEFAULT_SECONDS,
        minimum=0.0,
    )


def _deployment_cooldown_recording_enabled_for_request(
    request_kwargs: Optional[dict],
) -> bool:
    """Whether this request class may add failures to the shared cooldown pool."""
    if _responses_request_module._request_has_structured_codex_compaction(
        request_kwargs
    ):
        return _env_bool(
            _DEPLOYMENT_COOLDOWN_COMPACTION_ENABLED_ENV,
            _DEPLOYMENT_COOLDOWN_COMPACTION_DEFAULT_ENABLED,
        )
    return _env_bool(
        _DEPLOYMENT_COOLDOWN_ORDINARY_ENABLED_ENV,
        _DEPLOYMENT_COOLDOWN_ORDINARY_DEFAULT_ENABLED,
    )


def _deployment_cooldown_file_path() -> Optional[str]:
    return _state_module._deployment_cooldown_file_path()


def _deployment_cooldown_state_map(payload: dict[str, Any]) -> dict[str, Any]:
    payload.setdefault("schema_version", 1)
    cooldowns = payload.setdefault("cooldowns", {})
    if not isinstance(cooldowns, dict):
        cooldowns = {}
        payload["cooldowns"] = cooldowns
    return cooldowns


def _recent_transport_cut_strikes(state: Any, now: float) -> list[float]:
    """The times this state's route has had a body cut by the transport.

    The stamps are shared state because selection, the success callback and the
    failure recorder all run in different workers.  A stamp older than
    ``_TRANSPORT_CUT_CORRELATION_WINDOW_SECONDS`` cannot describe a cut now and
    is dropped here, so callers only ever see current evidence.
    """

    if not isinstance(state, dict):
        return []
    recent: list[float] = []
    for stamp in state.get("stream_cut_strikes") or []:
        try:
            value = float(stamp)
        except (TypeError, ValueError):
            continue
        if now - value <= _TRANSPORT_CUT_CORRELATION_WINDOW_SECONDS:
            recent.append(value)
    return recent


def _clean_deployment_cooldown_state(
    state: Any,
    *,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    if not isinstance(state, dict):
        return None
    cleaned = dict(state)
    reference = now if now is not None else time.time()
    try:
        cooldown_until = float(cleaned.get("cooldown_until") or 0.0)
    except (TypeError, ValueError):
        cooldown_until = 0.0
    if cooldown_until > 0 and now is not None and cooldown_until <= now:
        return None
    strikes = _recent_transport_cut_strikes(cleaned, reference)
    if strikes:
        cleaned["stream_cut_strikes"] = strikes
    else:
        cleaned.pop("stream_cut_strikes", None)
    if (
        cleaned.get("correlated_transport_cut")
        and cooldown_until <= reference
        and not strikes
        and not cleaned.get("item_cap_cut")
        and not cleaned.get("hedge_loss")
    ):
        # A correlation marker is evidence, not a cooldown.  Once its last cut
        # is older than the window it teaches nothing and is dropped instead of
        # living in the shared document forever.
        return None
    try:
        failures = int(cleaned.get("failures") or 0)
    except (TypeError, ValueError, OverflowError):
        # ``int(inf)`` is an OverflowError, and JSON reads ``1e999`` as inf: one
        # such entry made every shared cooldown update raise, so it could never
        # be pruned either.
        failures = 0
    cleaned["failures"] = max(0, failures)
    cleaned["cooldown_until"] = cooldown_until
    return cleaned


def _sync_deployment_cooldowns_from_shared_locked(
    cooldowns: dict[str, Any],
    now: float,
) -> None:
    shared: dict[str, dict[str, Any]] = {}
    expired_keys: list[str] = []
    for cooldown_key, state in list(cooldowns.items()):
        cleaned = _clean_deployment_cooldown_state(state, now=now)
        if cleaned is None:
            expired_keys.append(cooldown_key)
            continue
        shared[cooldown_key] = cleaned
        cooldowns[cooldown_key] = cleaned
    for cooldown_key in expired_keys:
        cooldowns.pop(cooldown_key, None)

    with _DEPLOYMENT_COOLDOWN_LOCK:
        _DEPLOYMENT_COOLDOWNS.clear()
        _DEPLOYMENT_COOLDOWNS.update({key: value.copy() for key, value in shared.items()})


def _deployment_cooldown_update_shared(callback: Any) -> Any:
    path = _deployment_cooldown_file_path()
    if not path:
        return None

    def update(payload: dict[str, Any]) -> Any:
        now = time.time()
        cooldowns = _deployment_cooldown_state_map(payload)
        _sync_deployment_cooldowns_from_shared_locked(cooldowns, now)
        result = callback(cooldowns, now)
        _sync_deployment_cooldowns_from_shared_locked(cooldowns, now)
        return result, now

    try:
        return _state_module._locked_json_state_update(path, update)
    except (OSError, sqlite3.Error):
        return None


def _session_deployment_affinity_enabled() -> bool:
    """Whether session deployment (prompt-cache) affinity steers routing.

    Enabled by default; set ``YOUNG_ROUTER_SESSION_DEPLOYMENT_AFFINITY`` to
    ``0``/``off``/``false`` to restore pure strategy-based selection.
    """

    value = os.getenv(_SESSION_DEPLOYMENT_AFFINITY_ENV, "").strip().lower()
    return value not in ("0", "off", "false")


def _request_session_affinity_id(request_kwargs: Optional[dict]) -> Optional[str]:
    """First session-like identifier in the request, for cache affinity."""

    request_kwargs = request_kwargs or {}
    found: list[str] = []

    def visit(value: Any, depth: int = 0) -> None:
        if depth > 6 or found:
            return
        if isinstance(value, dict):
            for key, nested in value.items():
                normal = _normal_trace_key(key)
                if (
                    any(fragment in normal for fragment in _SESSION_ID_KEY_FRAGMENTS)
                    and isinstance(nested, (str, int))
                    and str(nested).strip()
                ):
                    found.append(str(nested).strip())
                    return
                if isinstance(nested, (dict, list)):
                    visit(nested, depth + 1)
        elif isinstance(value, list):
            for nested in value[:20]:
                if isinstance(nested, (dict, list)):
                    visit(nested, depth + 1)

    visit(request_kwargs)
    # Pi and other OpenAI Responses clients use the prompt-cache key as their
    # stable conversation identifier while omitting session headers. It names
    # the same upstream cache namespace, so retain the deployment by this key
    # when no explicit session/thread id is present.
    if not found:
        for container in (
            request_kwargs,
            request_kwargs.get("extra_body"),
            request_kwargs.get("litellm_params"),
        ):
            if not isinstance(container, dict):
                continue
            value = container.get("prompt_cache_key")
            if isinstance(value, (str, int)) and str(value).strip():
                found.append(str(value).strip())
                break
    return found[0] if found else None


def _session_affinity_state_map(payload: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(payload, dict):
        return {}
    return {
        str(key): entry
        for key, entry in payload.items()
        if isinstance(entry, dict) and isinstance(entry.get("deployment_id"), str)
    }


def _session_affinity_timestamp(entry: Mapping[str, Any]) -> Optional[float]:
    """The entry's own timestamp, or None when it cannot be a time.

    Every other state family coerces its timestamps the same way.  A
    non-numeric ``updated_at`` in a hand-edited or truncated state file used to
    raise ``ValueError`` out of both the read and the write, so the entry was
    never pruned: session affinity (and with it deployment filtering) failed on
    every request until the file was deleted by hand.  An entry whose stamp
    cannot be read is treated as stale and dropped.
    """

    try:
        value = float(entry.get("updated_at"))
    except (TypeError, ValueError):
        return None
    return value if value == value else None


def _prune_session_affinity_entries(
    entries: dict[str, dict[str, Any]],
    now: float,
) -> dict[str, dict[str, Any]]:
    pruned: dict[str, dict[str, Any]] = {}
    for key, entry in entries.items():
        stamp = _session_affinity_timestamp(entry)
        if stamp is None or now - stamp > _SESSION_DEPLOYMENT_AFFINITY_TTL_SECONDS:
            continue
        pruned[key] = entry
    if len(pruned) <= _SESSION_DEPLOYMENT_AFFINITY_MAX_ENTRIES:
        return pruned
    keep = sorted(
        pruned.items(),
        key=lambda item: _session_affinity_timestamp(item[1]) or 0.0,
        reverse=True,
    )[:_SESSION_DEPLOYMENT_AFFINITY_MAX_ENTRIES]
    return dict(keep)


def _session_affinity_update_shared(
    callback: Any,
    *,
    read_only: bool = False,
) -> Any:
    """Run ``callback(entries, now)`` against worker-shared affinity state."""

    path = _state_module._session_deployment_affinity_file_path()
    if not path:
        return None

    def update(payload: dict[str, Any]) -> Any:
        now = time.time()
        entries = _prune_session_affinity_entries(
            _session_affinity_state_map(payload),
            now,
        )
        result = callback(entries, now)
        pruned = _prune_session_affinity_entries(entries, now)
        payload.clear()
        payload.update(pruned)
        return result

    try:
        return _state_module._locked_json_state_update(
            path, update, read_only=read_only
        )
    except (OSError, sqlite3.Error):
        return None


def _session_affinity_map_key(session_id: str, model_group: str) -> str:
    return f"session={session_id} model={model_group}"


def _record_session_deployment_affinity(
    request_kwargs: Optional[dict], *, rejected_reasoning: tuple[str, ...] = (),
) -> None:
    """Remember which deployment last served this session's model group.

    Recorded on request success (streaming completion included) so the next
    request for the same session and model group can reuse the upstream's
    warm prompt cache instead of paying a full fresh prefill elsewhere.
    """

    if not _session_deployment_affinity_enabled():
        return
    session_id = _request_session_affinity_id(request_kwargs)
    deployment_id = _deployment_id_from_request(request_kwargs)
    model_group = _request_public_model(request_kwargs)
    if not session_id or not deployment_id or not model_group:
        return
    key = _session_affinity_map_key(session_id, model_group)
    route_key = _deployment_route_key_from_request(request_kwargs)

    def record(
        entries: dict[str, dict[str, Any]],
        now: float,
    ) -> tuple[str, str]:
        previous = entries.get(key, {})
        entry = {
            "deployment_id": deployment_id,
            "route_key": route_key,
            "updated_at": now,
        }
        # Completion and the success callback can arrive in either order.
        # A removed item belongs to this route, even when the answer succeeded.
        prior = previous.get("rejected_reasoning", ()) if previous.get("deployment_id") == deployment_id else ()
        if prior or rejected_reasoning:
            entry["rejected_reasoning"] = list(dict.fromkeys((*prior, *rejected_reasoning)))[-512:]
        entries[key] = entry
        return key, deployment_id

    result = _session_affinity_update_shared(record)
    if not isinstance(result, tuple):
        with _SESSION_DEPLOYMENT_AFFINITY_LOCK:
            record(_SESSION_DEPLOYMENT_AFFINITY, time.time())
            pruned = _prune_session_affinity_entries(
                _SESSION_DEPLOYMENT_AFFINITY,
                time.time(),
            )
            _SESSION_DEPLOYMENT_AFFINITY.clear()
            _SESSION_DEPLOYMENT_AFFINITY.update(pruned)


def _clear_session_deployment_affinity(
    request_kwargs: Optional[dict],
    deployment_id: Optional[str],
) -> bool:
    """Forget a sticky route as soon as that route fails this session."""

    if not _session_deployment_affinity_enabled():
        return False
    if not isinstance(deployment_id, str) or not deployment_id.strip():
        return False
    session_id = _request_session_affinity_id(request_kwargs)
    model_group = _request_public_model(request_kwargs)
    if not session_id or not model_group:
        return False
    key = _session_affinity_map_key(session_id, model_group)
    deployment_id = deployment_id.strip()

    def clear(
        entries: dict[str, dict[str, Any]],
        _now: float,
    ) -> bool:
        entry = entries.get(key)
        if not isinstance(entry, dict) or entry.get("deployment_id") != deployment_id:
            return False
        entries.pop(key, None)
        return True

    result = _session_affinity_update_shared(clear)
    if isinstance(result, bool):
        cleared = result
    else:
        with _SESSION_DEPLOYMENT_AFFINITY_LOCK:
            entry = _SESSION_DEPLOYMENT_AFFINITY.get(key)
            cleared = (
                isinstance(entry, dict)
                and entry.get("deployment_id") == deployment_id
            )
            if cleared:
                _SESSION_DEPLOYMENT_AFFINITY.pop(key, None)
    if cleared:
        _trace_module._route_trace(
            "session_affinity_cleared",
            request_id=_trace_request_id(request_kwargs),
            session=_trace_session_context(request_kwargs),
            model_group=model_group,
            deployment_id=deployment_id,
            reason="deployment-failure",
        )
    return cleared


def _session_affinity_entry(
    request_kwargs: Optional[dict],
    model_group: Optional[str],
) -> dict:
    session_id = _request_session_affinity_id(request_kwargs)
    if not session_id or not model_group:
        return {}
    key = _session_affinity_map_key(session_id, model_group)

    def lookup(
        entries: dict[str, dict[str, Any]],
        now: float,
    ) -> dict:
        return entries.get(key, {})

    result = _session_affinity_update_shared(lookup, read_only=True)
    if isinstance(result, dict):
        return result
    with _SESSION_DEPLOYMENT_AFFINITY_LOCK:
        return lookup(_SESSION_DEPLOYMENT_AFFINITY, time.time())


def _with_session_deployment_affinity(
    candidates: Any,
    request_kwargs: Optional[dict],
    model_group: Optional[str],
) -> tuple[Any, Optional[str], bool]:
    """Prefer the conversation's warm route within the best eligible tier.

    This callback precedes LiteLLM's order filter. Ask that same selector which
    tier it will use so a successful fallback cannot hide a higher priority
    route on the next turn.
    """

    if not _session_deployment_affinity_enabled():
        return candidates, None, False
    if not isinstance(candidates, list) or len(candidates) < 2:
        return candidates, None, False
    sticky = _session_affinity_entry(request_kwargs, model_group).get("deployment_id")
    if not sticky:
        return candidates, None, False
    # Neither a cache key nor a signed replay overrides the configured order.
    # A successful response can reject individual items without failing the route.
    for deployment in litellm.utils.get_order_filtered_deployments(candidates):
        if _responses_request_module._deployment_id(deployment) == sticky:
            return [deployment], sticky, True
    return candidates, sticky, False


_CODEX_COMPACTION_CAPABILITY_PROBE_TIMEOUT_SECONDS = 15.0
# A single shared lease prevents all sixteen proxy workers from discovering an
# expired entry at once and sending the same probe concurrently.  It outlives
# the request timeout by a small margin so a suspended worker cannot leave the
# route unprotected forever.
_CODEX_COMPACTION_CAPABILITY_PROBE_LEASE_SECONDS = 20.0
_CODEX_COMPACTION_CAPABILITY_PROBE_WAIT_SECONDS = 0.05
_CODEX_COMPACTION_CAPABILITY_STATUSES = frozenset({"supported", "unsupported"})
_CODEX_COMPACTION_CAPABILITY_STATE_STATUSES = (
    _CODEX_COMPACTION_CAPABILITY_STATUSES | {"probing"}
)


class CodexCompactionCapabilityUnsupportedError(RuntimeError):
    """A route cannot satisfy the encrypted remote-compaction contract."""

    code = "upstream_compaction_unsupported"

    def __init__(
        self,
        *,
        deployment_id: Optional[str],
        route_key: Optional[str],
    ) -> None:
        message = (
            "The selected upstream route does not support encrypted Responses "
            "compaction. Codex should use its local context-checkpoint summary fallback."
        )
        super().__init__(message)
        self.status_code = 422
        self.failed_deployment_id = deployment_id
        self.failed_deployment_route_key = route_key
        self.body = {
            "error": {
                "type": "invalid_request_error",
                "code": self.code,
                "message": message,
            }
        }
        setattr(self, _CODEX_COMPACTION_CAPABILITY_UNSUPPORTED_ATTR, True)


def _is_codex_compaction_capability_unsupported_error(
    exception: Any,
) -> bool:
    if not isinstance(exception, Exception):
        return False
    if getattr(exception, _CODEX_COMPACTION_CAPABILITY_UNSUPPORTED_ATTR, False) is True:
        return True
    body = getattr(exception, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("code") == "upstream_compaction_unsupported":
            return True
    text = _exception_text(exception).lower()
    return "upstream_compaction_unsupported" in text


def _mark_real_compaction_failure_capability_unsupported(
    request_data: Optional[dict],
    exception: Exception,
) -> bool:
    """Turn a deterministic 400 on a real third-party compaction into route evidence.

    Every real third-party compaction follows a tiny capability probe.  When
    the probe passed (the deployment was cached ``supported``) but the real
    request is rejected with a deterministic 400 that is not a signature
    failure, the deployment cannot complete encrypted compactions in
    practice.  Record it unsupported for the capability TTL and stamp the
    exception so the synthesized client error switches Codex to its local
    checkpoint-summary path; later compactions re-probe other routes.
    """

    if not isinstance(request_data, dict) or not isinstance(exception, Exception):
        return False
    if not _request_uses_third_party_codex_compaction_route(request_data):
        return False
    if _is_codex_compaction_capability_probe(request_data):
        return False
    if _is_codex_compaction_capability_unsupported_error(exception):
        return False
    if _exception_status_code(exception) != 400:
        return False
    text = _exception_text(exception).lower()
    for marker in ("thinking_signature_invalid", "invalid_signature"):
        if marker in text:
            return False
    if _is_context_size_error(exception):
        return False
    if _cached_codex_compaction_capability_status(request_data) != "supported":
        return False
    _record_codex_compaction_capability(request_data, "unsupported")
    try:
        setattr(exception, _CODEX_COMPACTION_CAPABILITY_UNSUPPORTED_ATTR, True)
    except Exception:
        pass
    _trace_module._route_trace(
        "codex_compaction_capability_real_failure_unsupported",
        request_id=_trace_request_id(request_data),
        session=_trace_session_context(request_data),
        model_group=_responses_execution_module._request_model_group(request_data),
        deployment_id=_deployment_id_from_request(request_data),
        route_key=_deployment_route_key_from_request(request_data),
        exception=_trace_exception(exception),
    )
    return True


def _codex_compaction_capability_ttl_seconds() -> float:
    value = os.getenv(_CODEX_COMPACTION_CAPABILITY_TTL_SECONDS_ENV, "").strip()
    if not value:
        return _CODEX_COMPACTION_CAPABILITY_DEFAULT_TTL_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _CODEX_COMPACTION_CAPABILITY_DEFAULT_TTL_SECONDS
    if not math.isfinite(parsed):
        return _CODEX_COMPACTION_CAPABILITY_DEFAULT_TTL_SECONDS
    return max(0.0, parsed)


def _is_codex_compaction_capability_probe(
    request_kwargs: Optional[dict],
) -> bool:
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, metadata_key
        )
        if isinstance(metadata, dict) and metadata.get(
            _CODEX_COMPACTION_CAPABILITY_PROBE_METADATA_KEY
        ) is True:
            return True
    return False


def _request_uses_third_party_codex_compaction_route(
    request_kwargs: Optional[dict],
) -> bool:
    """Whether an encrypted compaction needs a one-time upstream probe.

    The official OpenAI Responses origin already defines the encrypted
    compaction protocol. Every other explicitly configured upstream origin is
    capability-probed instead of trusting a provider/model label.
    """

    if (
        not _responses_request_module._request_has_structured_codex_compaction(
            request_kwargs
        )
        or _is_codex_compaction_capability_probe(request_kwargs)
    ):
        return False
    # The generic router may leave a stale top-level api_base from the
    # previous deployment while rebuilding callback kwargs. The selected
    # deployment's nested parameters are the authoritative route marker for
    # capability classification; do not copy them to the client-facing
    # top-level request, which would create a credential/route override.
    selected_litellm_params = request_kwargs.get("litellm_params")
    selected_api_base = (
        selected_litellm_params.get("api_base")
        if isinstance(selected_litellm_params, dict)
        else None
    )
    if not isinstance(selected_api_base, str):
        selected_api_base = _responses_request_module._request_api_base(request_kwargs)
    host = _responses_request_module._api_base_host(selected_api_base)
    if host:
        return host != "api.openai.com"
    model_info = _request_context_module._request_model_info(request_kwargs)
    provider = model_info.get("provider") or (request_kwargs or {}).get(
        "custom_llm_provider"
    )
    return isinstance(provider, str) and provider.strip().lower() not in {
        "",
        "openai",
        "chatgpt",
    }


def _codex_compaction_capability_cache_key(
    request_kwargs: Optional[dict],
) -> Optional[str]:
    deployment_key = _deployment_cooldown_key_from_request(request_kwargs)
    return f"{deployment_key}|surface:openai/responses" if deployment_key else None


def _codex_compaction_capability_state_map(
    payload: dict[str, Any],
) -> dict[str, Any]:
    payload.setdefault("schema_version", 1)
    states = payload.setdefault("codex_compaction_capabilities", {})
    if not isinstance(states, dict):
        states = {}
        payload["codex_compaction_capabilities"] = states
    return states


def _clean_codex_compaction_capability_state(
    state: Any,
    *,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    if not isinstance(state, dict):
        return None
    status = state.get("status")
    if status not in _CODEX_COMPACTION_CAPABILITY_STATE_STATUSES:
        return None
    try:
        expires_at = float(state.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        return None
    if (
        not math.isfinite(expires_at)
        or expires_at <= 0
        or (now is not None and expires_at <= now)
    ):
        return None
    cleaned = dict(state)
    cleaned["status"] = status
    cleaned["expires_at"] = expires_at
    try:
        detected_at = float(cleaned.get("detected_at") or 0.0)
        cleaned["detected_at"] = detected_at if math.isfinite(detected_at) else 0.0
    except (TypeError, ValueError):
        cleaned["detected_at"] = 0.0
    return cleaned


def _sync_codex_compaction_capabilities_from_shared_locked(
    states: dict[str, Any],
    now: float,
) -> None:
    shared: dict[str, dict[str, Any]] = {}
    for cache_key, state in list(states.items()):
        cleaned = _clean_codex_compaction_capability_state(state, now=now)
        if cleaned is None:
            states.pop(cache_key, None)
            continue
        shared[cache_key] = cleaned
        states[cache_key] = cleaned
    with _CODEX_COMPACTION_CAPABILITY_LOCK:
        _CODEX_COMPACTION_CAPABILITIES.clear()
        _CODEX_COMPACTION_CAPABILITIES.update(
            {key: value.copy() for key, value in shared.items()}
        )


def _codex_compaction_capability_update_shared(callback: Any) -> Any:
    path = _deployment_cooldown_file_path()
    if not path:
        return None

    def update(payload: dict[str, Any]) -> Any:
        now = time.time()
        states = _codex_compaction_capability_state_map(payload)
        _sync_codex_compaction_capabilities_from_shared_locked(states, now)
        result = callback(states, now)
        _sync_codex_compaction_capabilities_from_shared_locked(states, now)
        return result, now

    try:
        return _state_module._locked_json_state_update(path, update)
    except (OSError, sqlite3.Error):
        return None


def _cached_codex_compaction_capability_status(
    request_kwargs: Optional[dict],
) -> Optional[str]:
    ttl = _codex_compaction_capability_ttl_seconds()
    cache_key = _codex_compaction_capability_cache_key(request_kwargs)
    if ttl <= 0 or not cache_key:
        return None

    def read(states: dict[str, Any], now: float) -> Optional[str]:
        state = _clean_codex_compaction_capability_state(
            states.get(cache_key), now=now
        )
        return str(state.get("status")) if state is not None else None

    result = _codex_compaction_capability_update_shared(read)
    if isinstance(result, tuple) and result[0] in _CODEX_COMPACTION_CAPABILITY_STATUSES:
        return result[0]
    with _CODEX_COMPACTION_CAPABILITY_LOCK:
        state = _clean_codex_compaction_capability_state(
            _CODEX_COMPACTION_CAPABILITIES.get(cache_key), now=time.time()
        )
    return (
        str(state.get("status"))
        if state is not None
        and state.get("status") in _CODEX_COMPACTION_CAPABILITY_STATUSES
        else None
    )


def _codex_compaction_capability_claim_probe(
    request_kwargs: Optional[dict],
) -> tuple[str, Optional[str]]:
    """Atomically claim a tiny probe, or report a final/shared in-flight state.

    The JSON state file is already locked across proxy workers for deployment
    cooldowns, so use the same critical section rather than adding a second
    process-local asyncio lock that would duplicate probes under uvicorn
    workers.
    """

    ttl = _codex_compaction_capability_ttl_seconds()
    cache_key = _codex_compaction_capability_cache_key(request_kwargs)
    if ttl <= 0 or not cache_key:
        return "probe", None
    deployment_id = _deployment_id_from_request(request_kwargs)
    route_key = _deployment_route_key_from_request(request_kwargs)
    lease_id = f"{os.getpid()}:{time.time_ns()}"

    def claim(states: dict[str, Any], now: float) -> tuple[str, Optional[str]]:
        state = _clean_codex_compaction_capability_state(
            states.get(cache_key), now=now
        )
        if state is not None:
            status = str(state.get("status"))
            if status in _CODEX_COMPACTION_CAPABILITY_STATUSES:
                return "cached", status
            if status == "probing":
                return "waiting", None
        states[cache_key] = {
            "status": "probing",
            "lease_id": lease_id,
            "deployment_id": deployment_id,
            "route_key": route_key,
            "detected_at": now,
            "expires_at": now + _CODEX_COMPACTION_CAPABILITY_PROBE_LEASE_SECONDS,
        }
        return "probe", lease_id

    result = _codex_compaction_capability_update_shared(claim)
    if (
        isinstance(result, tuple)
        and isinstance(result[0], tuple)
        and len(result[0]) == 2
        and result[0][0] in {"cached", "waiting", "probe"}
    ):
        return result[0]

    # The Core test harness and unusual read-only runtime roots have no shared
    # file. Keep the same lease semantics per process in that case.
    now = time.time()
    with _CODEX_COMPACTION_CAPABILITY_LOCK:
        state = _clean_codex_compaction_capability_state(
            _CODEX_COMPACTION_CAPABILITIES.get(cache_key), now=now
        )
        if state is not None:
            status = str(state.get("status"))
            if status in _CODEX_COMPACTION_CAPABILITY_STATUSES:
                return "cached", status
            if status == "probing":
                return "waiting", None
        _CODEX_COMPACTION_CAPABILITIES[cache_key] = {
            "status": "probing",
            "lease_id": lease_id,
            "deployment_id": deployment_id,
            "route_key": route_key,
            "detected_at": now,
            "expires_at": now + _CODEX_COMPACTION_CAPABILITY_PROBE_LEASE_SECONDS,
        }
    return "probe", lease_id


def _record_codex_compaction_capability(
    request_kwargs: Optional[dict],
    status: str,
    *,
    lease_id: Optional[str] = None,
) -> None:
    if status not in _CODEX_COMPACTION_CAPABILITY_STATUSES:
        return
    cache_key = _codex_compaction_capability_cache_key(request_kwargs)
    ttl = _codex_compaction_capability_ttl_seconds()
    if not cache_key or ttl <= 0:
        return
    deployment_id = _deployment_id_from_request(request_kwargs)
    route_key = _deployment_route_key_from_request(request_kwargs)
    now = time.time()
    expires_at = now + ttl

    def record(states: dict[str, Any], _now: float) -> bool:
        active = _clean_codex_compaction_capability_state(
            states.get(cache_key), now=_now
        )
        if lease_id is not None and (
            active is None
            or active.get("status") != "probing"
            or active.get("lease_id") != lease_id
        ):
            return False
        states[cache_key] = {
            "status": status,
            "deployment_id": deployment_id,
            "route_key": route_key,
            "detected_at": now,
            "expires_at": expires_at,
        }
        return True

    result = _codex_compaction_capability_update_shared(record)
    recorded = bool(isinstance(result, tuple) and result[0] is True)
    if result is None:
        with _CODEX_COMPACTION_CAPABILITY_LOCK:
            active = _clean_codex_compaction_capability_state(
                _CODEX_COMPACTION_CAPABILITIES.get(cache_key), now=now
            )
            if lease_id is not None and (
                active is None
                or active.get("status") != "probing"
                or active.get("lease_id") != lease_id
            ):
                return
            _CODEX_COMPACTION_CAPABILITIES[cache_key] = {
                "status": status,
                "deployment_id": deployment_id,
                "route_key": route_key,
                "detected_at": now,
                "expires_at": expires_at,
            }
            recorded = True
    if not recorded:
        return
    _trace_module._route_trace(
        "codex_compaction_capability_recorded",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=deployment_id,
        route_key=route_key,
        status=status,
        ttl_seconds=ttl,
        expires_at=expires_at,
    )


def _release_codex_compaction_capability_probe(
    request_kwargs: Optional[dict],
    lease_id: Optional[str],
) -> None:
    if not lease_id:
        return
    cache_key = _codex_compaction_capability_cache_key(request_kwargs)
    if not cache_key:
        return

    def release(states: dict[str, Any], now: float) -> None:
        active = _clean_codex_compaction_capability_state(
            states.get(cache_key), now=now
        )
        if (
            active is not None
            and active.get("status") == "probing"
            and active.get("lease_id") == lease_id
        ):
            states.pop(cache_key, None)

    result = _codex_compaction_capability_update_shared(release)
    if result is not None:
        return
    with _CODEX_COMPACTION_CAPABILITY_LOCK:
        active = _clean_codex_compaction_capability_state(
            _CODEX_COMPACTION_CAPABILITIES.get(cache_key), now=time.time()
        )
        if (
            active is not None
            and active.get("status") == "probing"
            and active.get("lease_id") == lease_id
        ):
            _CODEX_COMPACTION_CAPABILITIES.pop(cache_key, None)


def _codex_compaction_probe_payload(request_kwargs: dict) -> Optional[dict]:
    model = _request_public_model(request_kwargs)
    if not isinstance(model, str) or not model.strip():
        return None
    payload: dict[str, Any] = {
        "model": model,
        "input": [
            {
                "type": "compaction_trigger",
                "id": "young-router-compaction-capability-probe",
            }
        ],
        "stream": True,
        "tools": [],
        "client_metadata": {
            "x-codex-turn-metadata": '{"request_kind":"compaction"}',
        },
        "litellm_metadata": {
            _CODEX_COMPACTION_CAPABILITY_PROBE_METADATA_KEY: True,
        },
    }
    deployment_id = _deployment_id_from_request(request_kwargs)
    if deployment_id:
        payload[_VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY] = [deployment_id]
    target_order = _deployment_order_from_request(request_kwargs)
    if target_order is not None:
        payload["_target_order"] = target_order
    return payload


def _codex_compaction_probe_failure_status(value: Any) -> str:
    if isinstance(value, Exception):
        status_code = _exception_status_code(value)
        if status_code in {404, 405, 415, 422}:
            return "unsupported"
        text = _exception_text(value).lower()
    else:
        payload = _streaming_module._stream_chunk_dump(value)
        response = payload.get("response") if isinstance(payload, dict) else None
        error = response.get("error") if isinstance(response, dict) else None
        if not isinstance(error, dict):
            return "unknown"
        status_code = error.get("status_code")
        if status_code in {404, 405, 415, 422}:
            return "unsupported"
        text = " ".join(
            str(error.get(key) or "") for key in ("code", "type", "message")
        ).lower()
    return (
        "unsupported"
        if any(
            marker in text
            for marker in (
                "compaction",
                "unsupported",
                "not support",
                "invalid input",
                "invalid request",
                "unknown field",
            )
        )
        else "unknown"
    )


async def _probe_codex_compaction_capability(request_kwargs: dict) -> str:
    payload = _codex_compaction_probe_payload(request_kwargs)
    if payload is None:
        return "unknown"
    try:
        from litellm.proxy.proxy_server import llm_router

        if llm_router is None or not hasattr(llm_router, "aresponses"):
            return "unknown"

        async def consume() -> str:
            response = await llm_router.aresponses(**payload)
            if not hasattr(response, "__aiter__"):
                response_payload = _streaming_module._stream_chunk_dump(response)
                output = response_payload.get("output") if isinstance(response_payload, dict) else None
                return (
                    "supported"
                    if _streaming_module._codex_compaction_output_is_valid(output)
                    else "unsupported"
                )
            async for chunk in response:
                dumped = _streaming_module._stream_chunk_dump(chunk)
                if not isinstance(dumped, dict):
                    continue
                event_type = dumped.get("type")
                if event_type == "response.failed":
                    return _codex_compaction_probe_failure_status(chunk)
                if event_type != "response.completed":
                    continue
                completed = dumped.get("response")
                output = completed.get("output") if isinstance(completed, dict) else None
                return (
                    "supported"
                    if _streaming_module._codex_compaction_output_is_valid(output)
                    else "unsupported"
                )
            return "unknown"

        return await asyncio.wait_for(
            consume(), timeout=_CODEX_COMPACTION_CAPABILITY_PROBE_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        return "unknown"
    except Exception as exc:
        return _codex_compaction_probe_failure_status(exc)


async def _ensure_codex_compaction_capability(request_kwargs: Optional[dict]) -> str:
    """Probe an unverified route before sending signed history.

    The capability check belongs to the exact target route: official OpenAI
    hosts skip the probe, every other explicitly configured origin is probed.
    A cached or probed ``unsupported`` result raises a per-deployment
    capability failure so the request can advance to another candidate
    deployment; only when every candidate rejects encrypted compaction does
    the caller surface the explicit protocol error. New Codex tasks default
    to the local checkpoint summary (the LiteLLM selection keeps a neutral
    provider name unless the model explicitly opted in), and the proxy never
    forges or rewrites encrypted compaction items.
    """

    if not _request_uses_third_party_codex_compaction_route(request_kwargs):
        return "skipped"
    if not isinstance(request_kwargs, dict):
        return "skipped"
    while True:
        action, value = _codex_compaction_capability_claim_probe(request_kwargs)
        if action == "cached":
            status = value or "unknown"
            _trace_module._route_trace(
                "codex_compaction_capability_cache_hit",
                request_id=_trace_request_id(request_kwargs),
                session=_trace_session_context(request_kwargs),
                model_group=_responses_execution_module._request_model_group(request_kwargs),
                deployment_id=_deployment_id_from_request(request_kwargs),
                route_key=_deployment_route_key_from_request(request_kwargs),
                status=status,
            )
            break
        if action == "waiting":
            await asyncio.sleep(_CODEX_COMPACTION_CAPABILITY_PROBE_WAIT_SECONDS)
            continue
        lease_id = value
        status = await _probe_codex_compaction_capability(request_kwargs)
        if status in _CODEX_COMPACTION_CAPABILITY_STATUSES:
            _record_codex_compaction_capability(
                request_kwargs, status, lease_id=lease_id
            )
        else:
            _release_codex_compaction_capability_probe(request_kwargs, lease_id)
        break
    if status == "unsupported":
        raise CodexCompactionCapabilityUnsupportedError(
            deployment_id=_deployment_id_from_request(request_kwargs),
            route_key=_deployment_route_key_from_request(request_kwargs),
        )
    return status


def _image_generation_tool_unsupported_ttl_seconds() -> float:
    value = os.getenv(_IMAGE_GENERATION_TOOL_UNSUPPORTED_TTL_SECONDS_ENV, "").strip()
    if not value:
        return _IMAGE_GENERATION_TOOL_UNSUPPORTED_DEFAULT_TTL_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _IMAGE_GENERATION_TOOL_UNSUPPORTED_DEFAULT_TTL_SECONDS
    return max(0.0, parsed)


def _image_generation_tool_unsupported_state_map(
    payload: dict[str, Any],
) -> dict[str, Any]:
    payload.setdefault("schema_version", 1)
    states = payload.setdefault("image_tool_unsupported", {})
    if not isinstance(states, dict):
        states = {}
        payload["image_tool_unsupported"] = states
    return states


def _clean_image_generation_tool_unsupported_state(
    state: Any,
    *,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    if not isinstance(state, dict):
        return None
    try:
        expires_at = float(state.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        expires_at = 0.0
    if expires_at <= 0 or (now is not None and expires_at <= now):
        return None
    cleaned = dict(state)
    cleaned["expires_at"] = expires_at
    try:
        cleaned["detected_at"] = float(cleaned.get("detected_at") or 0.0)
    except (TypeError, ValueError):
        cleaned["detected_at"] = 0.0
    return cleaned


def _sync_image_generation_tool_unsupported_from_shared_locked(
    states: dict[str, Any],
    now: float,
) -> None:
    shared: dict[str, dict[str, Any]] = {}
    for cache_key, state in list(states.items()):
        cleaned = _clean_image_generation_tool_unsupported_state(state, now=now)
        if cleaned is None:
            states.pop(cache_key, None)
            continue
        shared[cache_key] = cleaned
        states[cache_key] = cleaned
    with _IMAGE_GENERATION_TOOL_UNSUPPORTED_LOCK:
        _IMAGE_GENERATION_TOOL_UNSUPPORTED.clear()
        _IMAGE_GENERATION_TOOL_UNSUPPORTED.update(
            {key: value.copy() for key, value in shared.items()}
        )


def _image_generation_tool_unsupported_update_shared(callback: Any) -> Any:
    path = _deployment_cooldown_file_path()
    if not path:
        return None

    def update(payload: dict[str, Any]) -> Any:
        now = time.time()
        states = _image_generation_tool_unsupported_state_map(payload)
        _sync_image_generation_tool_unsupported_from_shared_locked(states, now)
        result = callback(states, now)
        _sync_image_generation_tool_unsupported_from_shared_locked(states, now)
        return result, now

    try:
        return _state_module._locked_json_state_update(path, update)
    except (OSError, sqlite3.Error):
        return None


def _image_generation_tool_unsupported_key_for_deployment(
    deployment: Any,
) -> Optional[str]:
    return _deployment_cooldown_key_from_deployment(deployment)


def _image_generation_tool_unsupported_metadata_keys(
    request_kwargs: Optional[dict],
) -> set[str]:
    keys: set[str] = set()
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs,
            metadata_key,
        ) or {}
        values = metadata.get(_IMAGE_GENERATION_TOOL_UNSUPPORTED_METADATA_KEY)
        if isinstance(values, str) and values.strip():
            keys.add(values.strip())
        elif isinstance(values, list):
            keys.update(
                value.strip()
                for value in values
                if isinstance(value, str) and value.strip()
            )
    return keys


def _image_generation_tool_unsupported_cached_keys() -> set[str]:
    now = time.time()

    def read(states: dict[str, Any], current_time: float) -> set[str]:
        return {
            cache_key
            for cache_key, state in states.items()
            if _clean_image_generation_tool_unsupported_state(
                state,
                now=current_time,
            )
            is not None
        }

    result = _image_generation_tool_unsupported_update_shared(read)
    if isinstance(result, tuple) and isinstance(result[0], set):
        return result[0]
    with _IMAGE_GENERATION_TOOL_UNSUPPORTED_LOCK:
        return {
            cache_key
            for cache_key, state in _IMAGE_GENERATION_TOOL_UNSUPPORTED.items()
            if _clean_image_generation_tool_unsupported_state(state, now=now)
            is not None
        }


def _with_active_image_generation_tool_unsupported(
    deployments: List[dict],
    *,
    request_kwargs: Optional[dict] = None,
) -> tuple[List[dict], list[dict[str, Any]], bool]:
    if (
        not deployments
        or not _tools_module._request_has_image_generation_tool(request_kwargs)
        or _image_generation_tool_unsupported_ttl_seconds() <= 0
    ):
        return deployments, [], False

    def filter_active(
        states: dict[str, Any],
        now: float,
    ) -> tuple[List[dict], list[dict[str, Any]], bool]:
        available: list[dict] = []
        unsupported: list[dict[str, Any]] = []
        for deployment in deployments:
            cache_key = _image_generation_tool_unsupported_key_for_deployment(
                deployment
            )
            state = (
                _clean_image_generation_tool_unsupported_state(
                    states.get(cache_key),
                    now=now,
                )
                if cache_key
                else None
            )
            if state is None:
                available.append(deployment)
                continue
            trace_entry = _trace_deployment(deployment)
            trace_entry["image_tool_unsupported_key"] = cache_key
            trace_entry["image_tool_unsupported_remaining_seconds"] = round(
                max(0.0, float(state.get("expires_at") or 0.0) - now),
                3,
            )
            trace_entry["image_tool_unsupported_expires_at"] = round(
                float(state.get("expires_at") or 0.0),
                3,
            )
            unsupported.append(trace_entry)
        return available, unsupported, bool(unsupported)

    result = _image_generation_tool_unsupported_update_shared(filter_active)
    if isinstance(result, tuple) and isinstance(result[0], tuple):
        return result[0]
    with _IMAGE_GENERATION_TOOL_UNSUPPORTED_LOCK:
        return filter_active(_IMAGE_GENERATION_TOOL_UNSUPPORTED, time.time())


def _record_image_generation_tool_unsupported(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    if not _tools_module._request_has_image_generation_tool(request_kwargs):
        return False
    if not _is_image_generation_tool_capability_error(exception):
        return False
    deployment_id = (
        _deployment_id_from_request(request_kwargs)
        or _responses_execution_module._failed_deployment_id(exception)
    )
    route_key = (
        _deployment_route_key_from_request(request_kwargs)
        or _responses_execution_module._failed_deployment_route_key(exception)
    )
    cache_key = _deployment_cooldown_key(
        deployment_id=deployment_id,
        route_key=route_key,
    )
    if not cache_key:
        return False

    metadata = (
        _request_context_module._request_metadata_dict(
            request_kwargs,
            "litellm_metadata",
        )
        or {}
    )
    unsupported_keys = _image_generation_tool_unsupported_metadata_keys(request_kwargs)
    unsupported_keys.add(cache_key)
    updated_metadata = metadata.copy()
    updated_metadata[_IMAGE_GENERATION_TOOL_UNSUPPORTED_METADATA_KEY] = sorted(
        unsupported_keys
    )
    request_kwargs["litellm_metadata"] = updated_metadata
    try:
        setattr(exception, _IMAGE_GENERATION_TOOL_CAPABILITY_UNSUPPORTED_ATTR, True)
    except Exception:
        pass

    ttl = _image_generation_tool_unsupported_ttl_seconds()
    if ttl <= 0:
        return True
    now = time.time()
    expires_at = now + ttl
    def record(states: dict[str, Any], _now: float) -> None:
        states[cache_key] = {
            "deployment_id": deployment_id,
            "route_key": route_key,
            "detected_at": now,
            "expires_at": expires_at,
        }

    result = _image_generation_tool_unsupported_update_shared(record)
    if result is None:
        with _IMAGE_GENERATION_TOOL_UNSUPPORTED_LOCK:
            _IMAGE_GENERATION_TOOL_UNSUPPORTED[cache_key] = {
                "deployment_id": deployment_id,
                "route_key": route_key,
                "detected_at": now,
                "expires_at": expires_at,
            }
    _trace_module._route_trace(
        "image_generation_tool_unsupported_recorded",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=deployment_id,
        route_key=route_key,
        ttl_seconds=ttl,
        expires_at=expires_at,
        exception=_trace_exception(exception),
    )
    return True


def _web_search_tool_unsupported_ttl_seconds() -> float:
    value = os.getenv(_WEB_SEARCH_TOOL_UNSUPPORTED_TTL_SECONDS_ENV, "").strip()
    if not value:
        return _WEB_SEARCH_TOOL_UNSUPPORTED_DEFAULT_TTL_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _WEB_SEARCH_TOOL_UNSUPPORTED_DEFAULT_TTL_SECONDS
    return max(0.0, parsed)


def _web_search_tool_unsupported_state_map(
    payload: dict[str, Any],
) -> dict[str, Any]:
    payload.setdefault("schema_version", 1)
    states = payload.setdefault("web_search_tool_unsupported", {})
    if not isinstance(states, dict):
        states = {}
        payload["web_search_tool_unsupported"] = states
    return states


def _clean_web_search_tool_unsupported_state(
    state: Any,
    *,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    if not isinstance(state, dict):
        return None
    if state.get("status") not in {None, "unsupported"}:
        return None
    try:
        expires_at = float(state.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        expires_at = 0.0
    if expires_at <= 0 or (now is not None and expires_at <= now):
        return None
    cleaned = dict(state)
    cleaned["status"] = "unsupported"
    cleaned["expires_at"] = expires_at
    try:
        cleaned["detected_at"] = float(cleaned.get("detected_at") or 0.0)
    except (TypeError, ValueError):
        cleaned["detected_at"] = 0.0
    return cleaned


def _sync_web_search_tool_unsupported_from_shared_locked(
    states: dict[str, Any],
    now: float,
) -> None:
    shared: dict[str, dict[str, Any]] = {}
    for cache_key, state in list(states.items()):
        cleaned = _clean_web_search_tool_unsupported_state(state, now=now)
        if cleaned is None:
            states.pop(cache_key, None)
            continue
        shared[cache_key] = cleaned
        states[cache_key] = cleaned
    with _WEB_SEARCH_TOOL_UNSUPPORTED_LOCK:
        _WEB_SEARCH_TOOL_UNSUPPORTED.clear()
        _WEB_SEARCH_TOOL_UNSUPPORTED.update(
            {key: value.copy() for key, value in shared.items()}
        )


def _web_search_tool_unsupported_update_shared(callback: Any) -> Any:
    path = _deployment_cooldown_file_path()
    if not path:
        return None

    def update(payload: dict[str, Any]) -> Any:
        now = time.time()
        states = _web_search_tool_unsupported_state_map(payload)
        _sync_web_search_tool_unsupported_from_shared_locked(states, now)
        result = callback(states, now)
        _sync_web_search_tool_unsupported_from_shared_locked(states, now)
        return result, now

    try:
        return _state_module._locked_json_state_update(path, update)
    except (OSError, sqlite3.Error):
        return None


def _web_search_tool_unsupported_family(request_kwargs: Optional[dict]) -> str:
    families: set[str] = set()
    if not isinstance(request_kwargs, dict):
        return "unknown"
    if "web_search_options" in request_kwargs:
        families.add("hosted")
    tools = request_kwargs.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            tool_type = tool.get("type")
            if tool_type in _HOSTED_WEB_SEARCH_TOOL_TYPES:
                families.add("hosted")
            elif tool_type in _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES:
                families.add("provider_native")
    families.update(
        _web_search_tool_unsupported_input_families(request_kwargs.get("input"))
    )
    if not families:
        return "unknown"
    return "+".join(
        family for family in ("hosted", "provider_native") if family in families
    )


def _web_search_tool_unsupported_input_families(
    value: Any,
    *,
    depth: int = 0,
) -> set[str]:
    """Find hosted/provider-native declarations lifted into Responses input.

    Responses clients can carry ``additional_tools`` or a
    ``tool_search_output`` item in ``input`` instead of the top-level
    ``tools`` array. Keep the probe key aligned with the tool planner without
    treating arbitrary user text as a capability declaration.
    """
    if depth > 8:
        return set()
    if isinstance(value, list):
        families: set[str] = set()
        for item in value:
            families.update(
                _web_search_tool_unsupported_input_families(item, depth=depth + 1)
            )
        return families
    if not isinstance(value, dict):
        return set()
    families: set[str] = set()
    tool_type = value.get("type")
    if tool_type in _HOSTED_WEB_SEARCH_TOOL_TYPES:
        families.add("hosted")
    elif tool_type in _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES:
        families.add("provider_native")
    for key in ("tools", "input", "items", "output"):
        nested = value.get(key)
        if isinstance(nested, (dict, list)):
            families.update(
                _web_search_tool_unsupported_input_families(
                    nested, depth=depth + 1
                )
            )
    return families


def _web_search_tool_unsupported_request_has_search(
    request_kwargs: Optional[dict],
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    return (
        _request_contains_hosted_web_search_tool(request_kwargs)
        or bool(_web_search_tool_unsupported_input_families(request_kwargs.get("input")))
        or "web_search_options" in request_kwargs
    )


def _web_search_tool_unsupported_surface(request_kwargs: Optional[dict]) -> str:
    if not isinstance(request_kwargs, dict):
        return _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES
    surface = _request_current_upstream_surface(request_kwargs)
    if not surface:
        model_info = _request_context_module._request_model_info(request_kwargs)
        surface = _normalized_request_surface(
            model_info.get(_UPSTREAM_URL_SURFACE_KEY)
        )
    if not surface:
        surface = _request_client_surface(request_kwargs)
    return surface or _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES


def _web_search_tool_unsupported_cache_key(
    request_kwargs: Optional[dict],
    exception: Optional[Exception] = None,
) -> Optional[str]:
    if not isinstance(request_kwargs, dict):
        return None
    deployment_id = _deployment_id_from_request(request_kwargs)
    route_key = _deployment_route_key_from_request(request_kwargs)
    if exception is not None:
        deployment_id = deployment_id or _responses_execution_module._failed_deployment_id(
            exception
        )
        route_key = route_key or _responses_execution_module._failed_deployment_route_key(
            exception
        )
    deployment_key = _deployment_cooldown_key(
        deployment_id=deployment_id,
        route_key=route_key,
    )
    if not deployment_key:
        return None
    return (
        f"{deployment_key}|surface:{_web_search_tool_unsupported_surface(request_kwargs)}"
        f"|family:{_web_search_tool_unsupported_family(request_kwargs)}"
    )


def _set_web_search_tool_unsupported_request_state(
    request_kwargs: Optional[dict],
    *,
    state: dict[str, Any],
    cache_key: str,
    cache_hit: bool,
) -> None:
    if not isinstance(request_kwargs, dict):
        return
    if cache_hit:
        request_kwargs[_WEB_SEARCH_TOOL_UNSUPPORTED_CACHE_HIT_KEY] = True
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    updated_metadata = metadata.copy()
    updated_metadata[_WEB_SEARCH_TOOL_UNSUPPORTED_METADATA_KEY] = {
        "status": "unsupported",
        "cache_key": cache_key,
        "detected_at": state.get("detected_at"),
        "expires_at": state.get("expires_at"),
    }
    updated_metadata[_WEB_SEARCH_TOOL_UNSUPPORTED_CACHE_HIT_KEY] = bool(cache_hit)
    request_kwargs["litellm_metadata"] = updated_metadata


def _web_search_tool_unsupported_cached(
    request_kwargs: Optional[dict],
) -> Optional[dict[str, Any]]:
    if (
        not isinstance(request_kwargs, dict)
        or _web_search_tool_unsupported_ttl_seconds() <= 0
        or not _web_search_tool_unsupported_request_has_search(request_kwargs)
    ):
        return None
    cache_key = _web_search_tool_unsupported_cache_key(request_kwargs)
    if not cache_key:
        return None

    def read(states: dict[str, Any], now: float) -> Optional[dict[str, Any]]:
        state = _clean_web_search_tool_unsupported_state(
            states.get(cache_key),
            now=now,
        )
        if state is None:
            states.pop(cache_key, None)
            return None
        return state

    result = _web_search_tool_unsupported_update_shared(read)
    state = result[0] if isinstance(result, tuple) else None
    if state is None:
        with _WEB_SEARCH_TOOL_UNSUPPORTED_LOCK:
            state = _clean_web_search_tool_unsupported_state(
                _WEB_SEARCH_TOOL_UNSUPPORTED.get(cache_key),
                now=time.time(),
            )
            if state is None:
                _WEB_SEARCH_TOOL_UNSUPPORTED.pop(cache_key, None)
    if not isinstance(state, dict):
        return None
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    already_marked = (
        metadata.get(_WEB_SEARCH_TOOL_UNSUPPORTED_CACHE_HIT_KEY) is True
        and isinstance(metadata.get(_WEB_SEARCH_TOOL_UNSUPPORTED_METADATA_KEY), dict)
        and metadata[_WEB_SEARCH_TOOL_UNSUPPORTED_METADATA_KEY].get("cache_key")
        == cache_key
    )
    _set_web_search_tool_unsupported_request_state(
        request_kwargs,
        state=state,
        cache_key=cache_key,
        cache_hit=True,
    )
    if not already_marked:
        _trace_module._route_trace(
            "web_search_tool_unsupported_cache_hit",
            request_id=_trace_request_id(request_kwargs),
            session=_trace_session_context(request_kwargs),
            deployment_id=_deployment_id_from_request(request_kwargs),
            route_key=_deployment_route_key_from_request(request_kwargs),
            cache_key=cache_key,
            expires_at=state.get("expires_at"),
            remaining_seconds=round(
                max(0.0, float(state.get("expires_at") or 0.0) - time.time()),
                3,
            ),
            request=_trace_module._trace_request_summary(request_kwargs),
        )
    return state


def _record_web_search_tool_unsupported(
    exception: Exception,
    request_kwargs: Optional[dict],
    outer_request_kwargs: Optional[dict] = None,
) -> bool:
    if getattr(exception, _WEB_SEARCH_TOOL_CAPABILITY_UNSUPPORTED_ATTR, False):
        return True
    candidate = None
    for request in (request_kwargs, outer_request_kwargs):
        if not isinstance(request, dict):
            continue
        if not _web_search_tool_unsupported_request_has_search(request):
            continue
        if not _is_native_responses_web_search_unsupported_error(exception, request):
            continue
        if (
            _is_responses_endpoint_not_found_error(
                exception,
                request,
                outer_request_kwargs,
            )
            and not any(
                marker in _exception_text(exception)
                for marker in ("web_search", "web search")
            )
        ):
            # A bare Responses 404 means the whole protocol surface is absent;
            # protocol fallback owns that signal, not the web-search probe.
            continue
        candidate = request
        break
    if candidate is None:
        return False
    deployment_id = _deployment_id_from_request(candidate) or (
        _responses_execution_module._failed_deployment_id(exception)
    )
    route_key = _deployment_route_key_from_request(candidate) or (
        _responses_execution_module._failed_deployment_route_key(exception)
    )
    cache_key = _deployment_cooldown_key(
        deployment_id=deployment_id,
        route_key=route_key,
    )
    if cache_key:
        cache_key = (
            f"{cache_key}|surface:{_web_search_tool_unsupported_surface(candidate)}"
            f"|family:{_web_search_tool_unsupported_family(candidate)}"
        )
    if not cache_key:
        return False
    try:
        setattr(exception, _WEB_SEARCH_TOOL_CAPABILITY_UNSUPPORTED_ATTR, True)
    except Exception:
        pass
    ttl = _web_search_tool_unsupported_ttl_seconds()
    now = time.time()
    expires_at = now + ttl
    state = {
        "status": "unsupported",
        "deployment_id": deployment_id,
        "route_key": route_key,
        "surface": _web_search_tool_unsupported_surface(candidate),
        "family": _web_search_tool_unsupported_family(candidate),
        "detected_at": now,
        "expires_at": expires_at,
    }
    _set_web_search_tool_unsupported_request_state(
        candidate,
        state=state,
        cache_key=cache_key,
        cache_hit=False,
    )
    if ttl <= 0:
        return True

    def record(states: dict[str, Any], _now: float) -> None:
        states[cache_key] = state.copy()

    result = _web_search_tool_unsupported_update_shared(record)
    if result is None:
        with _WEB_SEARCH_TOOL_UNSUPPORTED_LOCK:
            _WEB_SEARCH_TOOL_UNSUPPORTED[cache_key] = state.copy()
    _trace_module._route_trace(
        "web_search_tool_unsupported_recorded",
        request_id=_trace_request_id(candidate),
        session=_trace_session_context(candidate),
        model_group=_responses_execution_module._request_model_group(candidate),
        deployment_id=state.get("deployment_id"),
        route_key=state.get("route_key"),
        surface=state.get("surface"),
        family=state.get("family"),
        cache_key=cache_key,
        ttl_seconds=ttl,
        expires_at=expires_at,
        exception=_trace_exception(exception),
    )
    return True


# OpenAI-chat gateways translate a client reasoning request through their own
# per-model thinking table.  A model they cannot map (a relay alias such as a
# prefixed spelling of a Gemini model) is refused while the completion request
# is converted, and the reasoned parameters are exactly the refused part.
_REASONING_CONFIGURATION_ERROR_MARKERS = (
    "thinking configuration",
    "thinking config",
    "thinking_config",
    "gemini thinking",
    "reasoning configuration",
    "reasoning config",
)
_REASONING_CONFIGURATION_REJECTION_MARKERS = (
    "does not have a known",
    "has no known",
    "no known",
    "unknown",
    "not support",
    "does not support",
    "unsupported",
    "not allowed",
    "invalid",
    "convert_request_failed",
    "不支持",
    "未知",
    "无效",
)


def _is_reasoning_configuration_unsupported_error(exception: Exception) -> bool:
    """Whether the upstream refused this model's reasoning configuration.

    The failure is deterministic and route-scoped: the same request without the
    optional reasoning fields is the compatible one, and the route itself
    remains healthy.  Keep the match on an explicit configuration-rejection
    phrase so an ordinary request/format 400 is never classified here.
    """

    status_code = _exception_status_code(exception)
    if status_code is not None and status_code not in (400, 422):
        return False
    text = _exception_text(exception).lower()
    if not text:
        return False
    if not any(marker in text for marker in _REASONING_CONFIGURATION_ERROR_MARKERS):
        return False
    return any(
        marker in text for marker in _REASONING_CONFIGURATION_REJECTION_MARKERS
    )


# A route that has no step for the tier this request named answers with its own
# wording, and a gateway may wrap that parameter refusal in its own status:
# tken refuses ``reasoning.effort = "disabled"`` (Codex's persistent mode, which
# names no tier at all) with a 502 whose body says ``invalid requested
# reasoning effort: ``***.effort has invalid value "disabled"``.  The status is
# therefore not evidence here; the sentence is.  The compatible request is the
# same one without the reasoning fields, so this shares the reasoning-parameter
# compat replay and its per-deployment memory instead of parking a healthy
# route for a refusal no replay of the same bytes can change.
_REASONING_EFFORT_ERROR_MARKERS = (
    "invalid requested reasoning effort",
    "effort has invalid value",
)


def _is_reasoning_effort_unsupported_error(exception: Exception) -> bool:
    """Whether a route refused the effort tier this request named."""

    text = _exception_text(exception).lower()
    if not text:
        return False
    return any(marker in text for marker in _REASONING_EFFORT_ERROR_MARKERS)


# A model's own output ceiling is a fact about the route, not about the bytes:
# MiniMax-M4 answers ``invalid params, model[minimax-m4] does not support max
# tokens > 262144 (2013)`` to a client budget of 666,749, and OpenAI spells the
# same refusal ``max_tokens is too large: ... supports at most N output
# tokens``.  The refusal names the ceiling, so the compatible request is the
# same one with the budget clamped to it; nothing about the route is broken.
_MAX_TOKENS_CAP_ERROR_MARKERS = (
    "does not support max tokens >",
    "max_tokens is too large",
    "max tokens is too large",
    "supports at most",
)
_MAX_TOKENS_CAP_VALUE_PATTERNS = (
    re.compile(r"max[ _]tokens\s*>\s*([0-9][0-9_,]*)", re.IGNORECASE),
    re.compile(
        r"supports at most\s*([0-9][0-9_,]*)\s*(?:output\s*)?tokens",
        re.IGNORECASE,
    ),
)


def _is_upstream_max_tokens_cap_error(exception: Exception) -> bool:
    """Whether the route refused an output budget its model cannot take."""

    text = _exception_text(exception).lower()
    if not text:
        return False
    if "max_tokens" not in text and "max tokens" not in text:
        return False
    return any(marker in text for marker in _MAX_TOKENS_CAP_ERROR_MARKERS)


def _upstream_max_tokens_cap_value(exception: Exception) -> Optional[int]:
    """The ceiling the refusal names, or ``None`` when it states none."""

    text = _exception_text(exception)
    for pattern in _MAX_TOKENS_CAP_VALUE_PATTERNS:
        match = pattern.search(text)
        if match is None:
            continue
        try:
            value = int(match.group(1).replace(",", "").replace("_", ""))
        except ValueError:
            continue
        if value > 0:
            return value
    return None


def _is_heavy_replay_start_timeout_error(exception: Exception) -> bool:
    """Whether this is the heavy-replay first-event budget expiring.

    The flag is written where the timeout is raised, because the classifier
    that decides a policy has no request to weigh.
    """

    if not _is_local_stream_start_timeout_error(exception):
        return False
    return _exception_body(exception).get("heavy_replay") is True


def _stream_start_timeout_policy_is_configured() -> bool:
    """Whether an operator stated a policy for first-event timeouts."""

    return (
        os.getenv(_RECOVERY_POLICY_STREAM_START_TIMEOUT_ENV, "").strip().lower()
        in _RECOVERY_POLICY_VALUES
    )


def _request_attempted_reasoning_parameters_compat_retry(
    request_kwargs: Optional[dict],
) -> bool:
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, metadata_key
        )
        if (
            metadata is not None
            and metadata.get(_REASONING_PARAMETERS_COMPAT_RETRY_METADATA_KEY) is True
        ):
            return True
    return False


def _reasoning_parameters_compat_ttl_seconds() -> float:
    value = os.getenv(_REASONING_PARAMETERS_COMPAT_TTL_SECONDS_ENV, "").strip()
    if not value:
        return _REASONING_PARAMETERS_COMPAT_DEFAULT_TTL_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _REASONING_PARAMETERS_COMPAT_DEFAULT_TTL_SECONDS
    return max(0.0, parsed)


def _reasoning_parameters_compat_state_map(
    payload: dict[str, Any],
) -> dict[str, Any]:
    payload.setdefault("schema_version", 1)
    states = payload.setdefault("reasoning_parameters_compat", {})
    if not isinstance(states, dict):
        states = {}
        payload["reasoning_parameters_compat"] = states
    return states


def _clean_reasoning_parameters_compat_state(
    state: Any,
    *,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    if not isinstance(state, dict):
        return None
    if state.get("status") not in {None, "compat"}:
        return None
    mode = state.get("mode")
    if mode not in {"strip", "google_thinking_level"}:
        return None
    try:
        expires_at = float(state.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        expires_at = 0.0
    if expires_at <= 0 or (now is not None and expires_at <= now):
        return None
    cleaned = dict(state)
    cleaned["status"] = "compat"
    cleaned["expires_at"] = expires_at
    try:
        cleaned["detected_at"] = float(cleaned.get("detected_at") or 0.0)
    except (TypeError, ValueError):
        cleaned["detected_at"] = 0.0
    return cleaned


def _sync_reasoning_parameters_compat_from_shared_locked(
    states: dict[str, Any],
    now: float,
) -> None:
    shared: dict[str, dict[str, Any]] = {}
    for cache_key, state in list(states.items()):
        cleaned = _clean_reasoning_parameters_compat_state(state, now=now)
        if cleaned is None:
            states.pop(cache_key, None)
            continue
        shared[cache_key] = cleaned
        states[cache_key] = cleaned
    with _REASONING_PARAMETERS_COMPAT_LOCK:
        _REASONING_PARAMETERS_COMPAT.clear()
        _REASONING_PARAMETERS_COMPAT.update(
            {key: value.copy() for key, value in shared.items()}
        )


def _reasoning_parameters_compat_update_shared(
    callback: Any,
    *,
    read_only: bool = False,
) -> Any:
    path = _deployment_cooldown_file_path()
    if not path:
        return None

    def update(payload: dict[str, Any]) -> Any:
        now = time.time()
        states = _reasoning_parameters_compat_state_map(payload)
        _sync_reasoning_parameters_compat_from_shared_locked(states, now)
        result = callback(states, now)
        _sync_reasoning_parameters_compat_from_shared_locked(states, now)
        return result, now

    try:
        return _state_module._locked_json_state_update(
            path, update, read_only=read_only
        )
    except (OSError, sqlite3.Error):
        return None


def _reasoning_parameters_compat_cache_key(
    request_kwargs: Optional[dict],
) -> Optional[str]:
    deployment_id = _deployment_id_from_request(request_kwargs)
    return f"id:{deployment_id}" if deployment_id else None


def _reasoning_parameters_compat_cached(
    request_kwargs: Optional[dict],
) -> Optional[dict[str, Any]]:
    if (
        not isinstance(request_kwargs, dict)
        or _reasoning_parameters_compat_ttl_seconds() <= 0
    ):
        return None
    cache_key = _reasoning_parameters_compat_cache_key(request_kwargs)
    if not cache_key:
        return None

    def read(states: dict[str, Any], now: float) -> Optional[dict[str, Any]]:
        state = _clean_reasoning_parameters_compat_state(
            states.get(cache_key),
            now=now,
        )
        if state is None:
            states.pop(cache_key, None)
            return None
        return state

    result = _reasoning_parameters_compat_update_shared(read, read_only=True)
    state = result[0] if isinstance(result, tuple) else None
    if state is None:
        with _REASONING_PARAMETERS_COMPAT_LOCK:
            state = _clean_reasoning_parameters_compat_state(
                _REASONING_PARAMETERS_COMPAT.get(cache_key),
                now=time.time(),
            )
            if state is None:
                _REASONING_PARAMETERS_COMPAT.pop(cache_key, None)
    if not isinstance(state, dict):
        return None
    _trace_module._route_trace(
        "reasoning_parameters_compat_cache_hit",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=_deployment_id_from_request(request_kwargs),
        route_key=_deployment_route_key_from_request(request_kwargs),
        cache_key=cache_key,
        expires_at=state.get("expires_at"),
        remaining_seconds=round(
            max(0.0, float(state.get("expires_at") or 0.0) - time.time()),
            3,
        ),
        request=_trace_module._trace_request_summary(request_kwargs),
    )
    return state


# --- upstream output-budget ceilings ---------------------------------------
# A route's model may cap the output budget below what the client asked for.
# The refusal names the ceiling, so the same request with the budget clamped to
# it is the compatible one; the ceiling is remembered per deployment in the
# shared state, so later turns clamp before the call instead of paying the
# refusal again.
_OUTPUT_TOKEN_BUDGET_KEYS = ("max_output_tokens", "max_completion_tokens", "max_tokens")
_OUTPUT_TOKEN_CAP_RETRY_METADATA_KEY = "young_router_output_token_cap_retry"
_OUTPUT_TOKEN_CAPS: dict[str, dict[str, Any]] = {}
_OUTPUT_TOKEN_CAPS_LOCK = threading.Lock()

# Codex turns its model's remaining context window into ``max_output_tokens``:
# on a 1M model a replay can leave 666,749 in the body even though its answer
# is a tool call or a few thousand tokens.  That is a client-side context
# allowance, not a requested answer length.  The OpenAI wires allow the field
# to be absent, so a context-sized value is omitted and the model keeps its own
# default instead of receiving an invented ceiling such as 262144.
_OPTIONAL_OUTPUT_TOKEN_BUDGET_KEYS = ("max_output_tokens", "max_completion_tokens")
_CONTEXT_SIZED_OUTPUT_TOKEN_BUDGET = 65_536


def _clamp_output_token_budget(request_kwargs: dict, cap: int) -> tuple[dict, bool]:
    """This request with every stated output budget at or below ``cap``."""

    changed = False
    updated = dict(request_kwargs)
    for key in _OUTPUT_TOKEN_BUDGET_KEYS:
        value = updated.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value > cap:
            updated[key] = cap
            changed = True
    extra_body = updated.get("extra_body")
    if isinstance(extra_body, dict):
        clamped_extra, extra_changed = _clamp_output_token_budget(extra_body, cap)
        if extra_changed:
            updated["extra_body"] = clamped_extra
            changed = True
    return (updated if changed else request_kwargs), changed


def _strip_context_sized_output_budget(
    request_kwargs: dict,
    *,
    learned_cap: Optional[int],
) -> tuple[dict, bool]:
    changed = False
    updated = dict(request_kwargs)
    for key in _OPTIONAL_OUTPUT_TOKEN_BUDGET_KEYS:
        value = updated.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        context_sized = value > _CONTEXT_SIZED_OUTPUT_TOKEN_BUDGET
        exceeds_learned_cap = learned_cap is not None and value > learned_cap
        if context_sized or exceeds_learned_cap:
            updated.pop(key, None)
            changed = True
    extra_body = updated.get("extra_body")
    if isinstance(extra_body, dict):
        stripped_extra, extra_changed = _strip_context_sized_output_budget(
            extra_body,
            learned_cap=learned_cap,
        )
        if extra_changed:
            updated["extra_body"] = stripped_extra
            changed = True
    return updated, changed


def _omit_optional_output_token_budget_above(
    request_kwargs: dict,
    cap: int,
) -> tuple[dict, bool]:
    """Remove optional output allowances the route already refused as too high."""

    changed = False
    updated = dict(request_kwargs)
    for key in _OPTIONAL_OUTPUT_TOKEN_BUDGET_KEYS:
        value = updated.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value > cap:
            updated.pop(key, None)
            changed = True
    extra_body = updated.get("extra_body")
    if isinstance(extra_body, dict):
        stripped_extra, extra_changed = _omit_optional_output_token_budget_above(
            extra_body,
            cap,
        )
        if extra_changed:
            updated["extra_body"] = stripped_extra
            changed = True
    return updated, changed


def _without_context_sized_output_budget(request_kwargs: dict) -> Optional[dict]:
    """Drop an optional remaining-context allowance before dispatch.

    Codex can use the whole remaining context window as its Responses
    ``max_output_tokens``.  MiniMax-M4 refuses a value above its own output
    ceiling, while the compatible request simply leaves the optional field
    out and lets the provider apply its normal output limit.  Keep a small,
    explicit client limit intact, and never drop ``max_tokens``: Anthropic
    Messages requires that field.
    """

    if not isinstance(request_kwargs, dict):
        return None
    learned_cap = _output_token_cap_cached(request_kwargs)
    updated, changed = _strip_context_sized_output_budget(
        request_kwargs,
        learned_cap=learned_cap,
    )
    if not changed:
        return None
    _trace_module._route_trace(
        "output_token_budget_omitted",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=_deployment_id_from_request(request_kwargs),
        route_key=_deployment_route_key_from_request(request_kwargs),
        learned_cap=learned_cap,
    )
    return updated


def _request_attempted_output_token_cap_retry(
    request_kwargs: Optional[dict],
) -> bool:
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, metadata_key
        )
        if (
            isinstance(metadata, dict)
            and metadata.get(_OUTPUT_TOKEN_CAP_RETRY_METADATA_KEY) is True
        ):
            return True
    return False


def _output_token_cap_retry_kwargs(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> Optional[tuple[dict, int]]:
    """The clamped replay for a budget the route's model cannot take."""

    if not isinstance(request_kwargs, dict):
        return None
    if _request_attempted_output_token_cap_retry(request_kwargs):
        return None
    if not _is_upstream_max_tokens_cap_error(exception):
        return None
    cap = _upstream_max_tokens_cap_value(exception)
    if cap is None or cap <= 0:
        return None
    stripped, stripped_changed = _omit_optional_output_token_budget_above(
        request_kwargs,
        cap,
    )
    clamped, clamped_changed = _clamp_output_token_budget(stripped, cap)
    if (not stripped_changed and not clamped_changed) or not isinstance(clamped, dict):
        return None
    metadata = _request_context_module._request_metadata_dict(
        clamped, "litellm_metadata"
    )
    retry_metadata = dict(metadata) if isinstance(metadata, dict) else {}
    retry_metadata[_OUTPUT_TOKEN_CAP_RETRY_METADATA_KEY] = True
    clamped["litellm_metadata"] = retry_metadata
    return clamped, cap


def _output_token_cap_state_map(payload: dict[str, Any]) -> dict[str, Any]:
    payload.setdefault("schema_version", 1)
    states = payload.setdefault("output_token_caps", {})
    if not isinstance(states, dict):
        states = {}
        payload["output_token_caps"] = states
    return states


def _output_token_cap_update_shared(
    callback: Any,
    *,
    read_only: bool = False,
) -> Any:
    path = _deployment_cooldown_file_path()
    if not path:
        return None

    def update(payload: dict[str, Any]) -> Any:
        now = time.time()
        states = _output_token_cap_state_map(payload)
        result = callback(states, now)
        return result, now

    try:
        return _state_module._locked_json_state_update(
            path, update, read_only=read_only
        )
    except (OSError, sqlite3.Error):
        return None


def _clean_output_token_cap_state(
    state: Any,
    *,
    now: Optional[float] = None,
) -> Optional[int]:
    if not isinstance(state, dict):
        return None
    try:
        cap = int(state.get("cap") or 0)
    except (TypeError, ValueError):
        return None
    try:
        expires_at = float(state.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        return None
    if cap <= 0 or expires_at <= 0 or (now is not None and expires_at <= now):
        return None
    return cap


def _output_token_cap_cached(request_kwargs: Optional[dict]) -> Optional[int]:
    """The ceiling this deployment stated, while that statement is fresh."""

    if not isinstance(request_kwargs, dict):
        return None
    if _reasoning_parameters_compat_ttl_seconds() <= 0:
        return None
    cache_key = _reasoning_parameters_compat_cache_key(request_kwargs)
    if not cache_key:
        return None

    def read(states: dict[str, Any], now: float) -> Optional[int]:
        cap = _clean_output_token_cap_state(states.get(cache_key), now=now)
        if cap is None:
            states.pop(cache_key, None)
        return cap

    result = _output_token_cap_update_shared(read, read_only=True)
    cap = result[0] if isinstance(result, tuple) else None
    if cap is None:
        with _OUTPUT_TOKEN_CAPS_LOCK:
            cap = _clean_output_token_cap_state(
                _OUTPUT_TOKEN_CAPS.get(cache_key), now=time.time()
            )
            if cap is None:
                _OUTPUT_TOKEN_CAPS.pop(cache_key, None)
    return cap


def _record_output_token_cap(request_kwargs: Optional[dict], cap: int) -> bool:
    """Remember the ceiling this deployment's model stated."""

    if not isinstance(request_kwargs, dict) or cap <= 0:
        return False
    cache_key = _reasoning_parameters_compat_cache_key(request_kwargs)
    if not cache_key:
        return False
    ttl = _reasoning_parameters_compat_ttl_seconds()
    now = time.time()
    state = {
        "cap": int(cap),
        "deployment_id": _deployment_id_from_request(request_kwargs),
        "route_key": _deployment_route_key_from_request(request_kwargs),
        "detected_at": now,
        "expires_at": now + ttl if ttl > 0 else 0.0,
    }

    def record(states: dict[str, Any], _now: float) -> None:
        states[cache_key] = dict(state)

    result = _output_token_cap_update_shared(record)
    if result is None:
        with _OUTPUT_TOKEN_CAPS_LOCK:
            _OUTPUT_TOKEN_CAPS[cache_key] = dict(state)
    _trace_module._route_trace(
        "output_token_cap_recorded",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=state.get("deployment_id"),
        route_key=state.get("route_key"),
        cache_key=cache_key,
        cap=state["cap"],
        ttl_seconds=ttl,
        expires_at=state.get("expires_at"),
    )
    return True


def _learn_output_token_cap_from_failure(
    exception: Any,
    request_kwargs: Optional[dict],
) -> None:
    """Remember the ceiling a refused attempt was told, whatever path refused.

    The clamped replay in the dispatch wrapper only covers the paths that
    wrapper serves.  Live 2026-12-14 on the lv deployment the refusal arrived
    through LiteLLM's generic-with-fallbacks path, which the wrapper never
    sees, so no replay ran and no ceiling was learned: the route answered 400
    on every turn while the turn itself was served by a sibling.  Learning the
    ceiling from the failed attempt itself is what makes the next turn to that
    route clamp before the call, on every path.
    """

    if not isinstance(request_kwargs, dict):
        return
    if not _is_upstream_max_tokens_cap_error(exception):
        return
    cap = _upstream_max_tokens_cap_value(exception)
    if cap is None or cap <= 0:
        return
    learned = request_kwargs
    if not _deployment_id_from_request(request_kwargs):
        failed_id = _responses_execution_module._failed_deployment_id(exception)
        if failed_id:
            model_info = request_kwargs.get("model_info")
            learned = {
                **request_kwargs,
                "model_info": {
                    **(model_info if isinstance(model_info, dict) else {}),
                    "id": failed_id,
                },
            }
    _record_output_token_cap(learned, cap)


_OUTPUT_TOKEN_CAP_TOUCHED: dict[str, float] = {}


def _with_learned_output_token_cap(request_kwargs: dict) -> Optional[dict]:
    """Clamp a stated output budget to the ceiling this deployment stated."""

    cap = _output_token_cap_cached(request_kwargs)
    if cap is None:
        return None
    clamped, changed = _clamp_output_token_budget(request_kwargs, cap)
    if not changed or not isinstance(clamped, dict):
        return None
    # A ceiling in use stays fresh: without this the statement would expire
    # while the route keeps serving clamped requests, and the next turn would
    # pay the refusal again just to relearn it.
    cache_key = _reasoning_parameters_compat_cache_key(request_kwargs)
    ttl = _reasoning_parameters_compat_ttl_seconds()
    if cache_key and ttl > 0:
        now = time.monotonic()
        if now - _OUTPUT_TOKEN_CAP_TOUCHED.get(cache_key, 0.0) >= ttl / 2:
            _OUTPUT_TOKEN_CAP_TOUCHED[cache_key] = now
            _record_output_token_cap(request_kwargs, cap)
    _trace_module._route_trace(
        "output_token_cap_applied",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=_deployment_id_from_request(request_kwargs),
        route_key=_deployment_route_key_from_request(request_kwargs),
        cap=cap,
        request=_trace_module._trace_request_summary(request_kwargs),
    )
    return clamped


def _trace_reasoning_parameters_compat_applied(
    request_kwargs: Optional[dict],
    *,
    mode: Optional[str] = None,
) -> None:
    _trace_module._route_trace(
        "reasoning_parameters_compat_applied",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=_deployment_id_from_request(request_kwargs),
        route_key=_deployment_route_key_from_request(request_kwargs),
        mode=mode,
        request=_trace_module._trace_request_summary(request_kwargs),
    )


def _record_reasoning_parameters_compat(
    request_kwargs: Optional[dict],
    mode: str,
) -> bool:
    """Remember the wire shape this deployment accepts for client reasoning.

    ``google_thinking_level`` keeps the client's requested level through the
    native Google thinking configuration; ``strip`` sends the same completion
    without reasoning fields so the model uses its provider default.  A later
    request that the route accepts with reasoning parameters re-learns the
    opposite once the entry expires.
    """

    if not isinstance(request_kwargs, dict):
        return False
    cache_key = _reasoning_parameters_compat_cache_key(request_kwargs)
    if not cache_key:
        return False
    ttl = _reasoning_parameters_compat_ttl_seconds()
    now = time.time()
    model = request_kwargs.get("model")
    state = {
        "status": "compat",
        "mode": mode,
        "deployment_id": _deployment_id_from_request(request_kwargs),
        "route_key": _deployment_route_key_from_request(request_kwargs),
        "upstream_model": model.strip() if isinstance(model, str) else None,
        "detected_at": now,
        "expires_at": now + ttl if ttl > 0 else 0.0,
    }

    def record(states: dict[str, Any], _now: float) -> None:
        states[cache_key] = state.copy()

    result = _reasoning_parameters_compat_update_shared(record)
    if result is None:
        with _REASONING_PARAMETERS_COMPAT_LOCK:
            _REASONING_PARAMETERS_COMPAT[cache_key] = state.copy()
    _trace_module._route_trace(
        "reasoning_parameters_compat_recorded",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=state.get("deployment_id"),
        route_key=state.get("route_key"),
        cache_key=cache_key,
        mode=mode,
        ttl_seconds=ttl,
        expires_at=state.get("expires_at"),
    )
    return True


def _image_generation_tool_all_deployments_unsupported(
    deployments: List[dict],
    request_kwargs: Optional[dict],
) -> bool:
    if (
        not deployments
        or not _tools_module._request_has_image_generation_tool(request_kwargs)
    ):
        return False
    candidate_keys = {
        cache_key
        for cache_key in (
            _image_generation_tool_unsupported_key_for_deployment(deployment)
            for deployment in deployments
        )
        if cache_key
    }
    if not candidate_keys:
        return False
    unsupported_keys = _image_generation_tool_unsupported_metadata_keys(request_kwargs)
    if _image_generation_tool_unsupported_ttl_seconds() > 0:
        unsupported_keys.update(_image_generation_tool_unsupported_cached_keys())
    return candidate_keys.issubset(unsupported_keys)


def _mark_image_generation_tool_exhaustion(
    exception: Exception,
    request_kwargs: Optional[dict],
    router: Any = None,
) -> bool:
    """Carry the all-routes image-tool verdict onto a later wrapper error."""

    if not isinstance(request_kwargs, dict) or not _tools_module._request_has_image_generation_tool(request_kwargs):
        return False
    if router is None:
        try:
            from litellm.proxy.proxy_server import llm_router as router
        except Exception:
            return False
    metadata = (
        _request_context_module._request_metadata_dict(request_kwargs, "metadata")
        or _request_context_module._request_metadata_dict(request_kwargs, "litellm_metadata")
        or {}
    )
    model_group = next(
        (
            metadata.get(key)
            for key in ("original_model_group", "model_group")
            if isinstance(metadata.get(key), str) and metadata.get(key).strip()
        ),
        _responses_execution_module._request_model_group(request_kwargs),
    )
    if not isinstance(model_group, str) or not model_group.strip():
        return False
    try:
        deployments = _router_configured_deployments(
            router, model_group, team_id=metadata.get("user_api_key_team_id")
        )
    except Exception:
        return False
    if not _image_generation_tool_all_deployments_unsupported(
        list(deployments or []), request_kwargs
    ):
        return False
    _mark_image_generation_all_deployments_unsupported(exception, request_kwargs)
    return True


def _protocol_fallback_ttl_seconds() -> float:
    value = os.getenv(_PROTOCOL_FALLBACK_TTL_SECONDS_ENV, "").strip()
    if not value:
        return _PROTOCOL_FALLBACK_DEFAULT_TTL_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _PROTOCOL_FALLBACK_DEFAULT_TTL_SECONDS
    return max(0.0, parsed)


def _protocol_fallback_state_map(payload: dict[str, Any]) -> dict[str, Any]:
    payload.setdefault("schema_version", 1)
    fallbacks = payload.setdefault("protocol_fallbacks", {})
    if not isinstance(fallbacks, dict):
        fallbacks = {}
        payload["protocol_fallbacks"] = fallbacks
    return fallbacks


def _clean_protocol_fallback_state(
    state: Any,
    *,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    if not isinstance(state, dict):
        return None
    fallback_surface = _normalized_request_surface(state.get("fallback_surface"))
    client_surface = _normalized_request_surface(state.get("client_surface"))
    from_surface = _normalized_request_surface(state.get("from_surface"))
    if not fallback_surface or not client_surface or not from_surface:
        return None
    try:
        expires_at = float(state.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        expires_at = 0.0
    if expires_at <= 0 or (now is not None and expires_at <= now):
        return None
    cleaned = dict(state)
    cleaned["fallback_surface"] = fallback_surface
    cleaned["client_surface"] = client_surface
    cleaned["from_surface"] = from_surface
    cleaned["expires_at"] = expires_at
    return cleaned


def _sync_protocol_fallbacks_from_shared_locked(
    fallbacks: dict[str, Any],
    now: float,
) -> None:
    shared: dict[str, dict[str, Any]] = {}
    expired_keys: list[str] = []
    for cache_key, state in list(fallbacks.items()):
        cleaned = _clean_protocol_fallback_state(state, now=now)
        if cleaned is None:
            expired_keys.append(cache_key)
            continue
        shared[cache_key] = cleaned
        fallbacks[cache_key] = cleaned
    for cache_key in expired_keys:
        fallbacks.pop(cache_key, None)
    with _PROTOCOL_FALLBACK_LOCK:
        _PROTOCOL_FALLBACKS.clear()
        _PROTOCOL_FALLBACKS.update({key: value.copy() for key, value in shared.items()})


def _protocol_fallback_update_shared(
    callback: Any,
    *,
    read_only: bool = False,
) -> Any:
    path = _deployment_cooldown_file_path()
    if not path:
        return None

    def update(payload: dict[str, Any]) -> Any:
        now = time.time()
        fallbacks = _protocol_fallback_state_map(payload)
        _sync_protocol_fallbacks_from_shared_locked(fallbacks, now)
        result = callback(fallbacks, now)
        _sync_protocol_fallbacks_from_shared_locked(fallbacks, now)
        return result, now

    try:
        return _state_module._locked_json_state_update(
            path, update, read_only=read_only
        )
    except (OSError, sqlite3.Error):
        return None


def _protocol_fallback_cache_key(
    deployment_id: Optional[str],
    client_surface: str,
) -> Optional[str]:
    if not isinstance(deployment_id, str) or not deployment_id.strip():
        return None
    normalized_client = _normalized_request_surface(client_surface)
    if not normalized_client:
        return None
    return f"{deployment_id.strip()}|{normalized_client}"


def _set_protocol_fallback_request_state(
    request_kwargs: Optional[dict],
    *,
    from_surface: str,
    client_surface: str,
    cache_hit: bool,
) -> None:
    if not isinstance(request_kwargs, dict):
        return
    normalized_from = _normalized_request_surface(from_surface)
    normalized_client = _normalized_request_surface(client_surface)
    if not normalized_from or not normalized_client:
        return
    request_kwargs[_PROTOCOL_FALLBACK_FROM_SURFACE_KEY] = normalized_from
    request_kwargs[_PROTOCOL_FALLBACK_CLIENT_SURFACE_KEY] = normalized_client
    request_kwargs[_PROTOCOL_FALLBACK_CACHE_HIT_KEY] = bool(cache_hit)
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    updated_metadata = metadata.copy()
    updated_metadata[_PROTOCOL_FALLBACK_FROM_SURFACE_KEY] = normalized_from
    updated_metadata[_PROTOCOL_FALLBACK_CLIENT_SURFACE_KEY] = normalized_client
    updated_metadata[_PROTOCOL_FALLBACK_CACHE_HIT_KEY] = bool(cache_hit)
    if _protocol_fallback_relax_tool_choice(request_kwargs):
        request_kwargs[_PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY] = True
        updated_metadata[_PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY] = True
    request_kwargs["litellm_metadata"] = updated_metadata


def _mark_protocol_fallback_relax_tool_choice(
    request_kwargs: Optional[dict],
) -> None:
    """Carry an explicit upstream request to use automatic tool selection.

    Some endpoints reject a named/required tool choice even though the
    protocol itself is usable.  The flag is set only after that concrete
    error and is consumed when the configured alternate surface is applied.
    """

    if not isinstance(request_kwargs, dict):
        return
    request_kwargs[_PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY] = True
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    updated_metadata = metadata.copy()
    updated_metadata[_PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY] = True
    request_kwargs["litellm_metadata"] = updated_metadata
    # The relaxed retry sends ``auto``. The response stream must not keep
    # enforcing a choice this attempt has already withdrawn.
    from . import codex_contract as _codex_contract_module

    _codex_contract_module._forget_descendant_wire_choice(request_kwargs)


def _can_relax_tool_choice(*requests: Optional[dict]) -> bool:
    """Keep explicit choices out of the generic downgrade on official DeepSeek."""

    from . import codex_contract

    if not any(
        codex_contract._request_targets_official_deepseek(request)
        for request in requests
        if isinstance(request, dict)
    ):
        return True
    for request in requests:
        if not isinstance(request, dict):
            continue
        choice = request.get("tool_choice")
        if choice in (None, "auto"):
            continue
        if isinstance(choice, dict) and choice.get("type") == "auto":
            continue
        if not codex_contract._has_injected_tool_choice(request):
            return False
    return True


def _protocol_fallback_relax_tool_choice(
    request_kwargs: Optional[dict],
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    if not _can_relax_tool_choice(request_kwargs):
        return False
    if request_kwargs.get(_PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY) is True:
        return True
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    return metadata.get(_PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY) is True


def _protocol_fallback_failure_recorded(
    request_kwargs: Optional[dict],
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    marker = request_kwargs.get(_PROTOCOL_FALLBACK_FAILURE_RECORDED_KEY)
    if marker is True:
        return True
    current_deployment_id = _deployment_id_from_request(request_kwargs)
    current_route_key = _deployment_route_key_from_request(request_kwargs)
    if isinstance(marker, dict):
        marker_deployment_id = marker.get("deployment_id")
        marker_route_key = marker.get("route_key")
        if (
            isinstance(marker_deployment_id, str)
            and marker_deployment_id
            and marker_deployment_id == current_deployment_id
        ):
            return True
        if (
            isinstance(marker_route_key, str)
            and marker_route_key
            and marker_route_key == current_route_key
        ):
            return True
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs,
        "litellm_metadata",
    ) or {}
    metadata_marker = metadata.get(_PROTOCOL_FALLBACK_FAILURE_RECORDED_KEY)
    if metadata_marker is True:
        return True
    if isinstance(metadata_marker, dict):
        return (
            metadata_marker.get("deployment_id") == current_deployment_id
            and isinstance(current_deployment_id, str)
            and bool(current_deployment_id)
        ) or (
            metadata_marker.get("route_key") == current_route_key
            and isinstance(current_route_key, str)
            and bool(current_route_key)
        )
    return False


def _clear_protocol_fallback_request_state(request_kwargs: Optional[dict]) -> None:
    if not isinstance(request_kwargs, dict):
        return
    for key in (
        _PROTOCOL_FALLBACK_FROM_SURFACE_KEY,
        _PROTOCOL_FALLBACK_CLIENT_SURFACE_KEY,
        _PROTOCOL_FALLBACK_CACHE_HIT_KEY,
        _PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY,
    ):
        request_kwargs.pop(key, None)
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    )
    if isinstance(metadata, dict):
        updated_metadata = metadata.copy()
        changed = False
        for key in (
            _PROTOCOL_FALLBACK_FROM_SURFACE_KEY,
            _PROTOCOL_FALLBACK_CLIENT_SURFACE_KEY,
            _PROTOCOL_FALLBACK_CACHE_HIT_KEY,
            _PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY,
        ):
            if key in updated_metadata:
                updated_metadata.pop(key, None)
                changed = True
        if changed:
            request_kwargs["litellm_metadata"] = updated_metadata


def _protocol_fallback_cached_surface(
    request_kwargs: Optional[dict],
    deployment: Any,
) -> str:
    if _protocol_fallback_ttl_seconds() <= 0:
        return ""
    if _deployment_protocol_mode(deployment) != _UPSTREAM_PROTOCOL_MODE_FALLBACK:
        return ""
    deployment_id = _responses_request_module._deployment_id(deployment)
    client_surface = _request_client_surface(request_kwargs)
    configured_surface = _deployment_surface(deployment)
    cache_key = _protocol_fallback_cache_key(deployment_id, client_surface)
    if not cache_key or not configured_surface:
        return ""

    def read(fallbacks: dict[str, Any], now: float) -> Optional[dict[str, Any]]:
        state = _clean_protocol_fallback_state(fallbacks.get(cache_key), now=now)
        if state is None:
            fallbacks.pop(cache_key, None)
            return None
        if state.get("fallback_surface") != configured_surface:
            fallbacks.pop(cache_key, None)
            return None
        return state

    result = _protocol_fallback_update_shared(read, read_only=True)
    state = result[0] if isinstance(result, tuple) else None
    if state is None:
        with _PROTOCOL_FALLBACK_LOCK:
            state = _clean_protocol_fallback_state(
                _PROTOCOL_FALLBACKS.get(cache_key), now=time.time()
            )
            if state is not None and state.get("fallback_surface") != configured_surface:
                _PROTOCOL_FALLBACKS.pop(cache_key, None)
                state = None
    if not isinstance(state, dict):
        return ""
    fallback_surface = _normalized_request_surface(state.get("fallback_surface"))
    if not fallback_surface:
        return ""
    _set_protocol_fallback_request_state(
        request_kwargs,
        from_surface=state.get("from_surface") or client_surface,
        client_surface=state.get("client_surface") or client_surface,
        cache_hit=True,
    )
    if state.get("relax_tool_choice") is True:
        _mark_protocol_fallback_relax_tool_choice(request_kwargs)
    _trace_module._route_trace(
        "protocol_fallback_cache_hit",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        deployment_id=deployment_id,
        client_surface=client_surface,
        from_surface=state.get("from_surface"),
        fallback_surface=fallback_surface,
        expires_at=state.get("expires_at"),
        remaining_seconds=round(max(0.0, float(state.get("expires_at") or 0.0) - time.time()), 3),
        request=_trace_module._trace_request_summary(request_kwargs),
    )
    return fallback_surface


def _record_protocol_fallback_success(request_kwargs: Optional[dict]) -> None:
    if not isinstance(request_kwargs, dict):
        return
    from_surface = _normalized_request_surface(
        request_kwargs.get(_PROTOCOL_FALLBACK_FROM_SURFACE_KEY)
    )
    client_surface = _normalized_request_surface(
        request_kwargs.get(_PROTOCOL_FALLBACK_CLIENT_SURFACE_KEY)
    )
    fallback_surface = _request_current_upstream_surface(request_kwargs)
    deployment_id = _request_surface_deployment_id(request_kwargs) or _deployment_id_from_request(request_kwargs)
    cache_key = _protocol_fallback_cache_key(deployment_id, client_surface)
    relax_tool_choice = _protocol_fallback_relax_tool_choice(request_kwargs)
    fallback_succeeded = bool(
        from_surface
        and client_surface
        and fallback_surface
        and fallback_surface != from_surface
    )
    # The first protocol's rejection is provisional.  A successful request
    # on the configured alternate protocol proves the route is usable, so it
    # must not leave a recovery/cooldown failure behind.
    if fallback_succeeded:
        _record_deployment_success_for_cooldown(request_kwargs)
    ttl = _protocol_fallback_ttl_seconds()
    if not fallback_succeeded or not cache_key or ttl <= 0:
        _clear_protocol_fallback_request_state(request_kwargs)
        return
    now = time.time()
    expires_at = now + ttl

    def record(fallbacks: dict[str, Any], _now: float) -> None:
        fallbacks[cache_key] = {
            "deployment_id": deployment_id,
            "client_surface": client_surface,
            "from_surface": from_surface,
            "fallback_surface": fallback_surface,
            "relax_tool_choice": relax_tool_choice,
            "created_at": now,
            "expires_at": expires_at,
        }

    result = _protocol_fallback_update_shared(record)
    if result is None:
        with _PROTOCOL_FALLBACK_LOCK:
            _PROTOCOL_FALLBACKS[cache_key] = {
                "deployment_id": deployment_id,
                "client_surface": client_surface,
                "from_surface": from_surface,
                "fallback_surface": fallback_surface,
                "relax_tool_choice": relax_tool_choice,
                "created_at": now,
                "expires_at": expires_at,
            }
    _trace_module._route_trace(
        "protocol_fallback_success",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        deployment_id=deployment_id,
        client_surface=client_surface,
        from_surface=from_surface,
        fallback_surface=fallback_surface,
        ttl_seconds=ttl,
        expires_at=expires_at,
        request=_trace_module._trace_request_summary(request_kwargs),
    )
    _clear_protocol_fallback_request_state(request_kwargs)


def _clear_protocol_fallback_cache_for_request(
    request_kwargs: Optional[dict],
    *,
    preserve_relaxed_tool_choice: bool = False,
) -> None:
    if not isinstance(request_kwargs, dict):
        return
    keep_relaxed_tool_choice = (
        preserve_relaxed_tool_choice
        and _protocol_fallback_relax_tool_choice(request_kwargs)
    )
    client_surface = _normalized_request_surface(
        request_kwargs.get(_PROTOCOL_FALLBACK_CLIENT_SURFACE_KEY)
    )
    deployment_id = _request_surface_deployment_id(request_kwargs) or _deployment_id_from_request(request_kwargs)
    cache_key = _protocol_fallback_cache_key(deployment_id, client_surface)
    if not cache_key:
        _clear_protocol_fallback_request_state(request_kwargs)
        if keep_relaxed_tool_choice:
            _mark_protocol_fallback_relax_tool_choice(request_kwargs)
        return

    def clear(fallbacks: dict[str, Any], _now: float) -> Optional[dict[str, Any]]:
        state = fallbacks.pop(cache_key, None)
        return state if isinstance(state, dict) else None

    result = _protocol_fallback_update_shared(clear)
    state = result[0] if isinstance(result, tuple) else None
    if state is None:
        with _PROTOCOL_FALLBACK_LOCK:
            state = _PROTOCOL_FALLBACKS.pop(cache_key, None)
    if isinstance(state, dict):
        _trace_module._route_trace(
            "protocol_fallback_cache_cleared",
            request_id=_trace_request_id(request_kwargs),
            session=_trace_session_context(request_kwargs),
            deployment_id=deployment_id,
            client_surface=client_surface,
            from_surface=state.get("from_surface"),
            fallback_surface=state.get("fallback_surface"),
            request=_trace_module._trace_request_summary(request_kwargs),
        )
    _clear_protocol_fallback_request_state(request_kwargs)
    if keep_relaxed_tool_choice:
        _mark_protocol_fallback_relax_tool_choice(request_kwargs)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _nested_dict(value: dict[str, Any], *keys: str) -> dict[str, Any]:
    current: Any = value
    for key in keys:
        if not isinstance(current, dict):
            return {}
        current = current.get(key)
    return current if isinstance(current, dict) else {}


def _safe_float(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _first_not_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _usage_detail_count(usage: dict[str, Any], container: str, key: str) -> int:
    details = usage.get(container)
    if not isinstance(details, dict):
        details = _as_dict(details)
    value = details.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _usage_int(value: Any) -> int:
    """One reported count, read from either a number or a numeric string.

    ``litellm`` hands a Responses usage back as its own model, and a relay that
    answers Anthropic-shaped blocks sometimes spells a count as text.  A
    missing or unparseable value is zero, which the caller treats as "not
    reported" rather than as a cache miss.
    """

    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else 0
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return 0
    return 0


def _usage_cache_counts(usage: dict[str, Any], input_tokens: int) -> tuple[int, int]:
    """How much of this turn's input the upstream served from, and wrote to, cache.

    The log's 缓存命中 column answers one question -- was this step cheap or
    was its whole prefix billed again -- so it reads the same set of spellings
    the Responses projection already reconciles, largest first.  A relay states
    the same fact several ways and zeroes the spellings it does not mean (the
    DeepSeek route answers ``prompt_tokens_details.cached_tokens`` *with*
    ``cache_read_input_tokens: 0``), so a maximum can only be a more complete
    report of one quantity, never a different one.  Everything is bounded by
    the input count: a reader that was told 30k cached of an 8k prompt would
    otherwise be reading a ratio that cannot exist.
    """

    cached = max(
        _usage_detail_count(usage, "input_tokens_details", "cached_tokens"),
        _usage_detail_count(usage, "prompt_tokens_details", "cached_tokens"),
        _usage_detail_count(usage, "prompt_tokens_details", "cache_read_tokens"),
        _usage_detail_count(usage, "prompt_tokens_details", "cache_hit_tokens"),
        _usage_int(usage.get("cached_tokens")),
        _usage_int(usage.get("cache_read_input_tokens")),
        _usage_int(usage.get("prompt_cache_hit_tokens")),
    )
    written = max(
        _usage_detail_count(usage, "input_tokens_details", "cache_write_tokens"),
        _usage_detail_count(usage, "prompt_tokens_details", "cache_write_tokens"),
        _usage_detail_count(usage, "prompt_tokens_details", "cache_creation_tokens"),
        _usage_int(usage.get("cache_creation_input_tokens")),
        _usage_int(usage.get("cache_write_tokens")),
    )
    if input_tokens:
        cached = min(cached, input_tokens)
        written = min(written, input_tokens)
    return cached, written


def _usage_summary(response_obj: Any, request_kwargs: dict[str, Any]) -> dict[str, Any]:
    usage = getattr(response_obj, "usage", None)
    if not isinstance(usage, dict) and hasattr(usage, "model_dump"):
        try:
            usage = usage.model_dump()
        except Exception:
            usage = None
    if not isinstance(usage, dict) and isinstance(response_obj, dict):
        usage = response_obj.get("usage")
    if not isinstance(usage, dict):
        usage = _nested_dict(request_kwargs, "standard_logging_object", "response", "usage")

    result: dict[str, Any] = {}
    if isinstance(usage, dict):
        for source_key, target_key in (
            ("prompt_tokens", "prompt_tokens"),
            ("completion_tokens", "completion_tokens"),
            ("total_tokens", "total_tokens"),
            ("input_tokens", "input_tokens"),
            ("output_tokens", "output_tokens"),
        ):
            # A count spelled as text is read like the cache counts beside it;
            # a reported zero stays a zero rather than an empty cell, and a
            # flag is not a count.
            raw = usage.get(source_key)
            if raw is None or isinstance(raw, bool):
                continue
            value = _usage_int(raw)
            if value or isinstance(raw, (int, float)):
                result[target_key] = value
        input_tokens = _usage_int(result.get("input_tokens", result.get("prompt_tokens")))
        cached, written = _usage_cache_counts(usage, input_tokens)
        # Only a reported count is written: a turn whose upstream said nothing
        # about its cache leaves the cells empty rather than claiming a miss.
        if cached:
            result["cache_read_tokens"] = cached
        if written:
            result["cache_write_tokens"] = written
    return result


def _response_type_summary(response_obj: Any) -> List[str]:
    seen: List[str] = []
    for item_type in _responses_output_module._response_types(response_obj):
        if item_type not in seen:
            seen.append(item_type)
        if len(seen) >= 12:
            break
    return seen


def _request_log_exception(request_kwargs: dict[str, Any], response_obj: Any) -> Optional[Exception]:
    exception = request_kwargs.get("exception")
    if isinstance(exception, Exception):
        return exception
    if isinstance(response_obj, Exception):
        return response_obj
    return None


def _request_log_error_summary(
    request_kwargs: dict[str, Any],
    response_obj: Any,
) -> dict[str, Any]:
    exception = _request_log_exception(request_kwargs, response_obj)
    if exception is not None:
        # Every failed attempt is logged, whatever path refused it, so this is
        # where a model's stated output ceiling is learned.
        _learn_output_token_cap_from_failure(exception, request_kwargs)
    standard = _as_dict(request_kwargs.get("standard_logging_object"))
    error: dict[str, Any] = {}

    if exception is not None and _is_local_turn_refusal_error(exception):
        # Nothing upstream answered, so the row may not borrow an upstream
        # status or an upstream class: the sanitized copy this proxy hands the
        # client wears ``503 ServiceUnavailableError`` so a client resends, and
        # copying that into the log made this router's own concurrency cap
        # indistinguishable from a provider's outage (live 2026-11-04).  The
        # route it refused is still named, which is the useful half.
        traced = _trace_exception(exception)
        error["local"] = True
        if traced.get("reason"):
            error["reason"] = traced.get("reason")
        if traced.get("failed_deployment_id"):
            error["failed_deployment_id"] = traced.get("failed_deployment_id")
        if traced.get("failed_deployment_route_key"):
            error["failed_route_key"] = traced.get("failed_deployment_route_key")
        if traced.get("failed_deployment_order") is not None:
            error["failed_deployment_order"] = traced.get("failed_deployment_order")
        return error

    if exception is not None:
        traced = _trace_exception(exception)
        if traced.get("class"):
            error["type"] = traced.get("class")
        if traced.get("status_code") is not None:
            error["status_code"] = traced.get("status_code")
        if traced.get("reason"):
            error["reason"] = traced.get("reason")
        if traced.get("failed_deployment_id"):
            error["failed_deployment_id"] = traced.get("failed_deployment_id")
        if traced.get("failed_deployment_route_key"):
            error["failed_route_key"] = traced.get("failed_deployment_route_key")
        if traced.get("failed_deployment_order") is not None:
            error["failed_deployment_order"] = traced.get("failed_deployment_order")
        if traced.get("retry_after_seconds") is not None:
            # A queued upstream stated how long the wait is; the 请求 row says
            # it instead of leaving the reader to guess from the timestamps.
            error["retry_after_seconds"] = traced.get("retry_after_seconds")

    for source_key, target_key in (
        ("error_type", "type"),
        ("error_status", "status_code"),
        ("error_code", "code"),
    ):
        value = standard.get(source_key)
        if value is not None and target_key not in error:
            error[target_key] = value

    if "type" not in error:
        error_type = request_kwargs.get("exception_type") or request_kwargs.get("error_type")
        if error_type is not None:
            error["type"] = _state_module._safe_log_text(error_type, limit=120)
    if "reason" not in error and error.get("status_code") is not None:
        error["reason"] = f"upstream-status-{error['status_code']}"

    return {key: value for key, value in error.items() if value not in (None, "")}


#: LiteLLM's own control-plane reads.  A read of one of these never selects a
#: route, so it has no public model, upstream, cost, or usage to report.
_LOCAL_CONTROL_PLANE_READ_PATHS = frozenset(
    {
        "/v1/models",
        "/models",
        "/health",
        "/health/liveliness",
        "/health/readiness",
        "/metrics",
    }
)


def _is_local_control_plane_read(request_kwargs: Optional[dict]) -> bool:
    """Whether this callback describes a control-plane read, not a turn.

    Codex, Claude Desktop, and this app's own client-model loop all read
    ``/v1/models``, and Core's own health probe reads ``/health``.  None of
    those requests reaches a deployment, so a request-log row for one carries no
    model, no cost, and no usage -- and when the read lands on a worker that is
    still loading its key, the refusal the row records is about this process's
    own startup and tells the reader nothing they did.

    Observed live 2026-11-03: 707 of 982 rows in the request log were
    ``/v1/models`` refusals with an empty provider column, produced while the
    proxy replaced its workers -- no client turn was made in that window at all
    (the access log held zero ``POST`` requests).  A key a real client cannot
    use still shows on the turns it sends, which is the row this log exists for.
    """

    call_type = (request_kwargs or {}).get("call_type")
    if not isinstance(call_type, str):
        return False
    path = call_type.split("?", 1)[0].strip().lower()
    return path in _LOCAL_CONTROL_PLANE_READ_PATHS


def _should_suppress_recent_failure_log(
    request_kwargs: Optional[dict],
    response_obj: Any,
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    exception = _request_log_exception(request_kwargs, response_obj)
    if exception is None:
        return False
    return _responses_surfaces_module._responses_chat_bridge_retry_kwargs(exception, request_kwargs, None) is not None


def _request_public_model(request_kwargs: Optional[dict]) -> Optional[str]:
    request_kwargs = request_kwargs or {}
    litellm_params = _as_dict(request_kwargs.get("litellm_params"))
    for container in (request_kwargs, litellm_params):
        for metadata_key in ("metadata", "litellm_metadata"):
            metadata = container.get(metadata_key)
            if not isinstance(metadata, dict):
                continue
            for model_key in ("deployment_model_name", "model_group"):
                model_name = metadata.get(model_key)
                if isinstance(model_name, str) and model_name.strip():
                    return model_name.strip()

    model_info = _request_context_module._request_model_info(request_kwargs)
    for model_key in ("model_group", "model_name"):
        model_name = model_info.get(model_key)
        if isinstance(model_name, str) and model_name.strip():
            return model_name.strip()
    return _responses_execution_module._request_model_group(request_kwargs)


def _request_log_surface(value: Any) -> str:
    """The protocol name a request row states, with "unknown" said as nothing.

    The Log tab's two protocol columns answer "which wire carried this turn",
    so a row that could not tell has to leave the cell empty.  ``unknown`` is a
    word about the absence of evidence, and drawn in a protocol column it would
    read as a wire no client ever called in on.
    """

    text = _state_module._safe_log_text(value, limit=40)
    return "" if text.casefold() in {"", "unknown"} else text


def _request_log_streamed(request_kwargs: Optional[dict]) -> Optional[bool]:
    """Whether the *client* asked for a streamed response, or ``None``.

    Read the body the client sent, not the kwargs at logging time: a bridge or
    the station web-search interception may have rewritten ``stream`` by then,
    and the row must state the mode the client chose.  A client that states no
    ``stream`` at all leaves the answer unknown rather than guessing the
    protocol's default into a column.
    """

    request_kwargs = request_kwargs if isinstance(request_kwargs, dict) else {}
    body = _trace_module._trace_original_request_body(request_kwargs)
    if isinstance(body, dict) and isinstance(body.get("stream"), bool):
        return body["stream"]
    value = request_kwargs.get("stream")
    return value if isinstance(value, bool) else None


def _successful_attempt_outcome(record: dict[str, Any]) -> str:
    if record.get("internal_attempt") == "head_hedge":
        return "hedge_winner"
    if record.get("dispatch_mode") == "fallback":
        return "fallback_winner"
    return "direct_delivery"


def _request_log_record(
    status: str,
    request_kwargs: Optional[dict],
    response_obj: Any = None,
    start_time: Any = None,
    end_time: Any = None,
) -> dict[str, Any]:
    request_kwargs = request_kwargs or {}
    litellm_params = _as_dict(request_kwargs.get("litellm_params"))
    standard = _as_dict(request_kwargs.get("standard_logging_object"))
    model_info = _request_context_module._request_model_info(request_kwargs)
    api_base = _responses_request_module._request_api_base(request_kwargs)
    response_cost = _safe_float(
        _first_not_none(request_kwargs.get("response_cost"), standard.get("response_cost"))
    )
    provider = _first_not_none(
        model_info.get("provider"),
        request_kwargs.get("custom_llm_provider"),
        standard.get("model_provider"),
    )
    upstream_model = _first_not_none(
        litellm_params.get("model"),
        model_info.get("model"),
        standard.get("model"),
        request_kwargs.get("model"),
    )
    api_key_name = _state_module._safe_log_text(model_info.get("api_key_name"), limit=120)
    public_model = _request_public_model(request_kwargs)
    route_key = _state_module._safe_log_text(
        _deployment_route_key_from_request(request_kwargs),
        limit=260,
    )
    deployment_id = _state_module._safe_log_text(
        _deployment_id_from_request(request_kwargs),
        limit=180,
    )
    request_exception = _request_log_exception(request_kwargs, response_obj)
    if route_key or deployment_id:
        routing_state = "selected"
    elif request_exception is not None and _is_local_gateway_auth_rejection_error(
        request_exception
    ):
        # This proxy refused the caller's key before choosing a route.  Left as
        # ``unselected`` the row read 路由前失败/上游异常, which sent the reader to
        # the providers for a failure none of them produced; the caller's key is
        # the one thing that has to change.
        routing_state = "gateway_auth_rejected"
    elif request_exception is not None and _is_no_deployments_available_error(
        request_exception
    ):
        routing_state = "no_available_deployment"
    elif (
        request_exception is not None
        and type(request_exception).__name__ == "ProxyModelNotFoundError"
    ):
        routing_state = "model_not_configured"
    else:
        routing_state = "unselected"
    tools_summary = _trace_module._trace_tools_summary(request_kwargs)
    request_started_at = _request_started_time(request_kwargs)
    request_timestamp = (
        _event_time(end_time)
        or _event_time(start_time)
        or _event_time(request_started_at)
    )
    completion_start_time, ttft_source = _completion_start_time(
        request_kwargs,
        end_time,
    )
    request_id = _trace_request_id(request_kwargs)
    if status == "stuck":
        # A local watchdog may carry the parent turn's ID while timing the
        # sibling. Finish the same row that its pre-call hook published.
        request_id = _pending_request_log_id_from_marker(
            _selected_deployment_marker_from_box()
        ) or request_id

    record: dict[str, Any] = {
        "ts": request_timestamp
        or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "status": status,
        "duration_ms": _duration_ms(start_time, end_time, request_kwargs),
        "time_to_first_token_ms": _time_to_first_token_ms(
            request_kwargs,
            start_time,
            end_time,
            (completion_start_time, ttft_source),
        ),
        "time_to_first_token_source": ttft_source,
        "first_stream_output_at": _event_time(completion_start_time),
        "call_type": _state_module._safe_log_text(request_kwargs.get("call_type"), limit=80),
        # The two wires this turn used: what the client called in on, and what
        # the request actually left on.  The outbound name is the adapted wire
        # (never the route's declared backup protocol), because a ``fallback``
        # route that answers Responses natively still declares a chat surface
        # and a row that copied the declaration would report a call that never
        # happened.
        "client_surface": _request_log_surface(
            _trace_module._trace_client_surface(request_kwargs)
        ),
        # The mode the client chose, stated beside the wire pair: a non-streaming
        # request is the one shape a relay's silent-connection ceiling can kill,
        # and it is also what a client falls back to after a stream fails.  The
        # Log tab draws it as its own column; ``None`` means the body stated
        # nothing.
        "stream": _request_log_streamed(request_kwargs),
        "upstream_surface": _request_log_surface(
            _trace_module._trace_outbound_surface(request_kwargs)
        ),
        "model_group": _state_module._safe_log_text(_responses_execution_module._request_model_group(request_kwargs), limit=160),
        "public_model": _state_module._safe_log_text(public_model, limit=160),
        "deployment_id": deployment_id,
        "route_key": route_key,
        "routing_state": routing_state,
        "deployment_order": _deployment_order_from_request(request_kwargs),
        "provider": _state_module._safe_log_text(provider, limit=120),
        "api_key_name": api_key_name,
        "upstream_model": _state_module._safe_log_text(upstream_model, limit=180),
        "api_base_host": _state_module._safe_log_text(_responses_request_module._api_base_host(api_base), limit=180),
        "request_id": _state_module._safe_log_text(request_id, limit=180),
        # LiteLLM may call the same turn's logging hooks with several rebuilt
        # dictionaries. Keep the per-deployment call id so a late callback can
        # be tied to the attempt that already timed out or was cancelled.
        "attempt_call_id": _state_module._safe_log_text(_litellm_call_id(request_kwargs), limit=180),
        "session": _trace_session_context(request_kwargs),
        "tool_types": tools_summary["types"],
        "tool_names": tools_summary["names"],
        "tool_count": tools_summary["count"],
        "top_level_tool_count": tools_summary["top_level_count"],
        "additional_tools_count": tools_summary["additional_tools_count"],
        "tool_origins": tools_summary["origins"],
        "tool_choice": _state_module._safe_log_text(request_kwargs.get("tool_choice"), limit=120),
        "has_web_search_tool": tools_summary["has_web_search_tool"],
        "has_image_generation_tool": tools_summary["has_image_generation_tool"],
        "has_image_input": _image_inputs_module._request_has_image_input(request_kwargs),
        # LiteLLM's own response cache, not the upstream prompt cache: a hit here
        # means this router answered without calling the provider at all.  The
        # token counts that describe an upstream prompt cache are in `usage`
        # (`cache_read_tokens` / `cache_write_tokens`); a row with
        # `router_response_cache_hit` false says nothing about them.
        "router_response_cache_hit": request_kwargs.get("cache_hit"),
        "response_cost": response_cost,
        "usage": _usage_summary(response_obj, request_kwargs),
        "response_types": _response_type_summary(response_obj),
    }

    if status == "success" and "function" in tools_summary["types"]:
        response_types = record.get("response_types") or []
        if "output_text" in response_types and "function_call" not in response_types:
            duration_ms = record.get("duration_ms")
            first_token_ms = record.get("time_to_first_token_ms")
            if (
                isinstance(duration_ms, int)
                and duration_ms >= _TEXT_ONLY_COMPLETION_MIN_DURATION_MS
                and isinstance(first_token_ms, int)
                and first_token_ms * 5 >= duration_ms * 4
            ):
                _trace_module._route_trace(
                    "responses_completed_text_only_after_buffered_stream",
                    request_id=record.get("request_id"),
                    session=record.get("session"),
                    model_group=record.get("model_group"),
                    public_model=record.get("public_model"),
                    deployment_id=record.get("deployment_id"),
                    route_key=record.get("route_key"),
                    duration_ms=duration_ms,
                    time_to_first_token_ms=first_token_ms,
                    response_types=response_types,
                    tool_types=record.get("tool_types"),
                )

    if status in {"failure", "stuck"}:
        record["error"] = _request_log_error_summary(request_kwargs, response_obj)
    if _streaming_module._is_head_hedge_attempt(request_kwargs):
        record["internal_attempt"] = "head_hedge"
        if parent := _CURRENT_HEAD_HEDGE_ATTEMPT.get():
            record["hedge_parent"] = parent
    elif deployment_id and _is_route_recovery_poll_payload(request_kwargs):
        record["dispatch_mode"] = "recovery"
    elif deployment_id and (
        _responses_request_module._request_excluded_deployment_ids(request_kwargs)
        - {deployment_id}
    ):
        record["dispatch_mode"] = "fallback"
    if status in {"pending", "stream"}:
        if record.get("internal_attempt") == "head_hedge":
            record["attempt_outcome"] = "hedge_in_flight"
        elif record.get("dispatch_mode") == "fallback":
            record["attempt_outcome"] = "fallback_in_flight"
    elif status in {"success", "succeeded"}:
        record["attempt_outcome"] = _successful_attempt_outcome(record)
    if status == "pending":
        started_at = _event_time(request_started_at or start_time)
        if started_at:
            record["started_at"] = started_at
    if status == "stuck":
        stuck: dict[str, Any] = {}
        reason = _state_module._safe_log_text(request_kwargs.get("stuck_reason"), limit=120)
        if reason:
            stuck["reason"] = reason
        timeout = _safe_float(request_kwargs.get("stream_idle_timeout_seconds"))
        if timeout is not None:
            stuck["stream_idle_timeout_seconds"] = timeout
        timeout = _safe_float(request_kwargs.get("stream_start_timeout_seconds"))
        if timeout is not None:
            stuck["stream_start_timeout_seconds"] = timeout
        saw_chunk = request_kwargs.get("stream_saw_chunk")
        if isinstance(saw_chunk, bool):
            stuck["stream_saw_chunk"] = saw_chunk
        buffered_chunks = request_kwargs.get("stream_buffered_chunks")
        if isinstance(buffered_chunks, int):
            stuck["stream_buffered_chunks"] = buffered_chunks
        if stuck:
            record["stuck"] = stuck

    return {key: value for key, value in record.items() if value not in (None, "", [], {})}


def _deployment_route_key(
    *,
    model_group: Any = None,
    provider: Any,
    model: Any,
    api_base: Any = None,
    api_key_name: Any = None,
    order: Any = None,
) -> str:
    parts = []
    public_model = str(model_group or "").strip()
    if public_model:
        parts.append(f"model={public_model}")
    parts.extend([
        f"provider={str(provider or 'unknown-provider').strip() or 'unknown-provider'}",
        f"upstream={str(model or 'unknown-model').strip() or 'unknown-model'}",
    ])
    host = _responses_request_module._api_base_host(str(api_base or "").strip())
    if host:
        parts.append(f"host={host}")
    key_name = str(api_key_name or "").strip()
    if key_name:
        parts.append(f"key={key_name}")
    coerced_order = _coerce_order(order)
    if coerced_order is not None:
        parts.append(f"order={coerced_order}")
    return " / ".join(parts)


def _deployment_route_key_from_deployment(deployment: Any) -> Optional[str]:
    if not isinstance(deployment, dict):
        return None
    model_info = deployment.get("model_info")
    litellm_params = deployment.get("litellm_params")
    if not isinstance(model_info, dict):
        model_info = {}
    if not isinstance(litellm_params, dict):
        litellm_params = {}
    route_key = model_info.get("route_key")
    api_base = litellm_params.get("api_base")
    if not api_base and isinstance(route_key, str) and route_key.strip():
        return route_key
    model_group = _first_not_none(
        deployment.get("model_name"),
        deployment.get("model_group"),
        model_info.get("model_group"),
        model_info.get("model_name"),
    )
    return _deployment_route_key(
        model_group=model_group,
        provider=model_info.get("provider"),
        model=litellm_params.get("model") or model_info.get("model"),
        api_base=api_base,
        api_key_name=model_info.get("api_key_name"),
        order=_responses_request_module._deployment_order(deployment),
    )


def _deployment_cooldown_key(
    *,
    deployment_id: Optional[str],
    route_key: Optional[str],
) -> Optional[str]:
    if isinstance(deployment_id, str) and deployment_id.strip():
        return f"id:{deployment_id.strip()}"
    if isinstance(route_key, str) and route_key.strip():
        return f"route:{route_key.strip()}"
    return None


def _deployment_cooldown_keys(
    *,
    deployment_id: Optional[str],
    route_key: Optional[str],
) -> list[str]:
    if isinstance(deployment_id, str) and deployment_id.strip():
        return [f"id:{deployment_id.strip()}"]
    if isinstance(route_key, str) and route_key.strip():
        return [f"route:{route_key.strip()}"]
    return []


def _deployment_cooldown_key_from_request(request_kwargs: Optional[dict]) -> Optional[str]:
    return _deployment_cooldown_key(
        deployment_id=_deployment_id_from_request(request_kwargs),
        route_key=_deployment_route_key_from_request(request_kwargs),
    )


def _deployment_cooldown_key_from_deployment(deployment: Any) -> Optional[str]:
    return _deployment_cooldown_key(
        deployment_id=_responses_request_module._deployment_id(deployment),
        route_key=_deployment_route_key_from_deployment(deployment),
    )


def _deployment_cooldown_keys_from_request(request_kwargs: Optional[dict]) -> list[str]:
    return _deployment_cooldown_keys(
        deployment_id=_deployment_id_from_request(request_kwargs),
        route_key=_deployment_route_key_from_request(request_kwargs),
    )


def _deployment_cooldown_keys_from_deployment(deployment: Any) -> list[str]:
    return _deployment_cooldown_keys(
        deployment_id=_responses_request_module._deployment_id(deployment),
        route_key=_deployment_route_key_from_deployment(deployment),
    )


def _base_url_cooldown_key(api_base: Any) -> Optional[str]:
    canonical = _api_base_module.canonical_base_url(api_base)
    if not canonical:
        return None
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return f"base:{digest}"


def _deployment_base_url_cooldown_key(deployment: Any) -> Optional[str]:
    if not isinstance(deployment, dict):
        return None
    litellm_params = deployment.get("litellm_params")
    if not isinstance(litellm_params, dict):
        return None
    return _base_url_cooldown_key(litellm_params.get("api_base"))


def _request_base_url_cooldown_key(request_kwargs: Optional[dict]) -> Optional[str]:
    if not isinstance(request_kwargs, dict):
        return None
    candidates: list[Any] = []
    litellm_params = request_kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        candidates.append(litellm_params.get("api_base"))
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, metadata_key
        )
        if isinstance(metadata, dict):
            candidates.append(metadata.get("api_base"))
    remembered_route = _remembered_attempt_route(request_kwargs) or {}
    remembered_params = remembered_route.get("litellm_params")
    if isinstance(remembered_params, dict):
        candidates.append(remembered_params.get("api_base"))
    candidates.append(_responses_request_module._request_api_base(request_kwargs))
    for candidate in candidates:
        key = _base_url_cooldown_key(candidate)
        if key:
            return key
    return None


def _deployment_cooldown_filter_keys(deployment: Any) -> list[str]:
    keys = _deployment_cooldown_keys_from_deployment(deployment)
    base_key = _deployment_base_url_cooldown_key(deployment)
    if base_key and base_key not in keys:
        keys.append(base_key)
    return keys


def _trace_deployment(value: Any, *, surface: str = "") -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    model_info = value.get("model_info")
    litellm_params = value.get("litellm_params")
    if not isinstance(model_info, dict):
        model_info = {}
    if not isinstance(litellm_params, dict):
        litellm_params = {}
    order = _coerce_order(litellm_params.get("order"))
    if order is None:
        order = _coerce_order(model_info.get("order"))
    model = litellm_params.get("model")
    api_key_name = model_info.get("api_key_name")
    dispatched_surface = _normalized_request_surface(surface)
    return {
        "id": model_info.get("id"),
        "token": model_info.get("id"),
        "provider": model_info.get("provider"),
        "api_key_name": api_key_name,
        "order": order,
        "model": model,
        "api_base": litellm_params.get("api_base"),
        "route_key": _deployment_route_key_from_deployment(value),
        "supports_responses_image_generation_tool": model_info.get(
            "supports_responses_image_generation_tool"
        ),
        "upstream_url_surface": model_info.get(_UPSTREAM_URL_SURFACE_KEY),
        "upstream_protocol_mode": model_info.get(_UPSTREAM_PROTOCOL_MODE_KEY, _UPSTREAM_PROTOCOL_MODE_FALLBACK),
        "supports_responses_image_input": model_info.get(_RESPONSES_IMAGE_INPUT_SUPPORT_KEY),
        "supports_responses_hosted_tools": model_info.get(
            _SUPPORTS_RESPONSES_HOSTED_TOOLS_KEY
        ),
        "supports_responses_client_tools": model_info.get(
            _SUPPORTS_RESPONSES_CLIENT_TOOLS_KEY
        ),
        "supports_responses_web_search": model_info.get(_SUPPORTS_RESPONSES_WEB_SEARCH_KEY),
        "supports_web_search": model_info.get(_SUPPORTS_WEB_SEARCH_KEY),
        "supports_vision": model_info.get("supports_vision"),
        # The wire this attempt is actually dispatched on.  It is stated by the
        # caller that adapted the request (selection or success), and is
        # deliberately separate from ``upstream_url_surface``: that field is the
        # route's configured backup protocol, and a ``fallback`` route that
        # answers /v1/responses natively still declares ``openai/chat``.  Using
        # the declaration as the wire told the trace a request had gone out as a
        # chat call when the upstream had served Responses.
        **({"surface": dispatched_surface} if dispatched_surface else {}),
    }


def _trace_deployments(deployments: Any) -> list[dict[str, Any]]:
    """Describe candidate routes; none of them has been dispatched yet.

    No ``surface`` is stated here on purpose: this list is the pool the router
    is choosing from, so claiming a wire for any entry would report a decision
    that has not been made.
    """

    if not isinstance(deployments, list):
        return []
    return [_trace_deployment(deployment) for deployment in deployments]


def _normalized_deployment_surface(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip().lower()
    return text if text in {
        _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES,
        _UPSTREAM_URL_SURFACE_OPENAI_CHAT,
        _UPSTREAM_URL_SURFACE_ANTHROPIC,
    } else ""


def _normalized_request_surface(value: Any) -> str:
    return _normalized_deployment_surface(value)


def _request_current_upstream_surface(request_kwargs: Optional[dict]) -> str:
    if not isinstance(request_kwargs, dict):
        return ""
    surface = _normalized_request_surface(
        request_kwargs.get(_CURRENT_UPSTREAM_URL_SURFACE_KEY)
    )
    if surface:
        return surface
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, metadata_key
        )
        if not isinstance(metadata, dict):
            continue
        surface = _normalized_request_surface(
            metadata.get(_CURRENT_UPSTREAM_URL_SURFACE_KEY)
        )
        if surface:
            return surface
    return ""


def _request_proxy_request_values(request_kwargs: Optional[dict]) -> list[str]:
    if not isinstance(request_kwargs, dict):
        return []
    values: list[str] = []
    containers: list[Any] = [request_kwargs]
    for key in ("litellm_params", "litellm_metadata", "metadata"):
        container = request_kwargs.get(key)
        if isinstance(container, dict):
            containers.append(container)
    for container in containers:
        proxy_request = container.get("proxy_server_request") if isinstance(container, dict) else None
        if isinstance(proxy_request, dict):
            candidates = [
                proxy_request.get(key)
                for key in ("url", "path", "route", "endpoint", "method")
            ]
        else:
            candidates = [
                getattr(proxy_request, key, None)
                for key in ("url", "path", "route", "endpoint", "method")
            ]
        for value in candidates:
            if isinstance(value, str) and value.strip() and value.strip() not in values:
                values.append(value.strip())
    return values


def _request_client_surface(request_kwargs: Optional[dict]) -> str:
    """Return the protocol used by the client-facing request, if known."""

    if not isinstance(request_kwargs, dict):
        return ""
    for value in _request_proxy_request_values(request_kwargs):
        lowered = value.lower()
        if "/v1/messages" in lowered:
            return _UPSTREAM_URL_SURFACE_ANTHROPIC
        if "/v1/responses" in lowered:
            return _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES
        if "/v1/chat/completions" in lowered or "/v1/completions" in lowered:
            return _UPSTREAM_URL_SURFACE_OPENAI_CHAT
    call_type = str(request_kwargs.get("call_type") or "").strip().lower()
    if call_type in {"messages", "amessages", "anthropic", "anthropic_messages"}:
        return _UPSTREAM_URL_SURFACE_ANTHROPIC
    if call_type in {"responses", "aresponses", "response"}:
        return _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES
    if call_type in {"completion", "acompletion", "chat_completion", "achat_completion"}:
        return _UPSTREAM_URL_SURFACE_OPENAI_CHAT
    if _responses_request_module._request_is_responses_api(request_kwargs):
        return _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES
    if request_kwargs.get("messages") is not None:
        return _UPSTREAM_URL_SURFACE_OPENAI_CHAT
    if request_kwargs.get("input") is not None:
        return _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES
    return ""


def _request_attempted_upstream_surfaces(request_kwargs: Optional[dict]) -> list[str]:
    if not isinstance(request_kwargs, dict):
        return []
    raw_values: Any = request_kwargs.get(_ATTEMPTED_UPSTREAM_URL_SURFACES_KEY)
    if raw_values is None:
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, "litellm_metadata"
        ) or {}
        raw_values = metadata.get(_ATTEMPTED_UPSTREAM_URL_SURFACES_KEY)
    if not isinstance(raw_values, list):
        return []
    surfaces: list[str] = []
    for value in raw_values:
        surface = _normalized_request_surface(value)
        if surface and surface not in surfaces:
            surfaces.append(surface)
    return surfaces


def _request_surface_deployment_id(request_kwargs: Optional[dict]) -> Optional[str]:
    if not isinstance(request_kwargs, dict):
        return None
    value = request_kwargs.get(_UPSTREAM_URL_SURFACE_DEPLOYMENT_ID_KEY)
    if not isinstance(value, str) or not value.strip():
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, "litellm_metadata"
        ) or {}
        value = metadata.get(_UPSTREAM_URL_SURFACE_DEPLOYMENT_ID_KEY)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _set_request_surface_state(
    request_kwargs: dict,
    *,
    surface: str,
    attempted_surfaces: Optional[list[str]] = None,
    deployment_id: Optional[str] = None,
    target_deployment_id: Optional[str] = None,
) -> None:
    surface = _normalized_request_surface(surface)
    if not surface:
        return
    previous_deployment_id = _request_surface_deployment_id(request_kwargs)
    if (
        previous_deployment_id
        and isinstance(deployment_id, str)
        and deployment_id.strip()
        and deployment_id.strip() != previous_deployment_id
    ):
        _clear_protocol_fallback_request_state(request_kwargs)
    request_kwargs[_CURRENT_UPSTREAM_URL_SURFACE_KEY] = surface
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    updated_metadata = metadata.copy()
    updated_metadata[_CURRENT_UPSTREAM_URL_SURFACE_KEY] = surface
    if isinstance(deployment_id, str) and deployment_id.strip():
        deployment_id = deployment_id.strip()
        request_kwargs[_UPSTREAM_URL_SURFACE_DEPLOYMENT_ID_KEY] = deployment_id
        updated_metadata[_UPSTREAM_URL_SURFACE_DEPLOYMENT_ID_KEY] = deployment_id
    if attempted_surfaces is not None:
        normalized_attempts: list[str] = []
        for value in attempted_surfaces:
            normalized = _normalized_request_surface(value)
            if normalized and normalized not in normalized_attempts:
                normalized_attempts.append(normalized)
        request_kwargs[_ATTEMPTED_UPSTREAM_URL_SURFACES_KEY] = normalized_attempts
        updated_metadata[_ATTEMPTED_UPSTREAM_URL_SURFACES_KEY] = normalized_attempts
    if isinstance(target_deployment_id, str) and target_deployment_id.strip():
        target_deployment_id = target_deployment_id.strip()
        request_kwargs[_SURFACE_TARGET_DEPLOYMENT_ID_KEY] = target_deployment_id
        updated_metadata[_SURFACE_TARGET_DEPLOYMENT_ID_KEY] = target_deployment_id
    else:
        request_kwargs.pop(_SURFACE_TARGET_DEPLOYMENT_ID_KEY, None)
        updated_metadata.pop(_SURFACE_TARGET_DEPLOYMENT_ID_KEY, None)
    request_kwargs["litellm_metadata"] = updated_metadata


def _request_surface_target_deployment_id(
    request_kwargs: Optional[dict],
) -> Optional[str]:
    if not isinstance(request_kwargs, dict):
        return None
    value = request_kwargs.get(_SURFACE_TARGET_DEPLOYMENT_ID_KEY)
    if not isinstance(value, str) or not value.strip():
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, "litellm_metadata"
        ) or {}
        value = metadata.get(_SURFACE_TARGET_DEPLOYMENT_ID_KEY)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _clear_request_surface_target(request_kwargs: Optional[dict]) -> None:
    if not isinstance(request_kwargs, dict):
        return
    request_kwargs.pop(_SURFACE_TARGET_DEPLOYMENT_ID_KEY, None)
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    )
    if isinstance(metadata, dict) and _SURFACE_TARGET_DEPLOYMENT_ID_KEY in metadata:
        updated_metadata = metadata.copy()
        updated_metadata.pop(_SURFACE_TARGET_DEPLOYMENT_ID_KEY, None)
        request_kwargs["litellm_metadata"] = updated_metadata


def _deployment_surface(deployment: Any) -> str:
    if not isinstance(deployment, dict):
        return ""
    model_info = deployment.get("model_info")
    if not isinstance(model_info, dict):
        return ""
    return _normalized_deployment_surface(model_info.get(_UPSTREAM_URL_SURFACE_KEY))


def _deployment_protocol_mode(deployment: Any) -> str:
    if not isinstance(deployment, dict):
        return _UPSTREAM_PROTOCOL_MODE_FALLBACK
    model_info = deployment.get("model_info")
    if not isinstance(model_info, dict):
        return _UPSTREAM_PROTOCOL_MODE_FALLBACK
    value = str(model_info.get(_UPSTREAM_PROTOCOL_MODE_KEY, _UPSTREAM_PROTOCOL_MODE_FALLBACK)).strip().lower()
    return value if value in {_UPSTREAM_PROTOCOL_MODE_FALLBACK, _UPSTREAM_PROTOCOL_MODE_FIXED} else _UPSTREAM_PROTOCOL_MODE_FALLBACK


def _model_concurrency_limit() -> int:
    """How many requests one route may serve at once when it states no cap."""

    return _concurrency_module.model_concurrency_limit()


def _model_concurrency_cap(deployment: Any) -> int:
    """The cap one deployment serves under: its own, else the global default.

    The number is read from the route's ``model_info``, so it travels with the
    deployment the Router already holds.  ``None`` on the route is the only
    value that inherits, so a route that states ``0`` stays explicitly
    unlimited even when the default is set.

    The *count* it is compared against is the one every worker shares
    (``proxy.concurrency``): LiteLLM's own per-deployment
    ``max_parallel_requests`` semaphore is per process — ``local_only`` in its
    client cache — so sixteen workers each counting their own requests let a
    route capped at 8 serve 128 at once.
    """

    return _concurrency_module.model_concurrency_cap(deployment)


def _ensure_attempt_lease_id(request_kwargs: Optional[dict]) -> Optional[str]:
    """Stamp the one identifier every hop of this turn shares.

    ``litellm_trace_id`` already serves, but it is LiteLLM's own and a path that
    does not fill it (a ``specific_deployment`` call, an adapter entry point)
    would leave the turn uncounted -- a cap that silently does not apply.  This
    marker is written once, before any deployment is selected, so the count
    covers every routed request and no route can be missed.

    It lives in ``litellm_metadata`` rather than at the top level, and that
    placement is what makes the marker usable at all:

    * A top-level key is forwarded to the provider.  LiteLLM passes unknown
      keyword arguments straight through to the upstream body, so a top-level
      marker reaches the provider as a stray field of this proxy's invention.
    * A top-level key never comes back.  The success callback sees the logging
      layer's ``model_call_details``, which is built from a fixed set of keys;
      anything else at the top level is dropped.  The slot that callback is
      supposed to release would then outlive every request it counted.

    ``litellm_metadata`` is LiteLLM's own internal bucket: it is not sent
    upstream, and it does survive into the callback, so the claim and the
    release read the same identifier.
    """

    if not isinstance(request_kwargs, dict):
        return None
    existing = _attempt_lease_id(request_kwargs)
    if existing:
        return existing
    # Prefer an identifier LiteLLM already puts on both copies of the request.
    # A marker of this proxy's own making is stripped from some of them, and then
    # the claim and the release each compute a different name for one turn's
    # slot -- measured live 2026-11-04: every release named an id no lease in the
    # file carried, so every turn leaked the slot it had just claimed.
    lease_id = _litellm_request_identifier(request_kwargs) or os.urandom(8).hex()
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    )
    if metadata is None:
        metadata = {}
    else:
        metadata = metadata.copy()
    metadata[_ATTEMPT_LEASE_ID_KEY] = lease_id
    request_kwargs["litellm_metadata"] = metadata
    # The success callback hands back the logging layer's copy, which nests the
    # metadata under ``litellm_params``; a marker that only exists at the top
    # level never comes back, so the slot it names is never released.
    litellm_params = request_kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        nested = litellm_params.get("litellm_metadata")
        nested = dict(nested) if isinstance(nested, dict) else {}
        nested[_ATTEMPT_LEASE_ID_KEY] = lease_id
        litellm_params["litellm_metadata"] = nested
    return lease_id


def _litellm_request_identifier(request_kwargs: Optional[dict]) -> Optional[str]:
    """The identifier LiteLLM itself gives this call, if it already has one."""

    if not isinstance(request_kwargs, dict):
        return None
    containers = [request_kwargs]
    for key in ("litellm_params", "litellm_metadata", "metadata"):
        nested = request_kwargs.get(key)
        if isinstance(nested, dict):
            containers.append(nested)
            for inner in ("litellm_metadata", "metadata"):
                deeper = nested.get(inner)
                if isinstance(deeper, dict):
                    containers.append(deeper)
    for key in ("litellm_trace_id", "litellm_call_id"):
        for container in containers:
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _litellm_call_id(request_kwargs: Optional[dict]) -> Optional[str]:
    """The identifier LiteLLM gives one deployment call, not the turn.

    ``_litellm_request_identifier`` prefers ``litellm_trace_id``, which is the
    turn: a fallback and the attempt that failed share it.  A retry allocates a
    new ``litellm_call_id``, so that is the field that can tell the two success
    callbacks apart.
    """

    if not isinstance(request_kwargs, dict):
        return None
    containers = [request_kwargs]
    for key in ("litellm_params", "litellm_metadata", "metadata"):
        nested = request_kwargs.get(key)
        if isinstance(nested, dict):
            containers.append(nested)
            for inner in ("litellm_metadata", "metadata"):
                deeper = nested.get(inner)
                if isinstance(deeper, dict):
                    containers.append(deeper)
    for container in containers:
        value = container.get("litellm_call_id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _attempt_lease_id(request_kwargs: Optional[dict]) -> Optional[str]:
    """The one identifier that names this turn, shared by every hop of it.

    The lease belongs to the *turn* and the deployment, not to the attempt: a
    fallback re-sends the same turn to a different route, and its own slot is
    the one it takes.  Keying by the turn is what keeps one turn from counting
    twice, and what lets a hop that fails in a way this proxy did not observe
    be released by the next hop's own claim.

    The location the marker is found in is deliberately *not* part of the
    identifier: a request that reaches the claim with the marker at the top
    level and the release through a metadata copy still has to compute one key,
    or the slot would be released under a name nothing holds.

    The identifier is looked up key-first, across every container.  A request
    that reaches this proxy plain carries ``litellm_trace_id`` at the top level,
    while the marker it was stamped with comes back nested under
    ``litellm_params``; searching one container at a time would return the trace
    id on the way in and the lease on the way out, which is two different
    identifiers for one turn and a slot that is never given back.
    """

    if not isinstance(request_kwargs, dict):
        return None
    containers = [
        request_kwargs,
        _request_context_module._request_metadata_dict(request_kwargs, "litellm_metadata"),
        _request_context_module._request_metadata_dict(request_kwargs, "metadata"),
    ]
    litellm_params = request_kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        # What a success callback hands back is the logging layer's copy of the
        # request, and it nests the metadata under ``litellm_params``.
        for key in ("litellm_metadata", "metadata"):
            nested = litellm_params.get(key)
            if isinstance(nested, dict):
                containers.append(nested)
    for key in _REQUEST_TURN_IDENTIFIER_KEYS:
        for container in containers:
            if not isinstance(container, dict):
                continue
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _lease_identifier_candidates(request_kwargs: Optional[dict]) -> list[str]:
    """Every name this turn's slot could be known by, in the copy at hand.

    The request reaches this proxy in several copies -- the pre-call dict, the
    deployment kwargs, and the logging layer's copy the callbacks receive -- and
    each drops different fields. A claim that registered its slot under one name
    and a release that looked for another leaked the slot, which is exactly what
    the traces showed. So both sides work with the whole set: the claim registers
    under all of them and the release collects by all of them, and one shared name
    is enough for the slot to come back.
    """

    if not isinstance(request_kwargs, dict):
        return []
    names: list[str] = []
    for name in (
        _attempt_lease_id(request_kwargs),
        _litellm_request_identifier(request_kwargs),
        _trace_request_id(request_kwargs),
    ):
        if isinstance(name, str) and name.strip() and name.strip() not in names:
            names.append(name.strip())
    return names


# Which route this turn's *current* attempt was sent to, keyed by the turn's
# own request identifiers.  A failure that arrives without one can still name
# the route it cut: LiteLLM's own mid-stream failover rebuilds the request from
# a peer entry, and the rebuilt dict carries neither ``model_info`` nor the
# selected-deployment marker, so live 2026-11-19 15:38 the gateway logged
# ``deployment_failover_marked`` with no deployment id at all, declined the
# cooldown for "no route identity on the request", and the next reconnect went
# straight back to the route that had just answered HTTP 500.
_ATTEMPT_ROUTE_REQUESTS: dict[str, tuple[float, dict[str, Any]]] = {}
_ATTEMPT_ROUTE_REQUESTS_LOCK = threading.Lock()
_ATTEMPT_ROUTE_REQUEST_LIMIT = 4096


# Routes this turn has already asked and been refused by, keyed by the same
# turn identifiers.  A refusal is this turn's own fact, not the walk's: the
# head hedge reads it so its "sibling" is a route the turn has not asked yet.
# Live 2026-12-03 02:04 one 1.18 MB chat turn was refused by the order-0 relay,
# moved to the order-1 relay, and then hedged back onto the order-0 relay -- the
# same prefill a second time, while two routes this turn had never asked were
# left untouched.  Nothing has to remember the refusal for a *later* turn (the
# same bytes still fit a different history), so the ledger answers only for the
# turn it was written for.
_REFUSED_ROUTE_REQUESTS: dict[str, tuple[float, frozenset[str]]] = {}
_REFUSED_ROUTE_REQUESTS_LOCK = threading.Lock()
_REFUSED_ROUTE_REQUEST_LIMIT = 4096


def _remember_refused_deployment(
    request_kwargs: Optional[dict],
    deployment_id: Optional[str],
) -> None:
    """Record that this turn's attempt on ``deployment_id`` was refused."""

    if not isinstance(request_kwargs, dict):
        return
    if not isinstance(deployment_id, str) or not deployment_id.strip():
        return
    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return
    refused = deployment_id.strip()
    now = time.time()
    with _REFUSED_ROUTE_REQUESTS_LOCK:
        for name, (marked_at, _ids) in list(_REFUSED_ROUTE_REQUESTS.items()):
            if now - marked_at > _TERMINAL_FAILURE_REQUEST_TTL_SECONDS:
                _REFUSED_ROUTE_REQUESTS.pop(name, None)
        if len(_REFUSED_ROUTE_REQUESTS) > _REFUSED_ROUTE_REQUEST_LIMIT:
            oldest = sorted(
                _REFUSED_ROUTE_REQUESTS.items(), key=lambda item: item[1][0]
            )
            for name, _entry in oldest[
                : len(_REFUSED_ROUTE_REQUESTS) - _REFUSED_ROUTE_REQUEST_LIMIT
            ]:
                _REFUSED_ROUTE_REQUESTS.pop(name, None)
        for name in names:
            entry = _REFUSED_ROUTE_REQUESTS.get(name)
            known = entry[1] if entry is not None else frozenset()
            _REFUSED_ROUTE_REQUESTS[name] = (now, known | {refused})


def _refused_deployments_for_request(
    request_kwargs: Optional[dict],
) -> set[str]:
    """The routes this turn has already been refused by."""

    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return set()
    refused: set[str] = set()
    now = time.time()
    with _REFUSED_ROUTE_REQUESTS_LOCK:
        for name in names:
            entry = _REFUSED_ROUTE_REQUESTS.get(name)
            if entry is None:
                continue
            marked_at, ids = entry
            if now - marked_at > _TERMINAL_FAILURE_REQUEST_TTL_SECONDS:
                _REFUSED_ROUTE_REQUESTS.pop(name, None)
                continue
            refused.update(ids)
    return refused


def _remember_attempt_route(
    request_kwargs: Optional[dict],
    marker: Any,
) -> None:
    """Record the route this attempt was dispatched to, for failures that lose it."""

    if not isinstance(request_kwargs, dict) or not isinstance(marker, dict):
        return
    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return
    model_info = marker.get("model_info")
    deployment_id = model_info.get("id") if isinstance(model_info, dict) else None
    if not isinstance(deployment_id, str) or not deployment_id.strip():
        return
    order = model_info.get("order") if isinstance(model_info, dict) else None
    if order is None:
        litellm_params = marker.get("litellm_params")
        if isinstance(litellm_params, dict):
            order = litellm_params.get("order")
    route = {
        "deployment_id": deployment_id.strip(),
        "route_key": (
            model_info.get("route_key") if isinstance(model_info, dict) else None
        ),
        "order": order,
        "surface": marker.get(_CURRENT_UPSTREAM_URL_SURFACE_KEY),
        "litellm_params": marker.get("litellm_params"),
    }
    now = time.time()
    with _ATTEMPT_ROUTE_REQUESTS_LOCK:
        for name, (marked_at, _route) in list(_ATTEMPT_ROUTE_REQUESTS.items()):
            if now - marked_at > _TERMINAL_FAILURE_REQUEST_TTL_SECONDS:
                _ATTEMPT_ROUTE_REQUESTS.pop(name, None)
        if len(_ATTEMPT_ROUTE_REQUESTS) > _ATTEMPT_ROUTE_REQUEST_LIMIT:
            oldest = sorted(
                _ATTEMPT_ROUTE_REQUESTS.items(), key=lambda item: item[1][0]
            )
            for name, _entry in oldest[
                : len(_ATTEMPT_ROUTE_REQUESTS) - _ATTEMPT_ROUTE_REQUEST_LIMIT
            ]:
                _ATTEMPT_ROUTE_REQUESTS.pop(name, None)
        for name in names:
            _ATTEMPT_ROUTE_REQUESTS[name] = (now, route)


def _remembered_attempt_route(request_kwargs: Optional[dict]) -> Optional[dict]:
    """The route last dispatched for this turn, when the request cannot say."""

    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return None
    with _ATTEMPT_ROUTE_REQUESTS_LOCK:
        for name in names:
            entry = _ATTEMPT_ROUTE_REQUESTS.get(name)
            if entry is None:
                continue
            marked_at, route = entry
            if time.time() - marked_at > _TERMINAL_FAILURE_REQUEST_TTL_SECONDS:
                _ATTEMPT_ROUTE_REQUESTS.pop(name, None)
                continue
            return dict(route)
    return None


# A turn's client-visible outcome has to reach LiteLLM's success callback, and
# the request is a different dict there than the one the stream was wrapped
# with: a flag set on one copy is simply absent from the other.  Live
# 2026-11-19 09:18 the gateway logged ``deployment_success`` 0.4 s after it had
# logged this attempt's terminal failure, and cleared the cooldown the failure
# had just set, so the client's retry went straight back to the route that cut
# the turn.  The verdict is therefore kept where both copies can name it: keyed
# by the turn's own request identifiers, the same names the concurrency lease
# uses, and consumed by whichever callback logs the outcome.
_TERMINAL_FAILURE_REQUESTS: dict[str, tuple[float, BaseException]] = {}
_TERMINAL_FAILURE_REQUESTS_LOCK = threading.Lock()
#: The LiteLLM call id of the attempt that failed.  A retry -- on the same
#: deployment or a sibling -- is a new call, so its success callback can be told
#: apart from the failed attempt's callback even though both share the turn's
#: request ids.
_FAILED_ATTEMPT_CALL_ID_ATTR = "_young_router_failed_attempt_call_id"
_TERMINAL_FAILURE_REQUEST_TTL_SECONDS = 6 * 60 * 60.0
_TERMINAL_FAILURE_REQUEST_LIMIT = 4096


def _prune_terminal_failure_requests(now: float) -> None:
    expired = [
        name
        for name, (marked_at, _failure) in _TERMINAL_FAILURE_REQUESTS.items()
        if now - marked_at > _TERMINAL_FAILURE_REQUEST_TTL_SECONDS
    ]
    for name in expired:
        _TERMINAL_FAILURE_REQUESTS.pop(name, None)
    # A callback that never came must not grow this without bound; the oldest
    # entries are the ones no live turn can still be waiting on.
    if len(_TERMINAL_FAILURE_REQUESTS) > _TERMINAL_FAILURE_REQUEST_LIMIT:
        oldest = sorted(
            _TERMINAL_FAILURE_REQUESTS.items(), key=lambda item: item[1][0]
        )
        for name, _entry in oldest[: len(_TERMINAL_FAILURE_REQUESTS) - _TERMINAL_FAILURE_REQUEST_LIMIT]:
            _TERMINAL_FAILURE_REQUESTS.pop(name, None)


# A thread that a route refused as too large keeps being refused, because the
# client replays the same history on every turn: live 2026-11-19 the Codex
# thread grew to 4,123 items (620 of them reasoning), the relay ended a turn
# with ``response.incomplete`` ``max_messages``, and the retry the client was
# told to send carried the identical body -- the inline retry cannot help a
# turn that had already shown text, so the reconnect hit the same cap.  The
# refusal is therefore remembered against the *thread*, and the next turn's
# replay is shortened before it is dispatched.  Each further refusal walks one
# step down ``_REPLAY_TOO_LARGE_SHORTENING_LADDER`` below, so the history
# converges on something the route accepts instead of failing once per turn.
_REPLAY_TOO_LARGE_SESSIONS: dict[str, tuple[float, int]] = {}
# The ladder a refused thread walks down, one refusal per turn.  Reasoning
# items are the first thing to go because they are what the client re-synthesises
# (620 of them in the live thread), but they are not enough on their own: that
# same replay carried ~3,350 function-call items, so the later stages cut whole
# old turns.  Nothing is applied until a route has actually refused.
_REPLAY_TOO_LARGE_SHORTENING_LADDER: tuple[tuple[int, Optional[int]], ...] = (
    (_REPLAY_REASONING_ELISION_KEEP_DEFAULT, None),
    (0, 2000),
    (0, 1200),
    (0, 700),
)
_REPLAY_TOO_LARGE_SESSIONS_LOCK = threading.Lock()
_REPLAY_TOO_LARGE_SESSION_TTL_SECONDS = 2 * 60 * 60.0
_REPLAY_TOO_LARGE_SESSION_LIMIT = 2048
_REPLAY_SHORTENING_STATE_KEY = "sessions"
# A mark says one thing: a route refused this thread's *replay* as too large.
# Entries written before that was the only thing a mark meant are not evidence
# -- a cap on the items a response generated used to land here too, and keeping
# those would shorten threads no route ever refused -- so an entry without this
# version reads as absent and the next write prunes it.
_REPLAY_SHORTENING_ENTRY_VERSION = 2


def _replay_session_key(request_kwargs: Optional[dict]) -> Optional[str]:
    """This turn's thread, as the client names it, plus its public model group."""

    session = _trace_session_context(request_kwargs or {})
    session_id = session.get("id")
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    # ``model`` alone is the route's upstream name in the deployment pre-call
    # hook (``openai/gpt-6.2-astra``) and the public group while the answer
    # streams (``gpt-6.2-astra``); one thread must not be two keys.
    model_group = _request_public_model(request_kwargs)
    return f"{session_id.strip()}|{model_group or ''}"


def _clean_replay_shortening_entry(
    entry: Any,
    now: float,
) -> Optional[tuple[float, int]]:
    if not isinstance(entry, dict):
        return None
    if entry.get("version") != _REPLAY_SHORTENING_ENTRY_VERSION:
        return None
    try:
        marked_at = float(entry.get("marked_at") or 0.0)
        stage = int(entry.get("stage"))
    except (TypeError, ValueError):
        return None
    if marked_at <= 0 or now - marked_at > _REPLAY_TOO_LARGE_SESSION_TTL_SECONDS:
        return None
    return marked_at, max(
        0, min(stage, len(_REPLAY_TOO_LARGE_SHORTENING_LADDER) - 1)
    )


def _shared_replay_shortening(
    key: str,
    now: float,
) -> Optional[tuple[float, int]]:
    """Read the mark another worker may have written.

    The registry is per process and the proxy runs sixteen workers; the client's
    reconnect after a refusal is a new request and usually a different worker.
    A mark that never leaves the worker that saw the refusal is not remembered
    at all, which is what kept this ladder from ever running on the gateway.
    """

    path = _state_module._replay_shortening_file_path()
    if not path:
        return None

    def lookup(payload: Any) -> Optional[tuple[float, int]]:
        entries = (
            payload.get(_REPLAY_SHORTENING_STATE_KEY)
            if isinstance(payload, dict)
            else None
        )
        if not isinstance(entries, dict):
            return None
        return _clean_replay_shortening_entry(entries.get(key), now)

    try:
        return _state_module._locked_json_state_update(
            path,
            lookup,
            read_only=True,
        )
    except Exception:
        # A store that cannot answer reads like one with nothing to say: the
        # request still asks the route, and the next refusal can try again.
        return None


def _publish_replay_shortening(
    key: str,
    marked_at: float,
    stage: int,
) -> None:
    path = _state_module._replay_shortening_file_path()
    if not path:
        return
    now = time.time()

    def update(payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        entries = payload.get(_REPLAY_SHORTENING_STATE_KEY)
        if not isinstance(entries, dict):
            entries = {}
            payload[_REPLAY_SHORTENING_STATE_KEY] = entries
        for name, entry in list(entries.items()):
            if _clean_replay_shortening_entry(entry, now) is None:
                entries.pop(name, None)
        entries[key] = {
            "marked_at": marked_at,
            "stage": stage,
            "version": _REPLAY_SHORTENING_ENTRY_VERSION,
        }

    try:
        _state_module._locked_json_state_update(path, update)
    except Exception:
        # Remembering this thread is best-effort: the refusal has already been
        # answered, and a store that could not commit must not hide it.
        pass


def _remember_replay_too_large(request_kwargs: Optional[dict]) -> None:
    """Remember that this thread's replay was refused as too large.

    Called where the refusal is *known* -- the terminal event that names an item
    cap, whether or not this turn can still retry -- so the client's own next
    turn is the one that gets the shorter history.
    """

    key = _replay_session_key(request_kwargs)
    if key is None:
        return
    now = time.time()
    with _REPLAY_TOO_LARGE_SESSIONS_LOCK:
        for name, (marked_at, _keep) in list(_REPLAY_TOO_LARGE_SESSIONS.items()):
            if now - marked_at > _REPLAY_TOO_LARGE_SESSION_TTL_SECONDS:
                _REPLAY_TOO_LARGE_SESSIONS.pop(name, None)
        previous_stage = _REPLAY_TOO_LARGE_SESSIONS.get(key, (now, -1))[1]
        stage = min(previous_stage + 1, len(_REPLAY_TOO_LARGE_SHORTENING_LADDER) - 1)
        _REPLAY_TOO_LARGE_SESSIONS[key] = (now, stage)
        if len(_REPLAY_TOO_LARGE_SESSIONS) > _REPLAY_TOO_LARGE_SESSION_LIMIT:
            oldest = sorted(
                _REPLAY_TOO_LARGE_SESSIONS.items(), key=lambda item: item[1][0]
            )
            for name, _entry in oldest[
                : len(_REPLAY_TOO_LARGE_SESSIONS)
                - _REPLAY_TOO_LARGE_SESSION_LIMIT
            ]:
                _REPLAY_TOO_LARGE_SESSIONS.pop(name, None)
    _publish_replay_shortening(key, now, stage)

def _forget_replay_too_large(request_kwargs: Optional[dict]) -> None:
    """Drop this thread's replay-shortening mark after a turn that succeeded.

    A stage is only evidence about the request that earned it: once the thread
    has answered with the shorter history, the next turn must try the full one
    again.  Leaving the mark in place is what kept a thread at the last stage
    forever -- every later request was cut to 700 items with no reasoning left,
    so the model re-derived work it had already done (live 2026-11-20, thread
    ``01a1ee60``: 8,183 items became 449, ``kept_reasoning: 0``, on every turn
    for hours).
    """

    key = _replay_session_key(request_kwargs)
    if key is None:
        return
    with _REPLAY_TOO_LARGE_SESSIONS_LOCK:
        _REPLAY_TOO_LARGE_SESSIONS.pop(key, None)
    path = _state_module._replay_shortening_file_path()
    if not path:
        return

    def update(payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        entries = payload.get(_REPLAY_SHORTENING_STATE_KEY)
        if isinstance(entries, dict):
            entries.pop(key, None)

    try:
        _state_module._locked_json_state_update(path, update)
    except Exception:
        pass


def _session_replay_shortening(
    request_kwargs: Optional[dict],
) -> Optional[tuple[int, Optional[int]]]:
    """How much of this thread's replay to keep: (reasoning items, total cap).

    ``None`` means the thread has not been refused, so nothing is removed.
    """

    key = _replay_session_key(request_kwargs)
    if key is None:
        return None
    now = time.time()
    with _REPLAY_TOO_LARGE_SESSIONS_LOCK:
        entry = _REPLAY_TOO_LARGE_SESSIONS.get(key)
        if entry is not None:
            marked_at, stage = entry
            if now - marked_at > _REPLAY_TOO_LARGE_SESSION_TTL_SECONDS:
                _REPLAY_TOO_LARGE_SESSIONS.pop(key, None)
                entry = None
    if entry is None:
        entry = _shared_replay_shortening(key, now)
        if entry is None:
            return None
        with _REPLAY_TOO_LARGE_SESSIONS_LOCK:
            _REPLAY_TOO_LARGE_SESSIONS[key] = entry
    _marked_at, stage = entry
    stage = max(0, min(int(stage), len(_REPLAY_TOO_LARGE_SHORTENING_LADDER) - 1))
    return _REPLAY_TOO_LARGE_SHORTENING_LADDER[stage]


# One turn may elide its replay's old reasoning only once, and the turn is
# represented by several dict copies (the fallback round rebuilds the payload
# from the original body), so the flag has to live where the id does -- the same
# reason the terminal verdict above is kept here.
_REASONING_ELIDED_REQUESTS: dict[str, float] = {}
_REASONING_ELIDED_REQUESTS_LOCK = threading.Lock()


def _request_replay_reasoning_elided(request_kwargs: Optional[dict]) -> bool:
    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return False
    now = time.time()
    with _REASONING_ELIDED_REQUESTS_LOCK:
        for name, marked_at in list(_REASONING_ELIDED_REQUESTS.items()):
            if now - marked_at > _TERMINAL_FAILURE_REQUEST_TTL_SECONDS:
                _REASONING_ELIDED_REQUESTS.pop(name, None)
        return any(name in _REASONING_ELIDED_REQUESTS for name in names)


def _mark_request_replay_reasoning_elided(request_kwargs: Optional[dict]) -> None:
    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return
    now = time.time()
    with _REASONING_ELIDED_REQUESTS_LOCK:
        for name in names:
            _REASONING_ELIDED_REQUESTS[name] = now


# One turn earns one more route after a route cut it while it was still only
# thinking.  Both relay spellings -- ``response.incomplete`` + ``max_messages``
# after the summary, and a body closed with no terminal at all -- arrive with no
# answer text, so the sibling can re-derive the thinking; that is a far cheaper
# answer than the reconnect Codex would otherwise do (live 2026-11-20 thread
# 01a1ee60 reconnected on these every few turns).  The limit is one hop: the
# same bytes reaching the same cap twice is a stop the reader is owed, and the
# recovery window this would otherwise open is four hours of thinking nobody
# can read.
_THINKING_ONLY_CUT_RETRY_REQUESTS: dict[str, float] = {}
_THINKING_ONLY_CUT_RETRY_LOCK = threading.Lock()


def _claim_thinking_only_cut_retry(request_kwargs: Optional[dict]) -> bool:
    """Claim this turn's one internal retry after a thinking-only cut."""

    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return False
    now = time.time()
    with _THINKING_ONLY_CUT_RETRY_LOCK:
        for name, marked_at in list(_THINKING_ONLY_CUT_RETRY_REQUESTS.items()):
            if now - marked_at > _TERMINAL_FAILURE_REQUEST_TTL_SECONDS:
                _THINKING_ONLY_CUT_RETRY_REQUESTS.pop(name, None)
        if any(name in _THINKING_ONLY_CUT_RETRY_REQUESTS for name in names):
            return False
        for name in names:
            _THINKING_ONLY_CUT_RETRY_REQUESTS[name] = now
        return True


def _mark_terminal_failure_for_request(
    request_kwargs: Optional[dict],
    exception: Optional[BaseException],
) -> None:
    """Record that this turn's client-visible terminal is a failure.

    Written on every name the turn is known by, because the copy that logs the
    outcome may carry only one of them.

    A head race's sibling is not the turn.  It is a second dispatch of the same
    bytes beside an attempt that is still on the client's stream, and its own
    refusal is closed on the sibling's row by the dispatch that asked for it
    (``_dispatch_stream_hedge`` -> ``_settle_failed_attempt``).  Filed as the
    turn's verdict it is adopted by the attempt that *did* answer: the sibling
    inherits the turn's request id and, through the payload metadata, its call
    id, so neither comparison in ``hook.async_log_success_event`` can tell the
    two attempts apart.  Live 2026-12-10 10:49: a youyangai answer that
    delivered 475k prompt tokens on 54b5dd2c was logged as
    api.deepseek.com's 402 "insufficient balance" from the sibling the turn
    had raced two minutes earlier.  The context value covers exactly that
    sibling's dispatch -- a hedge that won the race and fails mid-stream is
    read on the turn's own context and still registers here.
    """

    if exception is None:
        return
    if _CURRENT_HEAD_HEDGE_ATTEMPT.get() is not None:
        return
    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return
    now = time.time()
    with _TERMINAL_FAILURE_REQUESTS_LOCK:
        _prune_terminal_failure_requests(now)
        for name in names:
            _TERMINAL_FAILURE_REQUESTS[name] = (now, exception)


def _peek_terminal_failure_for_request(
    request_kwargs: Optional[dict],
) -> Optional[BaseException]:
    """Read this turn's recorded terminal failure without consuming it.

    A fallback attempt shares the turn's identifiers with the attempt that
    failed, so a callback can only decide whether the verdict belongs to it by
    comparing the route it served.  Peeking lets the fallback's success leave
    the verdict for the failed attempt's own callback instead of erasing the
    cooldown it just earned.
    """

    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return None
    now = time.time()
    with _TERMINAL_FAILURE_REQUESTS_LOCK:
        _prune_terminal_failure_requests(now)
        for name in names:
            entry = _TERMINAL_FAILURE_REQUESTS.get(name)
            if entry is not None:
                return entry[1]
    return None


def _take_terminal_failure_for_request(
    request_kwargs: Optional[dict],
) -> Optional[BaseException]:
    """Consume this turn's recorded terminal failure, if it has one."""

    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return None
    now = time.time()
    with _TERMINAL_FAILURE_REQUESTS_LOCK:
        _prune_terminal_failure_requests(now)
        found: Optional[BaseException] = None
        for name in names:
            entry = _TERMINAL_FAILURE_REQUESTS.pop(name, None)
            if entry is not None and found is None:
                found = entry[1]
    return found


def _attempt_lease_key(request_kwargs: Optional[dict], deployment: Any) -> Optional[str]:
    """The lease naming one turn's hold on one deployment, or ``None``."""

    lease_id = _attempt_lease_id(request_kwargs)
    deployment_key = _deployment_cooldown_key_from_deployment(deployment)
    if not lease_id or not deployment_key:
        return None
    return f"{deployment_key}|{lease_id}"


def _deployment_in_flight_count(deployment_key: str) -> Optional[int]:
    """How many live attempts hold a slot on one deployment, across workers."""

    return _concurrency_module.count_for(deployment_key)


def _claim_deployment_concurrency_slot(
    request_kwargs: Optional[dict],
    deployment: Any,
    cap: int,
) -> bool:
    """Take this turn's slot on *deployment*, or answer that it is full.

    The claim is idempotent for the same turn: a hop that re-enters with an
    identifier it already holds refreshes its own lease instead of taking a
    second slot, which is what makes a protocol-fallback retry on one
    deployment cost one slot and not two.

    A turn that waited for this slot (see ``_await_model_concurrency_slot``)
    claims with the moment it joined the line, so a slot that just freed goes to
    the turn that has been queued longest rather than to whichever request
    happened to ask next.
    """

    lease_key = _attempt_lease_key(request_kwargs, deployment)
    if not lease_key or cap <= 0:
        return True
    deployment_key = lease_key.split("|", 1)[0]
    lease_id = _attempt_lease_id(request_kwargs)
    if not _concurrency_module.claim(
        lease_key,
        deployment_key,
        cap,
        requested_at=_existing_concurrency_wait_ticket(request_kwargs),
        turn_key=lease_id,
    ):
        # A ticket is opened by the bounded recovery wait, where the caller can
        # keep its stream alive and later withdraw its place. An initial
        # refusal can end before any callback or iterator exists, so it must
        # never create a ticket that outlives that request.
        ticket = _existing_concurrency_wait_ticket(request_kwargs)
        if ticket is not None and lease_id:
            _concurrency_module.queue(lease_id, deployment_key, ticket)
        return False
    # Remember what this process holds, so the turn can give exactly its own
    # slots back instead of scanning the shared file for them.
    for lease_id in _lease_identifier_candidates(request_kwargs):
        with _HELD_CONCURRENCY_LEASES_LOCK:
            _HELD_CONCURRENCY_LEASES.setdefault(lease_id, set()).add(lease_key)
    return True


def _release_request_concurrency_slots(
    request_kwargs: Optional[dict], *, deployment_only: bool = False
) -> None:
    """Release every slot this turn still holds.

    A turn that ends on a route, or ends at all, must not leave a slot behind:
    the lease would eventually be pruned, but until then the cap would count a
    request nobody is serving.
    """

    names = _lease_identifier_candidates(request_kwargs)
    if not names:
        return
    held: set = set()
    queued = False
    with _HELD_CONCURRENCY_LEASES_LOCK:
        for lease_id in names:
            found = _HELD_CONCURRENCY_LEASES.get(lease_id)
            if found:
                held |= set(found)
            if not deployment_only and _WAIT_TICKETS.pop(lease_id, None) is not None:
                queued = True
        if deployment_only:
            deployment_key = _deployment_cooldown_key_from_request(request_kwargs)
            if deployment_key:
                held = {key for key in held if key.startswith(f"{deployment_key}|")}
            elif len(held) > 1:
                held.clear()
        # A lease is registered under every available alias. Remove it from all
        # aliases while holding the lock so another attempt's lease survives.
        for lease_id, keys in list(_HELD_CONCURRENCY_LEASES.items()):
            remaining = set(keys) - held
            if remaining:
                _HELD_CONCURRENCY_LEASES[lease_id] = remaining
            else:
                _HELD_CONCURRENCY_LEASES.pop(lease_id, None)
    if not held and not queued:
        # Nothing to give back is the ordinary shape (a turn that never claimed,
        # a listing).  It stays silent: a trace per request would drown the ones
        # that matter.
        return
    # The turn's place in line goes with it.  A turn that ends while still
    # queued holds no lease at all, so releasing only leases would leave its
    # ticket at the head of the line and keep refusing every later request for
    # that route.
    _concurrency_module.release(sorted(held), ticket_keys=names if queued else [])
    _trace_module._route_trace(
        "concurrency_slot_release",
        request_id=_trace_request_id(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=_deployment_id_from_request(request_kwargs),
        lease_ids=names,
        released=len(held),
        held_after=len(_HELD_CONCURRENCY_LEASES),
    )


def _with_active_model_concurrency(
    deployments: List[dict],
    *,
    request_kwargs: Optional[dict] = None,
) -> tuple[List[dict], list[dict[str, Any]], bool]:
    """Drop the routes whose concurrency cap is already full.

    Returns the eligible routes, the routes held back (for the trace), and
    whether anything was filtered.  An empty first list is returned as an empty
    list: the caller decides what a pool with no free slot means, because a
    group that has only one route still has to be served by it.

    The cap governs streaming turns, which can be held open with keepalives
    while they wait.  A non-streaming request has no such window -- its caller
    is blocked on one answer with a client-side timeout it did not choose --
    so it is admitted to the route as it stands rather than queued behind a
    slot that may free after its own deadline.
    """

    if not deployments or not isinstance(deployments, list):
        return deployments, [], False
    if not isinstance(request_kwargs, dict) or request_kwargs.get("stream") is not True:
        return deployments, [], False
    counts = _concurrency_module.counts()
    if counts is None:
        # No shared count means the cap cannot be made true across workers, so
        # this filter would be enforcing a number it cannot honour.  Say so once
        # per process instead of behaving as if the pool were empty.
        _trace_concurrency_store_unavailable(request_kwargs)
        return deployments, [], False
    eligible: list[dict] = []
    saturated: list[dict[str, Any]] = []
    for deployment in deployments:
        cap = _model_concurrency_cap(deployment)
        if cap <= 0:
            eligible.append(deployment)
            continue
        deployment_key = _deployment_cooldown_key_from_deployment(deployment)
        in_flight = counts.get(deployment_key, 0) if deployment_key else 0
        if in_flight >= cap:
            entry = _trace_deployment(deployment)
            entry["concurrency_limit"] = cap
            entry["concurrency_in_flight"] = in_flight
            saturated.append(entry)
            continue
        eligible.append(deployment)
    if saturated:
        return eligible, saturated, True
    return deployments, [], False


def _existing_concurrency_wait_ticket(request_kwargs: Optional[dict]) -> Optional[float]:
    """When this turn first had to wait for a slot, or ``None`` if never.

    The queue orders on this stamp, so it belongs to the turn: every hop of one
    request (a fallback peer, a recovery round) must present the same moment it
    joined the line.  Re-stamping per attempt would let a turn that has been
    waiting fall behind one that arrived a second ago.
    """

    lease_id = _attempt_lease_id(request_kwargs)
    if not lease_id:
        return None
    with _HELD_CONCURRENCY_LEASES_LOCK:
        return _WAIT_TICKETS.get(lease_id)


def _open_concurrency_wait_ticket(request_kwargs: Optional[dict]) -> Optional[float]:
    """This turn's place in line, stamped now if it has none yet."""

    lease_id = _attempt_lease_id(request_kwargs)
    if not lease_id:
        return None
    with _HELD_CONCURRENCY_LEASES_LOCK:
        if len(_WAIT_TICKETS) > 4096:
            # A ticket is dropped when its turn ends; this bound covers the turn
            # whose end this process never saw (a cancelled worker frame).  The
            # stamps are the only unbounded thing here, so they are what ages
            # out -- one float per abandoned turn is not worth a long-running
            # proxy growing for.
            cutoff = time.time() - _concurrency_module.lease_seconds()
            for key, stamp in list(_WAIT_TICKETS.items()):
                if stamp < cutoff:
                    _WAIT_TICKETS.pop(key, None)
        return _WAIT_TICKETS.setdefault(lease_id, time.time())


def _concurrency_wait_deadline() -> Optional[float]:
    """Until when this attempt may stay queued, or ``None`` to not queue.

    The one caller that sets it is the route-recovery round, with the deadline
    it already obeys.  There is deliberately no setting of its own: a queue is
    the recovery window's job, so it ends exactly when recovery ends -- four
    hours by default, and the operator's own value when it was changed.
    """

    return _CURRENT_CONCURRENCY_WAIT_DEADLINE.get()


def _set_concurrency_wait_deadline(value: Optional[float]) -> Any:
    return _CURRENT_CONCURRENCY_WAIT_DEADLINE.set(value)


def _reset_concurrency_wait_deadline(token: Any) -> None:
    _CURRENT_CONCURRENCY_WAIT_DEADLINE.reset(token)


async def _await_model_concurrency_slot(
    deployments: List[dict],
    *,
    request_kwargs: Optional[dict] = None,
    deadline: Optional[float] = None,
) -> List[dict]:
    """Wait for a route of this pool to have room, and answer what has room.

    A route at its concurrency cap is busy, not broken: the turn takes its place
    in line and is served when a running request finishes.  Refusing it instead
    made every turn above the cap end with an error, which a client can only
    answer by retrying -- the same request arriving again at the same full pool
    (live 2026-11-04: a group at its cap produced refusal after refusal every
    five seconds for minutes).

    Only an attempt that is already inside the recovery round queues: that
    round is where the client is receiving keepalives, and its deadline is what
    bounds the wait.  An ordinary attempt answers ``[]`` immediately, is refused
    by the caller, and the recovery round that follows does the waiting while
    holding this turn's place in line.
    """

    if not deployments:
        return []
    until = deadline if deadline is not None else _concurrency_wait_deadline()
    if until is None:
        return []
    remaining = until - time.monotonic()
    if remaining <= 0:
        return []
    lease_id = _attempt_lease_id(request_kwargs)
    if not lease_id:
        # No turn identity means no place in line to hold, and a queue entry
        # nothing can withdraw would block the route for every later request.
        return []
    requested_at = _open_concurrency_wait_ticket(request_kwargs)
    if requested_at is None:
        return []
    interval = _concurrency_module.MODEL_CONCURRENCY_WAIT_INTERVAL_SECONDS
    model_group = _responses_execution_module._request_model_group(request_kwargs)
    waited_from = time.monotonic()
    queued = False
    available: List[dict] = []
    saturated: list[dict[str, Any]] = []
    _trace_module._route_trace(
        "model_concurrency_queue_start",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=model_group,
        wait_seconds=round(remaining, 3),
        candidates=_trace_deployments(deployments),
    )
    try:
        while True:
            available, saturated, _filtered = _with_active_model_concurrency(
                deployments,
                request_kwargs=request_kwargs,
            )
            if available:
                break
            # Join exactly one line: the first route with no room.  A turn that
            # queued on a different route earlier moved on, and its old place
            # is dropped by the claim that took the new one.
            if not queued:
                for deployment in deployments:
                    cap = _model_concurrency_cap(deployment)
                    deployment_key = _deployment_cooldown_key_from_deployment(
                        deployment
                    )
                    if cap <= 0 or not deployment_key:
                        continue
                    _concurrency_module.queue(lease_id, deployment_key, requested_at)
                    queued = True
                    break
            now = time.monotonic()
            if now >= until:
                break
            # Jitter keeps sixteen workers from polling in lockstep, which is a
            # file write each time.
            delay = interval * (0.6 + random.random() * 0.8)
            await asyncio.sleep(min(delay, max(0.0, until - now)))
    finally:
        _trace_module._route_trace(
            "model_concurrency_queue_end",
            request_id=_trace_request_id(request_kwargs),
            session=_trace_session_context(request_kwargs),
            model_group=model_group,
            waited_seconds=round(time.monotonic() - waited_from, 3),
            served=bool(available),
            saturated=saturated,
        )
    # Empty means the budget ran out: the caller keeps the pool, so this round
    # ends the way a full pool has to and the next round queues again under the
    # same ticket.  The ticket is not dropped here -- this turn is still ahead
    # of whatever arrived after it.
    return available


def _trace_concurrency_store_unavailable(request_kwargs: Optional[dict]) -> None:
    global _CONCURRENCY_STORE_UNAVAILABLE_TRACED
    if _CONCURRENCY_STORE_UNAVAILABLE_TRACED:
        return
    _CONCURRENCY_STORE_UNAVAILABLE_TRACED = True
    _trace_module._route_trace(
        "model_concurrency_store_unavailable",
        request_id=_trace_request_id(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        limit=_model_concurrency_limit(),
    )


def _is_model_concurrency_rejection_error(exception: Exception) -> bool:
    """Whether *exception* is this proxy's own "that route is full" answer."""

    return bool(getattr(exception, _MODEL_CONCURRENCY_REJECTION_ATTR, False))


def _is_local_turn_refusal_error(exception: Exception) -> bool:
    """Whether *this* proxy refused the turn before any upstream answered.

    Two stops wear an upstream shape while being answers this installation
    produced: a full concurrency pool (raised between deployment selection and
    the call, then sanitized into a ``ServiceUnavailableError`` so the client
    resends) and a caller key this gateway would not accept.  Neither is
    evidence about a provider, and a reader who sees ``HTTP 503`` on such a row
    goes looking for an outage that does not exist -- live 2026-11-04 the
    request log showed the group's own cap refusals as upstream 503s while the
    real upstream refusal on the same model was still arriving.

    The sanitized copy keeps this verdict on an attribute, because the sentence
    it carries no longer says who refused.
    """

    if _is_model_concurrency_rejection_error(exception):
        return True
    if bool(getattr(exception, _SANITIZED_UPSTREAM_ROUTE_FAILURE_LOCAL_ATTR, False)):
        return True
    return _is_local_gateway_auth_rejection_error(exception)


def _model_concurrency_rejection_exception(
    request_kwargs: Optional[dict],
    deployment: Any,
) -> Exception:
    """The refusal a full pool raises when it has no other route to offer.

    It is deliberately not a 429: the upstream said nothing, nothing is
    rate-limited, and a client that reads it as an upstream limit would back
    off the model instead of the one busy route.  The message names the number
    and the route so the reader knows what to change, and the recovery policy
    treats it as an attempt that may advance.
    """

    cap = _model_concurrency_cap(deployment)
    deployment_key = _deployment_cooldown_key_from_deployment(deployment) or "route"
    exception = RuntimeError(
        f"model concurrency limit reached: {deployment_key} is already serving "
        f"{cap} request(s) at once; retry when a request finishes"
    )
    try:
        setattr(exception, _MODEL_CONCURRENCY_REJECTION_ATTR, True)
    except Exception:
        pass
    try:
        setattr(exception, "failed_deployment_id", _responses_request_module._deployment_id(deployment))
    except Exception:
        pass
    _trace_module._route_trace(
        "model_concurrency_limit_reached",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment=_trace_deployment(deployment),
        concurrency_limit=cap,
        concurrency_in_flight=_deployment_in_flight_count(deployment_key),
        exception=_trace_exception(exception),
    )
    return exception


def _active_cooldown_state_for_key(
    cooldowns: dict[str, Any],
    cooldown_key: str,
    now: float,
) -> Optional[dict[str, Any]]:
    state = cooldowns.get(cooldown_key)
    if not isinstance(state, dict):
        return None
    cooldown_until = float(state.get("cooldown_until") or 0.0)
    if cooldown_until > now:
        return state
    if cooldown_until > 0:
        cooldowns.pop(cooldown_key, None)
    return None


_REASONING_SUMMARY_OFF_VALUES = frozenset({"", "none", "off", "null", "false"})
# A route may state, per model, whether the thinking its Responses wire carries
# is readable, and which surfaces it serves at all.  Both answer the one
# question selection asks before it replaces the client's protocol, and a route
# that states neither is unknown rather than a "no".
_RESPONSES_WIRE_REASONING_KEY = "supports_responses_reasoning_summary"
_SUPPORTED_UPSTREAM_URL_SURFACES_KEY = "supported_upstream_url_surfaces"


def _request_asks_for_reasoning_summary(request_kwargs: Optional[dict]) -> bool:
    """Whether the client asked to see the model's thinking."""

    if not isinstance(request_kwargs, dict):
        return False
    reasoning = request_kwargs.get("reasoning")
    if isinstance(reasoning, dict):
        summary = reasoning.get("summary")
    else:
        summary = request_kwargs.get("model_reasoning_summary")
    if not isinstance(summary, str):
        return False
    return summary.strip().casefold() not in _REASONING_SUMMARY_OFF_VALUES


def _deployment_responses_wire_provides_reasoning(deployment: Any) -> Optional[bool]:
    """Whether this route's Responses wire streams thinking a client can read.

    Three answers, because the route's own declaration is the only evidence
    there is: a route that lists ``openai/responses`` among the surfaces it
    serves, or states that its Responses wire carries readable thinking, says
    yes; a route that states the opposite says no; a relay that says nothing is
    unknown, and unknown keeps the client's own protocol.
    """

    if not isinstance(deployment, dict):
        return None
    model_info = deployment.get("model_info")
    if not isinstance(model_info, dict):
        return None
    supported = model_info.get(_SUPPORTED_UPSTREAM_URL_SURFACES_KEY)
    if isinstance(supported, list) and supported:
        surfaces = {
            _normalized_request_surface(value) for value in supported
        }
        return _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES in surfaces
    declared = model_info.get(_RESPONSES_WIRE_REASONING_KEY)
    if isinstance(declared, bool):
        return declared
    return None


def _request_prefers_declared_chat_for_reasoning_summary(
    request_kwargs: Optional[dict],
    deployment: Any,
    client_surface: str,
) -> bool:
    """Use a fallback route's declared chat wire when Responses cannot show thinking.

    A route that declares ``openai/chat`` is also its own protocol fallback.
    The Responses wire of some relays answers without exposing the streamed
    reasoning text (DeepSeek returns an encrypted reasoning item with an empty
    summary), while the declared chat stream carries ``reasoning_content``
    chunk by chunk and the Responses chat bridge turns each chunk into a
    summary delta.  Only a client that asked for a summary needs that wire.

    "Some relays" is not "every relay": a ``fallback`` route whose Chat slot is
    merely this app's guess about its backup protocol may serve
    ``/v1/responses`` perfectly well, and sending it to Chat instead is a
    protocol change nobody asked for -- measured live 2026-11-05, every Codex
    turn on a ``kimi-k3.1-pro`` relay left on Chat while its Responses wire was
    never tried.  So the declared Chat wire is used only when the route states
    that its Responses wire cannot carry thinking; a route that says nothing
    keeps the client's own protocol and pays one refused round trip if the
    relay really cannot answer it.

    ``fixed`` mode and a route that declares another surface keep their own
    protocol choice.
    """

    if _deployment_protocol_mode(deployment) != _UPSTREAM_PROTOCOL_MODE_FALLBACK:
        return False
    if _deployment_surface(deployment) != _UPSTREAM_URL_SURFACE_OPENAI_CHAT:
        return False
    if client_surface != _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES:
        return False
    if not _request_asks_for_reasoning_summary(request_kwargs):
        return False
    return _deployment_responses_wire_provides_reasoning(deployment) is False


def _request_surface_for_deployment(
    request_kwargs: Optional[dict],
    deployment: Any,
) -> str:
    if _deployment_protocol_mode(deployment) == _UPSTREAM_PROTOCOL_MODE_FIXED:
        return _deployment_surface(deployment)
    deployment_id = _responses_request_module._deployment_id(deployment)
    active_deployment_id = _request_surface_deployment_id(request_kwargs)
    target_deployment_id = _request_surface_target_deployment_id(request_kwargs)
    requested_surface = _request_current_upstream_surface(request_kwargs)
    if (
        requested_surface
        and deployment_id
        and deployment_id in {active_deployment_id, target_deployment_id}
    ):
        return requested_surface
    client_surface = _request_client_surface(request_kwargs)
    if _request_prefers_declared_chat_for_reasoning_summary(
        request_kwargs,
        deployment,
        client_surface,
    ):
        return _UPSTREAM_URL_SURFACE_OPENAI_CHAT
    cached_surface = _protocol_fallback_cached_surface(request_kwargs, deployment)
    return cached_surface or client_surface or _deployment_surface(deployment)


def _surface_adapter_model(model: Any, surface: str) -> Any:
    if not isinstance(model, str) or not model.strip():
        return model
    upstream = model.strip()
    # Subscription-backed adapters carry their authentication transport in
    # the LiteLLM model prefix. Do not collapse ChatGPT OAuth routes into the
    # ordinary OpenAI API adapter merely because both speak Responses.
    if upstream.startswith("chatgpt/") and surface != _UPSTREAM_URL_SURFACE_ANTHROPIC:
        return upstream
    for prefix in (
        "anthropic/",
        "openai/",
        "chatgpt/",
    ):
        if upstream.startswith(prefix):
            upstream = upstream[len(prefix):]
            break
    if surface == _UPSTREAM_URL_SURFACE_ANTHROPIC:
        return f"anthropic/{upstream}"
    return f"openai/{upstream}"


_IMAGE_GENERATION_CALL_TYPES = frozenset(
    {
        "image_generation",
        "aimage_generation",
        "image_edit",
        "aimage_edit",
        "image_variation",
        "aimage_variation",
    }
)
_IMAGE_GENERATION_INTERNAL_REQUEST_KEYS = (
    "litellm_params",
    _CURRENT_UPSTREAM_URL_SURFACE_KEY,
    _ATTEMPTED_UPSTREAM_URL_SURFACES_KEY,
    _UPSTREAM_URL_SURFACE_DEPLOYMENT_ID_KEY,
    _SURFACE_TARGET_DEPLOYMENT_ID_KEY,
)


def _request_is_standalone_image_generation(
    request_kwargs: Optional[dict],
    function_name: Any = None,
) -> bool:
    """Identify the OpenAI Images API, whose body is not a chat surface.

    LiteLLM reuses the same deployment callback for Images and chat/Responses.
    The protocol markers are useful for routing the latter, but are internal
    fields for ``/v1/images/*`` and can be mistaken for provider parameters.
    """

    if not isinstance(request_kwargs, dict):
        return False
    names = [function_name]
    for value in names:
        normalized = str(value or "").strip().lower().rsplit(".", 1)[-1]
        normalized = normalized.lstrip("_")
        if normalized in _IMAGE_GENERATION_CALL_TYPES:
            return True
    if any(
        "/v1/images/generations" in value.lower()
        or "/v1/images/edits" in value.lower()
        or "/v1/images/variations" in value.lower()
        for value in _request_proxy_request_values(request_kwargs)
    ):
        return True
    call_type = str(request_kwargs.get("call_type") or "").strip().lower().rsplit(".", 1)[-1]
    return call_type in _IMAGE_GENERATION_CALL_TYPES and bool(
        request_kwargs.get("proxy_server_request")
    )


def _strip_image_generation_internal_request_keys(
    request_kwargs: Optional[dict],
    function_name: Any = None,
) -> None:
    """Keep router state out of the provider-facing Images request body."""

    if not _request_is_standalone_image_generation(request_kwargs, function_name):
        return
    for key in _IMAGE_GENERATION_INTERNAL_REQUEST_KEYS:
        request_kwargs.pop(key, None)
    # ``use_chat_completions_api`` is a surface adapter switch, not an Images
    # API option. It can otherwise be collected as an unknown provider field.
    request_kwargs.pop("use_chat_completions_api", None)


def _apply_surface_adapter_to_request(
    request_kwargs: dict,
    surface: str,
    upstream_model: Any,
    function_name: Any = None,
) -> None:
    image_request = _request_is_standalone_image_generation(
        request_kwargs,
        function_name,
    )
    surface = _normalized_request_surface(surface)
    if not surface:
        _strip_image_generation_internal_request_keys(request_kwargs, function_name)
        return
    adapted_model = _surface_adapter_model(upstream_model, surface)
    request_kwargs["model"] = adapted_model
    adapter = (
        "chatgpt"
        if isinstance(adapted_model, str) and adapted_model.startswith("chatgpt/")
        else "anthropic"
        if surface == _UPSTREAM_URL_SURFACE_ANTHROPIC
        else "openai"
    )
    request_kwargs["custom_llm_provider"] = adapter
    if image_request:
        # Images uses the OpenAI-compatible provider regardless of which
        # protocol surface the route advertises for text requests.
        request_kwargs.pop("use_chat_completions_api", None)
    elif surface == _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES:
        request_kwargs.pop("use_chat_completions_api", None)
    else:
        request_kwargs["use_chat_completions_api"] = True
        if _protocol_fallback_relax_tool_choice(request_kwargs):
            request_kwargs["tool_choice"] = "auto"
            for container_key in ("extra_body", "litellm_params"):
                container = request_kwargs.get(container_key)
                if not isinstance(container, dict):
                    continue
                updated_container = container.copy()
                updated_container.pop("tool_choice", None)
                updated_container.pop("function_call", None)
                request_kwargs[container_key] = updated_container

    litellm_params = request_kwargs.get("litellm_params")
    if isinstance(litellm_params, dict) and not image_request:
        updated_params = litellm_params.copy()
        updated_params["model"] = adapted_model
        updated_params["custom_llm_provider"] = request_kwargs[
            "custom_llm_provider"
        ]
        request_kwargs["litellm_params"] = updated_params
    _api_base_module.apply_surface_api_base(request_kwargs, surface)
    _strip_image_generation_internal_request_keys(request_kwargs, function_name)


def _failed_deployment_model_groups(request_kwargs: Optional[dict]) -> list[str]:
    """The public group(s) the failed attempt could have been selected from.

    The request's ``model`` is rewritten to the wire's model id before the
    upstream call (``anthropic/minimax-m4`` or ``openai/MiniMax-M4``), so it
    no longer names the router's model group.  The selected deployment's own
    ``model_group`` and the metadata copy survive that rewrite; asking them
    first is what lets the same-deployment wire fallback find the route it
    just failed on.
    """

    groups: list[str] = []
    model_info = _request_context_module._request_model_info(request_kwargs)
    if isinstance(model_info, dict):
        groups.append(str(model_info.get("model_group") or ""))
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs,
            metadata_key,
        )
        if not isinstance(metadata, dict):
            continue
        groups.append(str(metadata.get("deployment_model_name") or ""))
        groups.append(str(metadata.get("model_group") or ""))
    groups.append(
        str(_responses_execution_module._request_model_group(request_kwargs) or "")
    )
    return list(dict.fromkeys(group for group in groups if group.strip()))


def _next_upstream_surface_for_failed_deployment(
    router: Any,
    exception: Exception,
    request_kwargs: Optional[dict],
) -> Optional[tuple[str, str]]:
    """Return the configured fallback for this exact failed deployment.

    The primary protocol is always derived from the incoming request.  A
    fallback is therefore valid only after that primary protocol is known to
    be unsupported, and it must stay on the same deployment.
    """

    if not isinstance(request_kwargs, dict):
        return None
    failed_id = (
        _responses_execution_module._failed_deployment_id(exception)
        or _deployment_id_from_request(request_kwargs)
    )
    if not failed_id:
        return None
    deployment = None
    for model_group in _failed_deployment_model_groups(request_kwargs):
        try:
            deployments = _router_configured_deployments(router, model_group)
        except Exception:
            continue
        deployment = next(
            (
                candidate
                for candidate in deployments
                if _responses_request_module._deployment_id(candidate) == failed_id
            ),
            None,
        )
        if deployment is not None:
            break
    if _deployment_protocol_mode(deployment) != _UPSTREAM_PROTOCOL_MODE_FALLBACK:
        return None
    fallback_surface = _deployment_surface(deployment)
    if not fallback_surface:
        return None
    attempted = _request_attempted_upstream_surfaces(request_kwargs)
    current_surface = _request_current_upstream_surface(request_kwargs)
    if not current_surface:
        current_surface = _normalized_request_surface(
            getattr(exception, "failed_deployment_surface", None)
        )
    if current_surface and current_surface not in attempted:
        attempted.append(current_surface)
    if fallback_surface in attempted:
        return None
    client_surface = _request_client_surface(request_kwargs) or current_surface
    if not current_surface or not client_surface:
        return None
    _set_protocol_fallback_request_state(
        request_kwargs,
        from_surface=current_surface,
        client_surface=client_surface,
        cache_hit=False,
    )
    return fallback_surface, failed_id


def _selected_deployment_request_marker(deployment: Any) -> Optional[dict]:
    if not isinstance(deployment, dict):
        return None
    model_info = deployment.get("model_info")
    litellm_params = deployment.get("litellm_params")
    if not isinstance(model_info, dict):
        model_info = {}
    if not isinstance(litellm_params, dict):
        litellm_params = {}
    model_info = model_info.copy()
    for key in ("model_name", "model_group"):
        model_group = deployment.get(key)
        if isinstance(model_group, str) and model_group.strip():
            model_info.setdefault("model_group", model_group.strip())
    litellm_params = {
        key: value
        for key, value in litellm_params.items()
        if key in {"api_base", "api_version", "custom_llm_provider", "model", "order"}
    }
    deployment_id = model_info.get("id")
    if not isinstance(deployment_id, str) or not deployment_id.strip():
        return None
    if model_info.get("order") is None and litellm_params.get("order") is not None:
        model_info["order"] = litellm_params.get("order")
    if model_info.get("model") is None and litellm_params.get("model") is not None:
        model_info["model"] = litellm_params.get("model")
    return {
        "model_info": model_info,
        "litellm_params": litellm_params,
    }


def _remember_selected_deployment(
    deployment: Any,
    *,
    surface: str = "",
) -> None:
    marker = _selected_deployment_request_marker(deployment)
    if marker is None:
        return
    # Beginning of the attempt: the clock that later decides whether this
    # route's refusal was about the route or about the request.
    _mark_attempt_started()
    surface = _normalized_request_surface(surface)
    if surface:
        marker[_CURRENT_UPSTREAM_URL_SURFACE_KEY] = surface
    _CURRENT_SELECTED_DEPLOYMENT.set(marker)
    selected_box = _CURRENT_SELECTED_DEPLOYMENT_BOX.get()
    if isinstance(selected_box, dict):
        selected_box["marker"] = marker
        hedge_turn_names = selected_box.get(_HEAD_HEDGE_TURN_NAMES_KEY)
        if hedge_turn_names:
            # This selection is the head hedge's own route.  Reserve it for the
            # turn until that dispatch settles: the turn's next attempt must be
            # a different route, or the race pays one upstream account for the
            # same prefill twice.
            _streaming_module._reserve_live_head_hedge_route(
                hedge_turn_names,
                _responses_request_module._deployment_id(deployment),
            )


def _selected_deployment_marker_from_box(selected_box: Any = None) -> Optional[dict]:
    if isinstance(selected_box, dict):
        marker = selected_box.get("marker")
        if isinstance(marker, dict):
            return marker
    marker = _CURRENT_SELECTED_DEPLOYMENT.get()
    if isinstance(marker, dict):
        return marker
    shared_box = _CURRENT_SELECTED_DEPLOYMENT_BOX.get()
    if isinstance(shared_box, dict):
        marker = shared_box.get("marker")
        if isinstance(marker, dict):
            return marker
    return None


def _apply_selected_deployment_marker_to_request(
    request_kwargs: Optional[dict],
    marker: Any,
    *,
    update_top_level: bool = True,
) -> bool:
    if not isinstance(request_kwargs, dict) or not isinstance(marker, dict):
        return False
    # The attempt's request-log row is published before the call and pinned on
    # this marker; carrying its id onto the request keeps every trace and every
    # log row this attempt emits attached to that one request instead of
    # falling back to "some request failed at this clock time".  A body that
    # already names its own call keeps it.
    pending_request_id = marker.get(_PENDING_REQUEST_LOG_ID_KEY)
    if (
        isinstance(pending_request_id, str)
        and pending_request_id.strip()
        and not _trace_request_id(request_kwargs)
    ):
        request_kwargs[_REQUEST_LOG_ID_KEY] = pending_request_id.strip()
    model_info = marker.get("model_info")
    litellm_params = marker.get("litellm_params")
    if not isinstance(model_info, dict) or not model_info:
        return False
    if not isinstance(litellm_params, dict):
        litellm_params = {}

    selected_model_info = model_info.copy()
    selected_litellm_params = litellm_params.copy()
    selected_surface = _normalized_request_surface(
        marker.get(_CURRENT_UPSTREAM_URL_SURFACE_KEY)
    )
    if update_top_level:
        request_kwargs["model_info"] = selected_model_info
        if selected_litellm_params:
            existing_litellm_params = request_kwargs.get("litellm_params")
            merged_litellm_params = (
                existing_litellm_params.copy()
                if isinstance(existing_litellm_params, dict)
                else {}
            )
            merged_litellm_params.update(selected_litellm_params)
            request_kwargs["litellm_params"] = merged_litellm_params

    litellm_metadata = _request_context_module._request_metadata_dict(request_kwargs, "litellm_metadata") or {}
    updated_metadata = litellm_metadata.copy()
    if marker.get(_HEAD_HEDGE_METADATA_KEY) is True:
        updated_metadata[_HEAD_HEDGE_METADATA_KEY] = True
    updated_metadata["model_info"] = selected_model_info
    deployment_model_name = selected_model_info.get("model_group")
    if isinstance(deployment_model_name, str) and deployment_model_name.strip():
        updated_metadata["deployment_model_name"] = deployment_model_name.strip()
    api_base = selected_litellm_params.get("api_base")
    if isinstance(api_base, str) and api_base.strip():
        updated_metadata["api_base"] = api_base
    request_kwargs["litellm_metadata"] = updated_metadata
    excluded_ids = _responses_request_module._request_excluded_deployment_ids(
        request_kwargs
    )
    excluded_ids.update(
        _responses_request_module._request_excluded_deployment_ids(marker)
    )
    if excluded_ids:
        request_kwargs["_excluded_deployment_ids"] = sorted(excluded_ids)
    if selected_surface:
        _set_request_surface_state(
            request_kwargs,
            surface=selected_surface,
            attempted_surfaces=_request_attempted_upstream_surfaces(request_kwargs),
            deployment_id=_deployment_id_from_request(request_kwargs),
            target_deployment_id=_request_surface_target_deployment_id(request_kwargs),
        )
    return True


def _apply_current_selected_deployment_to_request(
    request_kwargs: Optional[dict],
    *,
    selected_box: Any = None,
    update_top_level: bool = True,
) -> bool:
    return _apply_selected_deployment_marker_to_request(
        request_kwargs,
        _selected_deployment_marker_from_box(selected_box),
        update_top_level=update_top_level,
    )


def _surface_adapted_dispatch_kwargs(request_kwargs: Optional[dict]) -> dict:
    """Copy callback kwargs and reapply the selected protocol's wire values.

    LiteLLM's generic router rebuilds callback kwargs from the raw deployment
    parameters.  That merge can overwrite the surface adapter's top-level
    model/provider/api_base values even though the request-scoped surface
    marker is still present.  Keep routing state untouched and adapt only the
    copy handed to the provider callback.
    """

    if not isinstance(request_kwargs, dict):
        return {}
    adapted = request_kwargs.copy()
    marker = _selected_deployment_marker_from_box()
    surface = _request_current_upstream_surface(adapted)
    if not surface and isinstance(marker, dict):
        surface = _normalized_request_surface(
            marker.get(_CURRENT_UPSTREAM_URL_SURFACE_KEY)
        )
    if not surface:
        return adapted
    upstream_model = None
    if isinstance(marker, dict):
        marker_params = marker.get("litellm_params")
        if isinstance(marker_params, dict):
            upstream_model = marker_params.get("model")
    if upstream_model is None:
        upstream_model = adapted.get("model")
    _apply_surface_adapter_to_request(adapted, surface, upstream_model)
    return adapted


def _remember_selected_deployment_for_request(
    request_kwargs: Optional[dict],
    deployment: Any,
) -> None:
    deployment_marker = _selected_deployment_request_marker(deployment)
    marker = _selected_deployment_marker_from_box()
    deployment_id = _responses_request_module._deployment_id(deployment)
    marker_id = (marker.get("model_info") or {}).get("id") if isinstance(marker, dict) else None
    if (
        not isinstance(marker, dict)
        or (deployment_id and marker_id and marker_id != deployment_id)
    ):
        marker = deployment_marker
    if marker is not None and isinstance(request_kwargs, dict):
        selected_surface = _normalized_request_surface(
            marker.get(_CURRENT_UPSTREAM_URL_SURFACE_KEY)
        )
        if not selected_surface:
            surface = _request_current_upstream_surface(request_kwargs)
            if surface:
                marker[_CURRENT_UPSTREAM_URL_SURFACE_KEY] = surface
    _apply_selected_deployment_marker_to_request(
        request_kwargs,
        marker,
        update_top_level=True,
    )
    # A failure can arrive in a copy of this request that kept none of the
    # marker (LiteLLM's own mid-stream failover rebuilds it from a peer entry),
    # so the route this attempt was sent to is also kept where the turn's own
    # request ids can name it.
    _remember_attempt_route(request_kwargs, marker)


def _trace_request_id(request_kwargs: Optional[dict]) -> Optional[str]:
    request_kwargs = request_kwargs or {}
    for key in (_REQUEST_LOG_ID_KEY, "request_id", "litellm_call_id", "call_id"):
        value = request_kwargs.get(key)
        if isinstance(value, str) and value.strip():
            return value
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = request_kwargs.get(metadata_key)
        if not isinstance(metadata, dict):
            continue
        for key in ("request_id", "litellm_call_id", "call_id"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


def _normal_trace_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def _trace_session_context(request_kwargs: Optional[dict]) -> dict[str, Any]:
    request_kwargs = request_kwargs or {}
    result: dict[str, Any] = {}

    def set_value(kind: str, key: str, value: Any, path: str) -> None:
        if kind in result:
            return
        if not isinstance(value, (str, int)):
            return
        text = _trace_module._sanitize_trace_text(str(value), limit=180)
        if not text:
            return
        result[kind] = text
        result[f"{kind}_key"] = key
        result[f"{kind}_path"] = path

    def visit(value: Any, path: str, depth: int = 0) -> None:
        if depth > 6 or (result.get("id") and result.get("name")):
            return
        if isinstance(value, dict):
            for key, nested in value.items():
                normal = _normal_trace_key(key)
                next_path = f"{path}.{key}" if path else str(key)
                if any(fragment in normal for fragment in _SESSION_ID_KEY_FRAGMENTS):
                    set_value("id", str(key), nested, next_path)
                if any(fragment in normal for fragment in _SESSION_NAME_KEY_FRAGMENTS):
                    set_value("name", str(key), nested, next_path)
                if isinstance(nested, (dict, list)):
                    visit(nested, next_path, depth + 1)
        elif isinstance(value, list):
            for index, nested in enumerate(value[:20]):
                if isinstance(nested, (dict, list)):
                    visit(nested, f"{path}[{index}]", depth + 1)

    visit(request_kwargs, "")
    return result


def _trace_exception(exception: Exception) -> dict[str, Any]:
    status_code = _exception_status_code(exception)
    text = _exception_text(exception)
    # A sanitized stop is a copy this proxy built, so the classifiers below can
    # only see its rewritten sentence.  The reason the original earned is
    # carried across, which is what keeps a full concurrency pool or a rejected
    # caller key from reading as the 503 the sanitized copy wears on the wire.
    preserved_reason = getattr(
        exception,
        _SANITIZED_UPSTREAM_ROUTE_FAILURE_REASON_ATTR,
        None,
    )
    if isinstance(preserved_reason, str) and preserved_reason.strip():
        reason = preserved_reason.strip()
    elif _is_local_shutdown_exception(exception):
        reason = "local-proxy-shutdown"
    elif _is_local_gateway_auth_rejection_error(exception):
        # This proxy answered, before any route existed: the caller's key was
        # not the master key and there is no database to look a virtual key up
        # in.  Reporting ``other`` sent the reader to inspect upstreams that
        # were never contacted.
        reason = "local-gateway-auth-rejected"
    elif _is_image_generation_all_deployments_unsupported_error(exception):
        reason = "image-generation-tool-all-deployments-unsupported"
    elif _is_codex_compaction_capability_unsupported_error(exception):
        reason = "codex-compaction-unsupported"
    elif _is_no_deployments_available_error(exception):
        reason = "no-available-deployment"
    elif _is_model_concurrency_rejection_error(exception):
        # This proxy answered, not the upstream: the group's every route was
        # already serving its cap.  ``other`` reads as an upstream defect and
        # sends the reader to the providers for a limit this installation set.
        reason = "model-concurrency-limit"
    elif type(exception).__name__ == "ProxyModelNotFoundError":
        reason = "model-not-configured"
    elif _is_content_safeguard_refusal_error(exception):
        # Reads the refusal wording this LiteLLM build has no marker for as well
        # as its English list: a relay's Chinese "违反了…防护限制" sentence used
        # to fall through to the branch below and be traced as an image
        # parameter/capability rejection, which is what sent triage to the
        # request's ``size`` while the route had refused the generated picture.
        reason = "terminal-prompt-or-policy"
    elif _is_upstream_relay_capacity_error(exception):
        # A relay whose channel pool is empty answers like nothing else here, and
        # ``other`` hid it: the stop it produces is transient, so a trace that
        # could not name it is how the same pool kept being read as a request
        # error.  A pool that is empty *for this caller* because the group only
        # serves one client family is named for that instead: the next attempt
        # carries that client's marks, and triage reading "capacity" would look
        # for accounts that are not missing.
        reason = (
            "upstream-client-identity-required"
            if _client_fingerprint_module.demands_client_identity(exception)
            else "upstream-relay-capacity"
        )
    elif _is_upstream_channel_refused_error(exception):
        # The station's channel refused, not this route's key.  ``other`` hid
        # which side of the relay the refusal belonged to, and the credential
        # label sent the reader to refresh an account that was never refused.
        reason = "upstream-channel-refused"
    elif _is_upstream_queue_wait_error(exception):
        # The upstream queued this model behind its own wait.  Read by the 403
        # marker below it became a rejected session, which sent the reader to
        # refresh an account that was never refused (live 2026-11-25: Codex
        # thread 01a211fa showed 正在思考 while every row of its turn said
        # 上游会话被拒绝).
        reason = "upstream-queued"
    elif _is_upstream_session_rejected_error(exception):
        reason = "upstream-session-rejected"
    elif _is_upstream_account_restricted_error(exception):
        reason = "upstream-account-restricted"
    elif _is_upstream_client_version_rejected_error(exception):
        # A trace that said only ``other`` is exactly why this refusal read as
        # the request's own 400 while the route kept being selected first.
        reason = "upstream-client-version-rejected"
    elif _is_upstream_model_unpriced_error(exception):
        # ``other`` is what this 400 read as while the trace kept pointing the
        # reader at the request instead of the station's missing price entry.
        reason = "upstream-model-unpriced"
    elif _is_upstream_model_unavailable_error(exception):
        reason = "upstream-model-unavailable"
    elif _is_thinking_tool_choice_unsupported_error(exception):
        # Named so triage can tell it from the generic compatibility refusal it
        # used to land in -- that label is what hid a refusal paid on every turn.
        reason = "thinking-tool-choice-refused"
    elif _is_reasoning_effort_unsupported_error(exception):
        reason = "reasoning-effort-unsupported"
    elif _is_upstream_max_tokens_cap_error(exception):
        # ``other`` sent triage to the upstream for a ceiling the request
        # itself exceeded (live 2026-12-14: every minimax ``falcon`` row read
        # "unknown reason | HTTP 400").
        reason = "upstream-max-tokens-cap"
    elif _is_upstream_tool_history_rejected_error(exception):
        reason = "upstream-tool-history-rejected"
    elif _is_encrypted_replay_refused_error(exception):
        # The one cause the reader can act on is which history was sent, and
        # ``other`` hid exactly that: a station's raw envelope read as an
        # unclassified stop while the route had named the encrypted items it
        # could not decrypt.
        reason = "encrypted-replay-refused"
    elif _is_upstream_request_field_rejected_error(exception):
        reason = "upstream-request-field-rejected"
    elif _is_image_generation_tool_runtime_fallback_error(exception):
        reason = "image-generation-tool-runtime-fallback"
    elif _is_upstream_deployment_failover_error(exception):
        reason = "upstream-auth-or-balance"
    elif _is_upstream_gateway_bad_request_error(exception):
        reason = "upstream-gateway-bad-request"
    elif _is_upstream_request_body_storage_capacity_error(exception):
        reason = "upstream-request-body-capacity"
    elif _is_context_size_error(exception):
        # Name the branch.  A reader triaging from the trace cannot tell this
        # refusal from ``other``, and ``other`` is exactly how the CN sentence
        # read while it was still unmatched — which is what hid the missing
        # truncation retry behind an apparently generic client error.
        reason = "context-size-refused"
    elif _is_request_body_size_rejection_error(exception):
        reason = "upstream-request-body-too-large"
    elif _is_responses_schema_unsupported_error(exception):
        reason = "responses-schema-unsupported"
    elif _is_audio_input_unsupported_error(exception):
        reason = "audio-input-unsupported"
    elif _is_unreadable_audio_input_error(exception):
        reason = "invalid-audio-data"
    elif _is_upstream_request_unprocessable_error(exception):
        # The upstream's own generic refusal ("The request could not be
        # processed by the model").  Read as an image capability refusal it
        # claimed a chat-to-chat turn was a Responses request the route did not
        # support; the upstream said neither.
        reason = "upstream-request-unprocessable"
    elif _is_image_parameter_or_capability_bad_request_error(exception):
        reason = "image-parameter-or-capability-bad-request"
    elif _is_upstream_model_not_found_error(exception):
        # 404 for the model itself.  A trace that said ``other`` could not be
        # told apart from a request this router had never classified.
        reason = "upstream-model-not-found"
    elif _is_deployment_compatible_bad_request_error(exception):
        reason = "upstream-compatible-bad-request"
    elif _is_upstream_incomplete_terminal_error(exception):
        # The route ended the turn with its own terminal and no error attached.
        # Naming it here separates "the upstream stated an outcome" from a body
        # that simply stopped, which is a different cause to triage and a
        # different sentence for the reader.
        reason = "upstream-incomplete-terminal"
    elif getattr(exception, "stream_incomplete", False) and status_code is None:
        reason = "upstream-stream-incomplete"
    elif _is_route_cut_stream_error(exception):
        # Name the branch.  "other" is what this stop read as while it kept
        # arriving as an unclassified terminal failure, and a trace that says
        # only ``other`` is why the missing cooldown went unnoticed.
        reason = "upstream-truncated-stream"
    elif _is_local_stream_timeout_error(exception):
        # The local stream watchdog assigns 504 itself; reporting it as an
        # upstream status fabricates a gateway response that never arrived.
        phase = getattr(exception, _STREAM_START_TIMEOUT_PHASE_ATTR, None)
        if phase in (_STREAM_START_TIMEOUT_HEDGE_LOSS_PHASE, _STREAM_START_TIMEOUT_HEDGE_ABANDONED_PHASE):
            # The cooldown counter uses a timeout-shaped exception. Neither
            # an earlier answer nor a disconnect spent the timeout budget.
            reason = phase
            status_code = None
        else:
            reason = _exception_body_reason(exception)
    elif _exception_indicates_network_connectivity_error(exception):
        reason = "upstream-network-connectivity"
    elif _is_upstream_body_read_failure(exception):
        # "other" is how a read that failed with no sentence of its own read in
        # the trace, and that is why a client could be told the router could not
        # classify a stop the transport had described by its own class name.
        reason = "upstream-body-read-failed"
    elif status_code == 402:
        # Payment required is the upstream's own statement about this account,
        # not a transient class.  LiteLLM's ``APIError`` reached the temporary
        # branch below and the row read 上游临时不可用 for an account that had
        # already said its balance was zero.
        reason = "upstream-auth-or-balance"
    elif _is_upstream_http_route_error(exception):
        status = status_code or _nested_upstream_status_code(exception)
        reason = f"upstream-status-{status}"
    elif type(exception).__name__ in _UPSTREAM_TEMPORARY_ERROR_CLASS_NAMES:
        reason = "upstream-temporary-class"
    elif any(marker in text for marker in _UPSTREAM_TEMPORARY_ERROR_MARKERS):
        reason = "upstream-temporary-text"
    else:
        reason = "other"
    return {
        "class": type(exception).__name__,
        "status_code": status_code,
        "reason": reason,
        "text": _trace_module._sanitize_trace_text(text),
        "failed_deployment_id": _responses_execution_module._failed_deployment_id(exception),
        "failed_deployment_route_key": _responses_execution_module._failed_deployment_route_key(exception),
        "failed_deployment_order": _responses_execution_module._failed_deployment_order(exception),
        # The wire the failed attempt was actually dispatched on.  Without it a
        # refusal on a bridged chat call and a refusal of the native Responses
        # wire read the same in the trace, which is the difference between "this
        # route cannot serve Responses" and "this route broke after we adapted".
        "failed_deployment_surface": _responses_execution_module._failed_deployment_surface(
            exception
        ),
        "recovery_policy": _recovery_policy_for_exception(exception),
        # The wait the upstream itself stated, when it stated one.  The row and
        # the recovery pane read the same field, so no consumer re-parses the
        # envelope to say how long the queue asked for.
        **({"retry_after_seconds": wait} if (wait := _upstream_queue_wait_seconds(exception)) is not None else {}),
    }


def _stop_cause_is_named(exception: Exception) -> bool:
    """Whether this module can say *why* the turn stopped.

    The one authority on that is :func:`_trace_exception`, which already walks
    every classifier this package has and answers ``other`` only when none of
    them owns the stop.  Two reader-facing sentences depend on it: a stop with
    a cause may not be described as one the router could not classify, and a
    stop without one may not be described as a refusal the client earned.
    """

    return _trace_exception(exception).get("reason") != "other"


def _recovery_diagnostic(exception: Exception) -> dict[str, Any]:
    """Return a stable, secret-free explanation for local recovery status."""
    status_code = _exception_status_code(exception)
    text = _exception_text(exception)

    if _is_local_turn_refusal_error(exception):
        # This router refused, not a provider: a full concurrency pool carries
        # the words "concurrency limit", which the rate-limit branch below read
        # as an upstream asking for a wait.  The recovery tab then told the user
        # an upstream was throttling while every route was simply at the cap
        # this installation set -- and nothing upstream had been contacted.
        if _is_local_gateway_auth_rejection_error(exception):
            return {
                "kind": "local_gateway_auth",
                "title": "This router rejected the client key",
                "detail": (
                    "The request never reached a provider: this gateway did not "
                    "accept the caller's key. Change the client's key."
                ),
            }
        return {
            "kind": "local_capacity",
            "title": "This router's concurrency limit",
            "detail": (
                "Every route of this model was already serving as many requests "
                "at once as this installation allows, so the turn was not sent "
                "upstream. Nothing is broken at the provider; the turn waits for "
                "a running request to finish."
            ),
        }

    if any(marker in text for marker in _UPSTREAM_BALANCE_ERROR_MARKERS):
        result = {
            "kind": "billing",
            "title": "Billing or credit limit",
            "detail": "The upstream reported insufficient balance, quota, or credits.",
        }
    elif _is_request_body_size_rejection_error(exception):
        result = {
            "kind": "request_size",
            "title": "Request body too large",
            "detail": (
                "An upstream refused this request body by size. Start a new task "
                "so the conversation sent upstream is smaller."
            ),
        }
    elif _is_upstream_relay_capacity_error(exception):
        result = {
            "kind": "relay_capacity",
            "title": "Upstream account pool unavailable",
            "detail": (
                "The upstream has no available accounts or channels for this route."
            ),
        }
    elif _is_upstream_model_unavailable_error(exception):
        result = {
            "kind": "upstream_model_unavailable",
            "title": "Upstream model temporarily unavailable",
            "detail": "The upstream reported that this route cannot currently serve the model.",
        }
    elif _is_upstream_channel_refused_error(exception):
        result = {
            "kind": "upstream_channel_refused",
            "title": "The station's upstream channel refused",
            "detail": (
                "The station behind this route answered with its own upstream "
                "error: the channel it selected refused the turn. The route's "
                "key was accepted, and the next attempt may reach another "
                "channel, so this route is not parked."
            ),
        }
    elif _is_upstream_queue_wait_error(exception):
        queue_wait = _upstream_queue_wait_seconds(exception)
        result = {
            "kind": "upstream_queued",
            "title": "The upstream queued this model",
            "detail": (
                "The upstream accepted the route's credential and put this "
                "model in its own queue"
                + (
                    f"; it stated a {queue_wait:g} s wait before the next "
                    "attempt"
                    if queue_wait is not None
                    else "; it stated no wait for the next attempt"
                )
                + ". Nothing is broken at this route and no account needs "
                "signed in again."
            ),
        }
    elif _is_upstream_account_restricted_error(exception):
        result = {
            "kind": "account_restricted",
            "title": "Upstream account restricted",
            "detail": (
                "The upstream refused the account behind this route, so the "
                "route is parked and another route answers."
            ),
        }
    elif _is_upstream_client_version_rejected_error(exception):
        result = {
            "kind": "upstream_client_outdated",
            "title": "Upstream route client out of date",
            "detail": (
                "The route's own channel runs a client too old to serve this "
                "model, so the route is parked and another route answers."
            ),
        }
    elif _is_upstream_model_unpriced_error(exception):
        result = {
            "kind": "upstream_model_unpriced",
            "title": "Upstream model has no price configured",
            "detail": (
                "The station behind this route refuses this model because its "
                "administrator has not priced it, so the route is parked and "
                "another route answers."
            ),
        }
    elif _is_upstream_tool_history_rejected_error(exception):
        result = {
            "kind": "tool_history_rejected",
            "title": "Replayed tool records incomplete",
            "detail": (
                "The upstream refused this replay because a tool call has no "
                "matching output. Start a new task after the interrupted tool "
                "call so the history sent upstream is complete."
            ),
        }
    elif _is_encrypted_replay_refused_error(exception):
        result = {
            "kind": "encrypted_replay_refused",
            "title": "Encrypted history unreadable",
            "detail": (
                "The route's upstream account did not mint this conversation's "
                "encrypted reasoning or subagent messages, so it cannot decrypt "
                "them. Another route that did mint them answers the same "
                "history; start a new task if none can."
            ),
        }
    elif status_code in (401, 403) or any(
        marker in text
        for marker in (
            "authentication",
            "unauthorized",
            "api key",
            "invalid key",
            "permission denied",
            "access denied",
        )
    ):
        result = {
            "kind": "authentication",
            "title": "Authentication rejected",
            "detail": "Check the provider API key and account permissions.",
        }
    elif _is_local_shutdown_exception(exception):
        # The route is healthy and the upstream answered; this process closed
        # the stream while it was being replaced.  Reporting "network" here
        # sends the user to inspect a provider that did nothing wrong.
        result = {
            "kind": "local_shutdown",
            "title": "Router restarting",
            "detail": (
                "The router was restarting while this turn was streaming, so the "
                "response was cut short. Send the message again."
            ),
        }
    elif _is_route_cut_stream_error(exception):
        # The route answered and then closed the body mid-stream. Saying
        # "network" here sends the user to inspect connectivity that is fine;
        # saying "unknown" hides that this route is the thing to skip.
        result = {
            "kind": "truncated_stream",
            "title": "Upstream cut the response short",
            "detail": (
                "The upstream closed this response before it finished writing "
                "it, so the route is parked and another route answers."
            ),
        }
    elif _exception_indicates_network_connectivity_error(exception):
        result = {
            "kind": "network",
            "title": "Network connection failed",
            "detail": "LiteLLM cannot currently reach the upstream service.",
        }
    elif status_code == 429 or any(
        marker in text
        for marker in (
            "rate limit",
            "too many requests",
            "concurrency limit",
            "retry later",
            "try again later",
        )
    ):
        if _is_quota_window_rate_limit_error(exception):
            result = {
                "kind": "rate_limit_window",
                "title": "Rate limit window closed",
                "detail": (
                    "The upstream named a reset beyond the retry horizon, so this "
                    "route is parked until that window closes instead of being "
                    "retried first on every request."
                ),
            }
        else:
            result = {
                "kind": "rate_limit",
                "title": "Rate limited",
                "detail": "The upstream is asking LiteLLM to wait before trying again.",
            }
    elif _is_local_stream_timeout_error(exception) or _exception_indicates_timeout_or_long_wait(exception):
        result = {
            "kind": "timeout",
            "title": "Upstream timed out",
            "detail": "The upstream did not complete within the configured time.",
        }
    elif _is_no_deployments_available_error(exception):
        result = {
            "kind": "unknown",
            "title": "No healthy route",
            "detail": "No configured upstream route is currently available.",
        }
    elif status_code is not None and status_code >= 500:
        result = {
            "kind": "unknown",
            "title": "Upstream service unavailable",
            "detail": "The upstream returned a temporary server error.",
        }
    else:
        result = {
            "kind": "unknown",
            "title": "Recovery is retrying",
            "detail": "LiteLLM is waiting for the upstream to become available.",
        }

    if status_code is not None:
        result["status_code"] = status_code
    return result


def _coerce_order(value: Any) -> Optional[_RouteOrder]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 1
        try:
            number = float(text)
        except ValueError:
            return None
        if not math.isfinite(number):
            return None
        return int(number) if number.is_integer() else number
    return None


def _exception_status_code(exception: Exception) -> Optional[int]:
    def coerce(value: Any) -> Optional[int]:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if 100 <= value <= 999 else None
        if isinstance(value, float) and value.is_integer():
            value = int(value)
            return value if 100 <= value <= 999 else None
        if isinstance(value, str) and re.fullmatch(r"\s*[1-9]\d{2}\s*", value):
            return int(value)
        return None

    def mapping_status(value: Any) -> Optional[int]:
        if not isinstance(value, dict):
            return None
        for key in ("status_code", "status", "http_status", "http_status_code"):
            status = coerce(value.get(key))
            if status is not None:
                return status
        error = value.get("error")
        if isinstance(error, dict):
            for key in ("status_code", "status", "http_status", "http_status_code"):
                status = coerce(error.get(key))
                if status is not None:
                    return status
        return None

    for candidate in (
        getattr(exception, "status_code", None),
        getattr(exception, "status", None),
        mapping_status(getattr(exception, "body", None)),
        mapping_status(getattr(exception, "error", None)),
    ):
        status = coerce(candidate)
        if status is not None:
            return status
    response = getattr(exception, "response", None)
    for candidate in (
        getattr(response, "status_code", None),
        getattr(response, "status", None),
        mapping_status(getattr(response, "body", None)),
        mapping_status(getattr(response, "json", None)),
    ):
        status = coerce(candidate)
        if status is not None:
            return status
    return None


_NESTED_UPSTREAM_STATUS_PATTERN = re.compile(
    # ``403: {...}`` is the shape LiteLLM's OpenAI-compatible client emits when
    # it turns a server refusal into a connection error.  The labelled forms
    # cover the other spellings the same wrapper produces.
    r"(?:"
    r"\b(?:http(?:\s+status)?|status(?:\s+code)?|error(?:\s+code)?)\D{0,3}([4-9]\d\d)\b"
    r"|(?:^|[-\s])([4-9]\d\d)\s*:"
    r")",
    re.IGNORECASE,
)


def _nested_upstream_status_code(exception: Exception) -> Optional[int]:
    """The HTTP status an error wrapper carried, when the wrapper hid it.

    A transport wrapper answers ``status_code`` for itself, so an upstream that
    replied "403" inside an ``APIConnectionError`` reads as a network failure.
    The distinction matters: a connection that never reached a server is a
    transient outage worth waiting through, while a server that answered with a
    refusal will answer the same way on the next attempt and belongs in the
    route's cooldown accounting.  Only a status this error's own text spells
    out counts, so a plain connection failure stays a connection failure.
    """

    if _exception_status_code(exception) is not None:
        return None
    pending = [exception]
    seen: set[int] = set()
    while pending:
        candidate = pending.pop()
        candidate_id = id(candidate)
        if candidate_id in seen:
            continue
        seen.add(candidate_id)
        match = _NESTED_UPSTREAM_STATUS_PATTERN.search(_exception_text(candidate))
        if match is not None:
            try:
                return int(match.group(1) or match.group(2))
            except ValueError:
                return None
        for attr in ("__cause__", "__context__", "original_exception"):
            nested = getattr(candidate, attr, None)
            if isinstance(nested, Exception) and id(nested) not in seen:
                pending.append(nested)
    return None


def _duration_unit_seconds(value: float, unit: Optional[str]) -> float:
    unit = (unit or "seconds").strip().lower()
    if unit in {"m", "min", "mins", "minute", "minutes"}:
        return value * 60.0
    return value


def _parse_retry_after_seconds(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        seconds = float(value)
        return seconds if seconds >= 0 and seconds < float("inf") else None
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if not text:
        return None
    try:
        seconds = float(text)
        return seconds if seconds >= 0 and seconds < float("inf") else None
    except ValueError:
        pass
    match = re.search(
        r"(?:retry-after|retry\s+after|retry\s+again\s+in|try\s+again\s+in)"
        r"\s*[:=]?\s*(\d+(?:\.\d+)?)\s*"
        r"(seconds?|secs?|s|minutes?|mins?|m)?",
        text,
    )
    if not match:
        return None
    seconds = _duration_unit_seconds(float(match.group(1)), match.group(2))
    return seconds if seconds >= 0 and seconds < float("inf") else None


def _quota_reset_cooldown_horizon_seconds() -> float:
    value = os.getenv(_QUOTA_RESET_COOLDOWN_HORIZON_SECONDS_ENV, "").strip()
    if not value:
        return _QUOTA_RESET_COOLDOWN_HORIZON_DEFAULT_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        return _QUOTA_RESET_COOLDOWN_HORIZON_DEFAULT_SECONDS
    return max(0.0, parsed)


def _quota_reset_absolute_seconds(text: str) -> Optional[float]:
    """Seconds until the absolute reset time a 429 names, if it names one.

    Providers state a window reset as a wall-clock moment ("reset at 2030-01-02
    03:04:05 utc+8"), which is not a duration: the same message means a
    different wait at every second it is read.  The offset is honored when the
    message carries one, because a station that answers in local time would
    otherwise be read as UTC and the wait would be wrong by the offset — the
    difference between parking a route for the stated window and parking it for
    hours.  A time already in the past is returned as 0.0 so a stale cached
    message never extends a cooldown.
    """

    match = re.search(
        r"(\d{4})-(\d{2})-(\d{2})"
        r"[ tT]+"
        r"(\d{1,2}):(\d{2})(?::(\d{2}))?"
        r"\s*(utc|gmt|z)?\s*([+-]\s*\d{1,2}(?::?\d{2})?)?",
        text,
        re.IGNORECASE,
    )
    if match is None:
        return None
    hour, minute = int(match.group(4)), int(match.group(5))
    second = int(match.group(6) or 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    offset = match.group(8)
    tzinfo = timezone.utc
    if offset:
        normalized = offset.replace(" ", "")
        sign = -1 if normalized.startswith("-") else 1
        digits = normalized.lstrip("+-")
        if ":" in digits:
            offset_hours, _, offset_minutes = digits.partition(":")
        elif len(digits) > 2:
            offset_hours, offset_minutes = digits[:-2], digits[-2:]
        else:
            offset_hours, offset_minutes = digits, "0"
        try:
            tzinfo = timezone(
                sign
                * timedelta(hours=int(offset_hours or 0), minutes=int(offset_minutes or 0))
            )
        except ValueError:
            # Not an offset a clock can have (a day or more): the digits after
            # the time were something else, so the stamp is read as UTC, the
            # way it is when no offset is written.  ``timezone`` is what
            # refuses it, and it used to sit below this handler -- so upstream
            # text with such a token raised out of error classification.
            tzinfo = timezone.utc
    try:
        reset_at = datetime(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            hour,
            minute,
            second,
            tzinfo=tzinfo,
        )
    except ValueError:
        return None
    try:
        remaining = (reset_at - datetime.now(timezone.utc)).total_seconds()
    except (OverflowError, OSError, ValueError):
        return None
    return max(0.0, remaining)


def _quota_reset_relative_seconds(text: str) -> Optional[float]:
    """Seconds a 429 states as a wait for its own reset, if it states one.

    A gateway states the same window as a duration ("quota resets in 30
    minutes") rather than a wall-clock moment.  Both say when the route is
    ready again, so both are read here; only the wall-clock form needs the
    offset arithmetic in :func:`_quota_reset_absolute_seconds`.
    """

    match = re.search(
        r"(?:reset|resets|available\s+again|try\s+again|retry)\s*"
        r"(?:at|in|after|on)?\s*[:=]?\s*"
        r"(\d+(?:\.\d+)?)\s*"
        r"(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b",
        text,
        re.IGNORECASE,
    )
    if match is None:
        return None
    value = float(match.group(1))
    unit = match.group(2).lower()
    if unit.startswith("h"):
        value *= 3600.0
    elif unit.startswith("m"):
        value *= 60.0
    return value if value >= 0 and value < float("inf") else None


def _exception_quota_reset_seconds(exception: Exception) -> Optional[float]:
    """How long a 429 that states its own window reset says the route is out.

    Returns ``None`` when the answer refuses only this moment (a plain burst
    limit with no reset statement), which is what keeps the ``recovery``
    default honest: an answer that never said when it would be ready is still
    retried rather than parked.
    """

    text = _exception_text(exception)
    if not text:
        return None
    lowered = text.lower()
    if not any(marker in lowered for marker in _UPSTREAM_QUOTA_RESET_MARKERS):
        return None
    absolute = _quota_reset_absolute_seconds(text)
    if absolute is not None:
        return absolute
    relative = _quota_reset_relative_seconds(text)
    if relative is not None:
        return relative
    return _exception_retry_after_seconds(exception)


def _is_quota_window_rate_limit_error(exception: Exception) -> bool:
    """Whether a rate-limit answer named a reset beyond the retry horizon.

    The horizon is the boundary between "busy right now" and "out until the
    window rolls": inside it the route is retried as before, beyond it the
    route is cooled so the next request does not pay the same refusal first.
    """

    if _exception_status_code(exception) != 429:
        return False
    reset_seconds = _exception_quota_reset_seconds(exception)
    if reset_seconds is None:
        return False
    return reset_seconds > _quota_reset_cooldown_horizon_seconds()


def _header_retry_after_seconds(headers: Any) -> Optional[float]:
    if headers is None:
        return None
    values: list[Any] = []
    getter = getattr(headers, "get", None)
    if callable(getter):
        values.extend([getter("Retry-After"), getter("retry-after")])
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                values.append(value)
    for value in values:
        seconds = _parse_retry_after_seconds(value)
        if seconds is not None:
            return seconds
    return None


def _exception_retry_after_seconds(exception: Exception) -> Optional[float]:
    for attr in ("retry_after", "retry_after_seconds"):
        seconds = _parse_retry_after_seconds(getattr(exception, attr, None))
        if seconds is not None:
            return seconds
    for headers in (
        getattr(exception, "headers", None),
        getattr(getattr(exception, "response", None), "headers", None),
    ):
        seconds = _header_retry_after_seconds(headers)
        if seconds is not None:
            return seconds
    return _parse_retry_after_seconds(_exception_text(exception))


def _route_exhaustion_retry_delay_for_exception(
    exception: Exception,
    configured_delay_seconds: float,
) -> float:
    if configured_delay_seconds <= 0:
        return 0.0
    queue_wait = (
        _upstream_queue_wait_seconds(exception)
        if _is_upstream_queue_wait_error(exception)
        else None
    )
    if queue_wait is not None:
        # The queued upstream stated its own wait.  Retrying before it drains
        # pays the same envelope again, and the same-route round exists to wait
        # this out rather than to poll a backlog.
        return max(
            configured_delay_seconds,
            min(queue_wait, _STREAM_ROUTE_EXHAUSTION_RETRY_AFTER_MAX_SECONDS),
        )
    if _exception_status_code(exception) != 429:
        return configured_delay_seconds
    retry_after = _exception_retry_after_seconds(exception)
    if retry_after is None:
        return configured_delay_seconds
    capped_retry_after = min(retry_after, _STREAM_ROUTE_EXHAUSTION_RETRY_AFTER_MAX_SECONDS)
    return max(configured_delay_seconds, capped_retry_after)


def _is_upstream_deployment_failover_error(exception: Exception) -> bool:
    if _is_terminal_prompt_or_policy_error(exception):
        return False
    status_code = _exception_status_code(exception)
    if status_code in (401, 402, 403):
        return True
    if _is_ssl_verification_error(exception):
        return True
    text = _exception_text(exception)
    return any(marker in text for marker in _UPSTREAM_BALANCE_ERROR_MARKERS)


def _is_upstream_http_route_error(exception: Exception) -> bool:
    """An HTTP failure that did not reject the caller's request body.

    Unknown status codes belong to the route that returned them. A short list
    of body/validation statuses retains its request-error treatment; spelling
    each gateway's other codes must not be required to advance or park a route.
    Local authentication and explicit body/policy verdicts keep their own paths.
    """

    if (
        _is_local_gateway_auth_rejection_error(exception)
        or _is_local_shutdown_exception(exception)
        or _is_no_deployments_available_error(exception)
        or _is_context_size_error(exception)
        or _is_request_body_size_rejection_error(exception)
        or _is_terminal_prompt_or_policy_error(exception)
    ):
        return False
    status = _exception_status_code(exception)
    if status is None:
        status = _nested_upstream_status_code(exception)
    if status == 404:
        text = _exception_text(exception).lower()
        generic_not_found = re.search(r"\bnot found\b", text)
        route_context = any(
            marker in text
            for marker in (
                "account",
                "api",
                "channel",
                "deployment",
                "endpoint",
                "model",
                "provider",
                "resource",
                "route",
            )
        )
        if generic_not_found and not route_context:
            return False
    return status is not None and status >= 400 and status not in {400, 409, 422}


def _exception_indicates_network_connectivity_error(exception: Exception) -> bool:
    if _is_ssl_verification_error(exception):
        return False
    text = _exception_text(exception)
    exception_class = type(exception).__name__.lower()
    if exception_class in {
        "apiconnectionerror",
        "connecterror",
        "connectionerror",
        "networkerror",
    }:
        return True
    if not text:
        return False
    return any(
        marker in text
        for marker in (
            "api connection error",
            "apiconnectionerror",
            "connecterror",
            "error sending request",
            "error sending a request",
            "cannot connect to host",
            "failed to connect",
            "connection refused",
            "connection reset",
            "connection aborted",
            "connection closed",
            "connection lost",
            "server disconnected",
            "network is unreachable",
            "network unreachable",
            "no route to host",
            "temporary failure in name resolution",
            "name or service not known",
            "nodename nor servname provided",
        )
    )


_NETWORK_CONNECTIVITY_MARKER_ATTR = "_young_router_network_connectivity"

#: Failures that mean the upstream was never reached at all.  Deliberately
#: narrower than ``_exception_indicates_network_connectivity_error``: that table
#: also holds "connection reset", "connection closed" and "stream ended", which
#: describe a body this proxy had already been handed, and those must keep the
#: network policy (keep the route, another attempt may resume).  Only wording
#: that can appear before a single byte of response travelled belongs here.
_UPSTREAM_UNREACHABLE_ERROR_MARKERS = (
    "cannot connect to host",
    "connect call failed",
    "failed to connect",
    "connection refused",
    "connect timeout",
    "connecttimeout",
    "connection timed out",
    "network is unreachable",
    "network unreachable",
    "no route to host",
    "temporary failure in name resolution",
    "name or service not known",
    "nodename nor servname provided",
)


def _is_upstream_unreachable_error(exception: Exception) -> bool:
    """Whether this attempt never reached the upstream it was addressed to.

    ``_is_network_recovery_exception`` answers a different question -- "should
    the client's stream stay open while another attempt runs" -- and it is true
    for a dropped body as well.  This one answers "was this host ever there",
    and only the connect-phase shapes qualify: DNS, the handshake, the TLS
    exchange, and the wait for the response head.  A route that answered and
    then dropped, reset, or truncated keeps the network policy.
    """

    if _is_local_shutdown_exception(exception):
        return False
    if _is_ssl_verification_error(exception):
        # A certificate this proxy rejected is a configuration answer, not an
        # outage: the host is reachable and the route needs its certificate or
        # its hostname fixed before a replay can mean anything.
        return False

    pending = [exception]
    seen: set[int] = set()
    while pending:
        candidate = pending.pop()
        candidate_id = id(candidate)
        if candidate_id in seen:
            continue
        seen.add(candidate_id)
        text = _exception_text(candidate)
        if text and any(
            marker in text for marker in _UPSTREAM_UNREACHABLE_ERROR_MARKERS
        ):
            return True
        for attr in ("__cause__", "__context__", "original_exception"):
            nested = getattr(candidate, attr, None)
            if isinstance(nested, Exception) and id(nested) not in seen:
                pending.append(nested)
    return False


def _is_network_recovery_exception(exception: Exception) -> bool:
    """Return whether a route failure should keep the client stream in recovery.

    A sanitized upstream exception intentionally replaces the original message,
    so preserve an explicit marker when that wrapper is created.  The textual
    check also covers wrappers produced by LiteLLM before they reach this
    module.  This worker's own teardown is never a connectivity condition: the
    socket really did close, but nothing about the upstream became unreachable.
    """

    if _is_local_shutdown_exception(exception) or _is_ssl_verification_error(exception):
        return False
    # An upstream that answered with a refusal was reachable, even if the
    # adapter calls it a connection error or an earlier attempt disconnected.
    # The router's own empty-pool 429, on the other hand, has no upstream reply.
    status = _exception_status_code(exception)
    if (
        status is not None and 400 <= status < 500
        and not _is_no_deployments_available_error(exception)
    ) or _nested_upstream_status_code(exception) is not None:
        return False

    pending = [exception]
    seen: set[int] = set()
    while pending:
        candidate = pending.pop()
        candidate_id = id(candidate)
        if candidate_id in seen:
            continue
        seen.add(candidate_id)
        if bool(getattr(candidate, _NETWORK_CONNECTIVITY_MARKER_ATTR, False)):
            return True
        if _exception_indicates_network_connectivity_error(candidate):
            return True
        text = _exception_text(candidate)
        if (
            "upstream connection lost" in text
            or "temporary network connectivity error" in text
        ):
            return True
        for attr in ("__cause__", "__context__", "original_exception"):
            nested = getattr(candidate, attr, None)
            if isinstance(nested, Exception) and id(nested) not in seen:
                pending.append(nested)
    return False


def _is_route_cut_stream_error(exception: Exception) -> bool:
    """Whether a half-written body is the *route's* failure, not an outage.

    Every decision that acts on a truncated body asks this one question, so the
    ordering is stated once instead of at each call site.  A body that stopped
    mid-framing *and* carries a connectivity cause anywhere in its chain is an
    outage this machine is on the wrong side of: the stream stays open through
    the recovery poll and the route is not quarantined.  Only a body that
    stopped mid-framing with no connectivity cause is the route's own fault --
    it answered, cut the turn, and would cut the next one too.

    ``_is_upstream_truncated_stream_error`` is the text-level reading and is
    exported for the terminal-event branches; this is the routing decision.
    """

    if not _is_upstream_truncated_stream_error(exception):
        return False
    if _is_local_shutdown_exception(exception):
        # This worker closed the body, not the upstream.
        return False
    return not _is_network_recovery_exception(exception)


def _is_upstream_incomplete_terminal_error(exception: Exception) -> bool:
    """Whether the route *ended* the turn with its own incomplete terminal.

    A Responses upstream can stop a stream at ``response.incomplete`` or
    ``response.cancelled`` instead of ``response.completed``.  That is not a
    silent route: the upstream stated an outcome, and
    ``streaming._responses_incomplete_stream_exception`` keeps that frame in
    ``exception.body["terminal_event"]``.

    The distinction matters twice.  Read as a generic retryable cut, the turn
    reached the reader as "the route stopped answering while streaming", which
    is false -- it answered, with an outcome.  Read as an ordinary failed frame,
    it could overwrite a *named* upstream refusal (an error frame carries its
    own type/code/message, and the classifiers for those already exist), so a
    terminal that names an error is deliberately not this shape.
    """

    if isinstance(exception, _HistoricalNotesWithoutAnswer):
        return True
    if not (
        getattr(exception, "responses_stream_incomplete", False)
        or getattr(exception, "stream_incomplete", False)
    ):
        return False
    body = getattr(exception, "body", None)
    terminal = body.get("terminal_event") if isinstance(body, dict) else None
    if not isinstance(terminal, dict):
        return False
    if (
        terminal.get("error_code")
        or terminal.get("error_type")
        or terminal.get("error_message")
    ):
        return False
    return (
        terminal.get("type") in {"response.incomplete", "response.cancelled"}
        or str(terminal.get("status") or "").strip().lower()
        in {"incomplete", "cancelled"}
    )


def _is_ssl_verification_error(exception: Exception) -> bool:
    text = _exception_text(exception)
    if not text:
        return False
    return any(
        marker in text
        for marker in (
            "ssl: certificate_verify_failed",
            "certificate_verify_failed",
            "ssl certificate verify failed",
            "certificate verify failed",
            "certificate verification failed",
            "ssl verification failed",
            "ssl verify failed",
            "sslcertverificationerror",
            "unable to get local issuer certificate",
            "self signed certificate",
            "self-signed certificate",
            "hostname mismatch",
            "certificate has expired",
            "tlsv1 alert unknown ca",
        )
    )


def _is_cloudflare_browser_signature_block_error(exception: Exception) -> bool:
    status_code = _exception_status_code(exception)
    text = _exception_text(exception)
    if status_code not in (400, 403) and "error 1010" not in text:
        return False
    return any(
        marker in text
        for marker in (
            "cloudflare error 1010",
            "error 1010",
            "browser's signature",
            "browser signature",
            "site owner has blocked access",
            "access based on your browser",
        )
    )


def _should_retry_with_browser_compatible_headers(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> bool:
    return (
        _is_cloudflare_browser_signature_block_error(exception)
        and not _responses_request_module._request_forces_browser_compatible_headers(request_kwargs)
    )


def _is_image_generation_tool_runtime_fallback_error(exception: Exception) -> bool:
    return getattr(exception, "image_generation_tool_runtime_fallback", False) is True


def _is_image_generation_tool_capability_error(exception: Exception) -> bool:
    if getattr(
        exception,
        _IMAGE_GENERATION_TOOL_CAPABILITY_UNSUPPORTED_ATTR,
        False,
    ) is True:
        return True
    if _exception_status_code(exception) not in (400, 404, 422):
        return False
    if _is_terminal_prompt_or_policy_error(exception):
        return False
    if _is_responses_schema_unsupported_error(exception):
        return False
    text = _exception_text(exception)
    if not text:
        return False
    mentions_image_tool = any(
        marker in text
        for marker in (
            "image_generation",
            "image generation",
            "image_generation_tool",
            "image generation tool",
            "imagegen",
            "gpt-image",
        )
    )
    if not mentions_image_tool:
        return False
    return any(
        marker in text
        for marker in (
            "unsupported tool",
            "unsupported tool type",
            "unsupported_tool",
            "tool not supported",
            "tool is not supported",
            "tool unsupported",
            "unknown tool",
            "invalid tool type",
            "tool type is invalid",
            "not available",
            "isn't available",
            "is not available",
            "not directly exposed",
            "does not support",
            "doesn't support",
            "not support image",
            "requires an image model",
            "no access to",
            "without access to",
        )
    )


def _is_image_generation_all_deployments_unsupported_error(
    exception: Exception,
) -> bool:
    return getattr(
        exception,
        _IMAGE_GENERATION_TOOL_ALL_UNSUPPORTED_ATTR,
        False,
    ) is True


_IMAGE_GENERATION_TOOL_EXHAUSTED_REQUESTS: dict[str, float] = {}


def _mark_image_generation_all_deployments_unsupported(
    exception: Exception,
    request_kwargs: Optional[dict] = None,
) -> None:
    from . import image_generation as _image_generation_module

    message = _image_generation_module._image_generation_tool_unavailable_message()
    if isinstance(request_kwargs, dict):
        now = time.monotonic()
        for request_id in (
            _trace_request_id(request_kwargs),
            _litellm_call_id(request_kwargs),
        ):
            if isinstance(request_id, str) and request_id.strip():
                _IMAGE_GENERATION_TOOL_EXHAUSTED_REQUESTS[request_id] = now
        cutoff = now - 900.0
        for request_id, observed_at in list(_IMAGE_GENERATION_TOOL_EXHAUSTED_REQUESTS.items()):
            if observed_at < cutoff:
                _IMAGE_GENERATION_TOOL_EXHAUSTED_REQUESTS.pop(request_id, None)
        metadata = (
            _request_context_module._request_metadata_dict(
                request_kwargs, "litellm_metadata"
            )
            or {}
        )
        updated_metadata = metadata.copy()
        updated_metadata[_IMAGE_GENERATION_TOOL_ALL_UNSUPPORTED_METADATA_KEY] = True
        request_kwargs["litellm_metadata"] = updated_metadata
    try:
        setattr(exception, _IMAGE_GENERATION_TOOL_ALL_UNSUPPORTED_ATTR, True)
        setattr(exception, "status_code", 400)
        setattr(exception, "message", message)
        exception.args = (message,)
    except Exception:
        pass


def _image_generation_tool_exhausted_for_request(
    request_kwargs: Optional[dict],
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    now = time.monotonic()
    cutoff = now - 900.0
    for request_id, observed_at in list(_IMAGE_GENERATION_TOOL_EXHAUSTED_REQUESTS.items()):
        if observed_at < cutoff:
            _IMAGE_GENERATION_TOOL_EXHAUSTED_REQUESTS.pop(request_id, None)
    return any(
        isinstance(request_id, str)
        and request_id.strip()
        and request_id in _IMAGE_GENERATION_TOOL_EXHAUSTED_REQUESTS
        for request_id in (
            _trace_request_id(request_kwargs),
            _litellm_call_id(request_kwargs),
        )
    )


def _is_terminal_prompt_or_policy_error(exception: Exception) -> bool:
    status_code = _exception_status_code(exception)
    if status_code is not None and status_code < 400:
        return False
    text = _exception_text(exception)
    if not text:
        return False
    if any(
        marker in text
        for marker in (
            "content_policy",
            "content policy",
            "content-policy",
            "contentpolicy",
            # Azure OpenAI words the same refusal as "filtered due to the Azure
            # OpenAI content management policy", which matched none of the
            # spellings above: the stop reached the client as one nothing here
            # had classified, so the turn was retried against the identical
            # prompt instead of naming the refusal.
            "content management policy",
            "content filtering",
            "content filter",
            "policy_violation",
            "policy violation",
            "safety policy",
            "safety system",
            "safety guidelines",
            "safety_violation",
            "prompt violates",
            "prompt violation",
            "violates our policy",
            "violates the policy",
            "violates policy",
            "violates safety",
            "violates content",
            "request violates",
            "input violates",
            "blocked by safety",
            "blocked for safety",
            "blocked due to safety",
            "blocked_content",
            "content moderation",
            "moderation blocked",
            "unsafe prompt",
            "unsafe content",
            "considered high risk",
            "classified as high risk",
            "high-risk request",
            "high risk request",
            "not allowed by policy",
            "disallowed content",
            "disallowed prompt",
            "responsible ai policy",
            "policy reasons",
        )
    ):
        return True
    return type(exception).__name__ in {
        "ContentPolicyViolationError",
        "ModerationError",
    }


# The refusal sentences this proxy's upstreams write in Chinese.  They say the
# same thing as the English markers above -- the route's own content guard
# rejected this generation -- but none of those spellings appear in them.  Live
# 2026-12-09 08:50: two relays answered 400 "非常抱歉，生成的图片可能违反了关于与
# 第三方内容相似性的防护限制", and because this proxy could only read them with
# the English list, one was traced as an image-parameter refusal
# (``image-parameter-or-capability-bad-request``) and the other stopped the
# image walk as an unclassified policy stop.  The list is deliberately narrow:
# every marker names a content/safety verdict, never a parameter.
#
# ``image_generation._response_is_image_generation_policy_refusal`` keeps its own
# list for the *answer text* of a hosted image-generation tool: that one decides
# whether a completed response counts as the tool's refusal, and it must not
# inherit words this error-side reader needs.
_CONTENT_SAFEGUARD_REFUSAL_TEXT_MARKERS = (
    "内容政策",
    "内容安全",
    "安全策略",
    "相似性",
    "防护限制",
    "违反政策",
    "不符合政策",
    "违规内容",
)


def _is_content_safeguard_refusal_error(exception: Exception) -> bool:
    """Whether the route's own content/safety guard is what refused the request.

    This answers *what the route said*, which is the question a trace reason
    answers.  It is not the walk's ``_is_terminal_prompt_or_policy_error``: that
    one decides whether the same bytes must stop the turn, and adding wording to
    it would silently change failover for every chat turn.  Here the extra
    markers only name the refusal language this build of LiteLLM does not know.
    """

    if _is_terminal_prompt_or_policy_error(exception):
        return True
    status_code = _exception_status_code(exception)
    if status_code is not None and status_code < 400:
        return False
    text = _exception_text(exception)
    if not text:
        return False
    return any(
        marker in text for marker in _CONTENT_SAFEGUARD_REFUSAL_TEXT_MARKERS
    )


def _is_subscription_input_unsupported_error(exception: Exception) -> bool:
    if _exception_status_code(exception) != 400:
        return False
    text = _exception_text(exception)
    return (
        "user subscription sharing supports text, image, and file input" in text
        and "remove unsupported content" in text
    )


def _is_audio_input_unsupported_error(exception: Exception, request_data: Optional[dict] = None) -> bool:
    if _exception_status_code(exception) != 400:
        return False
    if "audio input is not supported by this model" in _exception_text(exception):
        return True
    if not _is_subscription_input_unsupported_error(exception):
        return False
    from .audio_input import has_audio

    return has_audio(request_data)


def _is_unreadable_audio_input_error(exception: Exception) -> bool:
    if _exception_status_code(exception) != 400:
        return False
    text = _exception_text(exception)
    return "invalid_audio_data" in text or "we couldn't read the audio input" in text


def _is_upstream_request_unprocessable_error(exception: Exception) -> bool:
    """Whether the upstream said it could not process the request it was sent.

    A relay passes Gemini's generic refusal through unchanged: "The request
    could not be processed by the model. Please retry; if the error persists,
    reduce the size of the prompt or conversation history."  The sentence names
    no image and no Responses wire, so classifying it as an image capability
    refusal made a chat-to-chat turn read as 上游不支持 Responses 请求格式.  It
    is a request-level refusal a sibling route can still answer, which is why
    the failover walk treats it like the other 400s above.
    """

    if _exception_status_code(exception) not in (400, 422):
        return False
    if _is_terminal_prompt_or_policy_error(exception):
        return False
    text = _exception_text(exception)
    if not text:
        return False
    return "could not be processed by the model" in text


def _is_image_parameter_or_capability_bad_request_error(exception: Exception) -> bool:
    if _exception_status_code(exception) not in (400, 422):
        return False
    if _is_content_safeguard_refusal_error(exception):
        # A route's content guard is a verdict on what it produced, not on a
        # field of the request: reading its "违反了…防护限制" sentence as an
        # image parameter refusal is how one relay's similarity stop was traced
        # as an unsupported ``size``/capability (live 2026-12-09 08:50).
        return False
    if _is_responses_schema_unsupported_error(exception):
        return False
    if _is_subscription_input_unsupported_error(exception):
        return False
    text = _exception_text(exception)
    if not text:
        return False
    # ``size``, ``quality``, ``resolution`` and ``dimension`` describe a text
    # request too -- "reduce the size of the prompt" is the upstream asking for
    # a shorter history, not an Images parameter.  Only a marker that names an
    # image, or the parameter phrase itself, identifies an image refusal.
    image_markers = (
        "image",
        "images/",
        "image_generation",
        "gpt-image",
        "dall-e",
        "output_format",
        "output format",
        "output_compression",
        "invalid size",
        "unsupported size",
        "size must",
        "invalid quality",
        "unsupported quality",
        "invalid dimensions",
        "unsupported dimensions",
        "invalid aspect ratio",
        "unsupported aspect ratio",
    )
    if not any(marker in text for marker in image_markers):
        return False
    return any(
        marker in text
        for marker in (
            "unsupported tool",
            "unsupported tool type",
            "unsupported_tool",
            "tool not supported",
            "tool is not supported",
            "tool unsupported",
            "unknown tool",
            "invalid tool",
            "invalid tool type",
            "image_generation tool",
            "image generation tool",
            "image_generation_tool",
            "image generation is not available",
            "image_generation is not available",
            "image_generation not available",
            "invalid model name",
            "model not found",
            "requires an image model",
            "unsupported model",
            "not support",
            "not supported",
            "unsupported",
            "unknown parameter",
            "unrecognized parameter",
            "unsupported parameter",
            "unsupported value",
            "invalid parameter",
            "invalid_request_error",
            "bad_response_status_code",
            "invalid size",
            "unsupported size",
            "size must",
            "invalid quality",
            "unsupported quality",
            "invalid output_format",
            "unsupported output_format",
            "invalid output format",
            "unsupported output format",
            "invalid dimensions",
            "unsupported dimensions",
            "invalid aspect ratio",
            "unsupported aspect ratio",
            "expected one of",
            "must be one of",
            "should be one of",
            "valid values",
            "allowed values",
        )
    )


#: The exception classes a route's own content guard raises through LiteLLM's
#: mapping.  ``ContentPolicyViolationError`` is the one a relay's
#: ``content_policy_violation`` body maps to; ``ModerationError`` is the spelling
#: other builds of the same mapper use.
_IMAGES_ROUTE_REFUSAL_CLASS_NAMES = frozenset(
    {
        "ContentPolicyViolationError",
        "ModerationError",
    }
)

#: The class the images walk reports such a refusal as.  It is the exception's
#: own nearest ancestor (``ContentPolicyViolationError`` subclasses
#: ``BadRequestError``), so the attempt keeps its real 400 and the group's
#: ``BadRequestErrorRetries`` policy -- never a retry of the deployment that
#: just refused the image it generated.
_IMAGES_ROUTE_REFUSAL_WALK_KIND = "BadRequestError"


def _is_images_route_scoped_content_refusal(
    exception: Exception,
    request_kwargs: Optional[dict] = None,
    function_name: Any = None,
) -> bool:
    """Whether a standalone Images attempt ended on that route's own content guard.

    The OpenAI Images API is not a chat surface: every deployment generates its
    own image, so a safety verdict belongs to the picture *that* route produced,
    not to the prompt the caller sent.  One relay refusing a generation for
    "similarity to third-party content" says nothing about the sibling that has
    not drawn anything yet, and the live incident of 2026-12-09 07:05 is exactly
    that shape: ``wawapii`` refused the edit under its content policy while
    ``flux-code`` of the same group stood healthy and was never asked.

    Only a standalone Images call qualifies.  On a chat or Responses wire the
    same exception still means the prompt itself was refused, which is the
    terminal stop ``_is_terminal_prompt_or_policy_error`` names.
    """

    if not isinstance(exception, Exception):
        return False
    if not _request_is_standalone_image_generation(request_kwargs or {}, function_name):
        return False
    status_code = _exception_status_code(exception)
    # A 5xx is the route failing, not its guard answering; the ordinary
    # transport and status handling already owns those.
    if status_code is not None and status_code >= 500:
        return False
    names = {cls.__name__ for cls in type(exception).__mro__}
    # A relay that maps its guard to the plain 400 carries the verdict only in
    # its sentence; the class check keeps the mapped exception independent of
    # wording, the text check keeps a relay's own mapping from escaping.
    if names & _IMAGES_ROUTE_REFUSAL_CLASS_NAMES:
        return True
    return _is_content_safeguard_refusal_error(exception)


def _images_route_refusal_walk_classification(
    exception: Exception,
    outcome: dict,
    request_kwargs: Optional[dict] = None,
    function_name: Any = None,
) -> Optional[dict]:
    """The attempt outcome the images walk needs to pass a route's refusal on.

    LiteLLM's Rust core derives a failed attempt's terminality from the class
    names in this outcome: ``ContentPolicyViolationError`` in the list ends the
    walk at that deployment (``FailureKind``), so no sibling of the same order
    is ever asked -- the client sees 400 and "No fallback was attempted" while
    the rest of the group is healthy.  The outcome is the router's *decision
    input*, not the record of the stop: the exception, the request row and the
    trace keep the upstream's own class and sentence, and the caller still
    receives the route's refusal once every candidate has answered.

    The replacement kind is the exception's nearest ancestor that LiteLLM
    already knows, and the list drops exactly the guard's own class names, so
    the attempt keeps its 400 and its retry policy while the walk may reach the
    next deployment.  Who may be asked is still the pool's and the group's own
    policy: this changes terminality alone, and the retry budget stays whatever
    ``BadRequestErrorRetries`` says (0 in this installation, so one attempt per
    deployment).
    """

    if not _is_images_route_scoped_content_refusal(
        exception,
        request_kwargs,
        function_name,
    ):
        return None
    classes = [
        str(name)
        for name in (outcome.get("classes") or ())
        if name not in _IMAGES_ROUTE_REFUSAL_CLASS_NAMES
    ]
    if _IMAGES_ROUTE_REFUSAL_WALK_KIND not in classes:
        # No ancestor says 400: an unclassified guard class.  Reporting it as a
        # plain API error still lets the walk advance without inventing a
        # retry policy the exception never had.
        return {"kind": "APIError", "classes": classes}
    return {"kind": _IMAGES_ROUTE_REFUSAL_WALK_KIND, "classes": classes}


def _request_contains_hosted_web_search_tool(request_kwargs: Optional[dict]) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    tools = request_kwargs.get("tools")
    if not isinstance(tools, list):
        return False
    return any(
        isinstance(tool, dict)
        and tool.get("type")
        in (_HOSTED_WEB_SEARCH_TOOL_TYPES | _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES)
        for tool in tools
    )


def _is_native_responses_web_search_unsupported_error(
    exception: Exception,
    request_kwargs: Optional[dict] = None,
) -> bool:
    status_code = _exception_status_code(exception)
    if status_code is not None and status_code not in {400, 404, 422}:
        return False
    if _is_terminal_prompt_or_policy_error(exception):
        return False
    text = _exception_text(exception)
    if not text:
        return False
    # A provider may wrap quota, auth, transport, or backend-search failures
    # in a 400/422 ``invalid_request_error`` that also repeats the requested
    # web-search type.  Those are not capability evidence and must not poison
    # the short negative probe memory.
    if (
        _is_upstream_deployment_failover_error(exception)
        or _is_network_recovery_exception(exception)
        or any(
            marker in text
            for marker in (
                *_UPSTREAM_BALANCE_ERROR_MARKERS,
                *_UPSTREAM_TEMPORARY_ERROR_MARKERS,
                "quota",
                "credit",
                "billing",
                "authentication",
                "unauthorized",
                "permission",
                "forbidden",
                "api key",
                "timed out",
                "timeout",
                "temporarily",
                "provider search",
                "search provider",
                "provider-search",
                "fetch failed",
                "search failed",
                "search error",
                "exa",
                "tavily",
                "brave search",
                "duckduckgo",
            )
        )
    ):
        return False
    request_has_hosted_web_search = _request_contains_hosted_web_search_tool(
        request_kwargs
    )
    if not any(
        marker in text
        for marker in (
            "web_search",
            "web search",
            "web_search_preview",
            "hosted web search",
        )
    ) and not request_has_hosted_web_search:
        return False
    return any(
        marker in text
        for marker in (
            "unsupported",
            "not supported",
            "does not support",
            "not support",
            "unsupported tool",
            "invalid tool",
            "unknown tool",
            "unrecognized tool",
            "tool type",
            "invalid_request_error",
            "not found",
            "unrecognized",
            "unknown",
            # Some OpenAI-compatible gateways reject Hosted web-search
            # declarations at schema validation time instead of returning a
            # conventional "unsupported tool" message. Keep these markers
            # behind the web-search guard above so unrelated schema errors do
            # not enter the web-search bridge.
            "input_schema",
            "input schema",
            "schema type error",
            "类型错误",
        )
    )


def _is_upstream_gateway_bad_request_error(exception: Exception) -> bool:
    if _exception_status_code(exception) != 400:
        return False
    text = _exception_text(exception)
    if not all(marker in text for marker in _UPSTREAM_HTML_BAD_REQUEST_MARKERS):
        return False
    if "openaiexception" in text or "openai exception" in text:
        return True
    return all(
        marker in text for marker in _LITELLM_MODEL_GROUP_FALLBACK_EXHAUSTED_MARKERS
    )


def _is_upstream_request_body_storage_capacity_error(exception: Exception) -> bool:
    """Recognize the route-local gateway capacity rejection seen on large bodies."""
    if _exception_status_code(exception) not in {400, 413}:
        return False
    return "request body storage capacity exhausted" in _exception_text(exception)


def _is_structured_codex_compaction_body_capacity_error(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> bool:
    """A signed compaction body may be too large for one gateway, not the model."""
    return (
        _responses_request_module._request_has_structured_codex_compaction(
            request_kwargs
        )
        and _is_upstream_request_body_storage_capacity_error(exception)
    )


def _is_request_scoped_priority_deployment_failover_error(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> bool:
    """Allow known compaction capability/storage rejections to advance routes.

    A compaction capability failure belongs to the probed deployment, not to
    the signed request: when another candidate deployment exists the request
    must advance to it. Only after every candidate has failed does the caller
    surface the explicit ``upstream_compaction_unsupported`` protocol error.
    """
    return (
        _is_codex_compaction_capability_unsupported_error(exception)
        or _is_priority_deployment_failover_error(exception)
        or _is_structured_codex_compaction_body_capacity_error(
            exception,
            request_kwargs,
        )
    )


def _is_request_body_size_rejection_error(exception: Exception) -> bool:
    """Whether an upstream explicitly refused this request body by size.

    HTTP 413 is the route's own, explicit answer that this body cannot fit
    through it.  The same bytes will not fit later, and no cooldown or recovery
    wait can shrink them, so the failure belongs to the request rather than to
    the route.  A gateway that reports its own storage-capacity failure keeps
    the existing failover treatment (a structured compaction body may fit
    another gateway), and a structured compaction transport error is never
    inferred as a size limit.

    An OpenAI-compatible worker that refuses an over-large body with HTTP 400
    states the same verdict in its own words.  Only a 413 carries the limit as
    protocol, so a gateway-local 400 without a known size sentence is left to
    the ordinary route treatment; the sentences below are the ones an upstream
    uses to say "these bytes, not this route".
    """

    status_code = _exception_status_code(exception)
    if status_code == _REQUEST_BODY_SIZE_REJECTED_STATUS_CODE:
        return not _is_upstream_request_body_storage_capacity_error(exception)
    if status_code != 400:
        return False
    if _is_upstream_request_body_storage_capacity_error(exception):
        return False
    if _is_context_size_error(exception):
        # A context-window refusal names tokens, not bytes, and the length is
        # the conversation's own; it must not be read as a body limit.
        return False
    text = _exception_text(exception)
    return any(marker in text for marker in _REQUEST_BODY_SIZE_REJECTION_MARKERS)


def _remember_request_body_size_rejection(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> None:
    """Record on the request that a route refused its body by size.

    Route failover must still be able to reach a gateway with a larger body
    limit, so the rejection is remembered per request instead of ending the
    turn: once every candidate has answered the same way, the request is
    unservable and the route recovery poll must not hold the client open for
    the configured recovery window retrying identical bytes.
    """

    if not _is_request_body_size_rejection_error(exception):
        return
    if not isinstance(request_kwargs, dict):
        return
    # The same marking path also receives a raw deployment marker; only a real
    # request dict may carry the sticky flag.
    if not any(
        key in request_kwargs for key in ("input", "messages", "model", "call_type")
    ):
        return
    metadata = (
        _request_context_module._request_metadata_dict(
            request_kwargs,
            "litellm_metadata",
        )
        or {}
    )
    if metadata.get(_REQUEST_BODY_SIZE_REJECTED_METADATA_KEY) is True:
        return
    updated_metadata = metadata.copy()
    updated_metadata[_REQUEST_BODY_SIZE_REJECTED_METADATA_KEY] = True
    request_kwargs["litellm_metadata"] = updated_metadata


def _request_body_size_rejected(request_kwargs: Optional[dict]) -> bool:
    """Whether this request already hit an explicit upstream size rejection."""

    if not isinstance(request_kwargs, dict):
        return False
    containers: List[Any] = [request_kwargs]
    litellm_params = request_kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        containers.append(litellm_params)
    for container in containers:
        for metadata_key in ("litellm_metadata", "metadata"):
            metadata = _request_context_module._request_metadata_dict(
                container,
                metadata_key,
            )
            if (
                isinstance(metadata, dict)
                and metadata.get(_REQUEST_BODY_SIZE_REJECTED_METADATA_KEY) is True
            ):
                return True
    return False


def _is_context_size_error(exception: Exception) -> bool:
    text = _exception_text(exception)
    if not text:
        return False
    if type(exception).__name__ == "ContextWindowExceededError":
        return True
    if "max_output_tokens" in text and not any(
        marker in text
        for marker in (
            "max_input_tokens",
            "input tokens",
            "prompt tokens",
            "context length",
            "context window",
            "maximum context",
        )
    ):
        return False
    if any(
        marker in text
        for marker in (
            "maximum context length",
            "context length exceeded",
            "context window exceeded",
            "exceeds the context window",
            "exceeded context window",
            "context length limit",
            "context window limit",
            "prompt is too long",
            "prompt too long",
            "input is too long",
            "input too long",
            "too many input tokens",
            "too many prompt tokens",
            "reduce the length of the input",
            "reduce your input",
            "tokens exceeds the model",
            "tokens exceed the model",
            # A CN endpoint states the same refusal in its own words.  The
            # English markers above never matched it, so the sentence fell
            # through to the bare ``status_code in {400, ...}`` rule and the
            # turn ended as an unclassified client error (traced as ``other``)
            # instead of advancing to a peer route.
            "超出模型长度上限",
            "精简对话",
        )
    ):
        return True
    return bool(
        re.search(
            r"\b(?:input|prompt|context)\b.{0,80}\b(?:tokens?|length|window)\b.{0,80}\b(?:exceed|exceeds|exceeded|too long|larger than|greater than|maximum|limit)",
            text,
        )
        or re.search(
            r"\b(?:exceed|exceeds|exceeded|too long|larger than|greater than)\b.{0,80}\b(?:input|prompt|context)\b.{0,80}\b(?:tokens?|length|window)\b",
            text,
        )
    )


def _deployment_id_from_request(request_kwargs: Optional[dict]) -> Optional[str]:
    model_info = _request_context_module._request_model_info(request_kwargs)
    deployment_id = model_info.get("id")
    if isinstance(deployment_id, str) and deployment_id.strip():
        return deployment_id
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(request_kwargs, metadata_key)
        if not metadata:
            continue
        nested_model_info = metadata.get("model_info")
        if isinstance(nested_model_info, dict):
            deployment_id = nested_model_info.get("id")
            if isinstance(deployment_id, str) and deployment_id.strip():
                return deployment_id
    return None


def _deployment_route_key_from_request(request_kwargs: Optional[dict]) -> Optional[str]:
    request_kwargs = request_kwargs or {}
    model_info = _request_context_module._request_model_info(request_kwargs)
    route_key = model_info.get("route_key")
    api_base = _responses_request_module._request_api_base(request_kwargs)
    if not api_base and isinstance(route_key, str) and route_key.strip():
        return route_key
    litellm_params = _as_dict(request_kwargs.get("litellm_params"))
    has_deployment_context = bool(
        model_info.get("id")
        or model_info.get("provider")
        or model_info.get("api_key_name")
        or model_info.get("order") is not None
        or litellm_params.get("model")
        or litellm_params.get("api_base")
        or request_kwargs.get("custom_llm_provider")
    )
    if not has_deployment_context:
        return None
    provider = _first_not_none(
        model_info.get("provider"),
        request_kwargs.get("custom_llm_provider"),
    )
    model_group = _request_public_model(request_kwargs)
    model = _first_not_none(
        litellm_params.get("model"),
        model_info.get("model"),
        request_kwargs.get("model"),
    )
    order = None
    if model_info.get("order") is not None or litellm_params.get("order") is not None:
        order = _deployment_order_from_request(request_kwargs)
    return _deployment_route_key(
        model_group=model_group,
        provider=provider,
        model=model,
        api_base=api_base,
        api_key_name=model_info.get("api_key_name"),
        order=order,
    )


def _order_from_route_key(route_key: Any) -> Optional[_RouteOrder]:
    if not isinstance(route_key, str):
        return None
    match = re.search(
        r"(?:^|/)\s*order\s*=\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(?:/|$)",
        route_key,
    )
    if match is None:
        return None
    return _coerce_order(match.group(1))


def _deployment_order_from_request(request_kwargs: Optional[dict]) -> Optional[_RouteOrder]:
    request_kwargs = request_kwargs or {}
    order = _coerce_order(request_kwargs.get("order"))
    if order is not None:
        return order
    has_deployment_context = False
    saw_defaultable_order = False
    saw_invalid_order = False
    for section_name in ("litellm_params", "model_info"):
        section = request_kwargs.get(section_name)
        if not isinstance(section, dict):
            continue
        has_deployment_context = has_deployment_context or any(
            section.get(key) is not None
            for key in ("id", "provider", "api_key_name", "model", "api_base")
        )
        if "order" not in section or section.get("order") is None:
            saw_defaultable_order = True
            order = _order_from_route_key(section.get("route_key"))
            if order is not None:
                return order
            continue
        order = _coerce_order(section.get("order"))
        if order is not None:
            return order
        saw_invalid_order = True
    model_info = _request_context_module._request_model_info(request_kwargs)
    has_deployment_context = has_deployment_context or any(
        model_info.get(key) is not None
        for key in ("id", "provider", "api_key_name", "model", "api_base")
    )
    if "order" in model_info:
        order = _coerce_order(model_info.get("order"))
        if order is not None:
            return order
        saw_invalid_order = True
    route_key_order = _order_from_route_key(model_info.get("route_key"))
    if route_key_order is not None:
        return route_key_order
    target_order = _coerce_order(request_kwargs.get("_target_order"))
    if target_order is not None:
        return target_order
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(request_kwargs, metadata_key)
        if not metadata:
            continue
        nested_model_info = metadata.get("model_info")
        if isinstance(nested_model_info, dict):
            has_deployment_context = has_deployment_context or any(
                nested_model_info.get(key) is not None
                for key in ("id", "provider", "api_key_name", "model", "api_base")
            )
            if "order" not in nested_model_info or nested_model_info.get("order") is None:
                saw_defaultable_order = True
                order = _order_from_route_key(nested_model_info.get("route_key"))
                if order is not None:
                    return order
                continue
            order = _coerce_order(nested_model_info.get("order"))
            if order is not None:
                return order
            saw_invalid_order = True
    if saw_invalid_order:
        return None
    if has_deployment_context or saw_defaultable_order:
        return 1
    return None


def _request_allows_failed_deployment_order(request_kwargs: Optional[dict]) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    if "order" in request_kwargs or "_target_order" in request_kwargs:
        return True
    if isinstance(request_kwargs.get("litellm_params"), dict):
        return True
    model_info = request_kwargs.get("model_info")
    if isinstance(model_info, dict) and "order" in model_info:
        return True
    if isinstance(model_info, dict) and _order_from_route_key(model_info.get("route_key")) is not None:
        return True
    request_model_info = _request_context_module._request_model_info(request_kwargs)
    if isinstance(request_model_info, dict) and "order" in request_model_info:
        return True
    if isinstance(request_model_info, dict) and _order_from_route_key(request_model_info.get("route_key")) is not None:
        return True
    return False


def _mark_endpoint_surface_failover(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> None:
    """Mark a 404/405 as this route's wire being wrong, not the route failing.

    A route that declares a fallback wire is tried on the client's protocol
    first.  When the upstream answers the endpoint itself with 404/405 (MiniMax's
    ``/v1/messages`` beside a working ``/v1/chat/completions`` is the live
    example), the same route must be asked again on its declared wire.  The
    generic helper marks that when the error is raised inside its call, but a
    streamed Messages turn raises while the client iterates the returned
    stream, outside that call.  The failure then reached the ordinary deployment
    failover, paid a cooldown and advanced to the next order tier -- the route
    the user had just put first was never tried on the wire it declared.

    Only a route that explicitly declares a different fallback wire is marked:
    a fixed route has nothing else to try, and a route that already failed on
    its declared wire must advance to a sibling.
    """

    if getattr(exception, "upstream_surface_unsupported", False):
        return
    if _exception_status_code(exception) not in (404, 405):
        return
    current_surface = _request_current_upstream_surface(
        request_kwargs
    ) or _normalized_request_surface(
        getattr(exception, "failed_deployment_surface", None)
    )
    if not current_surface:
        return
    model_info = _request_context_module._request_model_info(request_kwargs)
    if not isinstance(model_info, dict) or not model_info:
        marker = _selected_deployment_marker_from_box()
        marker_info = marker.get("model_info") if isinstance(marker, dict) else None
        if isinstance(marker_info, dict):
            model_info = marker_info
    if not isinstance(model_info, dict):
        return
    configured_surface = _normalized_request_surface(
        model_info.get(_UPSTREAM_URL_SURFACE_KEY)
    )
    protocol_mode = str(
        model_info.get(
            _UPSTREAM_PROTOCOL_MODE_KEY,
            _UPSTREAM_PROTOCOL_MODE_FALLBACK,
        )
    ).strip().lower()
    if (
        protocol_mode != _UPSTREAM_PROTOCOL_MODE_FALLBACK
        or not configured_surface
        or configured_surface == current_surface
    ):
        return
    try:
        exception.upstream_surface_unsupported = True  # type: ignore[attr-defined]
    except Exception:
        pass


def _mark_exception_for_deployment_failover(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> None:
    try:
        setattr(
            exception,
            _ROUTE_FAILURE_POLICY_ATTR,
            _recovery_policy_for_exception(exception),
        )
    except Exception:
        pass
    _remember_request_body_size_rejection(exception, request_kwargs)
    # LiteLLM can invoke this hook with a request copy from the previous
    # deployment while the exception already carries the route that actually
    # failed.  Applying that stale marker here used to overwrite the request
    # with route A, then exclude route A even though route B had returned the
    # error; the next ordered fallback consequently selected A again.  A
    # marker may update the request only when it names the same route as an
    # existing failure identity.  When the exception has no identity yet, the
    # marker remains the authoritative selected route as before.
    failed_id_from_exception = _responses_execution_module._failed_deployment_id(
        exception
    )
    selected_marker = _selected_deployment_marker_from_box()
    selected_marker_id = None
    if isinstance(selected_marker, dict):
        selected_marker_info = selected_marker.get("model_info")
        if isinstance(selected_marker_info, dict):
            selected_marker_id = selected_marker_info.get("id")
    if (
        not failed_id_from_exception
        or not selected_marker_id
        or selected_marker_id == failed_id_from_exception
    ):
        _apply_current_selected_deployment_to_request(request_kwargs)
    # The request now names the route that actually failed (or still held the
    # authoritative selection), so a wire mismatch can be judged against that
    # route's declared fallback rather than a stale request copy.
    _mark_endpoint_surface_failover(exception, request_kwargs)
    # The attempt that held this route's slot is over, whatever comes next: the
    # hop this exception starts claims again (and asking for a slot this turn
    # already holds refreshes it), so releasing here cannot under-count. Without
    # it, every turn that failed over left its slot on the failed route counted
    # for the whole lease window -- observed live 2026-11-04: three turns that
    # refused on one route and were served by a sibling left three leases behind,
    # and that is exactly the traffic a refusing route produces.
    _release_request_concurrency_slots(request_kwargs, deployment_only=True)
    pool_answered = _is_no_deployments_available_error(exception)
    # An exception identity is stronger than every request copy.  In
    # particular, do not let a stale request's id or route key replace a
    # failure id supplied by LiteLLM's selected-deployment callback.
    deployment_id = None if pool_answered else failed_id_from_exception
    request_deployment_id = _deployment_id_from_request(request_kwargs)
    route_key = _responses_execution_module._failed_deployment_route_key(exception)
    if not deployment_id:
        deployment_id = request_deployment_id
    if not route_key and (
        not failed_id_from_exception or request_deployment_id == failed_id_from_exception
    ):
        route_key = _deployment_route_key_from_request(request_kwargs)
    remembered_route = None
    if not deployment_id or not route_key:
        remembered_route = _remembered_attempt_route(request_kwargs)
        if remembered_route:
            remembered_id = remembered_route.get("deployment_id")
            if not deployment_id:
                deployment_id = remembered_id
            if not route_key and remembered_id == deployment_id:
                route_key = remembered_route.get("route_key")
    # The pool answering "nothing available" is not a route failure: the
    # deployment the request was last pointed at was never contacted, so naming
    # it here would exclude the only route of a single-route group on every
    # round -- the poll then answers locally for its whole window while the
    # router's own cooldown is the only thing keeping the route out (live
    # 2026-11-12: two rounds, five seconds, no upstream contact at all).
    _record_image_generation_tool_unsupported(exception, request_kwargs)
    _record_web_search_tool_unsupported(exception, request_kwargs)
    if deployment_id and not pool_answered and not getattr(exception, "failed_deployment_id", None):
        try:
            exception.failed_deployment_id = deployment_id  # type: ignore[attr-defined]
        except Exception:
            pass
    if route_key and not getattr(exception, "failed_deployment_route_key", None):
        try:
            exception.failed_deployment_route_key = route_key  # type: ignore[attr-defined]
        except Exception:
            pass
    # A route that gates on the client that called it refuses every replay the
    # same way, so the verdict is remembered for that route and the client's own
    # marks are sent with the next attempt.  Read after the failure identity is
    # stamped: the mark belongs to the route that actually answered.
    _client_fingerprint_module.remember(exception, request_kwargs)
    # The hedge's next sibling must be a route this turn has not asked yet; the
    # route that just answered is not a sibling for the same bytes.  A pool
    # answering "nothing available" named no route at all, so it records none.
    if deployment_id and not pool_answered:
        _remember_refused_deployment(request_kwargs, deployment_id)
    deployment_order = _responses_execution_module._failed_deployment_order(exception)
    if deployment_order is None and isinstance(selected_marker, dict):
        marker_info = selected_marker.get("model_info")
        marker_params = selected_marker.get("litellm_params")
        marker_id = marker_info.get("id") if isinstance(marker_info, dict) else None
        if marker_id == deployment_id:
            marker_order = (
                marker_info.get("order") if isinstance(marker_info, dict) else None
            )
            if marker_order is None and isinstance(marker_params, dict):
                marker_order = marker_params.get("order")
            deployment_order = _coerce_order(marker_order)
            if deployment_order is None and isinstance(marker_info, dict):
                deployment_order = _order_from_route_key(marker_info.get("route_key"))
    if deployment_order is None and isinstance(remembered_route, dict) and remembered_route.get("order") is not None:
        # The rebuilt request carries no deployment context, so the order read
        # above is this proxy's default rather than the route's own.
        if remembered_route.get("deployment_id") == deployment_id:
            deployment_order = _coerce_order(remembered_route.get("order"))
    if deployment_order is None and (
        not failed_id_from_exception or request_deployment_id == deployment_id
    ) and _request_allows_failed_deployment_order(request_kwargs):
        deployment_order = _deployment_order_from_request(request_kwargs)
    if deployment_order is None:
        deployment_order = _order_from_route_key(route_key)
    deployment_surface = _request_current_upstream_surface(request_kwargs) or (
        remembered_route.get("surface") if isinstance(remembered_route, dict) else None
    )
    if deployment_surface and not getattr(
        exception, "failed_deployment_surface", None
    ):
        try:
            exception.failed_deployment_surface = deployment_surface  # type: ignore[attr-defined]
        except Exception:
            pass
    if (
        deployment_order is not None
        and (
            _request_allows_failed_deployment_order(request_kwargs)
            or bool(failed_id_from_exception or route_key)
        )
        and getattr(exception, "failed_deployment_order", None) is None
    ):
        try:
            exception.failed_deployment_order = deployment_order  # type: ignore[attr-defined]
        except Exception:
            pass
    should_sync_exclusions = (
        not pool_answered
        and not _is_local_stream_timeout_error(exception)
        and not _is_local_shutdown_exception(exception)
        and (
            not _should_retry_same_deployment_before_fallback(exception)
            or _same_deployment_retry_exhausted(exception)
        )
    )
    protocol_surface_failover = _is_upstream_surface_failover_error(exception)
    if should_sync_exclusions and not protocol_surface_failover:
        _sync_failed_deployment_exclusions(
            request_kwargs, exception, deployment_id=deployment_id
        )
    try:
        exception.num_retries = 0  # type: ignore[attr-defined]
    except Exception:
        pass
    _trace_module._route_trace(
        "deployment_failover_marked",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=deployment_id,
        route_key=route_key,
        deployment_order=deployment_order,
        request=_trace_module._trace_request_summary(request_kwargs),
        exception=_trace_exception(exception),
    )
    # This hop's refusal has to reach the request log, and nothing above will
    # report it: LiteLLM's failure callback never runs for a stream that failed
    # after it started, and a turn that recovers on the next route reports only
    # its success.  The reason is kept on the in-flight row here and written
    # when the router demonstrably moves on -- or when the turn ends in an error.
    # Writing it now would also do it while a reader is simply closing the body.
    _remember_failed_hop(exception, request_kwargs)
    if _protocol_fallback_attempt_active(request_kwargs):
        _mark_protocol_fallback_failure(exception, request_kwargs)
        return
    if protocol_surface_failover:
        return
    if not _protocol_fallback_failure_recorded(request_kwargs):
        _record_deployment_failure_for_cooldown(exception, request_kwargs)


def _mark_exception_for_upstream_surface_failover(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> None:
    if (
        _is_forced_tool_choice_unsupported_error(exception, request_kwargs)
        and _can_relax_tool_choice(request_kwargs)
    ):
        _mark_protocol_fallback_relax_tool_choice(request_kwargs)
    try:
        exception.upstream_surface_unsupported = True  # type: ignore[attr-defined]
    except Exception:
        pass
    _mark_exception_for_deployment_failover(exception, request_kwargs)


def _protocol_fallback_attempt_active(
    request_kwargs: Optional[dict],
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    from_surface = _normalized_request_surface(
        request_kwargs.get(_PROTOCOL_FALLBACK_FROM_SURFACE_KEY)
    )
    if not from_surface:
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs,
            "litellm_metadata",
        ) or {}
        from_surface = _normalized_request_surface(
            metadata.get(_PROTOCOL_FALLBACK_FROM_SURFACE_KEY)
        )
    current_surface = _request_current_upstream_surface(request_kwargs)
    return bool(
        from_surface
        and current_surface
        and current_surface != from_surface
    )


def _mark_protocol_fallback_failure(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> None:
    if _protocol_fallback_failure_recorded(request_kwargs):
        return
    if getattr(exception, _PROTOCOL_FALLBACK_FAILURE_RECORDED_ATTR, False):
        return
    try:
        setattr(exception, _PROTOCOL_FALLBACK_FAILURE_RECORDED_ATTR, True)
    except Exception:
        pass
    recovery_policy = _recovery_policy_for_exception(exception)
    if recovery_policy == _RECOVERY_POLICY_COOLDOWN and isinstance(request_kwargs, dict):
        marker = {
            "deployment_id": (
                _responses_execution_module._failed_deployment_id(exception)
                or _deployment_id_from_request(request_kwargs)
            ),
            "route_key": (
                _responses_execution_module._failed_deployment_route_key(exception)
                or _deployment_route_key_from_request(request_kwargs)
            ),
        }
        request_kwargs[_PROTOCOL_FALLBACK_FAILURE_RECORDED_KEY] = marker
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs,
            "litellm_metadata",
        ) or {}
        updated_metadata = metadata.copy()
        updated_metadata[_PROTOCOL_FALLBACK_FAILURE_RECORDED_KEY] = marker
        request_kwargs["litellm_metadata"] = updated_metadata
    # Count the completed protocol pair once only when its configured policy
    # permits cooldown accounting. A deterministic request error records
    # neither a deployment failure nor a marker that could suppress a later,
    # genuinely transient wrapper failure.
    _record_deployment_failure_for_cooldown(
        exception,
        request_kwargs,
        force=True,
    )
    _clear_protocol_fallback_cache_for_request(request_kwargs)


def _exception_excluded_deployment_ids(exception: Exception) -> set[str]:
    excluded = getattr(exception, "excluded_deployment_ids", None)
    if isinstance(excluded, (list, tuple, set)):
        return {item for item in excluded if isinstance(item, str)}
    return set()


def _sync_failed_deployment_exclusions(
    request_kwargs: Optional[dict],
    exception: Exception,
    *,
    deployment_id: Optional[str] = None,
) -> None:
    excluded_ids = set(_CURRENT_EXCLUDED_DEPLOYMENT_IDS.get() or ())
    excluded_ids.update(_exception_excluded_deployment_ids(exception))
    if isinstance(request_kwargs, dict):
        excluded_ids.update(_responses_request_module._request_excluded_deployment_ids(request_kwargs))
    failed_id = deployment_id or _responses_execution_module._failed_deployment_id(exception)
    if (
        failed_id
        and not _is_local_stream_timeout_error(exception)
        and not _is_local_shutdown_exception(exception)
        and (
            not _should_retry_same_deployment_before_fallback(exception)
            or _same_deployment_retry_exhausted(exception)
        )
    ):
        excluded_ids.add(failed_id)
    if excluded_ids:
        if isinstance(request_kwargs, dict):
            serialized = sorted(excluded_ids)
            request_kwargs["_excluded_deployment_ids"] = serialized
            metadata = request_kwargs.get("litellm_metadata")
            if isinstance(metadata, dict):
                metadata = metadata.copy()
                metadata["excluded_deployment_ids"] = serialized
                request_kwargs["litellm_metadata"] = metadata
        _CURRENT_EXCLUDED_DEPLOYMENT_IDS.set(excluded_ids)
        try:
            exception.excluded_deployment_ids = sorted(excluded_ids)  # type: ignore[attr-defined]
        except Exception:
            pass


def _is_priority_deployment_failover_error(exception: Exception) -> bool:
    if _is_model_concurrency_rejection_error(exception):
        # The route is busy, not broken: this attempt belongs to some other
        # deployment of the group, and another hop would have taken it if the
        # pool had reported it as unavailable in the first place.  It never
        # reaches a provider, so it is checked before every textual classifier.
        return True
    if _is_codex_compaction_capability_unsupported_error(exception):
        # The probed deployment cannot satisfy the encrypted remote-compaction
        # contract. That is this deployment's capability failure: advance to
        # another candidate deployment when one exists instead of treating the
        # whole request as a terminal client error.
        return True
    if _is_request_body_size_rejection_error(exception):
        # Body limits are gateway-local: the same bytes may fit another
        # candidate route, so an explicit size rejection advances the request
        # instead of ending the turn on the first gateway.
        return True
    if _is_context_size_error(exception):
        # A length refusal keeps its own handling: the same deployment is
        # retried once with native ``truncation: auto`` before the turn is
        # allowed to end.  That retry is why this branch returns False — a
        # failover here would exclude the route before it could truncate, and
        # would let a second refusal advance to a peer and loop.
        return False
    if _is_terminal_prompt_or_policy_error(exception):
        return False
    if _is_image_generation_all_deployments_unsupported_error(exception):
        return False
    if _is_image_generation_tool_runtime_fallback_error(exception):
        return True
    if _is_upstream_surface_failover_error(exception):
        return True
    if getattr(exception, "stream_incomplete", False):
        return True
    if _is_route_cut_stream_error(exception):
        # The route answered and then closed the body mid-framing.  The turn the
        # reader was consuming is over, but the route is what failed: another
        # deployment can serve the replay, and the caller must advance to it
        # (and park this one) instead of ending on the cut.  Without this, a
        # stream read error never reached the failover path at all -- it had no
        # deployment marker and no predicate owned it, so the recovery poll
        # replayed a seed no round could dispatch until the client gave up
        # (live 2026-11-18: 213 empty rounds, 17 minutes of keepalives).
        return True
    if _is_upstream_body_read_failure(exception):
        # The same fault with the transport detail missing: reading an accepted
        # response failed and no sentence names framing.  A sibling can serve
        # the bytes; the read that died cannot.
        return True
    if _is_encrypted_replay_refused_error(exception):
        # This route's account cannot read the signed history it was sent, but
        # a sibling whose organization minted those items can.  Advance instead
        # of ending the turn on a stop the user cannot act on.
        return True
    if _is_upstream_relay_capacity_error(exception):
        # The station's channel pool is empty, which the policy already reads as
        # "another attempt can reach another channel".  Without this the attempt
        # was not dispatchable: the recovery poll opened on a cooldown-policy
        # seed and produced empty rounds until the window expired.
        return True
    if _is_upstream_model_unavailable_error(exception):
        return True
    if _is_upstream_channel_refused_error(exception):
        # The station's channel can differ per attempt, and a sibling route may
        # answer the same bytes: advance instead of ending the turn here.
        return True
    if _is_upstream_session_rejected_error(exception):
        # The route's own credential is what the upstream refused, even though
        # the adapter reports it as a 400.  No replay changes that answer, and a
        # sibling deployment can still serve the same bytes, so the route is
        # parked and the turn advances.
        return _recovery_policy_setting(
            _RECOVERY_POLICY_REQUEST_ERROR_ENV,
            _RECOVERY_POLICY_COOLDOWN,
        )
    if _is_upstream_account_restricted_error(exception):
        # This attempt cannot be answered by the route that refused its own
        # account; another candidate deployment still can.
        return True
    if _is_upstream_client_version_rejected_error(exception):
        # The route's channel client is too old for this model.  A sibling of
        # the same group answered the identical bytes, so the attempt advances
        # instead of ending the turn on the stale route.
        return True
    if _is_upstream_model_unpriced_error(exception):
        # The station has no price for this model, so it refuses every attempt
        # on this route while a sibling of the same group can answer.  The
        # attempt advances instead of ending the turn on the station's empty
        # price table.
        return True
    if _is_upstream_tool_history_rejected_error(exception):
        # This route refuses the replayed tool history; a peer may accept it.
        return True
    if _is_upstream_request_field_rejected_error(exception):
        # A wire implementation detail -- a container this proxy builds, or a
        # key litellm adds -- is what the route refused.  A sibling of the same
        # group may validate a different payload shape, so the attempt advances
        # instead of ending the turn on the route whose validator is strictest.
        return True
    if _is_upstream_deployment_failover_error(exception):
        return True
    if _is_upstream_gateway_bad_request_error(exception):
        return True
    if _is_audio_input_unsupported_error(exception):
        return True
    if _is_subscription_input_unsupported_error(exception):
        return True
    if _is_upstream_request_unprocessable_error(exception):
        # The route could not process these bytes; a sibling of the same group
        # may, so the attempt advances instead of ending the turn here.
        return True
    if _is_image_parameter_or_capability_bad_request_error(exception):
        return True
    if _is_deployment_compatible_bad_request_error(exception):
        return True
    if _is_upstream_http_route_error(exception):
        return True
    if _exception_indicates_network_connectivity_error(exception):
        return True
    if type(exception).__name__ in _UPSTREAM_TEMPORARY_ERROR_CLASS_NAMES:
        return True
    text = _exception_text(exception)
    return any(marker in text for marker in _UPSTREAM_TEMPORARY_ERROR_MARKERS)


def _exception_indicates_timeout_or_long_wait(exception: Exception) -> bool:
    status_code = _exception_status_code(exception)
    if status_code in (408, 504):
        return True
    text = _exception_text(exception)
    if not text:
        return False
    if any(
        marker in text
        for marker in (
            "timeout",
            "timed out",
            "time out",
            "deadline exceeded",
            "deadline_exceeded",
            "upstream request timeout",
            "stream start timeout",
            "stream idle timeout",
            "without the first stream event",
            "without a new chunk",
            "all channels",
            "all upstreams",
            "所有渠道",
            "均失败",
            "超时",
        )
    ):
        return True
    if re.search(r"\b(?:after|within|in)\s+\d+(?:\.\d+)?\s*s\b", text):
        return True
    if re.search(r"\b\d+(?:\.\d+)?\s*(?:seconds?|secs?)\b", text) and any(
        marker in text for marker in ("wait", "waiting", "timeout", "timed out", "deadline")
    ):
        return True
    return False


def _cooldown_failure_declined(
    exception: Exception,
    request_kwargs: Optional[dict],
    reason: str,
) -> None:
    """Say why a failed attempt was not counted against its route.

    A refusal this proxy classified as ``recovery_cooldown`` that still leaves no
    cooldown behind reads in the trace exactly like one it never classified at
    all -- and that is how a route kept being selected first on every turn while
    the classification said it should have been parked.
    """

    _trace_module._route_trace(
        "deployment_cooldown_declined",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=_deployment_id_from_request(request_kwargs),
        route_key=_deployment_route_key_from_request(request_kwargs),
        reason=reason,
        exception=_trace_exception(exception),
    )


def _is_unfinished_upstream_stream_error(exception: Exception) -> bool:
    """Whether a route answered, started a stream, and never finished it.

    Three spellings of one fact: the proxy's own incomplete-stream exception,
    the transport diagnosis of a cut body, and the adapter sentence for a
    Responses stream that closed without ``response.completed``.
    """

    if getattr(exception, "stream_incomplete", False):
        return True
    if _is_route_cut_stream_error(exception):
        return True
    if _is_upstream_body_read_failure(exception):
        return True
    text = _exception_text(exception).lower()
    if not text:
        return False
    return any(
        marker in text
        for marker in (
            "before any terminal event",
            "responses stream incomplete",
            "closed the responses stream",
            "closed this connection while the answer was streaming",
        )
    )


def _is_repeatable_transient_route_failure(exception: Exception) -> bool:
    """Whether this transient failure may park its route once it repeats.

    Three shapes are the route's own failure even though one occurrence is
    written off as ``recovery``: a 5xx it answered before streaming, a host it
    could not be reached at, and a stream it cut mid-answer.  ``recovery`` is
    right about the *turn* -- another attempt may complete the same bytes --
    and wrong as a standing answer.  Live 2026-11-18: one route answered 15 of
    its 20 attempts with 500s, 502s and connectivity failures and was never
    parked, so every round of a 261,000-token replay paid it first; the same
    day another cut stream after stream (``ReadError: connection closed``,
    ``closed the responses stream before any terminal event``) and was declined
    for the same reason.

    Counting is all this decides.  The ordinary threshold turns two of them
    into a cooldown, so a single blip still parks nothing -- which is the
    2026-11-12 lesson that kept the network policy as ``recovery`` in the first
    place.  What is *not* counted: the pool's own "no deployments available",
    this worker's teardown, this proxy's own stream watchdogs (a silent route
    is not a failing one), a concurrency cap (the route is busy, not broken),
    and a station's channel refusal (the station picks a channel per attempt).
    """

    if _is_no_deployments_available_error(exception):
        return False
    if _is_upstream_queue_wait_error(exception):
        # The upstream put this model in its own queue: the route's credential
        # and its channel are fine, and the wait it stated is what the next
        # attempt obeys.  Counting it would park a healthy route after the
        # configured threshold and hide the queue behind a cooldown.
        return False
    if _is_local_shutdown_exception(exception):
        return False
    if _is_local_stream_timeout_error(exception):
        return False
    if _is_model_concurrency_rejection_error(exception):
        return False
    if _is_upstream_channel_refused_error(exception):
        return False
    if _is_unfinished_upstream_stream_error(exception):
        return True
    status_code = _exception_status_code(exception)
    if status_code is None:
        status_code = _nested_upstream_status_code(exception)
    if status_code is not None and status_code >= 500:
        return True
    return _exception_indicates_network_connectivity_error(exception)


def _should_count_deployment_failure_for_cooldown(
    exception: Exception,
    request_kwargs: Optional[dict] = None,
) -> bool:
    """The classification the cooldown gate applies, as a question.

    Production reaches this answer inside
    ``_record_deployment_failure_for_cooldown``, which also records *why* a
    failure was declined; the tests ask it directly so one case can name the
    classification without standing up a whole request.  It is the same two
    conditions, kept here rather than duplicated in each test.
    """

    del request_kwargs
    if _is_sanitized_upstream_route_failure_error(exception):
        return False
    recovery_policy = _recovery_policy_for_exception(exception)
    if recovery_policy == _RECOVERY_POLICY_COOLDOWN:
        return True
    return recovery_policy == _RECOVERY_POLICY_RECOVERY and (
        _is_repeatable_transient_route_failure(exception)
    )


def _record_deployment_failure_for_cooldown(
    exception: Exception,
    request_kwargs: Optional[dict],
    *,
    force: bool = False,
) -> None:
    if not _deployment_cooldown_enabled():
        _cooldown_failure_declined(exception, request_kwargs, "cooldown_disabled")
        return
    if not _deployment_cooldown_recording_enabled_for_request(request_kwargs):
        _cooldown_failure_declined(
            exception, request_kwargs, "recording_disabled_for_request_class"
        )
        return
    if _is_sanitized_upstream_route_failure_error(exception):
        _cooldown_failure_declined(
            exception, request_kwargs, "sanitized_route_failure"
        )
        return
    # `force` only bypasses the once-per-fallback de-duplication gate. It
    # must never turn a deterministic request/construction error into a
    # cooldown failure. An explicit request-error recovery policy may opt
    # into cooldown accounting, so evaluate the policy before honoring the
    # protocol-fallback force path.
    recovery_policy = _recovery_policy_for_exception(exception)
    if recovery_policy != _RECOVERY_POLICY_COOLDOWN:
        if not (
            recovery_policy == _RECOVERY_POLICY_RECOVERY
            and _is_repeatable_transient_route_failure(exception)
        ):
            _cooldown_failure_declined(
                exception, request_kwargs, f"policy:{recovery_policy}"
            )
            return
    if not force and getattr(
        exception, _DEPLOYMENT_COOLDOWN_FAILURE_RECORDED_ATTR, False
    ):
        _cooldown_failure_declined(
            exception, request_kwargs, "already_recorded_for_this_attempt"
        )
        return
    if getattr(exception, "empty_completion", False):
        # The route finished the turn; the answer was empty because the request
        # asked for more thinking than its budget allowed.  That is a fact about
        # the request, and charging it to the route is what let one
        # ``max_output_tokens: 16`` probe quarantine the fastest route for five
        # minutes -- the whole of which was served by a relay seven times
        # slower.
        _cooldown_failure_declined(
            exception, request_kwargs, "empty_completion_is_not_a_route_failure"
        )
        return

    deployment_id = _responses_execution_module._failed_deployment_id(exception) or _deployment_id_from_request(request_kwargs)
    route_key = _responses_execution_module._failed_deployment_route_key(exception) or _deployment_route_key_from_request(
        request_kwargs
    )
    if not deployment_id:
        remembered_route = _remembered_attempt_route(request_kwargs) or {}
        deployment_id = remembered_route.get("deployment_id")
        route_key = route_key or remembered_route.get("route_key")
    network_failure = (
        _is_network_recovery_exception(exception)
        and not bool(getattr(exception, "item_cap_cut", False))
        and not _is_local_stream_timeout_error(exception)
    )
    deployment_cooldown_keys = _deployment_cooldown_keys(
        deployment_id=deployment_id,
        route_key=route_key,
    )
    # A confirmed network failure belongs to the whole base URL: every model
    # and key behind it reaches the same host and transport.  Charge the
    # shared base-URL counter instead of only the single deployment that
    # happened to be selected, so reaching the threshold parks every sibling
    # route under that base URL and survives a single-route model group.
    base_url_cooldown_key = (
        _request_base_url_cooldown_key(request_kwargs) if network_failure else None
    )
    cooldown_keys = list(deployment_cooldown_keys)
    if base_url_cooldown_key and base_url_cooldown_key not in cooldown_keys:
        cooldown_keys.append(base_url_cooldown_key)
    if not cooldown_keys:
        _cooldown_failure_declined(
            exception, request_kwargs, "no_route_identity_on_the_request"
        )
        return

    if deployment_id and not getattr(exception, "failed_deployment_id", None):
        try:
            setattr(exception, "failed_deployment_id", deployment_id)
        except Exception:
            pass
    if deployment_id and _should_count_deployment_failure_for_cooldown(
        exception,
        request_kwargs,
    ):
        # Affinity is a prompt-cache preference. Once its route fails, the
        # next turn must be able to discover a sibling even before the route
        # reaches its cooldown strike threshold.
        _clear_session_deployment_affinity(request_kwargs, deployment_id)
    # A counted route failure must stop this attempt's own success callback from
    # clearing it: the transport closes normally when the proxy replaces the
    # body with a fallback.  The callback compares its call id with this one, so
    # a retry on the same route is still allowed to clear the count.
    failed_call_id = _litellm_call_id(request_kwargs)
    if failed_call_id:
        try:
            setattr(exception, _FAILED_ATTEMPT_CALL_ID_ATTR, failed_call_id)
        except Exception:
            pass
    _mark_terminal_failure_for_request(request_kwargs, exception)

    try:
        setattr(exception, _DEPLOYMENT_COOLDOWN_FAILURE_RECORDED_ATTR, True)
    except Exception:
        pass

    # A body the upstream demonstrably closed mid-stream is strong route
    # evidence: the route cut a turn the reader was already consuming, and the
    # next request must not select it again. A generic ``stream_incomplete``
    # marker is weaker: it also covers a clean EOF without a protocol terminal
    # and synthesized 503s, which can be transient. Those use the configured
    # failure threshold like ordinary server errors.
    start_timeout = _is_local_stream_start_timeout_error(exception)
    # A dispatch-clock expiry on an ordinary request is not the silence the
    # one-strike rule is about.  A relay that buffers its answer does not write
    # the response head before it has prefilled, so the clock can expire on a
    # route that has answered every request it was given.  Live 2026-11-20
    # 15:28: ``stream_start_timeout after 11.1409s`` parked both glm-5.3-flash
    # routes after one attempt each (``连续 1 次尝试失败``), and the client's
    # retry got RouterRateLimitError.  The same shape at 15:58 cut a healthy
    # gemini-3.8-flash route whose first byte was 13.69 s away.
    #
    # The one-strike rule stays where the evidence is strong: a route that held
    # the whole first-event budget after its response head arrived, a body the
    # upstream cut mid-stream, and a heavy replay that spent its whole 120/300 s
    # dispatch budget without a head -- that last one is the 2026-11-19
    # incident, where two deployments of one group answered nothing for ninety
    # minutes while every selection paid the full heavy budget.  An ordinary
    # dispatch expiry is charged like any other transient failure, to the
    # configured threshold (2 by default).
    #
    # A head-race loss uses the ordinary cooldown duration rather than the
    # heavy-replay timeout duration: a sibling actually answered this request.
    dispatch_timeout = start_timeout and (
        getattr(exception, _STREAM_START_TIMEOUT_PHASE_ATTR, "")
        == _STREAM_START_TIMEOUT_DISPATCH_PHASE
    )
    hedge_loss = start_timeout and (
        getattr(exception, _STREAM_START_TIMEOUT_PHASE_ATTR, "")
        == _STREAM_START_TIMEOUT_HEDGE_LOSS_PHASE
    )
    hedge_abandoned = start_timeout and (
        getattr(exception, _STREAM_START_TIMEOUT_PHASE_ATTR, "")
        == _STREAM_START_TIMEOUT_HEDGE_ABANDONED_PHASE
    )
    heavy_start_timeout = start_timeout and _request_is_heavy_replay(request_kwargs)
    item_cap_cut = bool(getattr(exception, "item_cap_cut", False))
    if item_cap_cut:
        threshold = _deployment_cooldown_failure_threshold()
    elif hedge_loss or hedge_abandoned:
        # Both shapes mean this route stayed silent beyond the parallel-route
        # trigger. A sibling win is stronger evidence than a client disconnect.
        threshold = _head_hedge_abandoned_cooldown_failure_threshold()
    elif _is_route_cut_stream_error(exception) or (
        start_timeout and (not dispatch_timeout or heavy_start_timeout)
    ):
        threshold = 1
    else:
        threshold = _deployment_cooldown_failure_threshold()
    if not threshold:
        return
    # A cooldown hands the next attempt to a sibling route.  A public model
    # that configures exactly one deployment has none: parking its only route
    # empties the group's pool, and the recovery poll then holds the client
    # open until the whole five-minute cooldown expires and retries the same
    # route.  A local stream timeout already means this attempt produced no
    # usable bytes; on a sole route, retrying it is the only recovery step
    # available, so the watchdog must not park the group's only candidate.
    # Other single-route failures (for example 429/503) keep the park-and-wait
    # behaviour the recovery poll relies on.  The failure still marks this
    # turn and its exclusions; it just cannot remove the only route from the
    # group.
    if _is_local_stream_timeout_error(exception) and (
        _request_group_deployment_count(request_kwargs) == 1
    ):
        _cooldown_failure_declined(
            exception, request_kwargs, "only_route_of_model_group"
        )
        return
    cooldown_seconds = (
        _stream_start_timeout_cooldown_seconds()
        if heavy_start_timeout and not hedge_loss and not hedge_abandoned
        else _deployment_cooldown_seconds()
    )
    request_log = _request_log_record("cooldown", request_kwargs)
    transport_cut = _is_route_cut_stream_error(exception)
    failure_reason = _trace_exception(exception).get("reason") or "other"
    request_host = str(request_log.get("api_base_host") or "")
    cleared_by_correlation: dict[str, dict[str, Any]] = {}
    correlated_with: Optional[str] = None

    def stamp_state(state: dict[str, Any]) -> None:
        state["network_failure"] = network_failure
        state["deployment_id"] = deployment_id
        state["route_key"] = route_key
        for key in (
            "model_group",
            "provider",
            "upstream_model",
            "api_base_host",
            "deployment_order",
        ):
            value = request_log.get(key)
            if value not in (None, ""):
                state[key] = value

    def record(cooldowns: dict[str, Any], now: float) -> list[tuple[str, int, float]]:
        nonlocal correlated_with
        started: list[tuple[str, int, float]] = []

        if transport_cut and request_host:
            # Ask whether another *host* cut a body in the same window.  Two
            # routes on one station failing together is the station's own
            # fault and still parks them; two different hosts failing together
            # is the path they share, which no cooldown can repair.
            for other_key, other in list(cooldowns.items()):
                if other_key in cooldown_keys or not isinstance(other, dict):
                    continue
                strikes = _recent_transport_cut_strikes(other, now)
                if not strikes:
                    other.pop("stream_cut_strikes", None)
                    continue
                other["stream_cut_strikes"] = strikes
                other_host = str(other.get("api_base_host") or "")
                if other_host and other_host != request_host:
                    correlated_with = correlated_with or other_host

            if correlated_with:
                # The route that reported the outage first is already parked.
                # It is the same outage, not a second verdict: withdraw the
                # cooldown the first cut earned and keep a marker so later cuts
                # in this window correlate too.  A cooldown another reason
                # started (a balance refusal, a 401) keeps its verdict.
                for other_key, other in list(cooldowns.items()):
                    if not isinstance(other, dict):
                        continue
                    if (
                        str(other.get("last_failure_reason") or "")
                        != "upstream-truncated-stream"
                    ):
                        continue
                    if float(other.get("cooldown_until") or 0.0) <= now:
                        continue
                    if not _recent_transport_cut_strikes(other, now):
                        continue
                    snapshot = dict(other)
                    snapshot["cooldown_key"] = other_key
                    cleared_by_correlation[other_key] = snapshot
                    other["failures"] = 0
                    other["cooldown_until"] = 0.0
                    other["correlated_transport_cut"] = True
                    other["correlated_with"] = request_host

        # Process the base-URL key first: when it reaches its threshold, the
        # deployment keys behind it keep their failure tally but must not add
        # duplicate active cooldown rows for the same outage.
        processing_keys = (
            [base_url_cooldown_key, *deployment_cooldown_keys]
            if base_url_cooldown_key
            else list(cooldown_keys)
        )
        for cooldown_key in processing_keys:
            state = cooldowns.get(cooldown_key)
            if not isinstance(state, dict):
                state = {}
                cooldowns[cooldown_key] = state
            else:
                existing_cooldown_until = float(state.get("cooldown_until") or 0.0)
                if existing_cooldown_until > 0 and existing_cooldown_until <= now:
                    state["failures"] = 0
                    state["cooldown_until"] = 0.0

            if transport_cut:
                strikes = _recent_transport_cut_strikes(state, now)
                strikes.append(now)
                state["stream_cut_strikes"] = strikes[-_TRANSPORT_CUT_STRIKES_MAX:]

            if transport_cut and correlated_with:
                # This cut is evidence of the outage, not of this route.  Do
                # not add a failure or extend a cooldown, but keep the stamp so
                # the next host's cut is recognised as the same event.  A
                # failure another reason had already counted (a 502 below the
                # threshold) keeps its tally: this cut says nothing about it.
                if float(state.get("cooldown_until") or 0.0) <= now:
                    if str(state.get("last_failure_reason") or "") in (
                        "",
                        "upstream-truncated-stream",
                    ):
                        state["failures"] = 0
                        state["last_failure_at"] = now
                        state["last_failure_reason"] = failure_reason
                        state["correlated_transport_cut"] = True
                        state["correlated_with"] = correlated_with
                stamp_state(state)
                continue

            if item_cap_cut:
                # The rule is a rate, not a tally: two turns cut by the route's
                # own item budget inside five minutes park it.  The timestamps
                # live in the shared state entry because the gateway runs five
                # workers -- a per-process tally would see a fifth of the caps
                # and the rate would never be reached.  `item_cap_strikes` also
                # survives the success callback, which clears `failures` when
                # the capped attempt's body closes normally 0.4 s later.
                strikes = [
                    float(stamp)
                    for stamp in (state.get("item_cap_strikes") or [])
                    if now - float(stamp) <= _ITEM_CAP_COOLDOWN_WINDOW_SECONDS
                ]
                strikes.append(now)
                state["item_cap_strikes"] = strikes
                state["item_cap_cut"] = True
                failures = len(strikes)
            elif hedge_loss:
                # Same shape, different evidence: a route that produced no head
                # while a sibling did, twice inside the window, is too slow for
                # this group.  The timestamps stay in the shared entry and, like
                # ``item_cap_strikes``, they outlive the success callback that
                # erases ``failures`` -- the losing attempt is cancelled, never
                # successful, so nothing here would otherwise survive the next
                # turn that answers.
                strikes = [
                    float(stamp)
                    for stamp in (state.get("hedge_loss_strikes") or [])
                    if now - float(stamp) <= _HEDGE_LOSS_COOLDOWN_WINDOW_SECONDS
                ]
                strikes.append(now)
                state["hedge_loss_strikes"] = strikes
                state["hedge_loss"] = True
                failures = len(strikes)
            else:
                failures = int(state.get("failures") or 0) + 1
            state["failures"] = failures
            state["last_failure_at"] = now
            state["last_failure_reason"] = failure_reason
            if base_url_cooldown_key and cooldown_key == base_url_cooldown_key:
                state["cooldown_scope"] = "base_url"
            stamp_state(state)

            if failures >= threshold:
                base_is_cooled = bool(
                    base_url_cooldown_key
                    and cooldown_key != base_url_cooldown_key
                    and isinstance(
                        base_state := cooldowns.get(base_url_cooldown_key), dict
                    )
                    and float(base_state.get("cooldown_until") or 0.0) > now
                )
                if base_is_cooled:
                    continue
                cooldown_until = now + cooldown_seconds
                previous_until = float(state.get("cooldown_until") or 0.0)
                state["cooldown_until"] = cooldown_until
                if cooldown_until > previous_until:
                    started.append((cooldown_key, failures, cooldown_until))
        return started

    result = _deployment_cooldown_update_shared(record)
    if isinstance(result, tuple) and isinstance(result[0], list):
        started_entries = result[0]
        now = result[1]
    else:
        now = time.time()
        with _DEPLOYMENT_COOLDOWN_LOCK:
            started_entries = record(_DEPLOYMENT_COOLDOWNS, now)

    if started_entries:
        first_cooldown_key, first_failures, first_cooldown_until = started_entries[0]
        _trace_module._route_trace(
            "deployment_cooldown_started",
            request_id=_trace_request_id(request_kwargs),
            session=_trace_session_context(request_kwargs),
            model_group=_responses_execution_module._request_model_group(request_kwargs),
            deployment_id=deployment_id,
            route_key=route_key,
            cooldown_key=first_cooldown_key,
            cooldown_keys=cooldown_keys,
            cooldown_started_keys=[entry[0] for entry in started_entries],
            failures=first_failures,
            failure_threshold=threshold,
            cooldown_seconds=cooldown_seconds,
            cooldown_remaining_seconds=round(max(0.0, first_cooldown_until - now), 3),
            exception=_trace_exception(exception),
        )

    if cleared_by_correlation:
        cleared_keys = list(cleared_by_correlation)
        for cleared_key, cleared_state in cleared_by_correlation.items():
            _trace_module._route_trace(
                "deployment_cooldown_cleared",
                request_id=_trace_request_id(request_kwargs),
                session=_trace_session_context(request_kwargs),
                model_group=_responses_execution_module._request_model_group(
                    request_kwargs
                ),
                deployment_id=cleared_state.get("deployment_id") or deployment_id,
                route_key=cleared_state.get("route_key") or route_key,
                cooldown_key=cleared_key,
                cooldown_keys=cleared_keys,
                failures=cleared_state.get("failures"),
                reason="correlated_transport_cut",
                correlated_with=request_host,
            )

    if correlated_with:
        _cooldown_failure_declined(
            exception,
            request_kwargs,
            f"correlated_transport_cut:{correlated_with}",
        )


def _trace_deployment_success(request_kwargs: Optional[dict]) -> None:
    """State which route actually delivered the answer.

    ``selected_deployment`` is emitted when the router picks a route, before
    the request has run, so a selection on its own says nothing about whether
    the upstream answered.  This is the one funnel every success path already
    passes through, so it is where the route trace learns that a route is the
    one which worked.
    """

    if not isinstance(request_kwargs, dict):
        return
    route_key = _deployment_route_key_from_request(request_kwargs)
    deployment_id = _deployment_id_from_request(request_kwargs)
    if not route_key and not deployment_id:
        return
    request_id = _trace_request_id(request_kwargs)
    if request_id and _streaming_module._is_head_hedge_attempt(request_kwargs):
        request_id = _state_module._pending_hedge_parent_id(request_id) or request_id
    if request_id and not _claim_traced_deployment_success(request_id):
        return
    image_request = _request_is_standalone_image_generation(request_kwargs)
    trace_model_info = _request_context_module._request_model_info(request_kwargs)
    if image_request and isinstance(trace_model_info, dict):
        trace_model_info = trace_model_info.copy()
        trace_model_info.pop(_UPSTREAM_URL_SURFACE_KEY, None)
    _trace_module._route_trace(
        "deployment_success",
        request_id=request_id,
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=deployment_id,
        route_key=route_key,
        order=_deployment_order_from_request(request_kwargs),
        deployment=_trace_deployment(
            {
                "model_info": trace_model_info,
                "litellm_params": _as_dict(request_kwargs.get("litellm_params")),
            },
            # A success must name the wire the answer came back on.  A
            # ``fallback`` route often serves the client's own Responses wire
            # while declaring a chat backup, so the declaration would mislabel
            # the served route and split it from its own selection. Images has
            # no text protocol surface to report.
            surface=(
                ""
                if image_request
                else _request_current_upstream_surface(request_kwargs)
                or _request_adapted_surface(request_kwargs)
            ),
        ),
    )


def _record_deployment_success_for_cooldown(request_kwargs: Optional[dict]) -> None:
    # Successful requests also refresh the session's deployment affinity so
    # the next request for the same session/model group reuses the upstream's
    # warm prompt cache. Every success path (non-streaming completion, stream
    # completion, guarded stream success) funnels through here.
    #
    # This is also where a busy route becomes free again: an answer delivered
    # is the one fact every protocol's success path reports, and the attempt's
    # slot must be given back before the next request is filtered against the
    # count.  A stream that ends through the failure path releases in the
    # fallback wrapper instead; the lease TTL covers the paths neither sees.
    _release_request_concurrency_slots(request_kwargs, deployment_only=True)
    _record_session_deployment_affinity(request_kwargs)
    _trace_deployment_success(request_kwargs)
    if _request_replay_reasoning_elided(request_kwargs):
        # The shortened history answered, so it is no longer evidence that this
        # thread is too large: the next turn tries the whole replay again.
        _forget_replay_too_large(request_kwargs)
    cooldown_keys = _deployment_cooldown_keys_from_request(request_kwargs)
    base_url_cooldown_key = _request_base_url_cooldown_key(request_kwargs)
    if base_url_cooldown_key and base_url_cooldown_key not in cooldown_keys:
        cooldown_keys.append(base_url_cooldown_key)
    if not cooldown_keys:
        return

    def clear(cooldowns: dict[str, Any], _now: float) -> list[dict[str, Any]]:
        cleared: list[dict[str, Any]] = []
        for cooldown_key in cooldown_keys:
            existing = cooldowns.get(cooldown_key)
            if not isinstance(existing, dict):
                cooldowns.pop(cooldown_key, None)
                continue
            # Two tallies here are rates, not a count of the latest failure: the
            # route's own item budget (``item_cap_cut``) and a head race it lost
            # (``hedge_loss``).  A success is not evidence against either, and
            # neither attempt can reach this callback to balance it -- the
            # capped body closes "normally" 0.4 s later, and the race's loser is
            # cancelled.  Keep the strikes this window still holds and the
            # cooldown they earned; drop the entry only when both are gone.
            if existing.get("item_cap_cut") or existing.get("hedge_loss"):
                in_window = 0
                for strikes_key, window in (
                    ("item_cap_strikes", _ITEM_CAP_COOLDOWN_WINDOW_SECONDS),
                    ("hedge_loss_strikes", _HEDGE_LOSS_COOLDOWN_WINDOW_SECONDS),
                ):
                    strikes = [
                        float(stamp)
                        for stamp in (existing.get(strikes_key) or [])
                        if _now - float(stamp) <= window
                    ]
                    if strikes:
                        existing[strikes_key] = strikes
                        in_window = max(in_window, len(strikes))
                    else:
                        existing.pop(strikes_key, None)
                if in_window or float(existing.get("cooldown_until") or 0.0) > _now:
                    existing["failures"] = max(
                        int(existing.get("failures") or 0), in_window
                    )
                    continue
                cooldowns.pop(cooldown_key, None)
                continue
            if (
                existing.get("correlated_transport_cut")
                and float(existing.get("cooldown_until") or 0.0) <= _now
            ):
                # A correlation marker is not a cooldown the success withdrew;
                # dropping it silently keeps the cleared trace for real parks.
                cooldowns.pop(cooldown_key, None)
                continue
            state = cooldowns.pop(cooldown_key, None)
            if isinstance(state, dict) and state:
                state = state.copy()
                state["cooldown_key"] = cooldown_key
                cleared.append(state)
        return cleared

    result = _deployment_cooldown_update_shared(clear)
    if isinstance(result, tuple) and isinstance(result[0], list):
        cleared_states = result[0]
    else:
        with _DEPLOYMENT_COOLDOWN_LOCK:
            cleared_states = clear(_DEPLOYMENT_COOLDOWNS, time.time())
    if not cleared_states:
        return
    state = cleared_states[0]

    _trace_module._route_trace(
        "deployment_cooldown_cleared",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=state.get("deployment_id") or _deployment_id_from_request(request_kwargs),
        route_key=state.get("route_key") or _deployment_route_key_from_request(request_kwargs),
        cooldown_key=state.get("cooldown_key"),
        cooldown_keys=[entry.get("cooldown_key") for entry in cleared_states],
        failures=state.get("failures"),
    )


def _deployment_cooldown_trace_entry(
    deployment: dict,
    state: dict[str, Any],
    now: float,
    *,
    cooldown_key: Optional[str] = None,
) -> dict[str, Any]:
    entry = _trace_deployment(deployment)
    entry["cooldown_key"] = cooldown_key or _deployment_cooldown_key_from_deployment(deployment)
    entry["cooldown_failures"] = state.get("failures")
    entry["network_failure"] = state.get("network_failure") is True
    if isinstance(state.get("cooldown_scope"), str) and state["cooldown_scope"].strip():
        entry["cooldown_scope"] = state["cooldown_scope"].strip()
    entry["cooldown_remaining_seconds"] = round(
        max(0.0, float(state.get("cooldown_until") or 0.0) - now),
        3,
    )
    entry["cooldown_until"] = round(
        max(0.0, float(state.get("cooldown_until") or 0.0)),
        3,
    )
    return entry


#: What a route key says when the base it was written from was a reference.
#:
#: ``config.dump._deployment_route_key`` reads the *declared* base through
#: ``_api_base_host``, which parses ``os.environ/NAME`` as the hostname
#: ``os.environ``.  That substring is the only record of the declaration that
#: outlives LiteLLM's own resolution: for an unset reference LiteLLM deletes
#: ``api_base`` and ``api_key`` from the deployment outright -- it does not
#: blank them -- so what is left is a route with no address at all.
_UNRESOLVED_MANAGED_HOST = "host=os.environ"


def _deployment_environment_reference(value: Any) -> Optional[str]:
    """The variable an ``os.environ/`` reference names, or ``None``."""

    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.startswith("os.environ/"):
        return None
    name = text[len("os.environ/") :].strip()
    return name or None


def _deployment_unresolved_managed_address(deployment: Any) -> Optional[str]:
    """The environment variable this route needs and this process never got.

    ``None`` means the route has an address.  An empty string means the route
    was written from a reference and states no address any more, which is what
    LiteLLM leaves behind once it has resolved one that nothing set.
    """

    if not isinstance(deployment, dict):
        return None
    params = deployment.get("litellm_params")
    if not isinstance(params, dict):
        params = {}
    declared = params.get("api_base")
    name = _deployment_environment_reference(declared)
    if name is not None:
        if os.environ.get(name, "").strip():
            return None
        return name
    if str(declared or "").strip():
        return None
    model_info = deployment.get("model_info")
    if not isinstance(model_info, dict):
        return None
    if _UNRESOLVED_MANAGED_HOST not in str(model_info.get("route_key") or ""):
        return None
    return ""


def _with_resolvable_deployment_addresses(
    deployments: List[dict],
) -> tuple[List[dict], list[dict[str, Any]], bool]:
    """Drop routes whose address this process never resolved.

    A bundled worker publishes its loopback origin as an ``os.environ/``
    reference, and ``young_router.adapters.managed`` resolves it in the
    environment it execs the proxy with.  A host that never staged that worker
    sets nothing, and LiteLLM answers by deleting ``api_base`` and ``api_key``
    from the deployment -- after which the route is an OpenAI route with no
    address and no bearer.

    Leaving such a route in the pool is expensive, and observed live on the LV
    gateway 2026-11-04: a WorkBuddy route written from a reference that host
    could not resolve was selected first on every turn, cost the full round trip
    to `api.openai.com`'s address validation, and answered ``Missing
    credentials``; the fill-over then charged the same refusal twice more before
    the route was parked.  An address nothing resolved is not a route this
    process can serve, so it is not offered: the group's other routes answer,
    and a group with none left says it has none instead of inventing one.
    """

    if not deployments:
        return deployments, [], False
    available: list[dict] = []
    unresolved: list[dict[str, Any]] = []
    for deployment in deployments:
        name = _deployment_unresolved_managed_address(deployment)
        if name is None:
            available.append(deployment)
            continue
        entry = _trace_deployment(deployment)
        entry["unresolved_environment"] = name
        unresolved.append(entry)
    if not unresolved:
        return deployments, [], False
    return available, unresolved, True


def _with_active_deployment_cooldowns(
    deployments: List[dict],
    *,
    request_kwargs: Optional[dict] = None,
) -> tuple[List[dict], list[dict[str, Any]], bool]:
    # Balance and credit observations are shared by every worker and every
    # recovery hop.  Apply this before cooldown state so an account that cannot
    # pay for a priced route cannot be selected again by a fallback path that
    # bypasses the normal hook; a route the upstream prices at nothing stays.
    deployments = _relay_balance_module.filter_deployments(deployments)
    if not deployments or not _deployment_cooldown_enabled():
        return deployments, [], False

    def filter_active(cooldowns: dict[str, Any], now: float) -> tuple[List[dict], list[dict[str, Any]], bool]:
        available: list[dict] = []
        cooled: list[dict[str, Any]] = []
        for deployment in deployments:
            active_cooldown = next(
                (
                    (cooldown_key, state)
                    for cooldown_key in _deployment_cooldown_filter_keys(deployment)
                    if (
                        state := _active_cooldown_state_for_key(
                            cooldowns, cooldown_key, now
                        )
                    )
                    is not None
                ),
                None,
            )
            if active_cooldown is not None:
                cooldown_key, state = active_cooldown
                trace_entry = _deployment_cooldown_trace_entry(
                    deployment,
                    state,
                    now,
                    cooldown_key=cooldown_key,
                )
                cooled.append(trace_entry)
                continue
            available.append(deployment)

        if cooled:
            return available, cooled, True
        return deployments, [], False

    result = _deployment_cooldown_update_shared(filter_active)
    if isinstance(result, tuple) and isinstance(result[0], tuple):
        return result[0]
    with _DEPLOYMENT_COOLDOWN_LOCK:
        return filter_active(_DEPLOYMENT_COOLDOWNS, time.time())


def _router_configured_deployments(
    router: Any,
    model_name: str,
    *,
    team_id: Any = None,
) -> List[dict]:
    getter = getattr(router, "_get_all_deployments", None)
    if not callable(getter):
        return []
    original_getter = getattr(getter, "_original_get_all_deployments", None)
    if original_getter is None:
        original_getter = getattr(
            getattr(getter, "__func__", None),
            "_original_get_all_deployments",
            None,
        )

    if callable(original_getter):
        if getattr(original_getter, "__self__", None) is not None:
            deployments = original_getter(model_name=model_name, team_id=team_id)
        else:
            deployments = original_getter(router, model_name=model_name, team_id=team_id)
    else:
        token = _CURRENT_EXCLUDED_DEPLOYMENT_IDS.set(None)
        try:
            deployments = getter(model_name=model_name, team_id=team_id)
        finally:
            _CURRENT_EXCLUDED_DEPLOYMENT_IDS.reset(token)

    if isinstance(deployments, list):
        configured = deployments
    elif deployments is None:
        configured = []
    else:
        try:
            configured = list(deployments)
        except Exception:
            configured = []
    # This helper is used by protocol fallback, recovery, and diagnostics as
    # well as the normal LiteLLM selection hook.  Apply the balance predicate at
    # this shared boundary so those paths cannot reintroduce a deployment that
    # the normal candidate filter already removed.
    return _relay_balance_module.filter_deployments(configured)


def _preserved_failure_reason(exception: BaseException) -> str:
    """The reason a sanitized copy carries from the exception it was built on.

    A sanitized stop is a copy this proxy built, so its own sentence no longer
    says "no deployments available" or "upstream access forbidden" -- the text
    classes would answer "no" for the copy every recovery loop actually holds.
    The reason travels as an attribute for exactly this reason.
    """

    value = getattr(exception, _SANITIZED_UPSTREAM_ROUTE_FAILURE_REASON_ATTR, None)
    return value.strip() if isinstance(value, str) else ""


def _is_no_deployments_available_error(exception: BaseException) -> bool:
    if _preserved_failure_reason(exception) == "no-available-deployment":
        return True
    text = _exception_text(exception) if isinstance(exception, Exception) else str(exception).lower()
    if "no deployments available" in text:
        return True
    if "no healthy deployment" in text:
        return True
    if "available model group fallbacks=none" in text and "deployment" in text:
        return True
    return type(exception).__name__ == "RouterRateLimitError" and "deployment" in text


def _exception_body_reason(exception: Exception) -> Optional[str]:
    body = getattr(exception, "body", None)
    if isinstance(body, dict):
        reason = body.get("reason")
        if isinstance(reason, str) and reason.strip():
            return reason
    return None


def _exception_body(exception: Exception) -> dict:
    body = getattr(exception, "body", None)
    return body if isinstance(body, dict) else {}


def _is_local_stream_timeout_error(exception: Exception) -> bool:
    return _exception_body_reason(exception) in {
        "stream_idle_timeout",
        "stream_start_timeout",
    }


def _is_local_stream_start_timeout_error(exception: Exception) -> bool:
    if _exception_body_reason(exception) != "stream_start_timeout":
        return False
    body = _exception_body(exception)
    if body.get("saw_chunk") is True:
        return False
    buffered_chunks = _safe_float(body.get("buffered_chunks"))
    if buffered_chunks is not None and buffered_chunks > 0:
        return False
    return True


def _is_constrained_no_deployments_error(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> bool:
    if not _is_no_deployments_available_error(exception):
        return False
    if not isinstance(request_kwargs, dict):
        return False
    return (
        _responses_request_module._request_target_order(request_kwargs) is not None
        and bool(_responses_request_module._request_excluded_deployment_ids(request_kwargs))
    )


def _mark_no_deployments_for_order_exhaustion(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> None:
    if not _is_no_deployments_available_error(exception):
        return
    target_order = _responses_request_module._request_target_order(request_kwargs)
    if target_order is None:
        return
    if _responses_execution_module._failed_deployment_order(exception) is None:
        try:
            exception.failed_deployment_order = target_order  # type: ignore[attr-defined]
        except Exception:
            pass
    # No-healthy means the selected pool has no candidate, rather than a
    # newly identified failed deployment. Keep existing constraints intact;
    # recovery will deliberately rotate/reset orders on its next poll.


def _raise_retryable_stream_disconnect(
    request_data: dict,
    *,
    original_exception: Exception,
    fallback_exception: Optional[Exception],
) -> None:
    """Propagate an exhausted route as an ordinary upstream error.

    ``asyncio.CancelledError`` is reserved for an actual cancelled task.  A
    route pool that has been exhausted is a server-side failure; exposing it
    as cancellation makes streaming clients such as Cherry Studio report an
    unexplained interruption and discard the useful error details.
    """
    trigger_exception = fallback_exception or original_exception
    _trace_module._route_trace(
        "retryable_stream_disconnect",
        request_id=_trace_request_id(request_data),
        session=_trace_session_context(request_data),
        model_group=_responses_execution_module._request_model_group(request_data),
        original_exception=_trace_exception(original_exception),
        exception=_trace_exception(trigger_exception),
    )
    raise trigger_exception


def _should_sanitize_final_upstream_route_error(exception: Exception) -> bool:
    if _is_sanitized_upstream_route_failure_error(exception):
        return False
    if _is_context_size_error(exception):
        return False
    if _is_terminal_prompt_or_policy_error(exception):
        return False
    if _is_image_generation_tool_runtime_fallback_error(exception):
        return True
    return _recovery_policy_for_exception(exception) != _RECOVERY_POLICY_ERROR


def _should_retry_final_upstream_route_error(
    exception: Exception,
    request_kwargs: Optional[dict] = None,
) -> bool:
    if _is_constrained_no_deployments_error(exception, request_kwargs):
        return False
    return _recovery_policy_for_exception(exception) != _RECOVERY_POLICY_ERROR


def _should_retry_same_deployment_before_fallback(exception: Exception) -> bool:
    return _same_deployment_retry_pending(exception)


async def _sleep_before_final_route_retry(
    model: Optional[str],
    exception: Exception,
    request_kwargs: dict,
    *,
    attempt: int,
    max_retries: int,
    configured_delay_seconds: float,
) -> None:
    delay_seconds = _route_exhaustion_retry_delay_for_exception(
        exception,
        configured_delay_seconds,
    )
    _trace_module._route_trace(
        "final_route_retry",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=model or _responses_execution_module._request_model_group(request_kwargs),
        retry_attempt=attempt,
        max_retries=max_retries,
        retry_delay_seconds=delay_seconds,
        configured_retry_delay_seconds=configured_delay_seconds,
        exception=_trace_exception(exception),
    )
    no_deployments_available = _is_no_deployments_available_error(exception)
    _streaming_module._reset_route_exhaustion_retry_state(
        request_kwargs,
        exception,
        preserve_failed_deployment=not no_deployments_available,
        preserve_existing_exclusions=no_deployments_available,
    )
    if delay_seconds > 0:
        await asyncio.sleep(delay_seconds)


def _upstream_relay_capacity_message(exception: Exception) -> Optional[str]:
    """Extract the relay's own capacity message when it rejected the request.

    Relay providers (relay-style gateways) return a well-formed HTTP 400 whose body
    says their upstream channel pool is exhausted (e.g. "请稍后重试，暂无可用渠道，或切换模型").
    That message is the actual cause of the failure and must be preserved in
    logs; otherwise the record reads as if the model itself (kimi-k3) failed.
    """

    text = _exception_text(exception)
    if not any(marker in text for marker in _UPSTREAM_RELAY_CAPACITY_MARKERS):
        return None
    match = re.search(r'"message"\s*:\s*"([^"]+)"', text)
    if match:
        message = match.group(1).strip()
        if message:
            return message[:300]
    for marker in _UPSTREAM_RELAY_CAPACITY_MARKERS:
        start = text.find(marker)
        if start >= 0:
            return text[max(0, start - 40):start + len(marker) + 80].strip()[:300]
    return None


def _is_upstream_relay_capacity_error(exception: Exception) -> bool:
    return _upstream_relay_capacity_message(exception) is not None


def _is_upstream_account_restricted_error(exception: Exception) -> bool:
    """Whether the route refused the account that pays for it, not the request.

    The station reports this as an ordinary HTTP 400, so the status alone reads
    as the request's own verdict.  The invariant is that this refusal belongs to
    the route: a different request is refused identically, and a sibling
    deployment can still answer, so the route is cooled down and the turn
    advances instead of ending.
    """

    return any(
        marker in _exception_text(exception)
        for marker in _UPSTREAM_ACCOUNT_RESTRICTED_ERROR_MARKERS
    )


def _is_upstream_session_rejected_error(exception: Exception) -> bool:
    """Whether the route's own credential was refused by its upstream.

    A local adapter reports that as an HTTP 400 whose prose carries the
    upstream's status, so the status alone would read as the request's verdict
    and end the turn on a route that is simply logged out.
    """

    text = _exception_text(exception).lower()
    if _is_upstream_queue_wait_error(exception):
        return False
    return any(marker in text for marker in _UPSTREAM_SESSION_REJECTED_ERROR_MARKERS)


def _is_upstream_queue_wait_error(exception: Exception) -> bool:
    """Whether the upstream queued this model instead of refusing the account.

    ``http 403`` is one status an upstream gateway answers with while the model
    sits in its own queue (``isQueued: true``, ``queueCount``,
    ``retryAfterSeconds``).  The envelope names the queue and the
    wait, so the account is not the problem: the route's credential is intact and
    the upstream is asking for a later attempt.  Read by the 403 marker it became
    a rejected session, which parked a healthy route and wrote 上游会话被拒绝 into
    every row of a turn that was only waiting (live 2026-11-25).
    """

    text = _exception_text(exception).lower()
    if not text:
        return False
    if any(marker in text for marker in _UPSTREAM_QUEUE_WAIT_EXPLICIT_MARKERS):
        return True
    return any(
        marker in text for marker in _UPSTREAM_QUEUE_WAIT_FLAG_MARKERS
    ) and any(marker in text for marker in _UPSTREAM_QUEUE_WAIT_DETAIL_MARKERS)


def _upstream_queue_wait_seconds(exception: Exception) -> Optional[float]:
    """The wait the upstream's queue envelope itself stated, in seconds.

    ``None`` means the answer named the queue but no delay: the reader then
    knows the model is queued and that the upstream did not say for how long,
    which is a different fact from "wait zero seconds".
    """

    text = _exception_text(exception)
    if not text:
        return None
    match = _UPSTREAM_QUEUE_WAIT_SECONDS_PATTERN.search(text)
    if match is None:
        return None
    try:
        seconds = float(match.group(1))
    except (TypeError, ValueError):
        return None
    return seconds if 0 < seconds < float("inf") else None


def _is_upstream_channel_refused_error(exception: Exception) -> bool:
    """Whether the *station's* upstream channel refused, not this route's key.

    New API / sub2api answer for the channel they selected behind the route,
    not for the key this proxy holds: ``upstream access forbidden, please
    contact administrator`` (delivered as an SSE ``error`` frame mid-stream,
    after the route has already generated) and the sibling sentence
    ``upstream authentication failed``.  The route's own key was accepted --
    otherwise nothing would have streamed -- and the station picks a channel
    per attempt, so a later attempt can reach one that answers.

    Read as the route's credential (live 2026-11-12) this parked the only
    deployment of a single-route group, every retry answered "no deployments
    available" without contacting an upstream, and the turn ended on a
    sentence telling the reader to refresh an account that was never refused.
    """

    if _preserved_failure_reason(exception) == "upstream-channel-refused":
        return True
    text = _exception_text(exception).lower()
    return any(marker in text for marker in _UPSTREAM_CHANNEL_REFUSED_ERROR_MARKERS)


def _is_upstream_client_version_rejected_error(exception: Exception) -> bool:
    """Whether the route refused this model because *its own* client is too old.

    A relay channel answered every request for one model with HTTP 400
    ``Claude Code 2.1.63 does not support this model; version 2.1.280 or newer
    is required``.  The sentence is about the client the station bundles, not
    about this conversation: the same bytes were served by a sibling route of
    the same group, and the stale channel stayed first in the order because a
    plain 400 read as the request's own verdict -- so every request paid the
    same refused round trip and the turn ended on it.

    Read both halves: a named client *and* the version requirement.  A bare
    "does not support" 400 is a request or model refusal and keeps its own
    meaning.
    """

    text = _exception_text(exception)
    if not text:
        return False
    if not any(marker in text for marker in _UPSTREAM_CLIENT_VERSION_REJECTION_MARKERS):
        return False
    return re.search(_UPSTREAM_CLIENT_VERSION_REJECTION_PATTERN, text) is not None


def _upstream_client_version_rejected_message(model_group: str) -> str:
    """The one sentence for a route whose bundled client cannot serve the model.

    Shared by the Responses terminal event, the native chunk, and the raised
    final failure.  It names the stale client as the route's problem, never as
    the user's request, and never invites the same bytes to be sent again.
    """

    return (
        "The upstream route refused this model because the client its channel "
        f"runs is too old, and no other candidate route answered {model_group} "
        "this turn. Update that route's client or choose another model route."
    )


def _is_upstream_model_unpriced_error(exception: Exception) -> bool:
    """Whether the station refuses this model because nobody priced it.

    A New API station serves a model from its catalogue but refuses every
    request for it with HTTP 400 ``Model <id> has not been priced by the
    administrator yet`` (``模型 <id> 的价格尚未由管理员配置``).  The status alone
    reads as the request's own verdict, yet the sentence belongs to the route:
    a sibling deployment of the same group answers the identical request, and
    this route answers nothing until its administrator prices the model.

    Read the pricing sentence, not the status and not the model name -- a real
    "model not supported" or "model not found" 400 is a different refusal with
    its own meaning.
    """

    return any(
        marker in _exception_text(exception)
        for marker in _UPSTREAM_MODEL_UNPRICED_ERROR_MARKERS
    )


def _upstream_model_unpriced_message(model_group: str) -> str:
    """The one sentence for a station that has no price for this model.

    Shared by the Responses terminal event, the native chunk, and the raised
    final failure so the cause reads the same on every surface.  It names the
    station's own configuration and never invites a resend: the same bytes meet
    the same missing price entry.
    """

    return (
        "The station behind this route has no price configured for "
        f"{model_group}, so it refused the request, and no other candidate "
        "route answered this turn. Ask that station's administrator to enable "
        "the model there, or choose another model route."
    )


def _is_local_gateway_auth_rejection_error(exception: Exception) -> bool:
    """Whether *this* proxy rejected the caller before any route was chosen.

    LiteLLM authenticates every request itself, and a key that is not the
    configured master key is looked up as a virtual key.  Without a database
    that lookup cannot answer, so the auth handler refuses the call with
    ``ProxyException(type="no_db_connection", code=400)`` -- an answer this
    installation produced, not one any upstream gave.

    The distinction matters twice.  Read as an upstream error it named the
    tray's route-trace sentence 上游异常 ("upstream error") for a client whose
    own key was simply stale, which sent the reader to inspect providers that
    had never been contacted.  Read as an upstream error it also made an
    ordinary ``/v1/models`` probe with a wrong key look like a failed route.

    Read from LiteLLM's own ``ProxyErrorTypes`` value: the sentence is shared
    with a provider that reports a database problem, and that one *is* a route
    failure.
    """

    for candidate in (exception, getattr(exception, "original_exception", None)):
        if not isinstance(candidate, BaseException):
            continue
        value = getattr(candidate, "type", None)
        if not isinstance(value, str):
            continue
        if value.rsplit(".", 1)[-1].strip().lower() in _LOCAL_GATEWAY_AUTH_REJECTION_TYPES:
            return True
    return False


def _is_upstream_tool_history_rejected_error(exception: Exception) -> bool:
    """Whether the route refused this replay because its tool records do not pair.

    A turn that was cut between a tool call and its output leaves a history a
    strict route will not accept.  That verdict is about the replay reaching
    *this* route, not about the model or the account: another candidate may
    accept the same history, so the turn advances.  When every candidate
    refuses it, the one honest action left is starting a new task.
    """

    text = _exception_text(exception)
    return any(
        marker in text for marker in _UPSTREAM_TOOL_HISTORY_REJECTION_MARKERS
    )


def _mark_tool_history_terminal(exception: Exception) -> None:
    """Make an exhausted tool-history refusal terminal for this request."""

    try:
        setattr(exception, _TOOL_HISTORY_TERMINAL_ATTR, True)
        # Failover marking may already have preserved ``recovery`` on this
        # exception. Override it once no peer accepted the replay.
        setattr(exception, _ROUTE_FAILURE_POLICY_ATTR, _RECOVERY_POLICY_ERROR)
    except Exception:
        pass


def _is_tool_history_terminal(exception: Exception) -> bool:
    return bool(getattr(exception, _TOOL_HISTORY_TERMINAL_ATTR, False))


def _upstream_account_restricted_message(model_group: str) -> str:
    """The one sentence for a route whose own account the upstream restricted.

    Shared by the Responses terminal event, the native chunk, and the raised
    final failure so the cause reads the same on every surface.  It names the
    account and never suggests resending: the same bytes meet the same answer,
    and the account is what has to change.
    """

    return (
        "The upstream refused the account behind this route as restricted, "
        f"and no other candidate route answered {model_group} this turn. Sign "
        "the account in again or choose another model route."
    )


def _upstream_tool_history_rejected_message(model_group: str) -> str:
    """The one sentence for a history the upstream could not pair back up.

    Shared by the Responses terminal event, the native chunk, and the raised
    final failure.  It names the cause and the action that actually changes the
    outcome -- a new task -- instead of inviting another identical replay.
    """

    return (
        "The upstream rejected this conversation's tool records as "
        f"incomplete for {model_group}, and no other candidate route accepted "
        "it. Start a new task so the history sent upstream begins after the "
        "interrupted tool call."
    )


def _upstream_thinking_replay_rejected_message(model_group: str) -> str:
    """The one sentence for a route that refused the replayed thinking.

    Shared by the Responses terminal event and the raised final failure.  It
    names the cause -- a thinking-mode route refusing a history whose thinking
    came back unreadable -- and the action that changes the outcome, a new task,
    instead of inviting the same replay again.  ``reasoning_replay`` already
    repairs the shape the client kept; this is the answer for a history that
    carried no thinking at all to repair.
    """

    return (
        "The upstream refused this conversation's replayed thinking for "
        f"{model_group}: a thinking-mode route requires the reasoning text of "
        "earlier turns to be sent back, and this history no longer carries it. "
        "Start a new task; the same history meets the same refusal."
    )


def _is_upstream_request_field_rejected_error(exception: Exception) -> bool:
    """Whether every route refused the *fields* this proxy asked it to accept.

    A 4xx with no cause this router knows is not automatically unexplainable.
    The shape that matters most here is the one this proxy creates for itself:
    a key carried in the provider's own payload vocabulary -- ``extra_body``, a
    ``litellm_params`` container, an internal ``_young_router_*`` marker -- that
    the route's validator rejects by name.  Observed live: an Anthropic route
    answered HTTP 400 ``extra_body: extra inputs are not permitted``, the
    bridge had already produced the terminal event, and the reader was shown
    "the router could not classify the stop" for a payload defect this
    installation could read straight off the sentence.

    Read only the refusal's own field-naming shape, never a status: an
    ordinary 400 about the conversation stays the request's verdict and keeps
    its own message, and one whose sentence names no field at all (a bare
    ``invalid_request_error``) still belongs to the unclassified branch.

    A tools list that carries one name twice belongs here too: the duplicate is
    a tool this installation added to the body (the bridge's provider search is
    named ``web_search``), so the sentence names a field it built even though it
    never writes the words ``extra`` or ``unexpected``.

    A deferred tool whose hosted ``tool_search`` declaration the tool adapter
    rewrote belongs here for the same reason.  ``defer_loading`` is a flag this
    proxy copied onto a rebuilt tool list after converting (or dropping) the
    ``tool_search`` it depends on, so the validator's ``Deferred tools require
    tools.tool_search`` is a verdict on a body this installation shaped -- and
    the route trace used to record it as ``other`` while the reader was told the
    router could not classify the stop, which made Codex reconnect five times
    over a body it would send again unchanged (2026-11-19, ``gpt-6.2-astra``).
    """

    status_code = _exception_status_code(exception)
    if status_code is None:
        status_code = _nested_upstream_status_code(exception)
    # A station that delivers the refusal as an SSE ``error`` frame states no
    # status, so ``_stream_chunk_error_exception`` gives its ``upstream_error``
    # envelope a 502 in order to park a streamed route failure at all.  That
    # synthetic status must not swallow a payload verdict the sentence names:
    # the field/duplicate markers below are specific enough to keep the branch.
    if status_code not in {400, 422, 502}:
        return False
    text = _exception_text(exception)
    if any(marker in text for marker in _UPSTREAM_DUPLICATE_TOOL_NAME_MARKERS):
        return True
    if any(marker in text for marker in _UPSTREAM_DEFERRED_TOOL_LAYOUT_MARKERS):
        return True
    if not any(marker in text for marker in _UPSTREAM_FIELD_REJECTION_MARKERS):
        return False
    return any(
        field in text
        for field in (
            "extra_body",
            "litellm_params",
            "_young_router_",
            "client_metadata",
            "prompt_cache_key",
            "web_search_options",
        )
    )


def _upstream_request_field_rejected_message(model_group: str) -> str:
    """The one sentence for a route that refused a field this proxy sent.

    Shared by both wire formats.  It says the payload shape was refused rather
    than the conversation, names no cause the user can act on, and invites no
    resend: an identical body reaches the identical validator.
    """

    return (
        "The upstream rejected this request's field layout for "
        f"{model_group}, and no other candidate route accepted it. This is a "
        "payload-compatibility defect in the request this router sent, not "
        "something about the conversation; the route trace records the field "
        "the upstream named."
    )


def _request_group_deployment_count(
    request_kwargs: Optional[dict],
) -> Optional[int]:
    """How many routes the requested group configures, when that is knowable.

    ``None`` means "not knowable in this context" (no router, no model group),
    and every caller must then avoid promising a sibling rather than assume
    one: the sentence a client renders decides whether it resends this turn.
    """

    if not isinstance(request_kwargs, dict):
        return None
    try:
        from litellm.proxy.proxy_server import llm_router
    except Exception:
        return None
    if llm_router is None:
        return None
    return len(_streaming_module._configured_deployment_ids(llm_router, request_kwargs)) or None


_LITELLM_EXCEPTION_PREFIX = re.compile(r"^litellm\.[A-Za-z0-9_.]+:\s*")


def _sanitized_failure_sentence(exception: Exception) -> str:
    """The sentence a sanitized route failure already carries.

    The installed LiteLLM bakes its own class name into both ``str()`` and
    ``message`` (``litellm.ServiceUnavailableError: ...``), and that prefix is
    not part of what the reader needs.  ``message`` is where the sentence is,
    but it wears the prefix too -- re-deriving a sentence from an exception that
    already carried one put it in the middle of the client's text:
    ``litellm.ServiceUnavailableError: litellm.ServiceUnavailableError: The
    router was restarting...`` (live 2026-11-30 03:52).  Every layer that
    re-derives a sentence strips it here, once per wrap.
    """

    message = getattr(exception, "message", None)
    text = (
        message.strip()
        if isinstance(message, str) and message.strip()
        else str(exception).strip()
    )
    while True:
        match = _LITELLM_EXCEPTION_PREFIX.match(text)
        if match is None:
            return text
        text = text[match.end() :].strip()


def _sanitized_upstream_route_failure_message(
    model: Optional[str],
    exception: Exception,
    request_kwargs: Optional[dict],
) -> str:
    model_group = model or _responses_execution_module._request_model_group(request_kwargs) or "requested model"
    if _is_sanitized_upstream_route_failure_error(exception):
        # The sentence was already decided where the turn ended.  Re-deriving
        # one from its wrapper replaces the cause with the wrapper's own status
        # -- live 2026-11-12 the route-recovery poll's terminal event re-worded
        # a station refusal into "temporary upstream server error" and dropped
        # the sentence the reader could act on.
        original = _sanitized_failure_sentence(exception)
        if original:
            return original
    if _request_body_size_rejected(request_kwargs):
        # The replay itself was refused, not the route. Naming the cause keeps
        # the client from waiting for a route that cannot ever accept it.
        return (
            f"Upstream rejected this request body as too large for {model_group} "
            "on every candidate route. Start a new task so the conversation sent "
            "upstream is smaller than the upstream limit."
        )
    if _is_local_shutdown_exception(exception):
        # This process closed the stream while it was being replaced.  Naming
        # the route, the network, or the provider would all be false, and the
        # client can simply send the turn again -- which only happens if the
        # sentence carries a phrase the client's retry classifier recognises;
        # "terminated" is on that list.
        return (
            "The router was restarting while this turn was streaming, so the "
            "turn was terminated. Send the message again."
        )
    if _is_upstream_channel_refused_error(exception):
        # The station's channel refused, not this route's credential: the key
        # was accepted and the attempt arrived mid-stream.  The station selects
        # its channel per attempt, so a resend is the one action that can land
        # on a different one -- and the sentence may not promise a sibling route
        # when the group configures exactly one.
        channel_scope = (
            "This group configures no other route, so the next attempt reaches "
            "the same station."
            if _request_group_deployment_count(request_kwargs) == 1
            else "No other candidate route answered it either."
        )
        return (
            "The station behind this route refused the attempt with its own "
            f"upstream error for {model_group}. {channel_scope} The station "
            "selects its upstream channel per attempt, so another attempt can "
            "be served by a different one; send the message again. This "
            "attempt's stream ended without a terminal response event."
        )
    if _is_upstream_queue_wait_error(exception):
        # The upstream queued the model and stated when to come back; nothing
        # was refused and no account needs signing in again.  The sentence
        # carries the wait so the reader (and the client's retry classifier)
        # knows a later attempt is the right move.
        queue_wait = _upstream_queue_wait_seconds(exception)
        wait_sentence = (
            f" It reported a {queue_wait:g} s wait before the next attempt can"
            " be served."
            if queue_wait is not None
            else " It reported no wait for the next attempt."
        )
        route_scope = (
            " This group configures no other route, so the next attempt reaches "
            "the same queue."
            if _request_group_deployment_count(request_kwargs) == 1
            else " No other candidate route answered it either."
        )
        return (
            f"The upstream queued this model behind its own backlog for "
            f"{model_group}.{wait_sentence} The route's credential was "
            f"accepted.{route_scope} This attempt's stream ended without a "
            "terminal response event; send the message again once the queue "
            "has drained."
        )
    if _is_upstream_session_rejected_error(exception):
        # The route's own credential is what the upstream refused, even though
        # the adapter reports it as a 400.  No replay changes that answer, and a
        # sibling deployment can still serve the same bytes, so the route is
        # parked and the turn advances.  This is a message function: returning
        # the recovery-policy constant from here reached the client as the
        # literal word "recovery_cooldown".
        #
        # With one configured route there is no sibling to move the next
        # request to: promising one, and telling the reader to resend into the
        # same parked route, is what made a single-route group show a retry
        # button that could only meet "no deployments available" (live
        # 2026-11-12).  That sentence therefore carries no retry phrase.
        if _request_group_deployment_count(request_kwargs) == 1:
            return (
                "The upstream refused the credential behind this route for "
                f"{model_group}, and this group configures no other route. "
                "Fix or replace that route's account before sending this turn "
                "again; resending meets the same refusal."
            )
        # The route was parked, so the *next* request is served by a sibling --
        # that is exactly the stop a client should resend, and only a phrase the
        # client's retry classifier knows keeps the turn alive.  Note the client
        # regex is ``connection.?lost``, which tolerates a single character and
        # so matches "connection lost" but *not* "connection was lost"; the
        # "stream ended without" idiom below is the unambiguous one.
        return (
            "The upstream refused the credential behind this route, so it was "
            f"parked and another route will answer for {model_group}. This "
            "attempt's stream ended without a terminal response event; send the "
            "message again, or refresh that route's account if it stays parked."
        )
    if _is_upstream_account_restricted_error(exception):
        # Not the "temporary / retry later" sentence below: the refusal belongs
        # to the account behind the route, and a replay is refused identically.
        return _upstream_account_restricted_message(model_group)
    if _is_upstream_client_version_rejected_error(exception):
        # Same rule: every replay meets the same stale client, so a retry tip
        # would send the client back with the identical bytes.
        return _upstream_client_version_rejected_message(model_group)
    if _is_upstream_model_unpriced_error(exception):
        # Same rule: the station's price table is the thing that has to change,
        # so a retry tip would send the client back with the identical bytes.
        return _upstream_model_unpriced_message(model_group)
    if _is_upstream_tool_history_rejected_error(exception):
        # Same rule: only a new task changes this verdict, so a retry tip would
        # send the client back with the identical history.
        return _upstream_tool_history_rejected_message(model_group)
    if _is_thinking_replay_contract_error(exception):
        # Every route that could answer this history has been asked, and this
        # one refused it for reasoning the replay no longer carries.  The
        # generic tail ("temporary upstream route failure ... try again in a
        # moment") names a transport fault that does not exist and invites the
        # identical body -- what the reader saw on 2026-11-19 18:41.
        return _upstream_thinking_replay_rejected_message(model_group)
    if _is_upstream_request_field_rejected_error(exception):
        # Same rule again, and the one this proxy is most likely to produce
        # itself: a field layout this installation built is refused the same
        # way on every replay.
        return _upstream_request_field_rejected_message(model_group)
    if _is_terminal_prompt_or_policy_error(exception):
        # The same reading: the route judged the prompt, so a replay carries the
        # identical prompt to the identical verdict.  This sentence is the only
        # thing the Anthropic wire shape delivers, and the "temporary upstream
        # route failure" wording below would have sent the reader looking for a
        # transport fault that never existed.
        return (
            f"{model_group} refused this prompt under the route's own content "
            "policy, and no candidate route would accept it. Change the prompt "
            "or start a new task; the same text meets the same refusal."
        )
    if _is_model_concurrency_rejection_error(exception):
        # Nothing upstream was asked: this installation's own cap refused the
        # turn.  The generic tail would name an upstream route failure and a
        # stream that ended, neither of which happened, and it would send the
        # reader to inspect providers for a number they set themselves.  The
        # stop is one a resend clears -- a slot frees the moment a running
        # request finishes -- so it carries a phrase the client's retry
        # classifier knows.
        return (
            f"{model_group} is already serving as many requests at once as its "
            "concurrency limit allows, so this turn was not sent upstream. "
            "Nothing has to be reconfigured; please retry your request once one "
            "of the requests already running finishes."
        )
    if _is_upstream_model_not_found_error(exception):
        return (
            f"No candidate route serves {model_group} any more (the upstream "
            "answered that the model does not exist). Disable the stale "
            "provider route or choose another model; sending this turn again "
            "meets the same answer."
        )
    if _is_upstream_model_unavailable_error(exception):
        return (
            f"The upstream reported that {model_group} is currently unavailable "
            "on its route, and no other candidate route answered this turn. "
            "Please retry your request later or choose another model."
        )
    status_code = _exception_status_code(exception)
    relay_message = _upstream_relay_capacity_message(exception)
    if relay_message is not None:
        reason = "upstream relay channel unavailable"
    elif _is_upstream_deployment_failover_error(exception):
        reason = "upstream auth or balance error"
    elif status_code == 429:
        reason = "upstream rate limit"
    elif status_code == 408:
        reason = "upstream timeout"
    elif _exception_indicates_network_connectivity_error(exception):
        # "connection lost" is on the client's retry list, so a transport
        # failure the router can only wait out still reaches a client that
        # reconnects on its own instead of ending the turn.
        reason = "upstream connection lost"
    elif _is_upstream_gateway_bad_request_error(exception):
        reason = "temporary upstream gateway bad request"
    elif _is_deployment_compatible_bad_request_error(exception):
        reason = "upstream request compatibility error"
    elif status_code is not None and status_code >= 500:
        reason = "temporary upstream server error"
    elif _is_no_deployments_available_error(exception):
        reason = "no healthy upstream route"
    else:
        reason = "temporary upstream error"
    prefix = (
        "Upstream route failure"
        if _is_upstream_deployment_failover_error(exception)
        else "Temporary upstream route failure"
    )
    # Every caller of this function is a stop the router has already decided
    # about, and the sentence has to agree with that decision.  On the Anthropic
    # wire shape this message is all the client gets -- there is no error code
    # there to fall back on -- so the closing clause is what decides whether Pi
    # resends the turn or ends it:
    #
    # * a route whose own account, key, or TLS trust has to change cannot be
    #   served by any replay, so it names that and offers no retry phrase;
    # * a stop whose policy is ``error`` is a refusal no resend can change, so
    #   it also offers none;
    # * everything else here is transient -- a cooled-down pool, an exhausted
    #   relay channel, a 5xx -- and must carry a phrase the client's classifier
    #   matches.  "Retry later" read as advice but matched nothing, so those
    #   turns ended even though the next request would have been served by a
    #   sibling route.  "stream ended without" is on that list and is literally
    #   true: this attempt has no terminal response event.
    if _is_upstream_deployment_failover_error(exception) and not relay_message:
        # A balance or auth failure on *this* route is not something a resend
        # changes: the account behind it has to be topped up or replaced.  A
        # relay that names its own exhaustion is not this case -- its channel
        # pool refills on its own -- so it keeps the transient wording below
        # together with the relay's own sentence.
        return (
            f"{prefix} for {model_group} ({reason}) after LiteLLM fallback "
            "retries. The account or credential behind that route has to be "
            "topped up or replaced before it can answer; choose another model "
            "route for this turn."
        )
    if (
        not relay_message
        and _recovery_policy_for_exception(exception) == _RECOVERY_POLICY_ERROR
    ):
        return (
            f"{prefix} for {model_group} ({reason}) after LiteLLM fallback "
            "retries. No candidate route accepted this request, so it is not "
            "a transport failure a resend can clear; change the route or the "
            "request before sending it again."
        )
    message = (
        f"{prefix} for {model_group} ({reason}) after LiteLLM fallback "
        "retries, so the stream ended without a terminal response event. Send "
        "the message again or choose another model route."
    )
    if relay_message:
        # The relay rejected the request because its upstream channel pool is
        # exhausted.  Keep its own wording so logs attribute the failure to
        # the relay instead of implying the model route itself is down.
        message = f"{message} [upstream relay reported: {relay_message}]"
    return message


def _sanitized_upstream_route_exception(
    model: Optional[str],
    exception: Exception,
    request_kwargs: Optional[dict],
) -> Exception:
    message = _sanitized_upstream_route_failure_message(model, exception, request_kwargs)
    model_group = model or _responses_execution_module._request_model_group(request_kwargs) or ""
    if _is_thinking_replay_contract_error(exception):
        # A refusal of this replay is a 400 on the wire that reported it: no
        # route can answer this history as it stands, and a 503 told clients
        # to retry the same bytes (live 2026-11-19).
        error_cls = getattr(litellm, "BadRequestError", RuntimeError)
    else:
        error_cls = getattr(
            litellm,
            "ServiceUnavailableError",
            getattr(litellm, "InternalServerError", RuntimeError),
        )
    try:
        sanitized = error_cls(
            message=message,
            llm_provider="young-router",
            model=model_group,
        )
    except TypeError:
        try:
            sanitized = error_cls(
                message=message,
                model=model_group,
                llm_provider="young-router",
            )
        except TypeError:
            sanitized = RuntimeError(message)
    try:
        setattr(sanitized, _SANITIZED_UPSTREAM_ROUTE_FAILURE_ATTR, True)
    except Exception:
        pass
    # The installed LiteLLM bakes its class name into ``message``, and the proxy
    # answers with exactly that string -- so ``litellm.ServiceUnavailableError:``
    # sat in front of a sentence the reader was meant to act on.  The sentence
    # is the message here; the class is still in the trace.
    try:
        if isinstance(getattr(sanitized, "message", None), str):
            sanitized.message = message  # type: ignore[attr-defined]
        sanitized.args = (message,)
    except Exception:
        pass
    if _is_network_recovery_exception(exception):
        try:
            setattr(sanitized, _NETWORK_CONNECTIVITY_MARKER_ATTR, True)
        except Exception:
            pass
    try:
        setattr(
            sanitized,
            _SANITIZED_UPSTREAM_ROUTE_FAILURE_POLICY_ATTR,
            _recovery_policy_for_exception(exception),
        )
    except Exception:
        pass
    # The copy is what the request log and every later classifier see, so it has
    # to carry the two facts the rewritten sentence no longer states: why the
    # turn stopped, and whether an upstream was involved at all.
    try:
        setattr(
            sanitized,
            _SANITIZED_UPSTREAM_ROUTE_FAILURE_REASON_ATTR,
            _trace_exception(exception).get("reason"),
        )
    except Exception:
        pass
    if _is_local_turn_refusal_error(exception):
        try:
            setattr(sanitized, _SANITIZED_UPSTREAM_ROUTE_FAILURE_LOCAL_ATTR, True)
        except Exception:
            pass
    try:
        if _is_thinking_replay_contract_error(exception):
            # The wire that refused this replay said 400.  Forcing the
            # sanitized 503 onto it told every client the turn had hit a
            # transient route fault (live 2026-11-19), and a client that
            # retries a 503 resends the identical history.
            sanitized.status_code = getattr(  # type: ignore[attr-defined]
                litellm.BadRequestError, "status_code", 400
            )
        else:
            sanitized.status_code = (  # type: ignore[attr-defined]
                _REQUEST_BODY_SIZE_REJECTED_STATUS_CODE
                if _request_body_size_rejected(request_kwargs)
                else _SANITIZED_UPSTREAM_ROUTE_FAILURE_STATUS_CODE
            )
    except Exception:
        pass
    for attr in (
        "failed_deployment_id",
        "failed_deployment_route_key",
        "failed_deployment_order",
        "excluded_deployment_ids",
        "num_retries",
        "max_retries",
    ):
        value = getattr(exception, attr, None)
        if value is None:
            continue
        try:
            setattr(sanitized, attr, value)
        except Exception:
            pass
    return sanitized


def _raise_sanitized_upstream_route_failure(
    model: Optional[str],
    exception: Exception,
    request_kwargs: Optional[dict],
) -> None:
    sanitized = _sanitized_upstream_route_exception(model, exception, request_kwargs)
    _trace_module._route_trace(
        "sanitized_upstream_route_failure",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=model or _responses_execution_module._request_model_group(request_kwargs),
        excluded_deployment_ids=(request_kwargs or {}).get("_excluded_deployment_ids"),
        exception=_trace_exception(exception),
        upstream_relay_message=_upstream_relay_capacity_message(exception),
        client_message=_sanitized_failure_sentence(sanitized),
    )
    raise sanitized from exception


def _is_upstream_surface_failover_error(exception: Exception) -> bool:
    return bool(
        getattr(exception, "upstream_surface_unsupported", False)
        and _responses_execution_module._failed_deployment_id(exception)
    )


def _is_current_upstream_surface_incompatible_error(
    exception: Exception,
    request_kwargs: Optional[dict],
    outer_request_kwargs: Optional[dict] = None,
) -> bool:
    current_surface = _request_current_upstream_surface(request_kwargs)
    if not current_surface:
        current_surface = _request_current_upstream_surface(outer_request_kwargs)
    if not current_surface:
        return False
    if _is_terminal_prompt_or_policy_error(exception):
        return False

    status_code = _exception_status_code(exception)
    if status_code in {404, 405}:
        return True
    if (
        current_surface == _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES
        and _is_responses_schema_unsupported_error(exception)
    ):
        return True
    if status_code not in {400, 422}:
        return False

    text = _exception_text(exception)
    model_info = _request_context_module._request_model_info(request_kwargs)
    if not model_info:
        model_info = _request_context_module._request_model_info(
            outer_request_kwargs
        )
    configured_surface = _normalized_request_surface(
        model_info.get(_UPSTREAM_URL_SURFACE_KEY)
    )
    protocol_mode = str(
        model_info.get(
            _UPSTREAM_PROTOCOL_MODE_KEY,
            _UPSTREAM_PROTOCOL_MODE_FALLBACK,
        )
    ).strip().lower()
    client_surface = _request_client_surface(outer_request_kwargs)
    if not client_surface:
        client_surface = _request_client_surface(request_kwargs)
    invalid_parameter_combination = any(
        marker in text
        for marker in (
            "请求参数组合无效",
            "invalid parameter combination",
            "invalid parameters combination",
            "invalid combination of parameters",
            "invalid request parameter combination",
        )
    )
    forced_tool_choice_unsupported = _is_forced_tool_choice_unsupported_error(
        exception,
        request_kwargs,
        outer_request_kwargs,
    )
    # A named choice may already have been retried as ``auto`` and then had
    # its namespace/custom tools bridged to functions.  The bridge retains
    # the confirmed incompatibility state, so a repeated explicit
    # tool-choice rejection can advance to the configured protocol fallback
    # even though the active retry no longer carries a named choice.
    relaxed_tool_choice_still_rejected = (
        (_protocol_fallback_relax_tool_choice(request_kwargs)
         or _protocol_fallback_relax_tool_choice(outer_request_kwargs))
        and _is_forced_tool_choice_unsupported_text(exception)
    )
    if (
        (
            invalid_parameter_combination
            or forced_tool_choice_unsupported
            or relaxed_tool_choice_still_rejected
        )
        and protocol_mode == _UPSTREAM_PROTOCOL_MODE_FALLBACK
        and client_surface == current_surface
        and configured_surface
        and configured_surface != current_surface
    ):
        return True
    endpoint_markers = (
        "endpoint not found",
        "unknown endpoint",
        "unsupported endpoint",
        "endpoint is not supported",
        "method not allowed",
        "unsupported api protocol",
        "unsupported protocol",
    )
    if any(marker in text for marker in endpoint_markers):
        return True
    if current_surface == _UPSTREAM_URL_SURFACE_ANTHROPIC:
        return any(
            marker in text
            for marker in (
                "messages api is not supported",
                "messages endpoint is not supported",
                "anthropic messages is not supported",
            )
        )
    if current_surface == _UPSTREAM_URL_SURFACE_OPENAI_CHAT:
        return any(
            marker in text
            for marker in (
                "chat completions api is not supported",
                "chat completions endpoint is not supported",
                "chat/completions is not supported",
            )
        )
    return False


def _request_forced_tool_choice(
    request_kwargs: Optional[dict],
    outer_request_kwargs: Optional[dict] = None,
) -> Any:
    """Return the forced choice sent by this request's deployment."""

    for request in (request_kwargs, outer_request_kwargs):
        if not isinstance(request, dict) or "tool_choice" not in request:
            continue
        value = request.get("tool_choice")
        if value is None:
            continue
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"", "auto", "none"}:
                continue
            return value
        if isinstance(value, dict):
            choice_type = str(value.get("type") or "").strip().lower()
            if choice_type in {"", "auto", "none"}:
                continue
            return value
        return value
    # The deployment hook writes its injection onto a copy after the outer
    # adapter captured the client's auto choice. Use the same request-bound
    # wire record as the response contract so that refusal can be repaired.
    from . import codex_contract

    for request in (request_kwargs, outer_request_kwargs):
        choice = codex_contract._remembered_descendant_wire_choice(request)
        if choice is not None:
            return choice
    return None


def _is_forced_tool_choice_unsupported_error(
    exception: Exception,
    request_kwargs: Optional[dict],
    outer_request_kwargs: Optional[dict] = None,
) -> bool:
    """Recognize an explicit upstream rejection of a forced tool choice.

    This is intentionally narrower than a generic bad-request classifier. A
    protocol retry is safe only when the request actually forced a tool and
    the upstream response explicitly says that mode is unsupported or asks
    for tool_choice=auto.
    """

    if _exception_status_code(exception) not in {400, 422}:
        return False
    if _is_terminal_prompt_or_policy_error(exception):
        return False
    if _request_forced_tool_choice(request_kwargs, outer_request_kwargs) is None:
        return False
    return _is_forced_tool_choice_unsupported_text(exception)


def _is_forced_tool_choice_unsupported_text(exception: Exception) -> bool:
    """Match an upstream error that explicitly rejects forced tool choice."""

    if _exception_status_code(exception) not in {400, 422}:
        return False
    if _is_terminal_prompt_or_policy_error(exception):
        return False
    text = _exception_text(exception)
    if not text or ("tool_choice" not in text and "tool choice" not in text):
        return False

    unsupported_markers = (
        "unsupported",
        "not support",
        "does not support",
        "not allowed",
        "cannot force a tool",
        "invalid",
        "不支持",
        "不允许",
        "无效",
    )
    has_unsupported_marker = any(marker in text for marker in unsupported_markers)
    requests_auto = any(
        marker in text
        for marker in (
            "tool_choice=auto",
            "tool_choice = auto",
            "tool choice=auto",
            "tool choice = auto",
            "改用tool_choice=auto",
            "改用 tool_choice=auto",
            "请改用tool_choice=auto",
            "请改用 tool_choice=auto",
        )
    )
    forced_mode_marker = any(
        marker in text
        for marker in (
            "forced tool choice",
            "force tool choice",
            "forced choice",
            "force a tool",
            "强制选择",
            "强制工具",
        )
    )
    # A thinking route refuses every forced choice for the one reason it states
    # outright: measured live against the official DeepSeek endpoint, the same
    # payload answered 200 with ``tool_choice: auto`` (and with ``none`` or the
    # field absent) and 400 with ``required``.  The wording names the mode rather
    # than "forced", so requiring the forced wording here is what made every
    # Codex turn pay the refusal, upload included, before a sibling answered.
    thinking_mode_marker = any(
        marker in text
        for marker in (
            "thinking mode",
            "reasoning mode",
            "思考模式",
            "推理模式",
        )
    )
    return bool(
        requests_auto
        or _is_thinking_tool_choice_unsupported_error(exception)
        or (has_unsupported_marker and (forced_mode_marker or thinking_mode_marker))
    )


def _request_has_tool_compatibility_candidate(
    request_kwargs: Optional[dict],
    outer_request_kwargs: Optional[dict] = None,
) -> bool:
    """Require an actual tool payload before retrying an ambiguous 400.

    Some gateways use the same generic ``invalid parameter combination``
    text for unrelated request errors.  The permissive retry is only useful
    when the request carries a tool definition (including Responses input
    tool items), so a forced choice alone must not trigger it.
    """

    for request in (request_kwargs, outer_request_kwargs):
        if not isinstance(request, dict):
            continue
        tools = request.get("tools")
        if isinstance(tools, list) and any(
            isinstance(tool, dict) and tool.get("type") for tool in tools
        ):
            return True
        input_items = request.get("input")
        if isinstance(input_items, list) and any(
            isinstance(item, dict)
            and item.get("type")
            in {
                "additional_tools",
                "function_call",
                "function_call_output",
                "namespace",
                "custom",
                "tool_search",
            }
            for item in input_items
        ):
            return True
    return False


def _is_forced_tool_choice_auto_retry_error(
    exception: Exception,
    request_kwargs: Optional[dict],
    outer_request_kwargs: Optional[dict] = None,
) -> bool:
    """Allow one same-protocol auto-choice retry for an ambiguous 400.

    A few OpenAI-compatible gateways collapse the named-tool rejection into a
    generic invalid-parameter-combination response. The request still
    contains a forced choice, so trying auto once is the narrow tool
    compatibility fallback before changing protocol surfaces.
    """

    if not _request_has_tool_compatibility_candidate(
        request_kwargs,
        outer_request_kwargs,
    ):
        return False
    if _is_forced_tool_choice_unsupported_error(
        exception,
        request_kwargs,
        outer_request_kwargs,
    ):
        return True
    if _exception_status_code(exception) not in {400, 422}:
        return False
    if _request_forced_tool_choice(request_kwargs, outer_request_kwargs) is None:
        return False
    text = _exception_text(exception)
    return any(
        marker in text
        for marker in (
            "请求参数组合无效",
            "invalid parameter combination",
            "invalid parameters combination",
            "invalid combination of parameters",
            "invalid request parameter combination",
        )
    )


def _is_thinking_tool_choice_unsupported_error(exception: Exception) -> bool:
    """Recognize an upstream refusal of a tool choice in thinking mode.

    The official DeepSeek API accepts ``auto`` but rejects forced choices in
    thinking mode. The proxy's deployment hook can inject a forced choice
    after the request summary, so the summary alone does not show the wire body.
    """

    if _exception_status_code(exception) not in {400, 422}:
        return False
    if _is_terminal_prompt_or_policy_error(exception):
        return False
    text = _exception_text(exception)
    if not text:
        return False
    if "tool_choice" not in text and "tool choice" not in text:
        return False
    if "thinking" not in text and "reasoning" not in text:
        return False
    return any(
        marker in text
        for marker in (
            "not support",
            "does not support",
            "unsupported",
            "not allowed",
            "cannot force a tool",
            "不支持",
            "不允许",
        )
    )


def _is_upstream_model_not_found_error(exception: Exception) -> bool:
    if _exception_status_code(exception) != 404:
        return False
    text = _exception_text(exception)
    if not text:
        return False
    if "model_not_found" in text:
        return True
    return bool(
        re.search(
            r"\bmodel\b[^\n]{0,200}\b(?:not found|does not exist|not supported|unsupported|unknown)\b",
            text,
        )
    )


def _is_upstream_model_unavailable_error(exception: Exception) -> bool:
    # The upstream sent this availability verdict in an invalid_request_error
    # envelope. It serves the same model when available, so neither a schema
    # conversion nor immediately resending the same body addresses this refusal.
    return _exception_status_code(exception) == 400 and (
        "the requested model is currently unavailable" in _exception_text(exception)
    )


def _is_responses_endpoint_not_found_error(
    exception: Exception,
    request_kwargs: Optional[dict],
    outer_request_kwargs: Optional[dict],
) -> bool:
    if not (
        _responses_request_module._request_is_responses_api(request_kwargs)
        or _responses_request_module._request_is_responses_api(outer_request_kwargs)
    ):
        return False
    if _exception_status_code(exception) != 404:
        return False
    text = _exception_text(exception)
    return "not found" in text


def _is_deployment_compatible_bad_request_error(exception: Exception) -> bool:
    if _exception_status_code(exception) != 400:
        return False
    if _is_thinking_replay_contract_error(exception):
        return False
    if _is_responses_schema_unsupported_error(exception):
        return False
    if _is_upstream_model_unavailable_error(exception):
        return False
    if _is_upstream_client_version_rejected_error(exception):
        # A route whose bundled client is too old for the model states the
        # refusal as a plain 400 with an ``invalid_request_error`` type on its
        # Anthropic-shaped wire.  Without this it landed here as a generic
        # compatibility refusal, which is read as the request's own verdict:
        # the stale route stayed first in every order and ended the turn.
        return False
    if _is_upstream_gateway_bad_request_error(exception):
        return True
    text = _exception_text(exception)
    if any(
        marker in text
        for marker in (
            "unknown tool type",
            "unsupported tool type",
            "invalid tool type",
        )
    ):
        return False
    if "openaiexception" not in text and "openai exception" not in text:
        return False
    if "bad_response_status_code" in text:
        return not any(
            marker in text
            for marker in (
                "authentication",
                "api key",
                "permission",
                "policy",
                "content_policy",
                "content policy",
                "insufficient_quota",
                "quota",
            )
        )
    if "invalid_request_error" not in text:
        return False
    if any(
        marker in text
        for marker in (
            "authentication",
            "api key",
            "permission",
            "policy",
            "content_policy",
            "content policy",
            "insufficient_quota",
            "quota",
        )
    ):
        return False
    return True


def _is_upstream_request_shape_rejected_error(exception: Exception) -> bool:
    """Whether a route refused the *request body* this side built.

    Three classifiers describe one answer -- the Responses schema being
    unsupported, the deployment refusing parameters its validator does not
    know, and a gateway answering with its own HTML 400 -- and all three are a
    verdict on the shape of what was sent, never on the conversation.  Grouped
    so the terminal event can say which of the three it is instead of telling
    the reader the router could not classify a refusal it had just named.
    """

    return (
        _is_responses_schema_unsupported_error(exception)
        or _is_deployment_compatible_bad_request_error(exception)
        or _is_upstream_gateway_bad_request_error(exception)
    )


def _is_thinking_replay_contract_error(exception: Exception) -> bool:
    """Whether a route refused the replay because its thinking was not echoed.

    A thinking-mode route (DeepSeek's ``deepseek-flash`` is the one observed)
    keeps a per-turn reasoning field out of band: it answers a turn whose
    thinking it produced and, on the next call, refuses a history that dropped
    that field with ``the `reasoning_text` in the thinking mode must be passed
    back to the api`` (some spellings say ``reasoning_content``).

    That refusal is about *this* replay, not about the model, the account, or
    the request's shape: another route answers the same history without it.
    Reading it as a deterministic request error made the last route of a
    cooled-down group end the turn as ``upstream_route_failure`` -- after every
    other route had already refused for its own reason -- so the client showed
    a retry tip for a failure the user could not act on. Classified here, the
    group keeps looking for a route that can answer instead of ending the turn.

    One cause of that missing field is ours, not the client's: the contract is
    an *assistant message with tool calls must carry `reasoning_content`, even
    empty*. The chat bridge used to drop a reasoning item whose payload was only
    `encrypted_content`, which is exactly what Codex replays, so the bridged
    message arrived without the field and a route that answers the same history
    on Responses refused it here. ``patches._install_responses_chat_bridge_reasoning_replay_patch``
    repairs that replay before dispatch; this classifier stays as the reading
    for a refusal that still arrives from a provider the repair does not cover.
    """

    if _exception_status_code(exception) != 400:
        return False
    text = _exception_text(exception).lower()
    if "thinking mode" not in text and "reasoning_text" not in text:
        return False
    return "must be passed back" in text or "reasoning_content" in text


def _request_encrypted_replay_was_stripped(request_kwargs: Optional[dict]) -> bool:
    """Whether this turn's replay has already been relieved of its signed items."""

    if not isinstance(request_kwargs, dict):
        return False
    if request_kwargs.get(_ENCRYPTED_REPLAY_STRIPPED_METADATA_KEY) is True:
        return True
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs,
            metadata_key,
        )
        if (
            isinstance(metadata, dict)
            and metadata.get(_ENCRYPTED_REPLAY_STRIPPED_METADATA_KEY) is True
        ):
            return True
    return False


def _mark_encrypted_replay_stripped(request_kwargs: dict) -> None:
    """Record that this replay no longer carries its signed items.

    The marker rides where the other per-turn facts ride, so a hop that rebuilds
    its kwargs from this request still knows the body was repaired.
    """

    request_kwargs[_ENCRYPTED_REPLAY_STRIPPED_METADATA_KEY] = True
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs,
        "litellm_metadata",
    )
    updated = dict(metadata) if isinstance(metadata, dict) else {}
    updated[_ENCRYPTED_REPLAY_STRIPPED_METADATA_KEY] = True
    request_kwargs["litellm_metadata"] = updated


def _replay_item_without_encrypted_payload(item: dict) -> Optional[dict]:
    """This item with its undecryptable payload removed, or ``None`` to drop it.

    A ``reasoning`` item is nothing but the thinking it lost: its remaining
    ``summary`` is what the client already shows as visible reasoning, and an
    input reasoning item with no signed payload is the shape a thinking-mode
    wire refuses, so it is dropped whole.  Every other item keeps its visible
    parts -- a Codex ``agent_message`` is the subagent's text with one signed
    attachment -- and only the attached ciphertext is removed.
    """

    item_type = str(item.get("type") or "")
    if item_type == "reasoning":
        return None
    repaired = dict(item)
    repaired.pop("encrypted_content", None)
    content = repaired.get("content")
    if isinstance(content, list):
        kept_parts = [
            part
            for part in content
            if not (
                isinstance(part, dict)
                and str(part.get("type") or "") == "encrypted_content"
            )
        ]
        if len(kept_parts) != len(content):
            if kept_parts:
                repaired["content"] = kept_parts
            else:
                repaired.pop("content", None)
    kept_fields = {
        key
        for key, value in repaired.items()
        if key not in {"type", "id", "status"} and value not in (None, "")
    }
    if not kept_fields:
        return None
    return repaired


def _strip_unreadable_encrypted_replay(
    request_kwargs: Optional[dict],
    exception: Exception,
) -> bool:
    """Answer a decryption refusal by sending the history without its ciphertext.

    ``encrypted_content`` is bound to the organization that minted it, so a
    replay assembled from several turns is readable only where every item came
    from the same account.  A Codex thread served by more than one station --
    or whose subagent turns were answered elsewhere -- carries items no single
    route can decrypt, and every candidate answers the same 400.  The fallback
    then has nowhere to go and the turn ends on a history that is perfectly
    replayable without the opaque blobs (live 2026-11-18: eight turns died this
    way while the same session served 1,300 requests).

    The ciphertext is a cache of the model's own thinking, not the
    conversation: the client's messages, function calls, function outputs and
    visible reasoning summaries are all kept byte for byte, so the turn can be
    answered anywhere at the cost of the route re-thinking what those blobs
    held.  That trade is made only after a route refused to decrypt this exact
    replay, and only once per turn.

    The ``input`` list is edited in place: every hop of this attempt derives its
    kwargs from it, and a hop that resent the unreadable ciphertext would pay
    the same refusal again.
    """

    if not isinstance(request_kwargs, dict):
        return False
    if not _is_encrypted_replay_refused_error(exception):
        return False
    if _request_encrypted_replay_was_stripped(request_kwargs):
        return False
    items = request_kwargs.get("input")
    if not isinstance(items, list) or not items:
        return False
    kept: List[Any] = []
    dropped: dict[str, int] = {}
    repaired = 0
    for item in items:
        if not (isinstance(item, dict) and _value_has_encrypted_content(item)):
            kept.append(item)
            continue
        replacement = _replay_item_without_encrypted_payload(item)
        if replacement is None:
            item_type = str(item.get("type") or "unknown")
            dropped[item_type] = dropped.get(item_type, 0) + 1
            continue
        repaired += 1
        kept.append(replacement)
    if not dropped and not repaired:
        return False
    items[:] = kept
    _mark_encrypted_replay_stripped(request_kwargs)
    _trace_module._route_trace(
        "responses_encrypted_replay_stripped",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        dropped_items=sum(dropped.values()),
        dropped_by_type=dropped,
        repaired_items=repaired,
        exception=_trace_exception(exception),
    )
    return True


def _is_agent_message_item_refused_error(exception: Exception) -> bool:
    """Whether a route refused Codex's OpenAI-only hand-off item.

    Third-party Responses implementations answer the ``agent_message`` item
    type with a shape error that names the top-level ``input`` field: hanbao
    returns ``request field input must be a string`` even though it accepts an
    ordinary item list, images and ``tool_search``.  A few spellings quote the
    field; all of them are the same verdict, and none of them is a message
    *content* refusal (DeepSeek's chat wire says ``input content must be a
    string`` for that, which keeps its own failover reading).
    """

    if _exception_status_code(exception) not in (400, 422):
        return False
    text = _exception_text(exception)
    return any(
        marker in text
        for marker in (
            "request field input must be a string",
            "`input` must be a string",
            '"input" must be a string',
            "'input' must be a string",
        )
    )


def _strip_unsupported_agent_messages(
    request_kwargs: Optional[dict],
    exception: Exception,
) -> bool:
    """Answer a hand-off-item refusal with a portable user message.

    Codex's Multi-Agent V2 sends a sub-agent task as ``agent_message``, an
    OpenAI Beta item.  A third-party Responses endpoint may reject the item
    type while accepting the same text as an ordinary message.  The visible
    envelope and any plaintext payload are kept, so the child still receives
    its task; OpenAI-minted ciphertext cannot be read here and is dropped.

    The repair is per turn: it edits the ``input`` list in place, because every
    hop of this attempt derives its kwargs from it, and a second refusal would
    otherwise buy a third identical replay.  The marker also lets the pre-call
    conversion and this refusal path share one body instead of converting it
    twice.
    """

    if not isinstance(request_kwargs, dict):
        return False
    if not _is_agent_message_item_refused_error(exception):
        return False
    if not _responses_request_module._request_has_responses_shape(request_kwargs):
        return False
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs,
        "litellm_metadata",
    ) or {}
    if _AGENT_MESSAGE_ITEMS_BRIDGED_METADATA_KEY in metadata:
        return False
    items = request_kwargs.get("input")
    if not isinstance(items, list) or not items:
        return False
    updated_items, stats, changed = (
        _agent_message_module.agent_messages_as_user_messages(items)
    )
    if not changed:
        return False

    items[:] = updated_items
    updated_metadata = metadata.copy()
    updated_metadata[_AGENT_MESSAGE_ITEMS_BRIDGED_METADATA_KEY] = stats
    request_kwargs["litellm_metadata"] = updated_metadata
    _trace_module._route_trace(
        "agent_message_items_bridged",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=_deployment_id_from_request(request_kwargs),
        route_key=_deployment_route_key_from_request(request_kwargs),
        source="refusal",
        converted=stats.get("converted", 0),
        dropped_empty=stats.get("dropped_empty", 0),
        dropped_encrypted_parts=stats.get("dropped_encrypted_parts", 0),
        exception=_trace_exception(exception),
    )
    return True


def _is_encrypted_replay_refused_error(exception: Exception) -> bool:
    """Whether a route says it cannot decrypt the history it was sent.

    OpenAI's Responses wire binds ``encrypted_content`` -- a reasoning item, or
    the payload of a Codex ``agent_message`` -- to the organization that minted
    it.  A replay carrying items from another organization is answered with
    ``Encrypted function output content could not be decrypted or decoded``,
    sometimes followed by OpenAI's own explanation about load balancing across
    API keys.  A station may pass the sentence through in its own envelope, so
    the wording, not the status, is what identifies it.

    The refusal is about *this history at this route*, not about the request's
    bytes and not about the route being broken: a sibling whose account minted
    those items serves the same replay, and the refusing route's next request
    is unaffected.  Read as an unclassified request error it ended the turn on
    the first route and told the client nothing it could act on (live
    2026-11-18: a Codex thread carrying subagent messages died with the
    station's raw envelope after one sibling timed out).  Classified here, the
    command names its cause and the router keeps looking for a route that can
    read the history.
    """

    text = _exception_text(exception).lower()
    if not text:
        return False
    if _is_request_body_size_rejection_error(exception):
        return False
    return (
        "encrypted function output content could not be decrypted or decoded"
        in text
        or "encrypted content is tied to the organization that created it"
        in text
    )


def _upstream_encrypted_replay_refused_message(model_group: str) -> str:
    """The one sentence for a history no candidate route could decrypt.

    Shared by the Responses terminal event and the native chunk.  The signed
    items are bound to the organization that produced them, so the action that
    changes the outcome is a new task -- minted by whichever route serves it --
    and not another resend of the same history.
    """

    return (
        "No candidate route could decrypt this conversation's encrypted "
        f"history for {model_group}: the signed items were produced by a "
        "different upstream organization. Start a new task so the history is "
        "minted again on one route."
    )


def _is_responses_schema_unsupported_error(exception: Exception) -> bool:
    if _exception_status_code(exception) not in (400, 422):
        return False
    if _is_terminal_prompt_or_policy_error(exception):
        return False
    text = _exception_text(exception)
    if not text:
        return False
    if not any(
        marker in text
        for marker in (
            "invalid responses api request",
            "invalid_prompt",
            "responses api request",
        )
    ):
        return False
    return any(
        marker in text
        for marker in (
            "invalid_union",
            "invalid_type",
            "invalid_value",
            "invalid input: expected",
            "expected string, received array",
            "expected array, received undefined",
            "expected object, received",
            "expected string",
            "expected array",
        )
    )


def _is_xhigh_reasoning_unsupported_error(exception: Exception) -> bool:
    if _exception_status_code(exception) != 400:
        return False
    text = _exception_text(exception)
    if _XHIGH_REASONING_EFFORT not in text:
        return False
    if any(
        re.search(pattern, text)
        for pattern in (
            r"\bxhigh\b[^.\n]{0,80}\b(?:not supported|unsupported|not allowed)\b",
            r"\b(?:not support|does not support|not supported|unsupported|not allowed)\b[^.\n]{0,80}\bxhigh\b",
            r"不支持\s*xhigh",
            r"xhigh\s*不支持",
        )
    ):
        return True
    if (
        any(
            marker in text
            for marker in (
                "valid levels",
                "valid values",
                "supported values",
                "input should be",
                "expected",
                "only supports",
                "must be one of",
                "should be one of",
                "allowed values",
                "只支持",
            )
        )
        and all(
            re.search(rf"(?<![a-z0-9_]){level}(?![a-z0-9_])", text)
            for level in ("low", "medium", "high")
        )
    ):
        return True
    return False


def _valid_chat_tool_name(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not _CHAT_TOOL_NAME_PATTERN.match(name):
        return None
    return name
