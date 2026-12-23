"""Route recovery, failover, and keepalive for the Responses stream.

The stream can outlive its first upstream attempt: a route falls over, the
recovery poll waits for a cooldown, an upstream stalls after a partial answer,
and the client keeps its connection open through keepalive frames.  That whole
conversation lives here; :mod:`young_router.proxy.streaming` owns the delivery of
the chunks themselves and calls back into these helpers.

Importing either module first is safe: the helpers below resolve
:mod:`young_router.proxy.streaming` lazily through :class:`_StreamingModuleProxy`.
"""

from __future__ import annotations

import re
from contextlib import aclosing
from datetime import datetime, timezone

from . import responses_request as _responses_request_module
from . import request_context as _request_context_module
from . import responses_execution as _responses_execution_module
from . import routing as _routing_module
from . import state as _state_module
from . import trace as _trace_module


from .base import (
    Any,
    AsyncIterator,
    List,
    Optional,
    _CURRENT_EXCLUDED_DEPLOYMENT_IDS,
    _CURRENT_SELECTED_DEPLOYMENT_BOX,
    _JSONStreamEvent,
    _RouteOrder,
    _mark_exception_as_local_shutdown,
    _proxy_shutdown_event,
    asyncio,
    time,
)


# The delivery helpers in young_router.proxy.streaming that these recovery paths call
# back into.  Resolved lazily so importing either module first is safe.
class _StreamingModuleProxy:
    def __getattr__(self, name: str) -> Any:
        from . import streaming

        return getattr(streaming, name)


_streaming_module = _StreamingModuleProxy()


def _reset_route_exhaustion_retry_state(
    request_data: dict,
    exception: Exception,
    *,
    preserve_failed_deployment: bool = False,
    preserve_existing_exclusions: bool = False,
    preserve_target_order: bool = False,
) -> None:
    target_order = _responses_request_module._request_target_order(request_data)
    if target_order is None:
        target_order = _responses_execution_module._failed_deployment_order(exception)
    failed_id = (
        _responses_execution_module._failed_deployment_id(exception)
        or _routing_module._deployment_id_from_request(request_data)
    )
    existing_excluded_ids = _responses_request_module._request_excluded_deployment_ids(request_data)
    if preserve_failed_deployment and failed_id:
        excluded_ids = existing_excluded_ids
        excluded_ids.add(failed_id)
        _write_request_excluded_deployment_ids(request_data, excluded_ids)
        try:
            exception.excluded_deployment_ids = sorted(excluded_ids)  # type: ignore[attr-defined]
        except Exception:
            pass
    elif preserve_existing_exclusions and existing_excluded_ids:
        _write_request_excluded_deployment_ids(request_data, existing_excluded_ids)
    else:
        _write_request_excluded_deployment_ids(request_data, set())
        try:
            delattr(exception, "excluded_deployment_ids")
        except AttributeError:
            pass
        except Exception:
            pass
        if _routing_module._is_no_deployments_available_error(exception):
            try:
                delattr(exception, "failed_deployment_order")
            except AttributeError:
                pass
            except Exception:
                pass
    if preserve_target_order and target_order is not None:
        request_data["_target_order"] = target_order
    else:
        request_data.pop("_target_order", None)


def _write_request_excluded_deployment_ids(
    request_data: dict,
    excluded_ids: set[str],
) -> None:
    """Write one exclusion set to every place LiteLLM reads it from.

    ``_sync_failed_deployment_exclusions`` records a refusal twice: the
    underscore key and ``litellm_metadata.excluded_deployment_ids``, because
    LiteLLM rebuilds the router kwargs between the fallback call and deployment
    selection and only the metadata survives that rebuild. Clearing one copy is
    what made the recovery poll's pool reopen a no-op: every later attempt was
    refused before it reached an upstream, so the poll could never select the
    route it had just refreshed, and a single-route group looped for the whole
    window while the client showed a spinner.
    """

    serialized = sorted(excluded_ids)
    if serialized:
        request_data["_excluded_deployment_ids"] = serialized
    else:
        request_data.pop("_excluded_deployment_ids", None)
    metadata = request_data.get("litellm_metadata")
    if isinstance(metadata, dict) and (
        "excluded_deployment_ids" in metadata or serialized
    ):
        metadata = metadata.copy()
        if serialized:
            metadata["excluded_deployment_ids"] = serialized
        else:
            metadata.pop("excluded_deployment_ids", None)
        request_data["litellm_metadata"] = metadata
    _CURRENT_EXCLUDED_DEPLOYMENT_IDS.set(set(serialized))


def _configured_stream_deployments(router: Any, request_data: dict) -> list[dict]:
    # The wire model can also be another public group's name. Ask only the
    # group that owns the selected route, just as the hedge dispatch does.
    group = _streaming_module._stream_route_group(request_data)
    if not group:
        return []
    metadata = _request_context_module._request_metadata_dict(request_data, "metadata") or {}
    try:
        return _routing_module._router_configured_deployments(
            router, group, team_id=metadata.get("user_api_key_team_id"),
        )
    except Exception:
        return []


def _configured_deployment_orders(router: Any, request_data: dict) -> list[_RouteOrder]:
    return sorted({
        order for deployment in _configured_stream_deployments(router, request_data)
        if (order := _responses_request_module._deployment_order(deployment)) is not None
    })


def _configured_deployment_ids(router: Any, request_data: dict) -> set[str]:
    return {
        route for deployment in _configured_stream_deployments(router, request_data)
        if (route := _responses_request_module._deployment_id(deployment))
    }

def _next_configured_order(
    orders: list[_RouteOrder],
    previous_order: Optional[_RouteOrder],
) -> Optional[_RouteOrder]:
    if not orders:
        return None
    if previous_order is None:
        return orders[0]
    for order in orders:
        if order > previous_order:
            return order
    return orders[0]

def _route_recovery_exhausted_order(
    request_data: dict,
    exception: Exception,
) -> Optional[_RouteOrder]:
    order = _responses_execution_module._failed_deployment_order(exception)
    if order is None:
        order = _responses_request_module._request_target_order(request_data)
    if order is None:
        order = _routing_module._deployment_order_from_request(request_data)
    return order

def _route_recovery_next_poll_order(
    router: Any,
    request_data: dict,
    exception: Exception,
) -> Optional[_RouteOrder]:
    orders = _configured_deployment_orders(router, request_data)
    return _next_configured_order(orders, _route_recovery_exhausted_order(request_data, exception))


def _concurrency_queue_deadline(
    attempt_deadline: Optional[float],
    poll_deadline: Optional[float],
) -> Optional[float]:
    """The latest moment one recovery attempt may stay queued for a slot.

    Both deadlines already exist and the queue borrows them, so there is no
    separate wait setting to keep in step: this attempt's own start budget ends
    the wait it is inside, and the recovery window is what bounds the whole
    turn (four hours by default).  Two deadlines, one answer: the earlier one,
    because waiting past either ends a round that has not started answering.
    """

    candidates = [
        value for value in (attempt_deadline, poll_deadline) if value is not None
    ]
    return min(candidates) if candidates else None

async def _stream_streaming_error_fallback(
    request_data: dict,
    exception: Exception,
) -> AsyncIterator[Any]:
    # Streaming follows the same explicit same-route budget regardless of
    # client protocol. A failed fallback stream that has not delivered
    # visible output or a terminal event is a completed route attempt, not a
    # same-route retry; keep advancing while each failure adds a new excluded
    # deployment.  The configured deployment pool therefore bounds the loop.
    delay_seconds = _routing_module._stream_route_exhaustion_retry_delay_seconds()
    attempt = 0
    allow_repeated_attempt = False
    is_responses_stream = _streaming_module._request_is_responses_stream(request_data)
    is_structured_compaction = (
        _responses_request_module._request_has_structured_codex_compaction(
            request_data
        )
    )
    while True:
        buffered_chunks: List[Any] = []
        started_delivery = False
        excluded_before = (
            _responses_request_module._request_excluded_deployment_ids(
                request_data
            )
        )
        try:
            async for chunk in _streaming_module._stream_streaming_error_fallback_round(
                request_data,
                exception,
                allow_repeated_attempt=allow_repeated_attempt,
            ):
                if is_responses_stream and not started_delivery:
                    deliverable = bool(
                        _streaming_module._stream_chunk_has_visible_output(chunk)
                        or _streaming_module._responses_completed_chunk_has_usable_output(
                            chunk,
                            request_data,
                        )
                        or _streaming_module._responses_stream_chunk_is_incomplete_terminal(chunk)
                    )
                    if not deliverable:
                        buffered_chunks.append(chunk)
                        continue
                    started_delivery = True
                    for buffered_chunk in buffered_chunks:
                        yield buffered_chunk
                    buffered_chunks.clear()
                else:
                    started_delivery = True
                yield chunk
            return
        except Exception as exc:
            buffered_chunks.clear()
            # The attempt whose stream just ended is no longer in flight, so its
            # concurrency slot goes back before the next hop is selected
            # against the count.  Only an attempt that was cut before it
            # delivered visible output may advance; one that already rewrote
            # the client's stream keeps its slot until the lease ages out,
            # because the turn really did hold the route for that long.
            if not started_delivery:
                _routing_module._release_request_concurrency_slots(
                    request_data, deployment_only=True
                )
            if started_delivery:
                _routing_module._mark_same_deployment_retry_exhausted(exc)
                _routing_module._sync_failed_deployment_exclusions(request_data, exc)
                raise
            if (
                not _routing_module._is_no_deployments_available_error(exc)
                and not _routing_module._is_request_scoped_priority_deployment_failover_error(
                    exc,
                    request_data,
                )
            ):
                raise
            structured_compaction_wait_failed = (
                is_structured_compaction
                and _routing_module._is_local_stream_timeout_error(exc)
            )
            if structured_compaction_wait_failed:
                # A structured compaction replays the complete signed history.
                # Once its replacement route has consumed a timed-out stream
                # attempt, another ordered replay only adds another full
                # stream wait and cannot make that failed attempt valid.
                # Keep the existing timeout values; bound only the route hop.
                _routing_module._mark_same_deployment_retry_exhausted(exc)
                _routing_module._sync_failed_deployment_exclusions(
                    request_data,
                    exc,
                )
                _trace_module._request_route_trace(
                    "codex_compaction_streaming_fallback_stopped", request_data,
                    reason="stream_wait_timeout",
                    exception=_routing_module._trace_exception(exc),
                )
                raise
            excluded_after = (
                _responses_request_module._request_excluded_deployment_ids(
                    request_data
                )
            )
            newly_excluded = excluded_after - excluded_before
            from litellm.proxy.proxy_server import llm_router

            configured_deployment_ids = (
                _configured_deployment_ids(llm_router, request_data)
                if llm_router is not None
                else set()
            )
            remaining_deployment_ids = (
                configured_deployment_ids - excluded_after
            )
            route_attempt_consumed = bool(
                newly_excluded & configured_deployment_ids
            )
            if route_attempt_consumed:
                if not remaining_deployment_ids:
                    raise
                _trace_module._request_route_trace(
                    "streaming_error_fallback_route_hop", request_data,
                    excluded_deployment_ids=sorted(excluded_after),
                    newly_excluded_deployment_ids=sorted(newly_excluded),
                    remaining_deployment_ids=sorted(remaining_deployment_ids),
                    exception=_routing_module._trace_exception(exc),
                )
                exception = exc
                attempt = 0
                allow_repeated_attempt = True
                continue

            attempt_budget = _routing_module._same_deployment_retry_budget(exc)
            if attempt < attempt_budget:
                attempt += 1
                retry_delay_seconds = _routing_module._route_exhaustion_retry_delay_for_exception(
                    exc,
                    delay_seconds,
                )
                _trace_module._request_route_trace(
                    "route_exhaustion_retry", request_data,
                    retry_attempt=attempt,
                    max_retries=attempt_budget,
                    retry_delay_seconds=retry_delay_seconds,
                    configured_retry_delay_seconds=delay_seconds,
                    exception=_routing_module._trace_exception(exc),
                )
                _reset_route_exhaustion_retry_state(
                    request_data,
                    exc,
                    preserve_failed_deployment=False,
                    preserve_existing_exclusions=False,
                )
                exception = exc
                allow_repeated_attempt = True
                if retry_delay_seconds > 0:
                    await asyncio.sleep(retry_delay_seconds)
                continue

            _routing_module._mark_same_deployment_retry_exhausted(exc)
            _routing_module._sync_failed_deployment_exclusions(request_data, exc)
            excluded_after = (
                _responses_request_module._request_excluded_deployment_ids(
                    request_data
                )
            )
            newly_excluded = excluded_after - excluded_before
            remaining_deployment_ids = configured_deployment_ids - excluded_after
            if not (
                newly_excluded & configured_deployment_ids
                and remaining_deployment_ids
            ):
                raise
            _trace_module._request_route_trace(
                "streaming_error_fallback_route_hop", request_data,
                excluded_deployment_ids=sorted(excluded_after),
                newly_excluded_deployment_ids=sorted(newly_excluded),
                remaining_deployment_ids=sorted(remaining_deployment_ids),
                exception=_routing_module._trace_exception(exc),
            )
            exception = exc
            attempt = 0
            allow_repeated_attempt = True

async def _stream_route_recovery_poll_attempt(
    request_data: dict,
    exception: Exception,
    *,
    attempt: int,
    deadline: Optional[float] = None,
) -> AsyncIterator[Any]:
    selected_deployment_box: dict[str, Any] = {}
    fallback_iterator = _streaming_module._stream_streaming_error_fallback_round(
        request_data,
        exception,
        allow_repeated_attempt=True,
        route_recovery_poll=True,
    ).__aiter__()
    buffered_chunks: List[Any] = []
    completion_state = _streaming_module._ResponsesStreamCompletionState(request_data)
    started_delivery = False
    next_chunk_task = None

    def delivered(chunk: Any) -> Optional[Any]:
        """What this client receives for one upstream chunk, or ``None`` to drop it.

        ``_responses_stream_chunk_for_delivery`` answers ``None`` for a frame
        this client must not see.  Two traps live at this seam, both observed on
        a live recovery: without the request the reasoning-visibility rule read
        every attempt as "no summary asked for" and dropped the thinking of a
        client that had asked, and yielding that ``None`` handed LiteLLM's
        serializer a chunk it writes as the literal ``data: None`` -- a body
        every Responses client rejects as malformed JSON, which ended the turn
        exactly while this poll was trying to keep it alive.
        """

        return _streaming_module._responses_stream_chunk_for_delivery(
            chunk,
            request_data,
        )

    configured_timeout_seconds = _routing_module._stream_start_timeout_seconds_for_request(request_data)
    request_timeout_seconds = configured_timeout_seconds
    if deadline is not None and attempt > 1:
        remaining_poll_seconds = max(0.0, deadline - time.monotonic())
        if request_timeout_seconds > 0:
            request_timeout_seconds = min(request_timeout_seconds, remaining_poll_seconds)
        else:
            request_timeout_seconds = remaining_poll_seconds
    attempt_deadline = (
        time.monotonic() + request_timeout_seconds
        if request_timeout_seconds > 0
        else None
    )

    async def _cancel_next_chunk_task() -> None:
        nonlocal next_chunk_task
        task = next_chunk_task
        next_chunk_task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except (asyncio.CancelledError, StopAsyncIteration):
            pass
        except Exception:
            pass

    try:
        while True:
            if next_chunk_task is None:
                selected_deployment_box_token = _CURRENT_SELECTED_DEPLOYMENT_BOX.set(
                    selected_deployment_box
                )
                # A full pool is a queue here, not a refusal: this round is the
                # only attempt the client is watching through keepalives, so it
                # is the only attempt allowed to wait for a slot.  The wait is
                # bounded by the deadlines this round already obeys -- the
                # attempt's own start budget and the recovery window -- so no
                # separate setting decides how long a turn may queue.
                concurrency_deadline_token = (
                    _routing_module._set_concurrency_wait_deadline(
                        _concurrency_queue_deadline(attempt_deadline, deadline)
                    )
                )
                try:
                    next_chunk_task = asyncio.create_task(fallback_iterator.__anext__())
                finally:
                    _routing_module._reset_concurrency_wait_deadline(
                        concurrency_deadline_token
                    )
                    _CURRENT_SELECTED_DEPLOYMENT_BOX.reset(selected_deployment_box_token)
            try:
                wait_seconds = _streaming_module._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS
                if not started_delivery and attempt_deadline is not None:
                    remaining_seconds = attempt_deadline - time.monotonic()
                    if remaining_seconds <= 0:
                        await _cancel_next_chunk_task()
                        completed_compat = (
                            _streaming_module._codex_compaction_done_item_completed_compat(
                                completion_state,
                                request_data,
                                reason="route_recovery_attempt_deadline",
                            )
                        )
                        if completed_compat is not None:
                            for buffered_chunk in buffered_chunks:
                                if (delivered_chunk := delivered(buffered_chunk)) is not None:
                                    yield delivered_chunk
                            yield completed_compat
                            return
                        raise _streaming_module._stream_route_recovery_wait_timeout_exception(
                            request_data,
                            buffered_chunks=len(buffered_chunks),
                            timeout_seconds=configured_timeout_seconds,
                            selected_deployment_box=selected_deployment_box,
                        ) from None
                    wait_seconds = min(wait_seconds, remaining_seconds)
                chunk = await asyncio.wait_for(
                    asyncio.shield(next_chunk_task),
                    timeout=wait_seconds,
                )
                next_chunk_task = None
            except StopAsyncIteration:
                next_chunk_task = None
                completed_compat = _streaming_module._codex_compaction_done_item_completed_compat(
                    completion_state,
                    request_data,
                    reason="route_recovery_clean_eof",
                )
                if completed_compat is not None:
                    for buffered_chunk in buffered_chunks:
                        if (delivered_chunk := delivered(buffered_chunk)) is not None:
                            yield delivered_chunk
                    yield completed_compat
                return
            except asyncio.TimeoutError:
                if next_chunk_task is not None and next_chunk_task.done():
                    completed_task = next_chunk_task
                    next_chunk_task = None
                    # The task may complete at the exact keepalive boundary.
                    # Consume its chunk below rather than dropping it and
                    # starting a second recovery attempt.
                    try:
                        chunk = completed_task.result()
                    except StopAsyncIteration:
                        completed_compat = _streaming_module._codex_compaction_done_item_completed_compat(
                            completion_state,
                            request_data,
                            reason="route_recovery_clean_eof",
                        )
                        if completed_compat is not None:
                            for buffered_chunk in buffered_chunks:
                                if (delivered_chunk := delivered(buffered_chunk)) is not None:
                                    yield delivered_chunk
                            yield completed_compat
                        return
                elif not started_delivery:
                    if (
                        attempt_deadline is not None
                        and (attempt_deadline - time.monotonic()) <= 0
                    ):
                        await _cancel_next_chunk_task()
                        completed_compat = (
                            _streaming_module._codex_compaction_done_item_completed_compat(
                                completion_state,
                                request_data,
                                reason="route_recovery_attempt_timeout",
                            )
                        )
                        if completed_compat is not None:
                            for buffered_chunk in buffered_chunks:
                                if (delivered_chunk := delivered(buffered_chunk)) is not None:
                                    yield delivered_chunk
                            yield completed_compat
                            return
                        raise _streaming_module._stream_route_recovery_wait_timeout_exception(
                            request_data,
                            buffered_chunks=len(buffered_chunks),
                            timeout_seconds=configured_timeout_seconds,
                            selected_deployment_box=selected_deployment_box,
                        ) from None
                    yield _route_recovery_sse_keepalive(
                        attempt,
                        request_data=request_data,
                        phase="attempt",
                    )
                    continue
                else:
                    # The answer has started: this wake-up is only the
                    # keepalive interval, not a verdict on the route.  Raising
                    # the bare timeout here dropped an answer whose model was
                    # quiet for longer than the interval between two frames;
                    # the stream's own idle watchdog is what ends one that has
                    # really stopped, exactly as in the native attempt below.
                    yield _route_recovery_sse_keepalive(
                        attempt,
                        request_data=request_data,
                        phase="attempt",
                    )
                    continue

            if started_delivery:
                if (delivered_chunk := delivered(chunk)) is not None:
                    yield delivered_chunk
                if _streaming_module._responses_stream_chunk_is_completed(chunk):
                    return
                continue

            buffered_chunks.append(chunk)
            completion_state.remember(chunk)
            terminal_exception = _streaming_module._route_recovery_terminal_chunk_exception(
                chunk,
                request_data,
                selected_deployment_box,
                buffer=buffered_chunks,
            )
            if terminal_exception is not None:
                raise terminal_exception
            if not _streaming_module._stream_chunk_has_deliverable_route_recovery_output(
                chunk,
                request_data,
            ):
                continue

            completed_compat_chunk = _streaming_module._responses_output_limit_incomplete_as_completed_chunk(
                chunk,
                request_data,
            )
            if completed_compat_chunk is not None:
                chunk = completed_compat_chunk
                buffered_chunks[-1] = chunk

            if _streaming_module._responses_stream_chunk_is_incomplete_terminal(chunk):
                raise _streaming_module._responses_incomplete_stream_exception(
                    "route recovery attempt ended before response.completed",
                    buffer=buffered_chunks,
                    request_data=request_data,
                )

            started_delivery = True
            for buffered_chunk in buffered_chunks:
                if (delivered_chunk := delivered(buffered_chunk)) is not None:
                    yield delivered_chunk
            buffered_chunks.clear()
            if _streaming_module._responses_stream_chunk_is_completed(chunk):
                return
    except Exception as exc:
        completed_compat = _streaming_module._codex_compaction_done_item_completed_compat(
            completion_state,
            request_data,
            reason="route_recovery_stream_error_after_completed_compaction_item",
            exception=exc,
        )
        if completed_compat is not None:
            for buffered_chunk in buffered_chunks:
                if (delivered_chunk := delivered(buffered_chunk)) is not None:
                    yield delivered_chunk
            yield completed_compat
            return
        raise
    finally:
        await _cancel_next_chunk_task()
        try:
            await fallback_iterator.aclose()
        except Exception:
            pass

def _chat_completions_stream_chunk_is_terminal(
    chunk: Any,
    finished_choice_indices: set[int],
    *,
    expected_choices: int,
) -> bool:
    dumped = _streaming_module._stream_chunk_dump(chunk)
    choices = dumped.get("choices")
    if not isinstance(choices, list):
        return False
    for offset, choice in enumerate(choices):
        if not isinstance(choice, dict) or choice.get("finish_reason") is None:
            continue
        index = choice.get("index")
        finished_choice_indices.add(index if isinstance(index, int) else offset)
    return len(finished_choice_indices) >= expected_choices

def _anthropic_messages_stream_chunk_is_terminal(chunk: Any) -> bool:
    return _streaming_module._stream_chunk_type(chunk) == "message_stop"

def _native_stream_chunk_is_terminal(
    chunk: Any,
    request_data: dict,
    finished_choice_indices: set[int],
) -> bool:
    if _streaming_module._request_is_anthropic_messages_stream(request_data):
        return _streaming_module._anthropic_messages_stream_chunk_is_terminal(chunk)
    requested_choices = request_data.get("n")
    expected_choices = (
        requested_choices
        if isinstance(requested_choices, int) and requested_choices > 0
        else 1
    )
    return _chat_completions_stream_chunk_is_terminal(
        chunk,
        finished_choice_indices,
        expected_choices=expected_choices,
    )

def _native_stream_incomplete_exception(
    request_data: dict,
    *,
    buffered_chunks: int,
    selected_deployment_box: Optional[dict[str, Any]] = None,
    empty_completion: bool = False,
) -> Exception:
    is_anthropic = _streaming_module._request_is_anthropic_messages_stream(request_data)
    protocol_name = "Anthropic Messages" if is_anthropic else "Chat Completions"
    terminal_name = "message_stop" if is_anthropic else "finish_reason"
    reason = (
        "anthropic_messages_stream_incomplete"
        if is_anthropic
        else "chat_completions_stream_incomplete"
    )
    exception = RuntimeError(
        f"{protocol_name} stream ended without an answer" if empty_completion
        else f"{protocol_name} stream ended before a terminal {terminal_name}"
    )
    exception.status_code = 503  # type: ignore[attr-defined]
    exception.stream_incomplete = True  # type: ignore[attr-defined]
    exception.body = {  # type: ignore[attr-defined]
        "reason": reason,
        "buffered_chunks": buffered_chunks,
    }
    if empty_completion:
        # The route did close its own call; it just spent it without answer
        # text.  The marker has to be set before the failover mark below records
        # this attempt, or the route is charged with a cooldown for an empty
        # answer its own thinking budget produced -- the same reading as a
        # Responses turn whose answer was empty (``routing`` declines a cooldown
        # for exactly this marker).
        exception.empty_completion = True  # type: ignore[attr-defined]
    failure_request = request_data.copy()
    _routing_module._apply_current_selected_deployment_to_request(
        failure_request,
        selected_box=selected_deployment_box,
    )
    _routing_module._mark_exception_for_deployment_failover(
        exception,
        failure_request,
    )
    return exception

def _reject_empty_chat_stop(
    chunks: list[Any], request_data: dict, selected_deployment_box: Optional[dict] = None,
) -> None:
    # A fallback is buffered up to its terminal. Check the entire attempt,
    # including content on the finish frame, before recording route success.
    if request_data.get("n") not in (None, 1) or _streaming_module._request_is_anthropic_messages_stream(request_data):
        return
    choices = _bridge_choices(chunks[-1])
    # The AGY bridge forwards an explicit output limit as MAX_TOKENS.
    if any(c.get("finish_reason") == "length" for c in choices) and (
        _streaming_module._antigravity_module.is_bridge_tool_request(request_data)
    ):
        return
    if not any(c.get("finish_reason") in ("stop", "length") for c in choices):
        return
    for chunk in chunks:
        if _streaming_module._stream_chunk_has_visible_output(chunk):
            return
        for choice in _bridge_choices(chunk):
            delta = choice.get("delta") or {}
            if delta.get("refusal") or delta.get("audio") or delta.get("images"):
                return
    _trace_module._request_route_trace("empty_chat_completion", request_data, chunks=len(chunks))
    raise _native_stream_incomplete_exception(
        request_data, buffered_chunks=len(chunks), empty_completion=True,
        selected_deployment_box=selected_deployment_box,
    )


def _bridge_choices(chunk: Any) -> list[dict]:
    # The native bridge consumes choice zero, including coalesced SSE frames.
    return [
        choice for frame in _streaming_module._stream_chunk_dumps(chunk)
        for choice in frame.get("choices") or [] if isinstance(choice, dict) and choice.get("index", 0) == 0
    ]


def _validate_antigravity_completion(
    chunks: list[Any], request_data: dict, selected_deployment_box: Optional[dict[str, Any]] = None,
) -> None:
    antigravity = _streaming_module._antigravity_module
    if not antigravity.is_bridge_tool_request(request_data):
        return
    required = request_data.get("tool_choice") == "required"
    choices = [choice for chunk in chunks for choice in _bridge_choices(chunk)]
    if not any(choice.get("finish_reason") in {"stop", "tool_calls"} for choice in choices):
        return
    message = antigravity.bridge_completion_error(choices, request_data.get("tools") or [], required=required)
    if message is None:
        return
    exception = RuntimeError(message)
    exception.status_code = 502  # type: ignore[attr-defined]
    failure_request = request_data.copy()
    _routing_module._apply_current_selected_deployment_to_request(failure_request, selected_box=selected_deployment_box)
    _routing_module._mark_exception_for_deployment_failover(exception, failure_request)
    raise exception


async def _yield_antigravity_native_stream(
    response: Any,
    request_data: dict,
    *,
    selected_deployment_box: Optional[dict[str, Any]] = None,
) -> AsyncIterator[Any]:
    """Stream a native Antigravity attempt while validating at its terminal.

    The bridge consumes OpenAI Chat deltas one by one and turns tool calls
    into Gemini partialArgs.  Buffering this layer until finish_reason made
    every tool turn arrive in one burst; this reader forwards meaningful
    output immediately and keeps only the terminal validation/accounting.
    """

    buffered_chunks: List[Any] = []
    start_chunks: List[Any] = []
    delivered = False
    saw_terminal = False
    terminal_committed = False
    finished_choice_indices: set[int] = set()
    stream_options = request_data.get("stream_options")
    await_usage = (
        not _streaming_module._request_is_anthropic_messages_stream(request_data)
        and isinstance(stream_options, dict)
        and stream_options.get("include_usage") is True
    )
    source = _streaming_module._stream_with_idle_timeout(response, request_data)
    attempt = None
    success_request = request_data.copy()
    row_id = None
    summary = None
    try:
        async for chunk in source:
            if saw_terminal:
                if _streaming_module._stream_chunk_dump(chunk).get("usage") is not None:
                    summary = chunk
                    yield chunk
                    return
                continue
            chunk_exception = _streaming_module._stream_chunk_error_exception(chunk)
            if chunk_exception is not None:
                failure_request = request_data.copy()
                _routing_module._apply_current_selected_deployment_to_request(
                    failure_request,
                    selected_box=selected_deployment_box,
                )
                _routing_module._mark_exception_for_deployment_failover(
                    chunk_exception,
                    failure_request,
                )
                raise chunk_exception
            buffered_chunks.append(chunk)
            if not _native_stream_chunk_is_terminal(
                chunk,
                request_data,
                finished_choice_indices,
            ):
                meaningful = (
                    _streaming_module._stream_chunk_has_visible_output(chunk)
                    or _streaming_module._stream_chunk_has_meaningful_delta(chunk)
                )
                if not meaningful and not delivered:
                    start_chunks.append(chunk)
                    continue
                if not delivered:
                    for pending_chunk in start_chunks:
                        yield pending_chunk
                    start_chunks.clear()
                    delivered = True
                yield chunk
                continue
            _validate_antigravity_completion(
                buffered_chunks,
                request_data,
                selected_deployment_box,
            )
            _reject_empty_chat_stop(
                buffered_chunks,
                request_data,
                selected_deployment_box,
            )
            if not delivered:
                for pending_chunk in start_chunks:
                    yield pending_chunk
                start_chunks.clear()
                delivered = True
            _routing_module._apply_current_selected_deployment_to_request(
                success_request,
                selected_box=selected_deployment_box,
            )
            _routing_module._record_deployment_success_for_cooldown(success_request)
            marker = _routing_module._selected_deployment_marker_from_box(selected_deployment_box)
            row_id = (
                _routing_module._pending_request_log_id_from_marker(marker)
                or _routing_module._trace_request_id(success_request)
            )
            attempt = _state_module._in_flight_attempt(
                row_id,
                deployment_id=_routing_module._deployment_id_from_request(success_request),
            )
            summary = chunk
            terminal_committed = True
            saw_terminal = True
            yield chunk
            if not await_usage or _streaming_module._stream_chunk_dump(chunk).get("usage") is not None:
                return
    except Exception:
        if saw_terminal:
            return
        raise
    finally:
        await source.aclose()
        if terminal_committed and attempt is not None:
            entry = _state_module._take_pending_attempt(row_id, attempt)
            if entry is not None:
                record = entry["record"]
                success = _routing_module._request_log_record(
                    "success",
                    {
                        **success_request,
                        _routing_module._REQUEST_LOG_ID_KEY: row_id,
                    },
                    summary,
                    end_time=datetime.now(timezone.utc),
                )
                for key in (
                    "ts",
                    "time_to_first_token_ms",
                    "time_to_first_token_source",
                    "first_stream_output_at",
                    "usage",
                    "response_cost",
                    "client_surface",
                ):
                    if key in success:
                        record[key] = success[key]
                record.pop("heartbeat", None)
                record["status"] = "success"
                record["duration_ms"] = _state_module._attempt_duration_ms(entry)
                record["attempt_outcome"] = _routing_module._successful_attempt_outcome(record)
                _state_module._remember_terminal_attempt(record, "success")
                _state_module._append_recent_request(record)

    if saw_terminal:
        return

    raise _native_stream_incomplete_exception(
        request_data,
        buffered_chunks=len(buffered_chunks),
        selected_deployment_box=selected_deployment_box,
    )


async def _yield_native_stream_after_terminal(
    response: Any,
    request_data: dict,
    *,
    selected_deployment_box: Optional[dict[str, Any]] = None,
) -> AsyncIterator[Any]:
    """Validate a native SSE attempt before committing it to the client.

    Chat Completions and Anthropic Messages use different terminal frames, but
    both can be buffered until their own terminal frame. That preserves the
    same routing opportunity as Responses without exposing a partial replay.
    """

    buffered_chunks: List[Any] = []
    finished_choice_indices: set[int] = set()
    saw_terminal = False
    stream_options = request_data.get("stream_options")
    await_usage = (
        not _streaming_module._request_is_anthropic_messages_stream(request_data)
        and isinstance(stream_options, dict)
        and stream_options.get("include_usage") is True
    )
    source = _streaming_module._stream_with_idle_timeout(response, request_data)
    attempt = None
    terminal_replayed = False
    try:
        async for chunk in source:
            if saw_terminal:
                if _streaming_module._stream_chunk_dump(chunk).get("usage") is not None:
                    summary = chunk
                    yield chunk
                    return
                continue
            chunk_exception = _streaming_module._stream_chunk_error_exception(chunk)
            if chunk_exception is not None:
                failure_request = request_data.copy()
                _routing_module._apply_current_selected_deployment_to_request(
                    failure_request,
                    selected_box=selected_deployment_box,
                )
                _routing_module._mark_exception_for_deployment_failover(
                    chunk_exception,
                    failure_request,
                )
                raise chunk_exception
            buffered_chunks.append(chunk)
            if not _native_stream_chunk_is_terminal(
                chunk,
                request_data,
                finished_choice_indices,
            ):
                continue
            _validate_antigravity_completion(buffered_chunks, request_data, selected_deployment_box)
            _reject_empty_chat_stop(buffered_chunks, request_data, selected_deployment_box)
            saw_terminal = True
            success_request = request_data.copy()
            _routing_module._apply_current_selected_deployment_to_request(
                success_request,
                selected_box=selected_deployment_box,
            )
            _routing_module._record_deployment_success_for_cooldown(success_request)
            # This reader stops at the validated terminal (or trailing usage),
            # before LiteLLM reads EOF and runs its normal success callback.
            # Pin the actual winner before yielding control to the client.
            marker = _routing_module._selected_deployment_marker_from_box(selected_deployment_box)
            row_id = (
                _routing_module._pending_request_log_id_from_marker(marker)
                or _routing_module._trace_request_id(success_request)
            )
            attempt = _state_module._in_flight_attempt(
                row_id, deployment_id=_routing_module._deployment_id_from_request(success_request),
            )
            summary = chunk
            _trace_module._request_route_trace(
                "native_stream_replayed_after_terminal",
                request_data,
                chunks=len(buffered_chunks),
                surface=_routing_module._request_client_surface(request_data),
                first=[
                    _streaming_module._stream_chunk_type(chunk)
                    for chunk in buffered_chunks[:4]
                ],
            )
            for buffered_chunk in buffered_chunks:
                yield buffered_chunk
            terminal_replayed = True
            if not await_usage or _streaming_module._stream_chunk_dump(chunk).get("usage") is not None:
                return
    except Exception:
        if saw_terminal:
            return
        raise
    finally:
        await source.aclose()
        if terminal_replayed and attempt is not None:
            entry = _state_module._take_pending_attempt(row_id, attempt)
            if entry is not None:
                # Use the same accounting as a callback, keeping the dispatch
                # identity even when the stream still carries its parent's ID.
                record = entry["record"]
                success = _routing_module._request_log_record(
                    "success", {**success_request, _routing_module._REQUEST_LOG_ID_KEY: row_id},
                    summary, end_time=datetime.now(timezone.utc),
                )
                for key in ("ts", "time_to_first_token_ms", "time_to_first_token_source",
                            "first_stream_output_at", "usage", "response_cost", "client_surface"):
                    if key in success:
                        record[key] = success[key]
                record.pop("heartbeat", None)
                record["status"] = "success"
                record["duration_ms"] = _state_module._attempt_duration_ms(entry)
                record["attempt_outcome"] = _routing_module._successful_attempt_outcome(record)
                _state_module._remember_terminal_attempt(record, "success")
                _state_module._append_recent_request(record)

    if saw_terminal:
        return

    raise _native_stream_incomplete_exception(
        request_data,
        buffered_chunks=len(buffered_chunks),
        selected_deployment_box=selected_deployment_box,
    )

async def _stream_native_route_recovery_poll_attempt(
    request_data: dict,
    exception: Exception,
    *,
    attempt: int,
    deadline: Optional[float] = None,
) -> AsyncIterator[Any]:
    selected_deployment_box: dict[str, Any] = {}
    fallback_iterator = _streaming_module._stream_streaming_error_fallback_round(
        request_data,
        exception,
        allow_repeated_attempt=True,
        route_recovery_poll=True,
    ).__aiter__()
    buffered_chunks: List[Any] = []
    finished_choice_indices: set[int] = set()
    saw_terminal = False
    # Any frame at all is proof the upstream is producing.  The attempt
    # deadline below bounds how long this client waits for the route's *first*
    # byte; once a frame has arrived the stream is alive and the idle watchdog
    # is the only clock that may end it.  Without this flag a healthy long
    # answer was cancelled at the start budget while its thinking was still
    # arriving -- the client had already counted the tokens (live 2026-11-12:
    # 4m44s, 816 tokens, then "attempt timeout").
    saw_chunk = False
    next_chunk_task = None
    configured_timeout_seconds = (
        _routing_module._stream_start_timeout_seconds_for_request(request_data)
    )
    request_timeout_seconds = configured_timeout_seconds
    if deadline is not None and attempt > 1:
        remaining_poll_seconds = max(0.0, deadline - time.monotonic())
        if request_timeout_seconds > 0:
            request_timeout_seconds = min(
                request_timeout_seconds,
                remaining_poll_seconds,
            )
        else:
            request_timeout_seconds = remaining_poll_seconds
    attempt_deadline = (
        time.monotonic() + request_timeout_seconds
        if request_timeout_seconds > 0
        else None
    )

    async def cancel_pending_read() -> None:
        nonlocal next_chunk_task
        task, next_chunk_task = next_chunk_task, None
        await _streaming_module._cancel_pending_read(task)

    def record_success() -> None:
        success_request = request_data.copy()
        _routing_module._apply_current_selected_deployment_to_request(
            success_request,
            selected_box=selected_deployment_box,
        )
        _routing_module._record_deployment_success_for_cooldown(success_request)

    async def yield_completed_attempt() -> AsyncIterator[Any]:
        record_success()
        for buffered_chunk in buffered_chunks:
            yield buffered_chunk

    try:
        while True:
            if next_chunk_task is None:
                selected_deployment_box_token = _CURRENT_SELECTED_DEPLOYMENT_BOX.set(
                    selected_deployment_box
                )
                # See the chunked round above: only this attempt, which the
                # client watches through keepalives, may queue for a slot.
                concurrency_deadline_token = (
                    _routing_module._set_concurrency_wait_deadline(
                        _concurrency_queue_deadline(attempt_deadline, deadline)
                    )
                )
                try:
                    next_chunk_task = asyncio.create_task(
                        fallback_iterator.__anext__()
                    )
                finally:
                    _routing_module._reset_concurrency_wait_deadline(
                        concurrency_deadline_token
                    )
                    _CURRENT_SELECTED_DEPLOYMENT_BOX.reset(
                        selected_deployment_box_token
                    )
            try:
                wait_seconds = _streaming_module._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS
                if attempt_deadline is not None and not saw_chunk:
                    remaining_seconds = attempt_deadline - time.monotonic()
                    if remaining_seconds <= 0:
                        await cancel_pending_read()
                        if saw_terminal:
                            async for chunk in yield_completed_attempt():
                                yield chunk
                            return
                        raise _streaming_module._stream_route_recovery_wait_timeout_exception(
                            request_data,
                            buffered_chunks=len(buffered_chunks),
                            timeout_seconds=configured_timeout_seconds,
                            selected_deployment_box=selected_deployment_box,
                        ) from None
                    wait_seconds = min(wait_seconds, remaining_seconds)
                chunk = await asyncio.wait_for(
                    asyncio.shield(next_chunk_task),
                    timeout=wait_seconds,
                )
                next_chunk_task = None
            except StopAsyncIteration:
                next_chunk_task = None
                if not saw_terminal:
                    raise _native_stream_incomplete_exception(
                        request_data,
                        buffered_chunks=len(buffered_chunks),
                        selected_deployment_box=selected_deployment_box,
                    )
                async for chunk in yield_completed_attempt():
                    yield chunk
                return
            except asyncio.TimeoutError:
                if next_chunk_task is not None and next_chunk_task.done():
                    completed_task = next_chunk_task
                    next_chunk_task = None
                    try:
                        chunk = completed_task.result()
                    except StopAsyncIteration:
                        if not saw_terminal:
                            raise _native_stream_incomplete_exception(
                                request_data,
                                buffered_chunks=len(buffered_chunks),
                                selected_deployment_box=selected_deployment_box,
                            )
                        async for completed_chunk in yield_completed_attempt():
                            yield completed_chunk
                        return
                    except Exception:
                        if saw_terminal:
                            async for completed_chunk in yield_completed_attempt():
                                yield completed_chunk
                            return
                        raise
                elif (
                    attempt_deadline is not None
                    and not saw_chunk
                    and time.monotonic() >= attempt_deadline
                ):
                    await cancel_pending_read()
                    if saw_terminal:
                        async for completed_chunk in yield_completed_attempt():
                            yield completed_chunk
                        return
                    raise _streaming_module._stream_route_recovery_wait_timeout_exception(
                        request_data,
                        buffered_chunks=len(buffered_chunks),
                        timeout_seconds=configured_timeout_seconds,
                        selected_deployment_box=selected_deployment_box,
                    ) from None
                else:
                    yield _route_recovery_sse_keepalive(
                        attempt,
                        request_data=request_data,
                        phase="attempt",
                    )
                    continue
            except Exception:
                if saw_terminal:
                    async for completed_chunk in yield_completed_attempt():
                        yield completed_chunk
                    return
                raise

            chunk_exception = _streaming_module._stream_chunk_error_exception(chunk)
            if chunk_exception is not None:
                if saw_terminal:
                    async for completed_chunk in yield_completed_attempt():
                        yield completed_chunk
                    return
                failure_request = request_data.copy()
                _routing_module._apply_current_selected_deployment_to_request(
                    failure_request,
                    selected_box=selected_deployment_box,
                )
                _routing_module._mark_exception_for_deployment_failover(
                    chunk_exception,
                    failure_request,
                )
                raise chunk_exception

            saw_chunk = True
            buffered_chunks.append(chunk)
            saw_terminal = saw_terminal or _native_stream_chunk_is_terminal(
                chunk,
                request_data,
                finished_choice_indices,
            )
    finally:
        await cancel_pending_read()
        try:
            await fallback_iterator.aclose()
        except Exception:
            pass

#: How many rounds a single-route group may spend with an empty pool before the
#: poll stops.  One, not zero: the first round of a poll can meet only this
#: request's own exclusion (the fallback round left it behind), so `nothing to
#: try` is not yet evidence about the route.  Two rounds with an empty pool and
#: nothing cooling is: no attempt can reach an upstream any more, and holding the
#: client for the rest of the window is keepalives until it expires -- four hours
#: by default.  A route that is only cooling never gets here: the wait branch
#: above it serves out the cooldown and that same route answers.
_SINGLE_ROUTE_EMPTY_POOL_ROUNDS = 2

#: How many route-recovery rounds a *station-channel* refusal may spend on the
#: same single-route group.  The station picks its upstream channel per attempt,
#: so a fresh attempt can be served where the last one was refused; that is the
#: whole reason this class is not parked.  It is still a bound: a station whose
#: channels all refuse answers in a few seconds each (the refusal arrives after
#: the route has already generated), and the default recovery window is four
#: hours of keepalives.  Three rounds turn a transient refusal into a served
#: turn without turning a dead station into a held-open client.
_CHANNEL_REFUSED_SINGLE_ROUTE_ROUNDS = 3

#: How many times a single-route group may wait out the *router's own* cooldown
#: before the poll reports the opening refusal.  ``no deployments available ...
#: try again in 45 seconds`` is LiteLLM cooling the deployment it just saw fail,
#: not this module's cooldown state (which declines to charge a station refusal
#: to its route).  A poll that ticks every few seconds through that window
#: answers locally each time and then gives up while the route was only parked;
#: waiting the stated seconds and retrying the same route is the attempt that
#: can be served.  Two waits bound a dead station at roughly two cooldowns
#: instead of a four-hour keepalive window.
_ROUTE_RECOVERY_ROUTER_COOLDOWN_WAITS = 2

#: ``... try again in 45 seconds.`` -- the only place LiteLLM states the delay
#: it has parked a deployment for.
_ROUTER_COOLDOWN_SECONDS_PATTERN = re.compile(
    r"try again in\s+(\d+(?:\.\d+)?)\s*seconds?",
    re.IGNORECASE,
)


def _route_recovery_poll_keep_going(exception: Exception) -> bool:
    if _routing_module._is_upstream_model_not_found_error(exception):
        return False
    # A route that refuses this body by size will refuse it on every later
    # attempt too, so an explicit rejection ends the poll instead of replaying
    # identical bytes for the rest of the recovery window.
    if _routing_module._is_request_body_size_rejection_error(exception):
        return False
    # The poll replays the same bytes at the same route.  A validator that
    # refused them once (the observed case is DeepSeek's 400 for a replayed
    # thinking history without its ``reasoning_text``) refuses them again, so
    # waiting out the recovery window only holds the client open for hours.
    status_code = _routing_module._exception_status_code(exception)
    if (
        status_code in {400, 422}
        # "No healthy deployments" is also a 400, but it is the poll's own
        # signal to refresh the order pool; it is not a validator refusing
        # these bytes.
        and not _routing_module._is_no_deployments_available_error(exception)
    ):
        return False
    if _routing_module._is_thinking_replay_contract_error(exception):
        return False
    # A first-event timeout with nothing buffered means the route was sent the
    # request and answered with zero bytes.  That is a route that cannot serve
    # this request at all, not a transient pause: every later attempt replays
    # identical bytes against the same silent upstream and can only reproduce
    # the same silence.  Keep polling here and one silent deployment spends the
    # whole recovery window in start-budget waits while the client holds an open
    # stream.  A stream-idle timeout is not this case — that one did deliver
    # bytes, so a later attempt may legitimately resume.
    if _routing_module._is_local_stream_start_timeout_error(exception):
        return False
    return _routing_module._is_route_recovery_poll_error(exception)
def _route_recovery_sse_keepalive(
    attempt: int,
    *,
    request_data: Optional[dict] = None,
    phase: str = "poll",
) -> Any:
    if request_data is not None:
        _state_module._touch_route_recovery_state(
            _streaming_module._route_recovery_state_key(request_data)
        )
    if _streaming_module._request_is_responses_stream(request_data):
        event_type = _NetworkWaitEvent if phase == "network" else _JSONStreamEvent
        return event_type(
            {
                "type": "response.metadata",
                "metadata": {
                    "phase": phase,
                    "attempt": attempt,
                },
            }
        )
    if _streaming_module._request_uses_native_event_stream(request_data):
        comment = (
            f": young_router route_recovery phase={phase} attempt={attempt}\n\n"
        ).encode("utf-8")
        return _NetworkWaitComment(comment) if phase == "network" else comment
    return _streaming_module._sse_comment_event(
        f"young_router route_recovery phase={phase} attempt={attempt}"
    )

def _is_route_recovery_sse_keepalive(chunk: Any) -> bool:
    if isinstance(chunk, bytes):
        return chunk.startswith(b": young_router route_recovery ")
    if isinstance(chunk, str):
        return chunk.startswith(": young_router route_recovery ")
    if isinstance(chunk, dict) and chunk.get("type") == "response.metadata":
        metadata = chunk.get("metadata")
        return isinstance(metadata, dict) and isinstance(metadata.get("phase"), str)
    return False


class _NetworkWaitEvent(_JSONStreamEvent):
    """Local evidence that the recovery iterator owns the next upstream attempt."""


class _NetworkWaitComment(bytes):
    """The same opening on the Messages and Chat wires."""


def _network_wait_after_chunk(waiting: bool, chunk: Any) -> bool:
    # LiteLLM can wrap a recovery iterator in another stream. Read the opening
    # emitted by our poll; an upstream metadata field is not evidence of an
    # outage. The first ordinary frame restores delivery's own idle limits.
    if isinstance(chunk, (_NetworkWaitEvent, _NetworkWaitComment)):
        return True
    return waiting and (
        _is_route_recovery_sse_keepalive(chunk)
        or _is_stream_keepalive_chunk(chunk)
    )


def _stream_keepalive_chunk(request_data: Optional[dict], sequence: int) -> Any:
    """A no-op downstream event emitted while the delivery stream is silent.

    The wire form follows ``_route_recovery_sse_keepalive``: Responses
    clients parse every ``data:`` payload as JSON, so they receive a parseable
    ``response.metadata`` event; native event-stream clients receive a bare
    SSE comment; other SSE clients receive a comment string. The event carries
    no output, so clients that ignore unknown types observe nothing.
    """

    if _streaming_module._request_is_responses_stream(request_data):
        return _JSONStreamEvent(
            {
                "type": "response.metadata",
                "metadata": {
                    "phase": "keepalive",
                    "sequence": sequence,
                },
            }
        )
    if _streaming_module._request_uses_native_event_stream(request_data):
        return (f": young_router keepalive sequence={sequence}\n\n").encode("utf-8")
    return _streaming_module._sse_comment_event(f"young_router keepalive sequence={sequence}")

def _is_stream_keepalive_chunk(chunk: Any) -> bool:
    if isinstance(chunk, bytes):
        return chunk.startswith(b": young_router keepalive ")
    if isinstance(chunk, str):
        return chunk.startswith(": young_router keepalive ")
    return (
        isinstance(chunk, dict)
        and chunk.get("type") == "response.metadata"
        and isinstance(chunk.get("metadata"), dict)
        and chunk["metadata"].get("phase") == "keepalive"
    )

async def _yield_downstream_keepalive_stream(
    delivery: AsyncIterator[Any],
    request_data: dict,
) -> AsyncIterator[Any]:
    """Heartbeat wrapper around the final downstream delivery stream.

    While the wrapped delivery generator has nothing to yield -- the buffered
    start phase, a silent upstream reasoning window, or route-recovery polls --
    emit one keepalive chunk per interval so client-side byte-idle timers do
    not fire before the proxy's own budgets do.

    The heartbeat also *bounds* that silence, because it is the only layer that
    knows what the reader actually received: every inner budget times one read
    of one iterator, and a chain whose middle believes it is finished (observed
    live 2026-11-03: the route was recorded successful while the reader got
    nothing) holds the turn open with nothing behind it. One keepalive per
    interval is the clock; this wrapper counts the intervals that carried no
    renderable frame and ends the turn when the no-progress budget is spent.

    It is also where a retiring worker tells an idle stream to close.  Waiting
    on the upstream read alone means the stream only discovers the shutdown
    when the process cancels its task, and that cancellation unwinds through
    the ASGI task group before Starlette can write the final body frame, so
    the client sees a truncated chunked body ("error decoding response body")
    instead of the terminal frame.  The same wait therefore races the shared
    shutdown event and raises the teardown stop from inside the stream, while
    a task is not being cancelled, so the hook boundary writes its retryable
    terminal and the HTTP response ends normally.
    """

    interval = _routing_module._stream_keepalive_interval_seconds_for_request(
        request_data
    )

    # One resident reader task drives the wrapped generator and publishes every
    # outcome to a queue; the heartbeat below only reads that queue with its own
    # wait.  Ticking must not touch the reader: awaiting ``iterator.__anext__()``
    # under ``asyncio.wait_for`` hands the tick's cancel straight to the
    # generator, which then ends on its next iteration (``anext(): asynchronous
    # generator is already running`` / a bare ``StopAsyncIteration``).  The read
    # is instead cancelled once, when this wrapper is closed.
    #
    # The generator's own start/idle deadline therefore runs between real
    # chunks, exactly as the docstring above says, and a route that stalls
    # after partial answer text is timed out here and advanced to a peer
    # instead of being held open by the heartbeat until the turn is truncated
    # with ``response.failed``.
    iterator = delivery.__aiter__()
    outcomes: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    async def read_delivery() -> None:
        try:
            while True:
                chunk = await iterator.__anext__()
                outcomes.put_nowait(("chunk", chunk))
        except StopAsyncIteration:
            outcomes.put_nowait(("end", None))
        except asyncio.CancelledError:
            outcomes.put_nowait(("end", None))
            raise
        except BaseException as exception:  # noqa: BLE001 - replayed below.
            outcomes.put_nowait(("error", exception))

    reader = asyncio.create_task(read_delivery())
    shutdown_event = _proxy_shutdown_event()
    shutdown_wait: Optional[asyncio.Task[Any]] = (
        asyncio.create_task(shutdown_event.wait())
        if shutdown_event is not None
        else None
    )
    sequence = 0
    no_progress_seconds = _routing_module._stream_no_progress_seconds_for_request(
        request_data
    )
    last_progress_at = time.monotonic()
    network_wait = False
    saw_terminal = False

    async def wait_outcome(timeout: Optional[float]) -> tuple[str, Any]:
        getter = asyncio.create_task(outcomes.get())
        waiters: set[Any] = {getter}
        if shutdown_wait is not None and not saw_terminal:
            waiters.add(shutdown_wait)
        try:
            done, _pending = await asyncio.wait(
                waiters,
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if getter in done:
                return getter.result()
            if shutdown_wait is not None and shutdown_wait in done:
                return ("shutdown", None)
            return ("timeout", None)
        finally:
            if not getter.done():
                getter.cancel()
            try:
                await getter
            except (asyncio.CancelledError, StopAsyncIteration):
                pass
            except Exception:
                pass

    try:
        while True:
            kind, payload = await wait_outcome(interval if interval > 0 else None)
            if kind == "shutdown":
                if _routing_module._proxy_shutdown_in_progress():
                    raise _retiring_worker_stop_exception()
                if shutdown_wait is not None and shutdown_wait.done():
                    shutdown_wait = asyncio.create_task(shutdown_event.wait())
                continue
            if kind == "timeout":
                sequence += 1
                if (
                    no_progress_seconds > 0
                    and not network_wait
                    and time.monotonic() - last_progress_at >= no_progress_seconds
                ):
                    raise _streaming_module._stream_idle_timeout_exception(
                        request_data,
                        idle_seconds=no_progress_seconds,
                        saw_chunk=True,
                    ) from None
                yield _stream_keepalive_chunk(request_data, sequence)
                continue
            if kind == "end":
                return
            if kind == "error":
                raise payload
            chunk = payload
            if _streaming_module._responses_stream_chunk_state_terminal(chunk):
                saw_terminal = True
            network_wait = _network_wait_after_chunk(network_wait, chunk)
            if not _is_stream_keepalive_chunk(chunk) and not _is_route_recovery_sse_keepalive(chunk):
                last_progress_at = time.monotonic()
            yield chunk
    finally:
        if shutdown_wait is not None:
            if not shutdown_wait.done():
                shutdown_wait.cancel()
            try:
                await shutdown_wait
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        if not reader.done():
            reader.cancel()
        try:
            await reader
        except (asyncio.CancelledError, StopAsyncIteration):
            pass
        except Exception:
            pass
        await _streaming_module._close_async_iterator_safely(delivery)


def _retiring_worker_stop_exception() -> asyncio.CancelledError:
    """The cancellation-shaped stop a retiring worker hands its open streams.

    A real task cancellation cannot write this frame safely: it travels through
    the ASGI task group, which re-cancels the streaming task at its cleanup
    waits, so the final empty body frame never reaches the client and the
    client reports ``error decoding response body`` even when the terminal
    event itself was written.  Raising a marked cancellation from the stream's
    own wait lets the hook boundary write the retryable terminal and lets the
    response end normally.
    """

    stop = asyncio.CancelledError("young router worker retiring")
    try:
        _mark_exception_as_local_shutdown(stop)
    except Exception:
        pass
    return stop

async def _sleep_route_recovery_poll_interval(
    delay_seconds: float,
    *,
    attempt: int,
    request_data: Optional[dict] = None,
    phase: str = "interval",
    emit_for_short_delay: bool = False,
) -> AsyncIterator[Any]:
    if delay_seconds <= 0:
        return
    if delay_seconds < _streaming_module._ROUTE_RECOVERY_SSE_KEEPALIVE_MIN_DELAY_SECONDS:
        if emit_for_short_delay:
            yield _route_recovery_sse_keepalive(
                attempt,
                request_data=request_data,
                phase=phase,
            )
        await asyncio.sleep(delay_seconds)
        return

    remaining = delay_seconds
    while remaining > 0:
        yield _route_recovery_sse_keepalive(
            attempt,
            request_data=request_data,
            phase=phase,
        )
        sleep_seconds = min(_streaming_module._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS, remaining)
        await asyncio.sleep(sleep_seconds)
        remaining -= sleep_seconds

async def _stream_route_recovery_poll(
    request_data: dict,
    exception: Exception,
) -> AsyncIterator[Any]:
    uses_native_event_stream = _streaming_module._request_uses_native_event_stream(request_data)
    max_poll_seconds = _routing_module._recovery_max_seconds_for_request(request_data)
    if max_poll_seconds <= 0:
        return
    # The request body was already refused by size on this request: another
    # attempt forwards the same bytes, so the poll cannot make progress and
    # must not hold the client open until the recovery window expires.
    if _routing_module._request_body_size_rejected(request_data):
        _trace_module._request_route_trace(
            "route_recovery_poll_body_size_rejected", request_data,
            exception=_routing_module._trace_exception(exception),
        )
        return
    if not _routing_module._is_route_recovery_poll_error(exception):
        return
    started_at_monotonic = time.monotonic()
    poll_interval_seconds = _routing_module._recovery_interval_seconds()
    # A network outage is an external connectivity condition, not a request
    # failure.  Keep the existing stream alive until the client cancels it or
    # an upstream route recovers; otherwise the timeout below becomes the
    # exact point at which Codex receives a connection failure and starts its
    # own reconnect loop.
    network_recovery = (
        _routing_module._is_network_recovery_exception(exception)
        and _routing_module._recovery_policy_for_exception(exception)
        != _routing_module._RECOVERY_POLICY_ERROR
    )
    if network_recovery:
        # Establish every supported stream immediately while the first
        # upstream probe is pending.  Without this event a quiet offline
        # interval is indistinguishable from a failed request to the client.
        yield _route_recovery_sse_keepalive(
            0,
            request_data=request_data,
            phase="network",
        )
    deadline: Optional[float] = (
        None if network_recovery else started_at_monotonic + max_poll_seconds
    )
    last_exception = exception
    attempt = 0
    waited_for_all_cooldown = False
    # Whether this poll can ever do anything other than replay these bytes.
    # Read once, from the refusal that opened it: a cooldown or a network
    # outage may recover on its own and that same route then serves, while a
    # verdict about the body cannot -- and ``last_exception`` stops naming the
    # original verdict as soon as LiteLLM re-wraps it for the poll.
    single_route_deployment_ids = _route_recovery_poll_configured_deployment_ids(
        request_data
    )
    # A local stream timeout is this proxy's own watchdog: the upstream never
    # said it parked the route.  On a sole-route group the fallback round's own
    # exclusion then makes the pool answer "no deployments available ... try
    # again in N seconds" without contacting anything.  That is not a park to
    # serve out; the reopen below is what puts the route back, so retry at the
    # ordinary poll interval instead of holding the client for the stated delay.
    opening_was_local_stream_timeout = (
        _routing_module._is_local_stream_timeout_error(exception)
    )
    # A station-channel refusal is not a verdict on the bytes or on our key, and
    # it is not parked (see ``routing._recovery_policy_for_exception``).  On a
    # group with one route the poll is therefore the only retry there is, and it
    # has to be bounded: every round can take minutes when the station selects a
    # bad channel, and the recovery window is four hours.
    channel_refused_single_route = bool(
        _routing_module._is_upstream_channel_refused_error(exception)
        and len(single_route_deployment_ids) == 1
    )
    refusal_about_the_body = bool(
        len(single_route_deployment_ids) == 1
        and _routing_module._is_refusal_about_the_request_body(exception)
    )
    # A route at its cap is *busy*, not unreachable: the pool empties for as
    # long as other requests run and refills without anything here changing.
    # Measured live at the cap: the round after the opening one carries the
    # fallback round's own "no deployments available ... try again in 5
    # seconds", so reading only the latest exception counted a cap as "cannot
    # progress" and ended 5 of 6 turns at 5.3 s for bytes the route then served.
    opening_refusal_was_a_cap = bool(
        _routing_module._is_model_concurrency_rejection_error(exception)
    )
    single_route_empty_pool_rounds = 0
    router_cooldown_waits = 0
    router_cooldown_delay_seconds = 0.0
    ignore_local_constraints = bool(
        request_data.pop("_route_recovery_ignore_local_constraints", False)
    )
    if not _routing_module._is_streaming_error_fallback_eligible(
        exception,
        request_data,
    ):
        # Every round below is a dispatch through the same fallback that just
        # refused this exception, so no round can change the outcome.  Opening
        # the window anyway is keepalives with no attempt behind them: the
        # client waits out the whole recovery budget for a stop that was
        # already final.  Hand the failure back to the caller instead, where the
        # terminal sentence for its cause is built.
        _trace_module._request_route_trace(
            "route_recovery_poll_not_actionable", request_data,
            exception=_routing_module._trace_exception(exception),
        )
        raise exception
    recovery_state_key = _streaming_module._route_recovery_state_upsert(
        request_data,
        exception,
        status="polling",
        attempt=attempt,
        started_at_monotonic=started_at_monotonic,
        max_poll_seconds=max_poll_seconds,
        poll_interval_seconds=poll_interval_seconds,
    )

    _trace_module._request_route_trace(
        "route_recovery_poll_start", request_data,
        max_poll_seconds=max_poll_seconds,
        poll_interval_seconds=poll_interval_seconds,
        exception=_routing_module._trace_exception(exception),
    )

    try:
        while True:
            cooldown_wait = _route_recovery_poll_cooldown_wait(
                request_data,
                ignore_constraints=ignore_local_constraints,
            )
            if cooldown_wait is not None:
                waited_for_all_cooldown = True
                now = time.monotonic()
                if max_poll_seconds <= 0 or (
                    deadline is not None and now >= deadline
                ):
                    _trace_module._request_route_trace(
                        "route_recovery_poll_max_duration_reached", request_data,
                        poll_attempts=attempt,
                        elapsed_seconds=round(now - started_at_monotonic, 3),
                        max_poll_seconds=max_poll_seconds,
                        exception=_routing_module._trace_exception(last_exception),
                    )
                    break
                cooldown_until = cooldown_wait["cooldown_until"]
                delay_seconds = _route_recovery_cooldown_wait_delay(
                    cooldown_until,
                    poll_interval_seconds=poll_interval_seconds,
                    deadline=deadline,
                )
                _trace_module._request_route_trace(
                    "route_recovery_poll_waiting_for_cooldown", request_data,
                    poll_attempt=attempt,
                    cooldown_until=cooldown_until,
                    cooldown_remaining_seconds=round(
                        max(0.0, cooldown_until - time.time()), 3
                    ),
                    cooldown_deployments=cooldown_wait["cooldown_deployments"],
                    exception=_routing_module._trace_exception(last_exception),
                )
                new_recovery_state_key = _streaming_module._route_recovery_state_upsert(
                    request_data,
                    last_exception,
                    status="waiting",
                    attempt=attempt,
                    started_at_monotonic=started_at_monotonic,
                    max_poll_seconds=max_poll_seconds,
                    poll_interval_seconds=delay_seconds,
                    target_order=_responses_request_module._request_target_order(request_data),
                    cooldown_until=cooldown_until,
                    cooldown_deployments=cooldown_wait["cooldown_deployments"],
                )
                if new_recovery_state_key and new_recovery_state_key != recovery_state_key:
                    _streaming_module._route_recovery_state_remove(recovery_state_key)
                    recovery_state_key = new_recovery_state_key
                async for keepalive in _sleep_route_recovery_poll_interval(
                    delay_seconds,
                    attempt=attempt,
                    request_data=request_data,
                    phase="cooldown",
                    emit_for_short_delay=True,
                ):
                    yield keepalive
                continue
            if waited_for_all_cooldown:
                # Only this path deliberately reopens the full route pool.
                # Normal recovery must retain its ordered fallback constraints.
                _write_request_excluded_deployment_ids(request_data, set())
                request_data.pop("_target_order", None)
                request_data.pop(_streaming_module._ROUTE_RECOVERY_FORCED_TARGET_ORDER_KEY, None)
                for attribute in (
                    "excluded_deployment_ids",
                    "failed_deployment_id",
                    "failed_deployment_route_key",
                    "failed_deployment_order",
                    "failed_deployment_surface",
                ):
                    try:
                        delattr(last_exception, attribute)
                    except AttributeError:
                        pass
                    except Exception:
                        pass
                waited_for_all_cooldown = False
                ignore_local_constraints = False
            now = time.monotonic()
            if (
                attempt > 0
                and max_poll_seconds > 0
                and deadline is not None
                and now >= deadline
            ):
                _trace_module._request_route_trace(
                    "route_recovery_poll_max_duration_reached", request_data,
                    poll_attempts=attempt,
                    elapsed_seconds=round(now - started_at_monotonic, 3),
                    max_poll_seconds=max_poll_seconds,
                    exception=_routing_module._trace_exception(last_exception),
                )
                break
            attempt += 1
            attempt_started_at = now
            if channel_refused_single_route:
                # This class is retried on the route that refused: release both
                # the budget marker and this request's exclusion of it, or the
                # round below re-excludes the only deployment and answers
                # locally without contacting an upstream (live 2026-11-12).
                _routing_module._allow_same_deployment_retry(last_exception)
                _routing_module._allow_the_failed_deployment_again(
                    last_exception,
                    request_data,
                )
            if (
                _routing_module._is_request_scoped_priority_deployment_failover_error(
                    last_exception,
                    request_data,
                )
                and (
                    not _routing_module._should_retry_same_deployment_before_fallback(last_exception)
                    or _routing_module._is_local_stream_start_timeout_error(last_exception)
                )
            ):
                _routing_module._mark_exception_for_deployment_failover(last_exception, request_data)
                _routing_module._sync_failed_deployment_exclusions(request_data, last_exception)
            request_data.pop(_streaming_module._ROUTE_RECOVERY_FORCED_TARGET_ORDER_KEY, None)
            no_deployments_available = _routing_module._is_no_deployments_available_error(
                last_exception,
            )
            refresh_after_exhausted_poll = no_deployments_available and attempt > 1
            forced_target_order = None
            if refresh_after_exhausted_poll:
                previous_excluded_ids = sorted(
                    _responses_request_module._request_excluded_deployment_ids(request_data),
                )
                try:
                    from litellm.proxy.proxy_server import llm_router
                except Exception:
                    llm_router = None
                if llm_router is not None:
                    forced_target_order = _route_recovery_next_poll_order(
                        llm_router,
                        request_data,
                        last_exception,
                    )
                _trace_module._request_route_trace(
                    "route_recovery_poll_route_pool_reset", request_data,
                    poll_attempt=attempt,
                    next_target_order=forced_target_order,
                    excluded_deployment_ids=previous_excluded_ids,
                    exception=_routing_module._trace_exception(last_exception),
                )
            _reset_route_exhaustion_retry_state(
                request_data,
                last_exception,
                preserve_failed_deployment=(
                    _responses_execution_module._failed_deployment_id(last_exception) is not None
                    and not no_deployments_available
                    # A station-channel refusal is retried *on this route*: the
                    # deployment this round must be able to pick is the one the
                    # last round named, or every round answers locally out of
                    # its own exclusion (live 2026-11-12: the poll preserved the
                    # only route's exclusion and stopped after two local rounds
                    # without contacting an upstream).
                    and not channel_refused_single_route
                ),
                preserve_existing_exclusions=(
                    no_deployments_available
                    and not refresh_after_exhausted_poll
                ),
                preserve_target_order=(
                    no_deployments_available
                    and not refresh_after_exhausted_poll
                ),
            )
            if forced_target_order is not None:
                request_data[_streaming_module._ROUTE_RECOVERY_FORCED_TARGET_ORDER_KEY] = forced_target_order
            if len(single_route_deployment_ids) == 1 and (
                _routing_module._is_no_deployments_available_error(last_exception)
            ):
                # The pool answer carries the deployment this request *was*
                # pointed at, and every hop that marks it for failover copies
                # that id back into this request's exclusions.  A group with one
                # route has no other candidate, so each round reaches
                # ``filter_deployments`` empty and answers locally without
                # contacting an upstream (live 2026-11-12: 27 rounds over two
                # minutes, every one "no deployments available").  The answer
                # named no upstream, so this request's exclusion cannot be
                # evidence about the route: reopen it for this attempt.
                request_data.pop("_excluded_deployment_ids", None)
                # The dispatch rebuilds its exclusion set from this context
                # variable as well as from the request, so clearing only the
                # two dictionaries leaves the route excluded anyway.
                _CURRENT_EXCLUDED_DEPLOYMENT_IDS.set(set())
                metadata = request_data.get("litellm_metadata")
                if isinstance(metadata, dict):
                    metadata.pop("excluded_deployment_ids", None)
                for attribute in (
                    "failed_deployment_id",
                    "failed_deployment_order",
                    "failed_deployment_route_key",
                    "failed_deployment_surface",
                ):
                    try:
                        delattr(last_exception, attribute)
                    except Exception:
                        pass
            # Captured after the reset above: the reopen clears this request's
            # exclusions, so an earlier snapshot would hide the refusal this
            # attempt is about to record.
            excluded_before_attempt = (
                _responses_request_module._request_excluded_deployment_ids(
                    request_data
                )
            )

            target_order = forced_target_order
            if target_order is None:
                target_order = _responses_request_module._request_target_order(request_data)
            new_recovery_state_key = _streaming_module._route_recovery_state_upsert(
                request_data,
                last_exception,
                status="polling",
                attempt=attempt,
                started_at_monotonic=started_at_monotonic,
                max_poll_seconds=max_poll_seconds,
                poll_interval_seconds=poll_interval_seconds,
                target_order=target_order,
            )
            if new_recovery_state_key and new_recovery_state_key != recovery_state_key:
                _streaming_module._route_recovery_state_remove(recovery_state_key)
                recovery_state_key = new_recovery_state_key

            _trace_module._request_route_trace(
                "route_recovery_poll_attempt_start", request_data,
                poll_attempt=attempt,
                target_order=target_order,
                elapsed_seconds=round(attempt_started_at - started_at_monotonic, 3),
                remaining_poll_seconds=(
                    None
                    if deadline is None
                    else max(0.0, round(deadline - attempt_started_at, 3))
                ),
                exception=_routing_module._trace_exception(last_exception),
            )

            try:
                yielded = False
                poll_attempt = (
                    _streaming_module._stream_native_route_recovery_poll_attempt
                    if uses_native_event_stream
                    else _streaming_module._stream_route_recovery_poll_attempt
                )
                async for chunk in poll_attempt(
                    request_data,
                    last_exception,
                    attempt=attempt,
                    deadline=deadline,
                ):
                    if _is_route_recovery_sse_keepalive(chunk):
                        yield chunk
                        continue
                    if uses_native_event_stream:
                        yielded = True
                        yield chunk
                    else:
                        delivered_chunk = (
                            _streaming_module._responses_stream_chunk_for_delivery(
                                chunk,
                                request_data,
                            )
                        )
                        if delivered_chunk is not None:
                            yielded = True
                            yield delivered_chunk
                if yielded:
                    _trace_module._request_route_trace(
                        "route_recovery_poll_success", request_data,
                        poll_attempt=attempt,
                        elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                    )
                    return
                _trace_module._request_route_trace(
                    "route_recovery_poll_attempt_empty", request_data,
                    poll_attempt=attempt,
                    elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                    exception=_routing_module._trace_exception(last_exception),
                )
                # A refused attempt can come back as an empty stream rather
                # than an exception: the fallback round swallowed the upstream
                # refusal.  This 400 is deterministic for the route that
                # produced it, but another deployment may accept the same
                # history.  Exclude it and let the next attempt select a
                # sibling instead of replaying the refusal for hours or
                # ending the turn with a bare 400.
                if _routing_module._is_thinking_replay_contract_error(last_exception):
                    _routing_module._sync_failed_deployment_exclusions(
                        request_data,
                        last_exception,
                    )
                    _trace_module._request_route_trace(
                        "route_recovery_poll_route_excluded",
                        request_data,
                        poll_attempt=attempt,
                        elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                        excluded_deployment_ids=request_data.get(
                            "_excluded_deployment_ids"
                        ),
                        exception=_routing_module._trace_exception(last_exception),
                    )
                elif not _route_recovery_poll_keep_going(last_exception):
                    _trace_module._request_route_trace(
                        "route_recovery_poll_terminal_error", request_data,
                        poll_attempt=attempt,
                        elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                        exception=_routing_module._trace_exception(last_exception),
                    )
                    break
            except Exception as poll_exception:
                if yielded:
                    # The attempt releases its buffer only with deliverable
                    # output. Replaying from here would duplicate that answer
                    # or tool call on the same client stream.
                    last_exception = poll_exception
                    break
                if _routing_module._is_context_size_error(poll_exception):
                    _trace_module._request_route_trace(
                        "route_recovery_poll_context_size_error", request_data,
                        poll_attempt=attempt,
                        elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                        exception=_routing_module._trace_exception(poll_exception),
                    )
                    raise
                if (
                    (
                        _routing_module._is_route_cut_stream_error(poll_exception)
                        or _routing_module._is_upstream_body_read_failure(poll_exception)
                    )
                    and not _routing_module._is_network_recovery_exception(
                        poll_exception
                    )
                ):
                    # The round's own stream body failed while it was being read,
                    # so the exception names no route: the wrapper that consumed
                    # it resets the selected-route marker as it unwinds.  The
                    # round's box is still set here, and this is the only place
                    # left that can attribute the cut.  Unattributed, the same
                    # deployment is selected for every later round and the poll
                    # replays identical bytes until the client gives up (live
                    # 2026-11-18: 213 rounds in 17 minutes, each failing in
                    # milliseconds).
                    _routing_module._mark_exception_for_deployment_failover(
                        poll_exception,
                        request_data,
                    )
                if _routing_module._strip_unreadable_encrypted_replay(
                    request_data,
                    poll_exception,
                ):
                    # Every round has been resending ciphertext no route can
                    # read.  The reporter above already dropped it from the
                    # list this request carries, so the next round replays a
                    # history any candidate can serve instead of the same 400.
                    _trace_module._request_route_trace(
                        "route_recovery_poll_encrypted_replay_stripped", request_data,
                        poll_attempt=attempt,
                        elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                        exception=_routing_module._trace_exception(poll_exception),
                    )
                if _routing_module._is_thinking_replay_contract_error(poll_exception):
                    _routing_module._sync_failed_deployment_exclusions(
                        request_data,
                        poll_exception,
                    )
                    last_exception = poll_exception
                    _trace_module._request_route_trace(
                        "route_recovery_poll_route_excluded", request_data,
                        poll_attempt=attempt,
                        elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                        excluded_deployment_ids=request_data.get(
                            "_excluded_deployment_ids"
                        ),
                        exception=_routing_module._trace_exception(last_exception),
                    )
                elif not _route_recovery_poll_keep_going(poll_exception):
                    last_exception = poll_exception
                    _trace_module._request_route_trace(
                        "route_recovery_poll_terminal_error", request_data,
                        poll_attempt=attempt,
                        elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                        exception=_routing_module._trace_exception(last_exception),
                    )
                    break
                else:
                    last_exception = poll_exception
                    _trace_module._request_route_trace(
                        "route_recovery_poll_attempt_failed", request_data,
                        poll_attempt=attempt,
                        elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                        exception=_routing_module._trace_exception(last_exception),
                    )

            if (
                channel_refused_single_route
                and attempt >= _CHANNEL_REFUSED_SINGLE_ROUTE_ROUNDS
            ):
                # Every round reached the station and was refused by the channel
                # it picked.  The opening refusal is the one with the cause, and
                # the sentence built from it names the station; a wrapper from a
                # later empty-pool round would replace that with its own status.
                last_exception = exception
                _trace_module._request_route_trace(
                    "route_recovery_poll_channel_refused_exhausted",
                    request_data,
                    poll_attempt=attempt,
                    configured_deployment_ids=sorted(single_route_deployment_ids),
                    elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                    exception=_routing_module._trace_exception(last_exception),
                )
                break

            # A single-deployment group cannot refresh to another route: the
            # reopen below recomputes the same order and selects the same
            # deployment again. Once that route has actually refused this round,
            # every later attempt replays the same bytes at it, and holding the
            # client for the rest of the window is silence -- the client's own
            # retry is the attempt that can end up anywhere else. A round that
            # never reached an upstream (a preserved exclusion, a shared
            # cooldown) adds nothing new to the excluded set and is not this
            # case; multi-route groups keep their refresh, which is what selects
            # a different route.
            configured_deployment_ids = _route_recovery_poll_configured_deployment_ids(
                request_data
            )
            excluded_after_attempt = (
                _responses_request_module._request_excluded_deployment_ids(
                    request_data
                )
            )
            if (
                len(configured_deployment_ids) == 1
                and not network_recovery
                and configured_deployment_ids <= excluded_after_attempt
                and excluded_after_attempt - excluded_before_attempt
                and _routing_module._is_no_deployments_available_error(last_exception)
            ):
                _trace_module._request_route_trace(
                    "route_recovery_poll_single_route_exhausted", request_data,
                    poll_attempt=attempt,
                    configured_deployment_ids=sorted(configured_deployment_ids),
                    elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                    exception=_routing_module._trace_exception(last_exception),
                )
                break

            # A group with one configured deployment has nothing for the
            # reopen to select: it recomputes the same order and picks the same
            # route again.  So this pool's whole budget is two rounds, and what
            # makes the turn final is one of two facts:
            #
            # * the refusal was about *the body* -- a thinking replay without
            #   its thinking, a tool history that no longer pairs up, a
            #   parameter the route's validator will not take.  The same bytes
            #   at that route get the same answer, so one attempt is the whole
            #   answer.  (Measured live: replayed every five seconds for four
            #   hours behind keepalives.)
            # * the pool is empty and nothing is cooling it back in.  No later
            #   attempt can reach an upstream at all.  One round is granted
            #   first, because a poll's first round can meet only this
            #   request's own exclusion -- the fallback round just left it
            #   behind -- which says nothing yet about the route.
            #
            # A refusal about the route's *availability* is neither: the
            # cooldown branch above serves out the cooldown and that same route
            # answers, which is why a provider blip is not turned into a
            # user-visible failure on the deployments that have nowhere else to
            # go.
            single_route_group = len(single_route_deployment_ids) == 1
            if single_route_group and refusal_about_the_body:
                _trace_module._request_route_trace(
                    "route_recovery_poll_single_route_refused_the_body",
                    request_data,
                    poll_attempt=attempt,
                    configured_deployment_ids=sorted(single_route_deployment_ids),
                    elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                    exception=_routing_module._trace_exception(last_exception),
                )
                # Report the refusal that ended the turn, not the wrapper the
                # fallback round made of it: the wrapper says "upstream rate
                # limit" and carries ``stream_incomplete``, so the terminal read
                # as a transport blip that invited the same history again.  The
                # opening refusal is the one with a cause and a wire type.
                last_exception = exception
                break

            # Read the current exception, not the flag from the top of the
            # iteration: the round that just failed is the one holding the park.
            #
            # A route at its cap is exempt from both counters below (see
            # ``opening_refusal_was_a_cap``): the pool answer it produces is
            # this installation saying "busy", and the poll is how the turn
            # waits for a slot.  The rewrite that added the router-cooldown
            # wait dropped this exemption, which put a busy route back on a
            # two-wait budget.
            if (
                single_route_group
                and not opening_refusal_was_a_cap
                and not _routing_module._is_model_concurrency_rejection_error(last_exception)
                and _routing_module._is_no_deployments_available_error(last_exception)
            ):
                router_cooldown_seconds = _route_recovery_poll_router_cooldown_seconds(
                    last_exception
                )
                if _route_recovery_poll_cooldown_wait(request_data) is not None:
                    # This module's own cooldown has the route parked; the wait
                    # branch above serves it and reopens the same route.
                    pass
                elif router_cooldown_seconds > 0 and not opening_was_local_stream_timeout:
                    if not network_recovery and router_cooldown_waits >= _ROUTE_RECOVERY_ROUTER_COOLDOWN_WAITS:
                        _trace_module._request_route_trace(
                            "route_recovery_poll_router_cooldown_exhausted",
                            request_data,
                            poll_attempt=attempt,
                            router_cooldown_waits=router_cooldown_waits,
                            configured_deployment_ids=sorted(
                                single_route_deployment_ids
                            ),
                            elapsed_seconds=round(
                                time.monotonic() - started_at_monotonic, 3
                            ),
                            exception=_routing_module._trace_exception(
                                last_exception
                            ),
                        )
                        # Report the opening refusal: the wrapper only says the
                        # route is parked, and the client needs the cause.
                        last_exception = exception
                        break
                    # The only route is parked by the router itself, not by
                    # this module's state: "no deployments available ... try
                    # again in 45 seconds" is LiteLLM cooling the deployment it
                    # just saw fail.  Ticking through that window answers
                    # locally and then reports "cannot progress" while the
                    # route was merely cooling (live 2026-11-12: 5.2 s, two
                    # empty rounds, no upstream contact).  Wait the stated
                    # delay and retry that route; the round after it is the
                    # attempt that can be served.
                    router_cooldown_waits += 1
                    router_cooldown_delay_seconds = max(
                        1.0, min(router_cooldown_seconds, 120.0)
                    )
                    _trace_module._request_route_trace(
                        "route_recovery_poll_router_cooldown_wait",
                        request_data,
                        poll_attempt=attempt,
                        wait_seconds=round(router_cooldown_delay_seconds, 3),
                        router_cooldown_waits=router_cooldown_waits,
                        configured_deployment_ids=sorted(
                            single_route_deployment_ids
                        ),
                        elapsed_seconds=round(
                            time.monotonic() - started_at_monotonic, 3
                        ),
                        exception=_routing_module._trace_exception(
                            last_exception
                        ),
                    )
                else:
                    # A pool answer with no stated park and nothing cooling:
                    # no later round can reach an upstream.  One round is
                    # granted, because a poll's first round can meet only this
                    # request's own exclusion -- the fallback round just left it
                    # behind -- which says nothing yet about the route.  The
                    # same reading covers a local stream timeout, whose pool
                    # answer may state a delay the router never actually parks.
                    single_route_empty_pool_rounds += 1
                    if not network_recovery and single_route_empty_pool_rounds >= _SINGLE_ROUTE_EMPTY_POOL_ROUNDS:
                        _trace_module._request_route_trace(
                            "route_recovery_poll_single_route_cannot_progress",
                            request_data,
                            poll_attempt=attempt,
                            configured_deployment_ids=sorted(
                                single_route_deployment_ids
                            ),
                            empty_pool_rounds=single_route_empty_pool_rounds,
                            elapsed_seconds=round(
                                time.monotonic() - started_at_monotonic, 3
                            ),
                            exception=_routing_module._trace_exception(
                                last_exception
                            ),
                        )
                        # Report the opening refusal, not the pool's own
                        # answer: the wrapper says "no deployments available
                        # ... try again in 45 seconds" and hides the cause.
                        last_exception = exception
                        break

            now = time.monotonic()
            if max_poll_seconds <= 0 or (
                deadline is not None and now >= deadline
            ):
                _trace_module._request_route_trace(
                    "route_recovery_poll_max_duration_reached", request_data,
                    poll_attempts=attempt,
                    elapsed_seconds=round(now - started_at_monotonic, 3),
                    max_poll_seconds=max_poll_seconds,
                    exception=_routing_module._trace_exception(last_exception),
                )
                break

            if router_cooldown_delay_seconds:
                # One wait for the router's own park, then back to the normal
                # interval: the next round must be an attempt, not another tick.
                delay_seconds = (
                    router_cooldown_delay_seconds
                    if deadline is None
                    else min(
                        router_cooldown_delay_seconds,
                        max(0.0, deadline - now),
                    )
                )
                router_cooldown_delay_seconds = 0.0
            else:
                delay_seconds = (
                    poll_interval_seconds
                    if deadline is None
                    else min(poll_interval_seconds, max(0.0, deadline - now))
                )
            _trace_module._request_route_trace(
                "route_recovery_poll_next_attempt_scheduled", request_data,
                poll_attempt=attempt,
                poll_interval_seconds=delay_seconds,
                elapsed_seconds=round(now - started_at_monotonic, 3),
                exception=_routing_module._trace_exception(last_exception),
            )
            new_recovery_state_key = _streaming_module._route_recovery_state_upsert(
                request_data,
                last_exception,
                status="waiting",
                attempt=attempt,
                started_at_monotonic=started_at_monotonic,
                max_poll_seconds=max_poll_seconds,
                poll_interval_seconds=delay_seconds,
                target_order=_responses_request_module._request_target_order(request_data),
            )
            if new_recovery_state_key and new_recovery_state_key != recovery_state_key:
                _streaming_module._route_recovery_state_remove(recovery_state_key)
                recovery_state_key = new_recovery_state_key
            async for keepalive in _sleep_route_recovery_poll_interval(
                delay_seconds,
                attempt=attempt,
                request_data=request_data,
            ):
                yield keepalive

        if _routing_module._is_local_shutdown_exception(last_exception):
            _trace_module._request_route_trace(
                "route_recovery_poll_local_shutdown", request_data,
                poll_attempts=attempt,
                elapsed_seconds=round(time.monotonic() - started_at_monotonic, 3),
                exception=_routing_module._trace_exception(last_exception),
            )
            # The poll was stopped because this worker is exiting, not because
            # the route refused.  A body that closes here without a terminal is
            # a finished turn to the client, so state the restart as the
            # retryable stop it is.
            if uses_native_event_stream:
                yield _streaming_module._synthesized_native_stream_error_chunk(
                    request_data, last_exception
                )
            else:
                yield _streaming_module._synthesized_failed_response_event(
                    request_data, last_exception
                )
            return

        if uses_native_event_stream:
            if (
                _routing_module._is_context_size_error(last_exception)
                or _routing_module._is_terminal_prompt_or_policy_error(last_exception)
            ):
                raise last_exception
            yield _streaming_module._synthesized_native_stream_error_chunk(request_data, last_exception)
            return
        yield _streaming_module._synthesized_failed_response_event(request_data, last_exception)
    finally:
        _streaming_module._route_recovery_state_remove(recovery_state_key)

def _route_recovery_poll_cooldown_wait(
    request_data: dict,
    *,
    ignore_constraints: bool = False,
) -> Optional[dict[str, Any]]:
    """Describe an all-cooled route pool without opening another upstream call."""

    try:
        from litellm.proxy.proxy_server import llm_router
    except Exception:
        return None
    model_group = _responses_execution_module._request_model_group(request_data)
    if not isinstance(model_group, str) or not model_group.strip():
        return None
    try:
        metadata = _request_context_module._request_metadata_dict(
            request_data, "metadata"
        ) or {}
        deployments = _routing_module._router_configured_deployments(
            llm_router,
            model_group,
            team_id=metadata.get("user_api_key_team_id"),
        )
    except Exception:
        return None
    if not deployments:
        return None
    if ignore_constraints:
        # After a local fallback chain has exhausted its own route hints, the
        # next recovery stream must distinguish that local exhaustion from an
        # actual shared cooldown across the complete model group.
        constraints = request_data.copy()
        # An explicit empty list also overrides exclusions in the metadata,
        # without modifying the live request or its context during this read.
        constraints["_excluded_deployment_ids"] = []
        constraints.pop("_target_order", None)
        constraints.pop(_streaming_module._ROUTE_RECOVERY_FORCED_TARGET_ORDER_KEY, None)
    else:
        # An active explicit target/order is a real request constraint. Do not
        # hold an unrelated group route open merely because it is cooling.
        constraints = request_data
    constrained = _responses_request_module._with_retry_target_constraints(
        deployments,
        constraints,
    )
    if not constrained:
        return None
    available, cooled, cooldown_filtered = _routing_module._with_active_deployment_cooldowns(
        constrained,
        request_kwargs=request_data,
    )
    if not (cooldown_filtered and cooled and not available):
        return None
    cooldown_until_values: list[float] = []
    for entry in cooled:
        try:
            cooldown_until = float(entry.get("cooldown_until") or 0.0)
        except (TypeError, ValueError):
            continue
        if cooldown_until > time.time():
            cooldown_until_values.append(cooldown_until)
    if not cooldown_until_values:
        return None
    return {
        "cooldown_until": min(cooldown_until_values),
        "cooldown_deployments": cooled,
    }

def _route_recovery_poll_configured_deployment_ids(request_data: dict) -> set[str]:
    """The whole group, never the request's current exclusions.

    ``_configured_deployment_ids`` reads the pool through
    ``_router_configured_deployments``, which releases this request's exclusion
    block for the call; that is exactly the number the poll compares its own
    exhausted set against.
    """

    try:
        from litellm.proxy.proxy_server import llm_router
    except Exception:
        return set()
    if llm_router is None:
        return set()
    try:
        return _configured_deployment_ids(llm_router, request_data)
    except Exception:
        return set()


def _route_recovery_poll_router_cooldown_seconds(exception: Exception) -> float:
    """The delay LiteLLM states it has parked the only route for, if any.

    Read from the wrapper's own sentence: this module's cooldown state is not
    where that park lives, and a request-scoped exclusion is what the poll can
    clear itself.  Zero means the wrapper named no delay.
    """

    try:
        text = _routing_module._exception_text(exception)
    except Exception:
        text = str(exception)
    match = _ROUTER_COOLDOWN_SECONDS_PATTERN.search(text or "")
    if match is None:
        return 0.0
    try:
        return max(0.0, float(match.group(1)))
    except (TypeError, ValueError):
        return 0.0


def _route_recovery_cooldown_wait_delay(
    cooldown_until: float,
    *,
    poll_interval_seconds: float,
    deadline: Optional[float],
) -> float:
    remaining_cooldown = max(0.0, cooldown_until - time.time())
    remaining_poll = (
        float("inf")
        if deadline is None
        else max(0.0, deadline - time.monotonic())
    )
    return max(
        0.001,
        min(poll_interval_seconds, remaining_cooldown or 0.001, remaining_poll or 0.001),
    )
