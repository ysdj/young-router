from __future__ import annotations

import base64
import copy
import re
import threading
import time
import uuid
from collections import deque
from contextlib import aclosing
from contextvars import copy_context
from typing import Callable

from . import codex_fast_tier as _codex_fast_tier_module
from . import codex_contract as _codex_contract_module
from . import codex_edit_replay as _edit_replay_module
from . import codex_handoff as _codex_handoff_module
from . import antigravity as _antigravity_module
from . import anthropic_dsml as _anthropic_dsml_module
from . import anthropic_sse as _anthropic_sse_module
from . import audio_input as _audio_input_module
from . import image_generation as _image_generation_module
from . import image_inputs as _image_inputs_module
from . import responses_request as _responses_request_module
from . import request_context as _request_context_module
from . import responses_execution as _responses_execution_module
from . import responses_output as _responses_output_module
from . import responses_transcript as _responses_transcript_module
from . import historical_reasoning_note as _historical_note_module
from . import responses_tools as _responses_tools_module
from . import web_search_native as _web_search_native_module
from . import routing as _routing_module
from . import state as _state_module
from . import stream_continuation as _stream_continuation_module
from . import system_prompt_guard as _system_prompt_guard_module
from . import tool_history as _tool_history_module
from . import tools as _tools_module
from . import trace as _trace_module

from .base import (
    Any,
    AsyncIterator,
    Dict,
    Enum,
    List,
    Optional,
    _CURRENT_EXCLUDED_DEPLOYMENT_IDS,
    _CHAT_REASONING_DELTA_KEYS,
    _CURRENT_HEAD_HEDGE_ATTEMPT,
    _CURRENT_SELECTED_DEPLOYMENT_BOX,
    _CURRENT_SELECTED_DEPLOYMENT,
    _IMAGE_GENERATION_TOOL_FALLBACK_ATTEMPTS_METADATA_KEY,
    _JSONStreamEvent,
    _RESPONSES_STREAM_COMPLETED_TYPES,
    _RESPONSES_STREAM_INCOMPLETE_STATUSES,
    _RESPONSES_STREAM_INCOMPLETE_TYPES,
    _RESPONSES_CHAT_BRIDGE_ORIGINAL_MODEL_GROUP_KEY,
    _HEAD_HEDGE_METADATA_KEY,
    _HEAD_HEDGE_TURN_NAMES_KEY,
    _ROUTE_RECOVERY_POLL_METADATA_KEY,
    _RouteOrder,
    _STREAM_ERROR_FALLBACK_METADATA_KEY,
    _STREAM_ERROR_FALLBACK_START_BUFFER_CHUNKS,
    _STREAM_FALLBACK_METADATA_KEY,
    _STREAM_IDLE_TIMEOUT_METADATA_KEY,
    _STREAM_START_TIMEOUT_METADATA_KEY,
    _STREAM_START_TIMEOUT_DISPATCH_PHASE,
    _STREAM_START_TIMEOUT_FIRST_FRAME_PHASE,
    _STREAM_START_TIMEOUT_HEDGE_ABANDONED_PHASE,
    _STREAM_START_TIMEOUT_HEDGE_LOSS_PHASE,
    _STREAM_START_TIMEOUT_PHASE_ATTR,
    _START_TIMEOUT_OBSERVED_KEY,
    _SURFACE_TARGET_DEPLOYMENT_ID_KEY,
    _TERMINAL_FAILURE_REQUEST_KEY,
    _UPSTREAM_INPUT_ITEM_LIMIT_ATTR,
    _VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY,
    _UPSTREAM_URL_SURFACE_ANTHROPIC,
    _normalize_response_completed_event_usage,
    _proxy_shutdown_in_progress,
    asyncio,
    datetime,
    inspect,
    json,
    os,
    timezone,
)

_ROUTE_RECOVERY_FORCED_TARGET_ORDER_KEY = "_route_recovery_forced_target_order"
_CODEX_USAGE_REQUEST_OVERHEAD_BYTES = 32_768
_CODEX_USAGE_TOKENS_PER_BYTE = 1
_USAGE_BOUND_UNSERIALIZABLE = object()

def _route_recovery_state_key(request_data: Optional[dict]) -> str:
    request_id = _routing_module._trace_request_id(request_data)
    if request_id:
        return f"request:{request_id}"
    session = _routing_module._trace_session_context(request_data)
    session_id = session.get("id") if isinstance(session, dict) else None
    model_group = _responses_execution_module._request_model_group(request_data) or "unknown"
    if session_id:
        return f"session:{session_id}:model:{model_group}"
    return f"process:{os.getpid()}:model:{model_group}"

def _route_recovery_state_record(
    request_data: Optional[dict],
    exception: Optional[Exception],
    *,
    status: str,
    attempt: Optional[int] = None,
    started_at_monotonic: Optional[float] = None,
    max_poll_seconds: Optional[float] = None,
    poll_interval_seconds: Optional[float] = None,
    target_order: Any = None,
    cooldown_until: Optional[float] = None,
    cooldown_deployments: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    now = time.monotonic()
    record: dict[str, Any] = {
        "key": _route_recovery_state_key(request_data),
        "status": status,
        "pid": os.getpid(),
        "request_id": _routing_module._trace_request_id(request_data),
        "session": _routing_module._trace_session_context(request_data),
        "model_group": _responses_execution_module._request_model_group(request_data),
        "attempt": attempt,
        "max_poll_seconds": max_poll_seconds,
        "poll_interval_seconds": poll_interval_seconds,
        "attempt_timeout_seconds": _routing_module._stream_start_timeout_seconds_for_request(request_data),
        "target_order": target_order,
        "request": _trace_module._trace_request_summary(request_data),
    }
    if cooldown_until is not None and cooldown_until > 0:
        record["cooldown_until"] = round(cooldown_until, 3)
        record["cooldown_remaining_seconds"] = round(
            max(0.0, cooldown_until - time.time()), 3
        )
    if cooldown_deployments:
        record["cooldown_deployments"] = cooldown_deployments
    if started_at_monotonic is not None:
        record["elapsed_seconds"] = round(max(0.0, now - started_at_monotonic), 3)
        if max_poll_seconds is not None and max_poll_seconds > 0:
            record["remaining_poll_seconds"] = round(
                max(0.0, max_poll_seconds - (now - started_at_monotonic)),
                3,
            )
    if exception is not None:
        record["exception"] = _routing_module._trace_exception(exception)
        record["diagnostic"] = _routing_module._recovery_diagnostic(exception)
    return record

def _route_recovery_state_upsert(
    request_data: Optional[dict],
    exception: Optional[Exception],
    *,
    status: str,
    attempt: Optional[int] = None,
    started_at_monotonic: Optional[float] = None,
    max_poll_seconds: Optional[float] = None,
    poll_interval_seconds: Optional[float] = None,
    target_order: Any = None,
    cooldown_until: Optional[float] = None,
    cooldown_deployments: Optional[list[dict[str, Any]]] = None,
) -> str:
    record = _route_recovery_state_record(
        request_data,
        exception,
        status=status,
        attempt=attempt,
        started_at_monotonic=started_at_monotonic,
        max_poll_seconds=max_poll_seconds,
        poll_interval_seconds=poll_interval_seconds,
        target_order=target_order,
        cooldown_until=cooldown_until,
        cooldown_deployments=cooldown_deployments,
    )
    _state_module._upsert_route_recovery_state(record)
    return str(record.get("key") or "")

def _route_recovery_state_remove(key: str) -> None:
    if key:
        _state_module._remove_route_recovery_state(key)

def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return _jsonable(value.value)
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if hasattr(value, "model_dump"):
        try:
            return _jsonable(value.model_dump(mode="json", exclude_none=True))
        except TypeError:
            try:
                return _jsonable(value.model_dump())
            except Exception:
                return None
        except Exception:
            return None
    return None

def _usage_bound_jsonable(value: Any, *, depth: int = 0) -> Any:
    if depth > 32:
        return _USAGE_BOUND_UNSERIALIZABLE
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return _usage_bound_jsonable(value.value, depth=depth + 1)
    if isinstance(value, (list, tuple)):
        items = []
        for item in value:
            converted = _usage_bound_jsonable(item, depth=depth + 1)
            if converted is _USAGE_BOUND_UNSERIALIZABLE:
                return _USAGE_BOUND_UNSERIALIZABLE
            items.append(converted)
        return items
    if isinstance(value, dict):
        converted_dict: dict[str, Any] = {}
        for key, item in value.items():
            converted = _usage_bound_jsonable(item, depth=depth + 1)
            if converted is _USAGE_BOUND_UNSERIALIZABLE:
                return _USAGE_BOUND_UNSERIALIZABLE
            converted_dict[str(key)] = converted
        return converted_dict
    if hasattr(value, "model_dump"):
        try:
            dumped = value.model_dump(mode="json", exclude_none=True)
        except TypeError:
            try:
                dumped = value.model_dump()
            except Exception:
                return _USAGE_BOUND_UNSERIALIZABLE
        except Exception:
            return _USAGE_BOUND_UNSERIALIZABLE
        return _usage_bound_jsonable(dumped, depth=depth + 1)
    return _USAGE_BOUND_UNSERIALIZABLE

def _explicit_route_model_group(request_data: Optional[dict]) -> Optional[str]:
    route_key = _request_context_module._request_model_info(request_data).get(
        "route_key"
    )
    if not isinstance(route_key, str) or not route_key.strip():
        return None
    for route_part in route_key.split(" / "):
        key, separator, value = route_part.partition("=")
        if separator and key.strip().lower() == "model" and value.strip():
            return value.strip()
    return None

def _codex_request_input_token_upper_bound(
    request_data: Optional[dict],
) -> Optional[int]:
    if not _responses_request_module._request_has_codex_client_evidence(request_data):
        return None
    if not _responses_request_module._request_has_responses_shape(request_data):
        return None
    request_data = request_data or {}
    if "input" not in request_data:
        return None
    if request_data.get("previous_response_id"):
        return None
    if _image_inputs_module._request_has_image_input(request_data):
        return None
    payload: dict[str, Any] = {}
    for key in (
        "model",
        "input",
        "instructions",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "reasoning",
        "text",
        "include",
        "temperature",
        "top_p",
        "max_output_tokens",
        "truncation",
        "response_format",
        "user",
        "service_tier",
        "seed",
        "stop",
        "store",
        "client_metadata",
        "prompt_cache_key",
        "metadata",
        "extra_body",
    ):
        value = request_data.get(key)
        if key not in request_data or value is None:
            continue
        json_value = _usage_bound_jsonable(value)
        if json_value is _USAGE_BOUND_UNSERIALIZABLE:
            return None
        payload[key] = json_value
    try:
        payload_bytes = len(
            json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        )
    except Exception:
        return None
    return (
        payload_bytes + _CODEX_USAGE_REQUEST_OVERHEAD_BYTES
    ) * _CODEX_USAGE_TOKENS_PER_BYTE

def _normalize_sse_response_completed_block(
    block: str,
    delimiter: str,
    *,
    input_token_upper_bound: Optional[int] = None,
    request_data: Optional[dict] = None,
) -> str:
    if "data:" not in block:
        return block + delimiter
    line_separator = "\r\n" if "\r\n" in block else "\n"
    data_values: list[str] = []
    for line in block.splitlines():
        if not line.startswith("data:"):
            continue
        value = line[len("data:") :]
        if value.startswith(" "):
            value = value[1:]
        data_values.append(value)
    payload_text = "\n".join(data_values).strip()
    if not payload_text or payload_text == "[DONE]":
        return block + delimiter
    try:
        payload = json.loads(payload_text)
    except Exception:
        return block + delimiter
    if not isinstance(payload, dict):
        return block + delimiter
    original_payload = copy.deepcopy(payload)
    _normalize_response_function_call_arguments(payload)
    if payload.get("type") == "response.completed":
        _normalize_response_completed_event_usage(
            payload,
            input_token_upper_bound=input_token_upper_bound,
        )
    _image_generation_module._normalize_image_generation_result_status(payload)
    _responses_output_module._sanitize_reasoning_wrapper_event(payload, request_data)
    if payload == original_payload:
        return block + delimiter
    normalized_data = json.dumps(payload, ensure_ascii=False)
    next_lines: list[str] = []
    replaced_data = False
    for line in block.splitlines():
        if line.startswith("data:"):
            if not replaced_data:
                next_lines.append(f"data: {normalized_data}")
                replaced_data = True
            continue
        next_lines.append(line)
    return line_separator.join(next_lines) + delimiter

def _normalize_sse_response_completed_text(
    text: str,
    *,
    input_token_upper_bound: Optional[int] = None,
    request_data: Optional[dict] = None,
) -> str:
    if (
        "data:" not in text
        or (
            "response.completed" not in text
            and "image_generation_call" not in text
            and "response.output_item.added" not in text
            and "response.output_item.done" not in text
            and "function_call_arguments" not in text
            and "output_text" not in text
            and "content_part" not in text
        )
    ):
        return text
    output: list[str] = []
    index = 0
    while index < len(text):
        newline_index = text.find("\n\n", index)
        crlf_index = text.find("\r\n\r\n", index)
        candidates = [
            (position, delimiter)
            for position, delimiter in (
                (newline_index, "\n\n"),
                (crlf_index, "\r\n\r\n"),
            )
            if position >= 0
        ]
        if not candidates:
            output.append(
                _normalize_sse_response_completed_block(
                    text[index:],
                    "",
                    input_token_upper_bound=input_token_upper_bound,
                    request_data=request_data,
                )
            )
            break
        position, delimiter = min(candidates, key=lambda item: item[0])
        output.append(
            _normalize_sse_response_completed_block(
                text[index:position],
                delimiter,
                input_token_upper_bound=input_token_upper_bound,
                request_data=request_data,
            )
        )
        index = position + len(delimiter)
    return "".join(output)

def _normalize_sse_response_completed_chunk(
    chunk: str | bytes,
    *,
    input_token_upper_bound: Optional[int] = None,
    request_data: Optional[dict] = None,
) -> str | bytes:
    if isinstance(chunk, bytes):
        try:
            text = chunk.decode("utf-8")
        except Exception:
            return chunk
        normalized_text = _normalize_sse_response_completed_text(
            text,
            input_token_upper_bound=input_token_upper_bound,
            request_data=request_data,
        )
        if normalized_text == text:
            return chunk
        return normalized_text.encode("utf-8")
    return _normalize_sse_response_completed_text(
        chunk,
        input_token_upper_bound=input_token_upper_bound,
        request_data=request_data,
    )

def _function_call_arguments_valid(value: Any) -> bool:
    normalized, valid = _responses_request_module._codex_normalized_function_arguments(
        value,
        empty_is_object=True,
    )
    return bool(valid and isinstance(normalized, str))

def _payload_invalid_function_call_reason(payload: Any) -> Optional[str]:
    """Where a Responses event still carries function-call arguments nothing can read.

    Reached *after* normalization has had its turn, so a value reported here is
    one no parser accepts even with the containers an output limit left open
    closed (see ``_normalize_response_function_call_arguments``).  The reason is
    recorded rather than turned into a terminal: the value travels to the
    client exactly as the upstream wrote it, and a client that cannot read it
    runs the call with no arguments and reports that itself, which leaves the
    turn intact instead of ending it for a tool call the model was still in the
    middle of writing.
    """

    if not isinstance(payload, dict):
        return None
    event_type = payload.get("type")
    if event_type == "response.function_call_arguments.done":
        if not _function_call_arguments_valid(payload.get("arguments")):
            return "function call arguments are not a valid JSON object"
        return None
    if event_type == "response.output_item.done":
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") == "function_call":
            if not _function_call_arguments_valid(item.get("arguments")):
                return "function call arguments are not a valid JSON object"
        return None
    if _responses_stream_chunk_is_completed(payload):
        response = payload.get("response")
        output = response.get("output") if isinstance(response, dict) else None
        if isinstance(output, list):
            for item in output:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "function_call"
                    and not _function_call_arguments_valid(item.get("arguments"))
                ):
                    return "function call arguments are not a valid JSON object"
    return None

_ANNOUNCED_RESPONSE_ID_KEY = "_young_router_announced_response_id"
_ANNOUNCED_FRAMES_SENT_KEY = "_young_router_announced_frames_sent"

# The two frames that say "this turn exists" and carry no content of their own.
_RESPONSE_OPENING_FRAME_TYPES = frozenset(
    {"response.created", "response.in_progress"}
)


def _announced_response_id(request_data: Optional[dict]) -> Optional[str]:
    """The id this proxy already gave the client, if it has spoken."""

    if not isinstance(request_data, dict):
        return None
    value = request_data.get(_ANNOUNCED_RESPONSE_ID_KEY)
    return value if isinstance(value, str) and value else None


def _announce_response_id(request_data: dict) -> str:
    """Mint the id this turn is announced under, once per request."""

    existing = _announced_response_id(request_data)
    if existing is not None:
        return existing
    minted = "resp_" + uuid.uuid4().hex
    request_data[_ANNOUNCED_RESPONSE_ID_KEY] = minted
    return minted


def _response_opening_events(
    request_data: dict,
    completion_state: Any,
) -> list[Any]:
    """The frames that open a Responses turn before the upstream has spoken.

    A Responses client's clock starts at ``response.created``.  On this router
    that frame cannot come from the upstream: the routes serving these models
    answer on the Chat wire, where the first thing LiteLLM yields is the first
    token.  Measured on the live host, the upstream wrote its own
    ``response.created`` 230 ms in while the client still held nothing at
    900-1300 ms; the official endpoint opens the same turn at 170 ms.

    So the proxy opens it, on the route it has already chosen, and keeps the
    id: every later frame is rewritten to it, so the client sees one turn with
    one id no matter which deployment ends up answering.
    """

    announced_id = _announce_response_id(request_data)
    model = (
        request_data.get("model")
        if isinstance(request_data.get("model"), str)
        else None
    )
    payload: dict[str, Any] = {
        "id": announced_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "in_progress",
        "output": [],
    }
    if model:
        payload["model"] = model
    if not isinstance(getattr(completion_state, "created_response", None), dict):
        completion_state.created_response = copy.deepcopy(payload)
    _trace_module._request_route_trace(
        "responses_response_announced_before_upstream",
        request_data,
        response_id=announced_id,
        model=model,
    )
    return [
        _json_stream_event({"type": "response.created", "response": payload}),
        _json_stream_event({"type": "response.in_progress", "response": payload}),
    ]


def _align_sse_response_identity_block(
    block: str,
    announced_id: str,
) -> Optional[str]:
    """One encoded SSE block, rewritten under ``announced_id`` or dropped."""

    if "data:" not in block:
        return block
    data_values: list[str] = []
    for line in block.splitlines():
        if not line.startswith("data:"):
            continue
        value = line[len("data:") :]
        if value.startswith(" "):
            value = value[1:]
        data_values.append(value)
    payload_text = "\n".join(data_values).strip()
    if not payload_text or payload_text == "[DONE]":
        return block
    try:
        payload = json.loads(payload_text)
    except Exception:
        return block
    if not isinstance(payload, dict):
        return block
    response = payload.get("response")
    response_id = response.get("id") if isinstance(response, dict) else None
    if payload.get("type") in _RESPONSE_OPENING_FRAME_TYPES and response_id != announced_id:
        # A second opening carrying the upstream's id would give the client
        # two ids for one turn.
        return None
    if not isinstance(response, dict) or response_id == announced_id:
        return block
    rewritten = dict(payload)
    response = dict(response)
    response["id"] = announced_id
    rewritten["response"] = response
    normalized_data = json.dumps(rewritten, ensure_ascii=False)
    next_lines: list[str] = []
    replaced_data = False
    for line in block.splitlines():
        if line.startswith("data:"):
            if not replaced_data:
                next_lines.append(f"data: {normalized_data}")
                replaced_data = True
            continue
        next_lines.append(line)
    line_separator = "\r\n" if "\r\n" in block else "\n"
    return line_separator.join(next_lines)

def _align_sse_response_identity_text(
    text: str,
    announced_id: str,
) -> Optional[str]:
    """Every encoded SSE block in ``text``, aligned; ``None`` when none is left."""

    output: list[str] = []
    dropped = False
    index = 0
    while index < len(text):
        newline_index = text.find("\n\n", index)
        crlf_index = text.find("\r\n\r\n", index)
        candidates = [
            (position, delimiter)
            for position, delimiter in (
                (newline_index, "\n\n"),
                (crlf_index, "\r\n\r\n"),
            )
            if position >= 0
        ]
        if not candidates:
            block, delimiter = text[index:], ""
        else:
            position, delimiter = min(candidates, key=lambda item: item[0])
            block = text[index:position]
        aligned = _align_sse_response_identity_block(block, announced_id)
        if aligned is None:
            dropped = True
        else:
            output.append(aligned + delimiter)
        if not delimiter:
            break
        index = position + len(delimiter)
    if dropped and not output:
        return None
    return "".join(output)

def _align_sse_response_identity_chunk(
    chunk: str | bytes,
    announced_id: str,
) -> Optional[str | bytes]:
    if not isinstance(chunk, bytes):
        return _align_sse_response_identity_text(chunk, announced_id)
    try:
        text = chunk.decode("utf-8")
    except Exception:
        return chunk
    aligned = _align_sse_response_identity_text(text, announced_id)
    if aligned is None:
        return None
    return chunk if aligned == text else aligned.encode("utf-8")

def _align_announced_response_identity(
    delivered: Any,
    request_data: Optional[dict] = None,
) -> Any:
    """Keep every frame of a turn under the id the client was told about."""

    announced_id = _announced_response_id(request_data)
    if announced_id is None or delivered is None:
        return delivered
    if not _request_is_responses_stream(request_data):
        return delivered
    if isinstance(delivered, (str, bytes)):
        return _align_sse_response_identity_chunk(delivered, announced_id)
    if not isinstance(delivered, dict):
        return delivered
    frame_type = _stream_chunk_type(delivered)
    response = delivered.get("response")
    response_id = response.get("id") if isinstance(response, dict) else None
    if frame_type in _RESPONSE_OPENING_FRAME_TYPES and response_id != announced_id:
        # The turn is already open under our id.  A second opening carrying the
        # upstream's id would give the client two ids for one turn.
        return None
    if isinstance(response, dict) and response_id != announced_id:
        rewritten = dict(delivered)
        response = dict(response)
        response["id"] = announced_id
        rewritten["response"] = response
        return type(delivered)(rewritten) if type(delivered) is not dict else rewritten
    return delivered


def _delivered_frames(
    chunks: Any,
    request_data: Optional[dict] = None,
):
    """Deliver each frame, skipping the ones this router decides not to send."""

    for chunk in chunks:
        delivered = _responses_stream_chunk_for_delivery(chunk, request_data)
        if delivered is not None:
            yield delivered


_DELIVERED_STREAM_CHUNKS_KEY = "_young_router_delivered_stream_chunks"


def _delivered_stream_chunk_cache(request_data: Any) -> Optional[list]:
    if not isinstance(request_data, dict):
        return None
    cache = request_data.get(_DELIVERED_STREAM_CHUNKS_KEY)
    if not isinstance(cache, list):
        cache = []
        request_data[_DELIVERED_STREAM_CHUNKS_KEY] = cache
    return cache


def _stream_chunk_was_delivered(chunk: Any, request_data: Any) -> bool:
    cache = _delivered_stream_chunk_cache(request_data)
    if cache is None:
        return False
    return any(delivered is chunk for delivered in cache)


def _remember_delivered_stream_chunk(chunk: Any, request_data: Any) -> None:
    if chunk is None:
        return
    cache = _delivered_stream_chunk_cache(request_data)
    if cache is None:
        return
    cache.append(chunk)
    if len(cache) > 64:
        del cache[:-64]


def _responses_stream_chunk_for_delivery(
    chunk: Any,
    request_data: Optional[dict] = None,
) -> Any:
    """Adapt one chunk, then keep it under the id the client was given."""

    # A chunk can pass through two delivery layers: the guarded stream yields
    # frames it already adapted, and the hook pipeline adapts every frame it
    # receives again.  The reasoning-wrapper filter keeps per-item stream
    # state, so consuming the same already-cleaned frame twice corrupts it
    # (``<summary>answer</summary>`` came out as ``</summary>answer`` live).
    # The exact delivered object is remembered for the request; a repeated
    # delivery of that object is passed through untouched while a genuinely
    # new frame (even with equal content) is a different object.
    if _stream_chunk_was_delivered(chunk, request_data):
        return chunk
    delivered = _align_announced_response_identity(
        _responses_stream_chunk_adapted_for_delivery(chunk, request_data),
        request_data,
    )
    _remember_delivered_stream_chunk(delivered, request_data)
    return delivered


def _responses_stream_chunk_adapted_for_delivery(
    chunk: Any,
    request_data: Optional[dict] = None,
) -> Any:
    """Adapt one chunk to what this client must receive, or ``None`` to drop it.

    ``None`` is an answer, not a payload: the caller skips that chunk.  Yielding
    it instead reaches LiteLLM's serializer as neither a model, bytes, a string,
    nor a dict, so the frame is written with the Python literal ``data: None`` --
    a body every Responses client rejects as malformed JSON.  The request travels
    with the chunk because the decisions here are the request's own: the
    reasoning-visibility check reads ``request_data``, and without it a client
    that asked for a summary had its thinking silently dropped.
    """
    # The bound rebuilds and serializes the whole request; only a frame that
    # states the completion can use it, and this runs once per delivered frame.
    input_token_upper_bound = (
        _codex_request_input_token_upper_bound(request_data)
        if _responses_stream_chunk_is_completed(chunk)
        else None
    )
    if isinstance(chunk, _JSONStreamEvent):
        _normalize_response_function_call_arguments(chunk)
        invalid_reason = _payload_invalid_function_call_reason(chunk)
        if invalid_reason is not None:
            # A tool call whose arguments no parser accepts is the request's own
            # shape, not a route fault and not a reason to end the turn: the
            # event is delivered as the upstream wrote it so the client's own
            # tolerant reader runs the call and reports the arguments it could
            # not use.  Failing the response here threw that work away — the
            # Codex client treats a failed terminal as fatal, so a turn the
            # model was still writing died with it.
            _trace_module._request_route_trace(
                "responses_stream_unreadable_tool_call_arguments",
                request_data,
                reason=invalid_reason,
                event_type=_stream_chunk_type(chunk),
                arguments_length=len(str(chunk.get("arguments") or "")) if isinstance(chunk.get("arguments"), str) else None,
            )
        _image_generation_module._normalize_image_generation_result_status(chunk)
        _normalize_response_completed_event_usage(
            chunk,
            input_token_upper_bound=input_token_upper_bound,
        )
        _responses_output_module._sanitize_reasoning_wrapper_event(
            chunk,
            request_data,
        )
        if (
            _stream_chunk_type(chunk).startswith("response.reasoning_summary_")
            and not _web_search_native_module._public_reasoning_is_allowed(
                request_data
            )
        ):
            _trace_module._request_route_trace(
                "responses_summary_frame_dropped",
                request_data,
                event_type=_stream_chunk_type(chunk),
                reasoning=request_data.get("reasoning")
                if isinstance(request_data, dict)
                else None,
                model_reasoning_summary=request_data.get("model_reasoning_summary")
                if isinstance(request_data, dict)
                else None,
            )
            return None
        return chunk
    if isinstance(chunk, (str, bytes)):
        normalized = _normalize_sse_response_completed_chunk(
            chunk,
            input_token_upper_bound=input_token_upper_bound,
            request_data=request_data,
        )
        if _request_is_responses_stream(request_data):
            text = (
                normalized.decode("utf-8", errors="replace")
                if isinstance(normalized, bytes)
                else normalized
            )
            stripped = text.strip()
            if stripped.startswith(":") and not stripped.startswith("data:"):
                return _json_stream_event(
                    {
                        "type": "response.metadata",
                        "metadata": {"phase": "comment"},
                    }
                )
        return normalized
    dumped = _stream_chunk_dump(chunk)
    chunk_type = _stream_chunk_type(dumped)
    if (
        not chunk_type.startswith("response.")
        and chunk_type != "error"
        and not _request_is_responses_stream(request_data)
    ):
        return chunk
    json_chunk = _jsonable(chunk)
    if isinstance(json_chunk, dict):
        _normalize_response_function_call_arguments(json_chunk)
        invalid_reason = _payload_invalid_function_call_reason(json_chunk)
        if invalid_reason is not None:
            # Delivered, not failed: see the dict-event path above.
            _trace_module._request_route_trace(
                "responses_stream_unreadable_tool_call_arguments",
                request_data,
                reason=invalid_reason,
                event_type=_stream_chunk_type(json_chunk),
            )
        _image_generation_module._normalize_image_generation_result_status(json_chunk)
        _normalize_response_completed_event_usage(
            json_chunk,
            input_token_upper_bound=input_token_upper_bound,
        )
        _responses_output_module._sanitize_reasoning_wrapper_event(
            json_chunk,
            request_data,
        )
        if (
            _stream_chunk_type(json_chunk).startswith(
                "response.reasoning_summary_"
            )
            and not _web_search_native_module._public_reasoning_is_allowed(
                request_data
            )
        ):
            _trace_module._request_route_trace(
                "responses_summary_frame_dropped",
                request_data,
                event_type=_stream_chunk_type(json_chunk),
                reasoning=request_data.get("reasoning")
                if isinstance(request_data, dict)
                else None,
                model_reasoning_summary=request_data.get("model_reasoning_summary")
                if isinstance(request_data, dict)
                else None,
            )
            return None
        return _json_stream_event(json_chunk)
    return chunk

def _normalize_response_function_call_added_arguments(payload: Any) -> None:
    if not isinstance(payload, dict) or payload.get("type") != "response.output_item.added":
        return
    item = payload.get("item")
    if not isinstance(item, dict) or item.get("type") != "function_call":
        return
    if item.get("arguments") == "":
        return
    normalized_item = item.copy()
    normalized_item["arguments"] = ""
    payload["item"] = normalized_item

def _normalized_item_arguments(value: Any) -> Optional[str]:
    """One function call's arguments as a parseable object, or ``None``.

    A value an output limit cut short is closed rather than discarded: the
    fragment holds every byte the model wrote and only its closing brackets are
    missing, so the arguments that did arrive are usable.  A fragment cut
    inside a value is left alone — closing that would mean inventing a tail the
    model never wrote.
    """

    normalized, valid = _responses_request_module._codex_normalized_function_arguments(
        value,
        empty_is_object=True,
    )
    if valid and normalized is not None:
        return normalized
    closed = _responses_request_module._codex_closed_function_arguments(value)
    if closed is None:
        return None
    return json.dumps(closed, ensure_ascii=False, separators=(",", ":"))

def _normalize_response_function_call_arguments(payload: Any) -> None:
    """Normalize function-call arguments before a Responses event is delivered."""

    if not isinstance(payload, dict):
        return
    _normalize_response_function_call_added_arguments(payload)

    def normalize_item(item: Any) -> Any:
        if not isinstance(item, dict) or item.get("type") != "function_call":
            return item
        normalized = _normalized_item_arguments(item.get("arguments"))
        if normalized is None:
            return item
        if item.get("arguments") == normalized:
            return item
        normalized_item = item.copy()
        normalized_item["arguments"] = normalized
        return normalized_item

    event_type = payload.get("type")
    if event_type == "response.output_item.done":
        item = normalize_item(payload.get("item"))
        if item is not payload.get("item"):
            payload["item"] = item
        return

    if event_type == "response.function_call_arguments.done":
        normalized = _normalized_item_arguments(payload.get("arguments"))
        if normalized is not None:
            payload["arguments"] = normalized
        return

    if event_type != "response.completed":
        return
    response = payload.get("response")
    if not isinstance(response, dict):
        return
    output = response.get("output")
    if not isinstance(output, list):
        return
    normalized_output = [normalize_item(item) for item in output]
    if normalized_output != output:
        normalized_response = response.copy()
        normalized_response["output"] = normalized_output
        payload["response"] = normalized_response

def _stream_chunk_error_payload(chunk: Any) -> Any:
    # A read that carries an ``event: error`` frame beside provider output is
    # still an error: joining the read's ``data:`` lines and parsing them as one
    # payload answered nothing, so a route that failed mid-read looked healthy.
    for payload in _sse_stream_chunk_payloads(chunk):
        error = _stream_chunk_error_payload(payload)
        if error is not None:
            return error
    if isinstance(chunk, dict):
        error = chunk.get("error")
        if error is not None:
            return error
        response = chunk.get("response")
        if isinstance(response, dict):
            response_error = response.get("error")
            if response_error is not None:
                return response_error
            incomplete_details = response.get("incomplete_details")
            if incomplete_details is not None and (
                response.get("status") in _RESPONSES_STREAM_INCOMPLETE_STATUSES
                or chunk.get("type") in _RESPONSES_STREAM_INCOMPLETE_TYPES
            ):
                return incomplete_details
        chunk_type = chunk.get("type") or chunk.get("event") or chunk.get("object")
        if isinstance(chunk_type, str):
            normalized = chunk_type.strip().lower()
            if normalized == "error" or normalized.endswith(".error"):
                return chunk
        return None
    error = getattr(chunk, "error", None)
    if error is not None:
        return error
    if hasattr(chunk, "model_dump"):
        try:
            dumped = chunk.model_dump()
        except Exception:
            return None
        if isinstance(dumped, dict):
            return _stream_chunk_error_payload(dumped)
    return None

def _stream_chunk_error_exception(chunk: Any) -> Optional[Exception]:
    error = _stream_chunk_error_payload(chunk)
    if error is None:
        return None
    if isinstance(error, Exception):
        return error

    status_code: Optional[int] = None
    if isinstance(error, dict):
        message = _routing_module._first_not_none(
            error.get("message"),
            error.get("detail"),
            error.get("error"),
            error,
        )
        error_type = error.get("type")
        error_code = error.get("code")
        raw_status = _routing_module._first_not_none(error.get("status_code"), error.get("status"))
        if isinstance(raw_status, int):
            status_code = raw_status
        elif isinstance(raw_status, str) and raw_status.strip().isdigit():
            status_code = int(raw_status.strip())
    else:
        message = error
        error_type = None
        error_code = None

    parts = [str(message or "streaming upstream error")]
    if error_type:
        parts.append(f"type={error_type}")
    if error_code:
        parts.append(f"code={error_code}")
    text = " ".join(parts)
    lowered = text.lower()
    # Synthesized route/compaction failures may use ``invalid_request_error``
    # as their wire-level type while carrying the exact upstream status in the
    # message. Parse that explicit status before the generic invalid-request
    # inference, otherwise an upstream 404 is incorrectly downgraded to 400.
    # A wire payload's code is not necessarily text: a malformed upstream
    # error that carries an object or list there must not turn this mapping
    # into an unhandled TypeError inside the stream path.
    if status_code is None and (error_code if isinstance(error_code, str) else "") in {
        "upstream_compaction_failure",
        "upstream_route_failure",
    }:
        match = re.search(r"\bhttp\s+([45]\d\d)\b", lowered)
        if match is not None:
            status_code = int(match.group(1))
    if status_code is None and (
        "rate_limit" in lowered
        or "rate limit" in lowered
        or "concurrency" in lowered
    ):
        status_code = 429
    elif status_code is None and (
        error_type == "invalid_request_error"
        or error_code == "invalid_request_error"
        or error_code == "thinking_signature_invalid"
        or error_code == "invalid_audio_data"
        or "encrypted function output content could not be decrypted or decoded"
        in lowered
    ):
        status_code = 400
    elif status_code is None and error_type == "rate_limit_error":
        status_code = 429
    elif status_code is None and error_type == "overloaded_error":
        status_code = 529
    elif status_code is None and error_type == "api_error":
        status_code = 500
    elif (
        status_code is None
        and error_type == "upstream_error"
        and error_code != "stream_read_error"
    ):
        # The station's own envelope for "my upstream failed" (New API /
        # sub2api): ``{"type":"upstream_error","message":"Upstream access
        # forbidden, please contact administrator"}``.  It is an answer about
        # the route, not about the bytes, so a stream that ends on it must park
        # the route and advance to a sibling.  Without a status the frame read
        # as an unclassified stop: the route stayed first in the order, and the
        # client's own non-streaming fallback replayed the same 655k-byte turn
        # into that route's ~2-minute silent-connection ceiling (live
        # 2026-11-11, nine identical attempts).  A refusal the message itself
        # names (a field the route's validator rejected, a context ceiling)
        # still wins by its wording in the classifiers below.
        status_code = 502

    exception = RuntimeError(text)
    if status_code is not None:
        try:
            exception.status_code = status_code  # type: ignore[attr-defined]
        except Exception:
            pass
    try:
        exception.body = error  # type: ignore[attr-defined]
    except Exception:
        pass
    return exception

def _stream_chunk_priority_error_exception(
    chunk: Any,
    request_data: Optional[dict] = None,
) -> Optional[Exception]:
    exception = _stream_chunk_error_exception(chunk)
    if exception is None:
        return None
    _remember_audio_input_refusal(exception, request_data)
    return (
        exception
        if _routing_module._is_request_scoped_priority_deployment_failover_error(
            exception,
            request_data,
        )
        else None
    )

def _is_structured_codex_compaction_failure_chunk(chunk: Any) -> bool:
    """Recognize the terminal failure event produced for a prior compaction attempt."""
    dumped = _stream_chunk_dump(chunk)
    if dumped.get("type") != "response.failed":
        return False
    response = dumped.get("response")
    response = response if isinstance(response, dict) else {}
    error = response.get("error")
    return isinstance(error, dict) and error.get("code") in {
        "upstream_compaction_failure",
        "upstream_compaction_unsupported",
    }

def _stream_chunk_dump(chunk: Any) -> dict[str, Any]:
    if isinstance(chunk, dict):
        return chunk
    sse_payload = _sse_stream_chunk_payload(chunk)
    if sse_payload is not None:
        return sse_payload
    if hasattr(chunk, "model_dump"):
        try:
            dumped = chunk.model_dump()
        except Exception:
            return {}
        return dumped if isinstance(dumped, dict) else {}
    return {}

def _sse_stream_chunk_text(chunk: Any) -> Optional[str]:
    """The wire text of an encoded stream chunk, or ``None`` for any other shape."""

    if isinstance(chunk, bytes):
        try:
            return chunk.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(chunk, str):
        return chunk
    return None

def _sse_stream_frame_payloads(text: str) -> list[dict[str, Any]]:
    """Decode every complete SSE frame a transport read carries, in order.

    A provider transport hands over whatever bytes one socket read returned, so
    a single chunk routinely carries several frames -- ``message_delta`` and
    ``message_stop`` are usually written together, and so are the lifecycle
    frames of a fast answer.  Classifying only the last ``data:`` line of such a
    read (what a flattened line scan does) sees the terminal frame but drops the
    ceiling reason beside it, and the reverse: the terminal frame is invisible
    to a scan that stops at the first payload.  Every predicate downstream --
    terminal detection, the output-ceiling reason, visible output, and the
    error classifier -- asks about one frame, so the frames are decoded here and
    the caller asks each of them.

    A read that is not a frame sequence (a bare JSON body, or a fragment still
    missing its terminator) keeps the previous single-payload reading.
    """

    frames: list[dict[str, Any]] = []
    for block in re.split(r"\r\n\r\n|\n\n|\r\r", text):
        if not block.strip():
            continue
        payload = _sse_frame_payload_from_block(block)
        if payload is not None:
            frames.append(payload)
    return frames

def _sse_frame_payload_from_block(block: str) -> Optional[dict[str, Any]]:
    event_type: Optional[str] = None
    data_lines: list[str] = []
    for line in block.splitlines():
        if line.startswith("event:"):
            value = line.split(":", 1)[1].strip()
            event_type = value or None
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())
    payload_text = "\n".join(data_lines) if data_lines else block.strip()
    if not data_lines and not payload_text.startswith("{"):
        return None
    try:
        payload = json.loads(payload_text)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if not data_lines:
        chunk_type = payload.get("type")
        if not isinstance(chunk_type, str) or not (
            chunk_type == "error" or chunk_type.startswith("response.")
        ):
            return None
    if event_type and not isinstance(payload.get("type"), str):
        payload = payload.copy()
        payload["type"] = event_type
    return payload

def _sse_stream_chunk_payloads(chunk: Any) -> list[dict[str, Any]]:
    """Decode a structured wire chunk for local classification, never delivery.

    Returns one payload per frame the read carries, so a coalesced read is read
    as the sequence of frames it is rather than as whichever frame a flattened
    scan happened to keep.
    """

    text = _sse_stream_chunk_text(chunk)
    if text is None:
        return []
    return _sse_stream_frame_payloads(text)

def _sse_stream_chunk_payload(chunk: Any) -> Optional[dict[str, Any]]:
    """The first structured payload a wire chunk carries, if any."""

    payloads = _sse_stream_chunk_payloads(chunk)
    return payloads[0] if payloads else None

def _stream_chunk_dumps(chunk: Any) -> list[dict[str, Any]]:
    """Every frame this chunk carries, in wire order.

    A dict (or a Responses event) is one frame.  An encoded native read is
    whatever one socket read returned, which is usually several frames; the
    yes/no questions asked below -- is this terminal, does it carry output, does
    it carry an error -- are asked about the read as a whole, so they must see
    every frame instead of only whichever one a flattened scan kept.
    """

    if isinstance(chunk, dict):
        return [chunk]
    payloads = _sse_stream_chunk_payloads(chunk)
    if payloads:
        return payloads
    if hasattr(chunk, "model_dump"):
        try:
            dumped = chunk.model_dump()
        except Exception:
            return []
        return [dumped] if isinstance(dumped, dict) else []
    return []

def _stream_chunk_completed_dump(chunk: Any) -> dict[str, Any]:
    """The frame that states the completion, not the first frame of the read.

    A coalesced read is named by its last frame, so its ``response`` payload
    belongs to that frame; looking in the first frame finds nothing when a
    delta or lifecycle event travelled ahead of ``response.completed``.
    """

    dumps = _stream_chunk_dumps(chunk)
    for dumped in reversed(dumps):
        if dumped.get("type") in _RESPONSES_STREAM_COMPLETED_TYPES:
            return dumped
    return dumps[-1] if dumps else {}

def _stream_chunk_type(chunk: Any) -> str:
    """The frame type this chunk is read as.

    A coalesced transport read is named by its most advanced frame: that is the
    one whose arrival released a start buffer or closed a lifecycle, and naming
    the read after an earlier frame in the same read (or after nothing at all,
    which is what an unparseable joined payload produced) hid the frame that
    actually decided.
    """

    dumps = _stream_chunk_dumps(chunk)
    for dumped in reversed(dumps):
        chunk_type = dumped.get("type")
        if isinstance(chunk_type, str) and chunk_type:
            return chunk_type
    return ""

def _stream_chunk_response_status(chunk: Any) -> str:
    dumped = _stream_chunk_dump(chunk)
    response = dumped.get("response")
    if isinstance(response, dict):
        status = response.get("status")
        if isinstance(status, str):
            return status
    status = dumped.get("status")
    return status if isinstance(status, str) else ""

def _stream_chunk_is_native_terminal(chunk: Any) -> bool:
    """True for the frame that ends a Chat or Anthropic Messages stream.

    ``_responses_stream_chunk_is_completed`` only reads Responses events.  A
    native Messages stream ends on ``message_stop`` (bytes or a dict), and a
    Chat stream ends on ``[DONE]`` or a choice with a finish reason.  The
    cooldown's success accounting asks this question once per turn, so a
    streamed answer that completed must clear its route's failure count just
    like a whole-body answer does.
    """

    text = _sse_stream_chunk_text(chunk)
    if text is not None:
        return "event: message_stop" in text or "data: [DONE]" in text
    dumped = _stream_chunk_dump(chunk)
    if dumped.get("type") == "message_stop":
        return True
    choices = dumped.get("choices")
    if isinstance(choices, list):
        return any(
            isinstance(choice, dict) and choice.get("finish_reason") is not None
            for choice in choices
        )
    return False

def _responses_stream_chunk_is_completed(chunk: Any) -> bool:
    chunk_type = _stream_chunk_type(chunk)
    return chunk_type in _RESPONSES_STREAM_COMPLETED_TYPES or (
        chunk_type == "response"
        and _stream_chunk_response_status(chunk).lower() == "completed"
    )

def _responses_completed_chunk_has_usable_output(
    chunk: Any,
    request_data: Optional[dict] = None,
) -> bool:
    if not _responses_stream_chunk_is_completed(chunk):
        return False
    dumped = _stream_chunk_completed_dump(chunk)
    response = dumped.get("response")
    if _responses_request_module._request_has_structured_codex_compaction(
        request_data
    ):
        return isinstance(response, dict) and _codex_compaction_output_is_valid(
            response.get("output")
        )
    if isinstance(response, dict):
        return bool(
            _stream_chunk_has_visible_output(response)
            or _responses_output_module._payload_has_tool_activity(response)
        )
    return _stream_chunk_has_visible_output(dumped)

def _responses_completed_chunk_is_empty(
    chunk: Any,
    request_data: Optional[dict] = None,
) -> bool:
    return _responses_stream_chunk_is_completed(
        chunk
    ) and not _responses_completed_chunk_has_usable_output(chunk, request_data)

def _responses_stream_chunk_is_incomplete_terminal(chunk: Any) -> bool:
    return _stream_chunk_type(chunk) in _RESPONSES_STREAM_INCOMPLETE_TYPES or (
        _stream_chunk_response_status(chunk).lower() in _RESPONSES_STREAM_INCOMPLETE_STATUSES
    )

def _responses_stream_requires_terminal_delivery(
    request_data: Optional[dict],
) -> bool:
    """Whether this pipeline owes the reader a frame that states the outcome.

    A Responses reader has no end-of-body signal of its own: the shape it parses
    ends a turn only at ``response.completed``/``incomplete``/``failed``.  A body
    that closes without one leaves the client waiting on a turn nobody will ever
    finish -- observed live 2026-11-03, a deepseek route answered for seventeen
    minutes and then ended the stream with no terminal event, and the reader's
    own error was "stream ended before a terminal response event".
    """

    return _request_is_responses_stream(request_data)


def _stream_failure_ended_without_terminal(exception: Exception) -> bool:
    """Whether this exception is the stream *ending*, not a refusal of the turn.

    Only the shapes that cut a stream this proxy was already delivering owe the
    reader a terminal frame here: a body that stopped short of its terminal
    event, a read of an accepted response that failed, or a route that closed
    mid-answer.  A refusal that names the request itself (a malformed local
    chunk, an oversized prompt) already has a cause the reader must act on, and
    the layers above own it -- synthesizing there would replace a tested
    classified stop with a generic one.
    """

    if _routing_module._is_context_size_error(exception):
        # A prompt the route refused for its size has a cause the reader must
        # fix, and the truncation retry above owns it: naming it here would
        # replace that answer with a generic stop.
        return False
    ended_without_terminal = bool(
        getattr(exception, "responses_stream_incomplete", False)
        or getattr(exception, "stream_incomplete", False)
        or _routing_module._is_route_cut_stream_error(exception)
        or _routing_module._is_upstream_body_read_failure(exception)
        # This proxy's own watchdogs: their budgets expired with the body still
        # open, which is the same obligation -- the reader must be told, not
        # left waiting on a stream nobody will finish.
        or _routing_module._is_local_stream_timeout_error(exception)
        or _routing_module._is_local_stream_start_timeout_error(exception)
    )
    if not ended_without_terminal:
        return False
    # A policy of ``error`` says no replay can change this answer; those stops
    # already have a classified sentence and are the caller's to surface.
    return (
        _routing_module._recovery_policy_for_exception(exception)
        != _routing_module._RECOVERY_POLICY_ERROR
    )


def _responses_stream_chunk_state_terminal(chunk: Any) -> bool:
    """Whether this frame already states how the turn ended."""

    dumps = _stream_chunk_dumps(chunk)
    for candidate in dumps if dumps else [chunk]:
        if _responses_stream_chunk_is_completed(candidate):
            return True
        if _responses_stream_chunk_is_incomplete_terminal(candidate):
            return True
        if _is_young_router_terminal_failure_event(candidate):
            return True
    return False


def _is_young_router_terminal_failure_event(chunk: Any) -> bool:
    if bool(getattr(chunk, "_young_router_terminal_failure", False)):
        return True
    dumped = _stream_chunk_dump(chunk)
    if _stream_chunk_type(dumped) != "response.failed":
        return False
    response = dumped.get("response")
    response = response if isinstance(response, dict) else {}
    error = response.get("error")
    error = error if isinstance(error, dict) else {}
    # Only codes this router alone emits belong here.  ``context_length_exceeded``
    # and ``invalid_prompt`` are the client's own vocabulary (see the Codes it
    # maps in ``codex-api/src/sse/responses_error.rs``), so an upstream sending
    # them must keep its ordinary meaning instead of being taken for a terminal
    # this router already decided.  Our own events are recognised above by the
    # attribute, which survives even when the code is a shared one.
    return error.get("code") in {
        "image_generation_tool_unavailable",
        "router_restarting",
        "upstream_account_restricted",
        "upstream_client_outdated",
        "upstream_model_unpriced",
        "insufficient_quota",
        "upstream_compaction_failure",
        "upstream_compaction_unsupported",
        "upstream_relay_capacity",
        "upstream_route_failure",
    }

_OUTPUT_TOKEN_LIMIT_INCOMPLETE_REASONS = {
    "length",
    "max_completion_tokens",
    "max_output_tokens",
    "max_tokens",
}

def _request_output_token_budget(request_data: Optional[dict]) -> Optional[int]:
    """The output budget the client stated, when it stated one."""

    data = request_data or {}
    for key in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value > 0:
            return int(value)
    return None


def _responses_incomplete_output_tokens(chunk: Any) -> Optional[int]:
    """The output tokens a terminal event reports, from either wire shape."""

    event = _jsonable(chunk)
    if not isinstance(event, dict):
        event = _stream_chunk_dump(chunk)
    response = event.get("response") if isinstance(event, dict) else None
    usage = response.get("usage") if isinstance(response, dict) else None
    if not isinstance(usage, dict) and isinstance(event, dict):
        usage = event.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    value = usage.get("output_tokens")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        value = usage.get("completion_tokens")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _incomplete_stopped_below_client_budget(
    chunk: Any,
    request_data: Optional[dict],
) -> bool:
    """True when the route stopped well short of the budget the client set.

    A relay that resells a smaller model reports its own cap as
    ``reason: max_output_tokens``.  The client asked for far more, so the
    terminal is the route's truncation, not the client's limit; presenting it
    as a normal completion is how a half answer arrives with no error.
    """

    budget = _request_output_token_budget(request_data)
    if budget is None:
        return False
    output_tokens = _responses_incomplete_output_tokens(chunk)
    if output_tokens is None or output_tokens <= 0:
        return False
    return output_tokens < max(1, budget - 128)

# The reason must stand as its own token: ``max_tokens`` inside a longer word
# names something else, and ``length`` is also how an input ceiling is worded.
_OUTPUT_TOKEN_LIMIT_REASON_PATTERNS = tuple(
    (reason, re.compile(rf"(?<![a-z0-9_]){re.escape(reason)}(?![a-z0-9_])"))
    for reason in sorted(_OUTPUT_TOKEN_LIMIT_INCOMPLETE_REASONS)
)

# A message about the *input* ceiling is not an output limit, and several of
# its spellings (``context_length_exceeded``, ``maximum context length is N
# tokens``) contain ``length``; taken for an output limit they would let a
# truncated turn leave as a normal completion.
_CONTEXT_LENGTH_INCOMPLETE_RE = re.compile(
    r"context[\s_-]*(?:length|window|limit)"
    r"|(?:maximum|exceeds?|exceeded)[\s_-]+context"
    r"|(?:input|prompt)[\s_-]*length"
    r"|reduce[\s_-]+(?:the[\s_-]+)?length"
)

def _output_limit_incomplete_reason_from_text(value: str) -> Optional[str]:
    lowered = value.strip().lower()
    if not lowered:
        return None
    if _CONTEXT_LENGTH_INCOMPLETE_RE.search(lowered):
        return None
    for reason, pattern in _OUTPUT_TOKEN_LIMIT_REASON_PATTERNS:
        if pattern.search(lowered):
            return reason
    return None

def _responses_incomplete_terminal_reason(chunk: Any) -> str:
    event = _jsonable(chunk)
    if not isinstance(event, dict):
        event = _stream_chunk_dump(chunk)
    candidates: list[Any] = []
    response = event.get("response") if isinstance(event, dict) else None
    if isinstance(response, dict):
        candidates.extend(
            [
                response.get("incomplete_details"),
                response.get("error"),
            ]
        )
    if isinstance(event, dict):
        candidates.extend(
            [
                event.get("incomplete_details"),
                event.get("error"),
            ]
        )
    for candidate in candidates:
        if isinstance(candidate, dict):
            for key in ("reason", "code", "type"):
                value = candidate.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip().lower()
            for key in ("message", "detail"):
                value = candidate.get(key)
                if isinstance(value, str):
                    reason = _output_limit_incomplete_reason_from_text(value)
                    if reason is not None:
                        return reason
        elif isinstance(candidate, str) and candidate.strip():
            reason = _output_limit_incomplete_reason_from_text(candidate)
            return reason or candidate.strip().lower()
    return ""

def _unfinished_client_call(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and item.get("type") in {"function_call", "custom_tool_call"}
        and item.get("status") in {"incomplete", "in_progress"}
    )


def _codex_tool_output_limit(
    chunk: Any, request_data: dict, *, unfinished_call: bool = False,
) -> bool:
    if _stream_chunk_type(chunk) != "response.incomplete":
        return False
    response = _stream_chunk_dump(chunk).get("response")
    if not isinstance(response, dict) or response.get("error"):
        return False
    return (
        _responses_incomplete_terminal_reason(chunk) in _OUTPUT_TOKEN_LIMIT_INCOMPLETE_REASONS
        and _codex_contract_module._is_codex_responses_request(request_data)
        and not _incomplete_stopped_below_client_budget(chunk, request_data)
        and (unfinished_call or any(_unfinished_client_call(i) for i in response.get("output") or []))
    )


def _complete_incomplete_response_statuses(value: Any) -> None:
    if isinstance(value, dict):
        if value.get("status") == "incomplete":
            value["status"] = "completed"
        for nested in value.values():
            _complete_incomplete_response_statuses(nested)
    elif isinstance(value, list):
        for nested in value:
            _complete_incomplete_response_statuses(nested)

def _response_carries_client_output(response: Any) -> bool:
    """Whether a response carries output the client can act on.

    ``_response_text`` reads the whole payload, so a reasoning summary or a
    ``reasoning_text`` content block comes back as "text" too.  That is right
    for the identity question it answers, and wrong for every caller asking
    "did this turn deliver anything": a turn whose whole output budget went to
    thinking delivered no answer, and reading its reasoning as one dressed an
    empty stop up as a completion the reader could not see.

    Answer text and structured tool activity count; reasoning items and a
    whitespace-only message do not.
    """

    payload = _jsonable(response)
    if isinstance(payload, list):
        return any(_response_carries_client_output(item) for item in payload)
    if not isinstance(payload, dict):
        return _responses_output_module._text_has_visible_content(
            _responses_output_module._response_text(response)
        )
    for container_key in ("response", "item", "message"):
        nested = payload.get(container_key)
        if isinstance(nested, (dict, list)):
            return _response_carries_client_output(nested)
    if _responses_output_module._payload_has_tool_activity(payload):
        return True
    output_text = payload.get("output_text")
    if _responses_output_module._text_has_visible_content(output_text):
        return True
    output = payload.get("output")
    if isinstance(output, list):
        return any(
            isinstance(item, dict) and _response_item_has_assistant_text(item)
            for item in output
        )
    name = payload.get("type")
    if name == "output_text":
        return _responses_output_module._text_has_visible_content(payload.get("text"))
    if name == "message":
        return _response_item_has_assistant_text(payload)
    return False

def _responses_output_limit_incomplete_as_completed_chunk(
    chunk: Any,
    request_data: Optional[dict],
) -> Optional[_JSONStreamEvent]:
    if not _responses_stream_chunk_is_incomplete_terminal(chunk):
        return None
    reason = _responses_incomplete_terminal_reason(chunk)
    if reason not in _OUTPUT_TOKEN_LIMIT_INCOMPLETE_REASONS:
        return None
    if _incomplete_stopped_below_client_budget(chunk, request_data):
        # The route capped the answer below the budget this client asked for.
        # Leave the terminal event alone so the delivery path reports the
        # truncation instead of dressing it as a normal completion.
        return None
    event = _jsonable(chunk)
    if not isinstance(event, dict):
        return None
    response = event.get("response")
    if not isinstance(response, dict):
        return None
    if not _response_carries_client_output(response):
        # A budget spent entirely on thinking ends with no answer.  Reasoning
        # is not one: completing this terminal hands the client a turn that
        # produced nothing, which reads as "the thread stopped for no reason".
        # Leave the terminal alone so the delivery path fails it and the turn
        # is resent on a route that can finish.
        return None

    completed_event = copy.deepcopy(event)
    completed_response = completed_event.get("response")
    if not isinstance(completed_response, dict):
        return None
    completed_event["type"] = "response.completed"
    completed_response["status"] = "completed"
    completed_response.pop("incomplete_details", None)
    _complete_incomplete_response_statuses(completed_response.get("output"))
    _normalize_response_completed_event_usage(completed_event)
    _trace_module._request_route_trace(
        "responses_stream_output_limit_incomplete_completed_compat", request_data,
        reason=reason,
        response=_trace_module._trace_response_summary(completed_response, request_data),
    )
    return _json_stream_event(completed_event)

def _responses_output_limit_terminal_state_as_completed_chunk(
    chunk: Any,
    completion_state: Any,
    request_data: Optional[dict],
) -> Optional[_JSONStreamEvent]:
    if not _responses_stream_chunk_is_incomplete_terminal(chunk):
        return None
    reason = _responses_incomplete_terminal_reason(chunk)
    if reason not in _OUTPUT_TOKEN_LIMIT_INCOMPLETE_REASONS:
        return None
    if _incomplete_stopped_below_client_budget(chunk, request_data):
        # The route capped the answer below the budget this client asked for.
        # Leave the terminal event alone so the delivery path reports the
        # truncation instead of dressing it as a normal completion.
        return None
    completed_response = completion_state.completed_payload(request_data)
    if not _response_carries_client_output(completed_response):
        return None
    completed_event = {"type": "response.completed", "response": completed_response}
    _normalize_response_completed_event_usage(completed_event)
    _trace_module._request_route_trace(
        "responses_stream_output_limit_state_completed_compat", request_data,
        reason=reason,
        response=_trace_module._trace_response_summary(completed_response, request_data),
    )
    return _json_stream_event(completed_event)

_STREAM_OUTPUT_TOOL_ITEM_TYPES = {"function_call", "tool_search_call", "web_search_call"}

def _stream_output_item_is_tool_call(item_type: Any) -> bool:
    if not isinstance(item_type, str) or not item_type:
        return False
    if item_type in _STREAM_OUTPUT_TOOL_ITEM_TYPES:
        return True
    if item_type in {"custom_tool_call", "tool_call", "computer_call", "image_generation_call"}:
        return True
    return item_type.endswith("_call") or "tool_call" in item_type

def _stream_output_item_key(item: Any) -> Optional[str]:
    item_id = _web_search_native_module._response_item_get(item, "id")
    if not isinstance(item_id, str) or not item_id:
        item_id = _web_search_native_module._response_item_get(item, "call_id")
    return item_id if isinstance(item_id, str) and item_id else None

def _stream_output_item_identity_keys(item: Any) -> list[str]:
    keys: list[str] = []
    item_type = _web_search_native_module._response_item_get(item, "type")
    for key_name in ("id", "call_id"):
        if key_name == "call_id" and not _stream_output_item_is_tool_call(item_type):
            continue
        value = _web_search_native_module._response_item_get(item, key_name)
        if isinstance(value, str) and value and value not in keys:
            keys.append(value)
    return keys

def _mark_stream_output_item_identity_seen(item: Any, seen_item_ids: set[str]) -> None:
    for item_id in _stream_output_item_identity_keys(item):
        seen_item_ids.add(item_id)

def _pending_tool_item_key_for_item(
    pending_tool_items: dict[str, tuple[int, dict[str, Any]]],
    item: Any,
) -> Optional[str]:
    for item_id in _stream_output_item_identity_keys(item):
        if item_id in pending_tool_items:
            return item_id
    item_call_id = _web_search_native_module._response_item_get(item, "call_id")
    if isinstance(item_call_id, str) and item_call_id:
        for pending_key, (_index, pending_item) in pending_tool_items.items():
            pending_call_id = _web_search_native_module._response_item_get(
                pending_item,
                "call_id",
            )
            if pending_call_id == item_call_id:
                return pending_key
    return None

def _pop_pending_tool_item_for_item(
    pending_tool_items: dict[str, tuple[int, dict[str, Any]]],
    item: Any,
) -> Optional[tuple[int, dict[str, Any]]]:
    pending_key = _pending_tool_item_key_for_item(pending_tool_items, item)
    if pending_key is None:
        return None
    return pending_tool_items.pop(pending_key, None)

def _remember_stream_output_item_ids(
    chunk: Any,
    seen_item_ids: set[str],
    pending_tool_items: Optional[dict[str, tuple[int, dict[str, Any]]]] = None,
    completed_output_items: Optional[dict[int, dict[str, Any]]] = None,
) -> None:
    dumped = _stream_chunk_dump(chunk)
    chunk_type = _stream_chunk_type(dumped)
    if chunk_type not in {"response.output_item.added", "response.output_item.done"}:
        return
    item = dumped.get("item")
    item_id = _stream_output_item_key(item)
    item_type = _web_search_native_module._response_item_get(item, "type")
    if item_type == "web_search_call":
        json_item = _jsonable(item)
        if not isinstance(json_item, dict):
            return
        sanitized_item = _web_search_native_module._sanitize_web_search_call_item(json_item)
        if sanitized_item is None:
            return
        item = sanitized_item
        item_id = _stream_output_item_key(item)
    output_index = dumped.get("output_index")
    if not isinstance(output_index, int):
        output_index = len(completed_output_items or {})

    if (
        chunk_type == "response.output_item.added"
        and pending_tool_items is not None
        and _stream_output_item_is_tool_call(item_type)
        and item_id
    ):
        json_item = _jsonable(item)
        if isinstance(json_item, dict):
            pending_tool_items[item_id] = (output_index, json_item)
        return

    if chunk_type != "response.output_item.done":
        return

    if item_id:
        _mark_stream_output_item_identity_seen(item, seen_item_ids)
        if pending_tool_items is not None:
            _pop_pending_tool_item_for_item(pending_tool_items, item)
    if completed_output_items is not None:
        json_item = _jsonable(item)
        if isinstance(json_item, dict) and not _historical_note_module.is_note_item(
            json_item
        ):
            completed_output_items[output_index] = json_item

def _remember_completed_response_output_items(
    chunk: Any,
    completed_output_items: dict[int, dict[str, Any]],
    pending_tool_items: Optional[dict[str, tuple[int, dict[str, Any]]]] = None,
    seen_item_ids: Optional[set[str]] = None,
) -> None:
    for output_index, item in _completed_response_output_items(chunk):
        json_item = _jsonable(item)
        if not isinstance(json_item, dict):
            continue
        if _historical_note_module.is_note_item(json_item):
            continue
        item_type = _web_search_native_module._response_item_get(
            json_item,
            "type",
        )
        if item_type == "web_search_call":
            sanitized_item = _web_search_native_module._sanitize_web_search_call_item(
                json_item,
            )
            if sanitized_item is None:
                continue
            json_item = sanitized_item
        completed_output_items[output_index] = json_item
        item_id = _stream_output_item_key(json_item)
        if item_id:
            if seen_item_ids is not None:
                _mark_stream_output_item_identity_seen(json_item, seen_item_ids)
            if pending_tool_items is not None:
                _pop_pending_tool_item_for_item(pending_tool_items, json_item)

def _completed_response_output_items(chunk: Any) -> list[tuple[int, Any]]:
    if not _responses_stream_chunk_is_completed(chunk):
        return []
    dumped = _stream_chunk_completed_dump(chunk)
    response = dumped.get("response")
    if not isinstance(response, dict):
        return []
    output = response.get("output")
    if not isinstance(output, list):
        return []
    return list(enumerate(output))

def _json_stream_event(event: dict[str, Any]) -> _JSONStreamEvent:
    return _JSONStreamEvent(event)

def _sse_comment_event(text: str) -> str:
    safe = str(text).replace("\r", " ").replace("\n", " ")
    return f": {safe}\n\n"

def _synthesized_missing_completed_tool_events(
    chunk: Any,
    seen_item_ids: set[str],
    pending_tool_items: Optional[dict[str, tuple[int, dict[str, Any]]]] = None,
) -> list[_JSONStreamEvent]:
    dumped = _stream_chunk_dump(chunk)
    model = dumped.get("model")
    events: list[_JSONStreamEvent] = []
    for output_index, item in _completed_response_output_items(chunk):
        item_type = _web_search_native_module._response_item_get(item, "type")
        if not _stream_output_item_is_tool_call(item_type):
            continue
        if any(identity_key in seen_item_ids for identity_key in _stream_output_item_identity_keys(item)):
            continue

        done_item = _jsonable(item)
        if not isinstance(done_item, dict):
            continue
        if done_item.get("type") == "web_search_call":
            sanitized_item = _web_search_native_module._sanitize_web_search_call_item(done_item)
            if sanitized_item is None:
                continue
            done_item = sanitized_item
        added_item = done_item.copy()
        if added_item.get("status") == "completed":
            added_item["status"] = "in_progress"

        added_event: dict[str, Any] = {
            "type": "response.output_item.added",
            "output_index": output_index,
            "item": added_item,
        }
        done_event: dict[str, Any] = {
            "type": "response.output_item.done",
            "output_index": output_index,
            "item": done_item,
        }
        if model is not None:
            done_event["model"] = model
        pending_item = (
            _pop_pending_tool_item_for_item(pending_tool_items, item)
            if pending_tool_items is not None
            else None
        )
        if pending_item is not None:
            _pending_output_index, pending_done_item = pending_item
            if (
                not isinstance(done_item.get("id"), str)
                and isinstance(pending_done_item.get("id"), str)
            ):
                done_item["id"] = pending_done_item["id"]
            events.append(_json_stream_event(done_event))
        else:
            if model is not None:
                added_event["model"] = model
            events.extend([_json_stream_event(added_event), _json_stream_event(done_event)])
        _mark_stream_output_item_identity_seen(done_item, seen_item_ids)
    return events

def _synthesized_pending_tool_completion_events(
    pending_tool_items: dict[str, tuple[int, dict[str, Any]]],
    completed_output_items: dict[int, dict[str, Any]],
    created_response: Optional[dict[str, Any]],
    model: Optional[str],
) -> list[_JSONStreamEvent]:
    if not pending_tool_items:
        return []

    events: list[_JSONStreamEvent] = []
    for item_id, (output_index, item) in sorted(
        pending_tool_items.items(),
        key=lambda entry: entry[1][0],
    ):
        done_item = copy.deepcopy(item)
        done_item["status"] = "completed"
        if done_item.get("type") == "web_search_call":
            sanitized_item = _web_search_native_module._sanitize_web_search_call_item(done_item)
            if sanitized_item is None:
                continue
            done_item = sanitized_item
        done_event: dict[str, Any] = {
            "type": "response.output_item.done",
            "output_index": output_index,
            "item": done_item,
        }
        if model:
            done_event["model"] = model
        events.append(_json_stream_event(done_event))
        completed_output_items[output_index] = done_item

    response = copy.deepcopy(created_response) if isinstance(created_response, dict) else {}
    response.setdefault("id", "resp_synthesized")
    response.setdefault("object", "response")
    response["status"] = "completed"
    response["output"] = [
        item for _, item in sorted(completed_output_items.items(), key=lambda entry: entry[0])
    ]
    response = _web_search_native_module._sanitize_response_web_search_call_items(response)
    completed_event: dict[str, Any] = {
        "type": "response.completed",
        "response": response,
    }
    if model:
        completed_event["model"] = model
    events.append(_json_stream_event(completed_event))
    pending_tool_items.clear()
    return events

def _synthesized_completed_response_event(
    completed_output_items: dict[int, dict[str, Any]],
    created_response: Optional[dict[str, Any]],
    model: Optional[str],
    *,
    fallback_text: Optional[str] = None,
    fallback_phase: Optional[str] = None,
    end_turn: Optional[bool] = None,
    terminal: Any = None,
) -> Optional[_JSONStreamEvent]:
    text = fallback_text if isinstance(fallback_text, str) else ""
    if not completed_output_items and not _responses_output_module._text_has_visible_content(text):
        return None
    response = copy.deepcopy(created_response) if isinstance(created_response, dict) else {}
    response.setdefault("id", "resp_synthesized")
    response.setdefault("object", "response")
    if completed_output_items:
        response["output"] = [
            item for _, item in sorted(completed_output_items.items(), key=lambda entry: entry[0])
        ]
    else:
        response["output"] = [
            {
                "id": f"msg_synthesized_{os.getpid()}_{time.time_ns()}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                **({"phase": fallback_phase} if fallback_phase else {}),
                "content": [
                    {
                        "type": "output_text",
                        "text": text,
                        "annotations": [],
                    }
                ],
            }
        ]
        response["output_text"] = text
    response["status"] = "completed"
    if end_turn is not None:
        response["end_turn"] = end_turn
    terminal_dump = _stream_chunk_dump(terminal) if terminal is not None else {}
    terminal_response = terminal_dump.get("response")
    usage = terminal_response.get("usage") if isinstance(terminal_response, dict) else None
    if isinstance(usage, dict):
        response["usage"] = copy.deepcopy(usage)
    _image_generation_module._normalize_image_generation_result_status(response)
    response = _web_search_native_module._sanitize_response_web_search_call_items(response)
    completed_event: dict[str, Any] = {
        "type": "response.completed",
        "response": response,
    }
    if model:
        completed_event["model"] = model
    return _json_stream_event(completed_event)


def _stream_chunk_text_fragment(chunk: Any) -> tuple[str, bool]:
    dumped = _stream_chunk_dump(chunk)
    chunk_type = _stream_chunk_type(dumped)
    if chunk_type == "response.output_text.delta":
        delta = dumped.get("delta")
        return (delta, False) if isinstance(delta, str) else ("", False)
    if chunk_type == "response.output_text.done":
        text = dumped.get("text")
        return (text, True) if isinstance(text, str) else ("", True)
    return "", False

_SYNTHETIC_TIMEOUT_NOTICE_ID = "chatcmpl-timeout-guard"
_SYNTHETIC_TIMEOUT_NOTICE_MARKERS = ("**Request exceeded ", " limit**")
_SYNTHETIC_TIMEOUT_NOTICE_TOOL_MARKERS = (
    "Recommended tools:",
    "opencode, Claude Code, and Codex",
)

def _synthetic_timeout_notice_id(value: Any) -> bool:
    """Whether a response id names a relay's synthetic timeout guard.

    A relay answers an over-long turn with an ordinary completion whose id is
    ``chatcmpl-timeout-guard``; LiteLLM re-encodes that id into the
    ``resp_<base64>`` Responses id, so both spellings have to be read.
    """

    if not isinstance(value, str) or not value:
        return False
    if value.endswith(_SYNTHETIC_TIMEOUT_NOTICE_ID):
        return True
    if not value.startswith("resp_"):
        return False
    encoded = value[5:]
    try:
        decoded = base64.b64decode(
            encoded + "=" * (-len(encoded) % 4)
        ).decode("utf-8", "replace")
    except Exception:
        return False
    return _SYNTHETIC_TIMEOUT_NOTICE_ID in decoded

def _synthetic_timeout_notice_text(text: Any) -> bool:
    """Whether this text is the notice, not an answer that quotes it.

    The guard's whole message opens with its own request tag and states the
    limit; a real answer may mention the same words, so only a fragment that
    starts at the tag counts.
    """

    if not isinstance(text, str):
        return False
    stripped = text.lstrip()
    if not stripped.startswith("[req_"):
        return False
    if not all(marker in stripped for marker in _SYNTHETIC_TIMEOUT_NOTICE_MARKERS):
        return False
    return any(marker in stripped for marker in _SYNTHETIC_TIMEOUT_NOTICE_TOOL_MARKERS)

def _stream_chunk_synthetic_timeout_notice(chunk: Any) -> bool:
    dumped = _stream_chunk_dump(chunk)
    if not isinstance(dumped, dict):
        return False
    response = dumped.get("response")
    for value in (
        dumped.get("id"),
        response.get("id") if isinstance(response, dict) else None,
    ):
        if _synthetic_timeout_notice_id(value):
            return True
    for choice in dumped.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        for key in ("delta", "message"):
            part = choice.get(key)
            if isinstance(part, dict) and _synthetic_timeout_notice_text(
                part.get("content")
            ):
                return True
    for key in ("delta", "text", "output_text"):
        if _synthetic_timeout_notice_text(dumped.get(key)):
            return True
    return False

def _synthetic_timeout_notice_exception(chunk: Any, request_data: Any) -> Exception:
    from litellm.exceptions import APIError

    dumped = _stream_chunk_dump(chunk)
    upstream_id = dumped.get("id") if isinstance(dumped, dict) else None
    exception = APIError(
        status_code=502,
        message=(
            "upstream returned a synthetic timeout notice instead of an answer"
            + (
                f" ({upstream_id})"
                if isinstance(upstream_id, str) and upstream_id
                else ""
            )
        ),
        llm_provider="openai",
        model=str(dumped.get("model") or "") if isinstance(dumped, dict) else "",
    )
    if isinstance(request_data, dict):
        try:
            _routing_module._apply_current_selected_deployment_to_request(request_data)
            _routing_module._mark_exception_for_deployment_failover(
                exception, request_data
            )
        except Exception:
            pass
    _trace_module._request_route_trace(
        "upstream_synthetic_timeout_notice_rejected",
        request_data,
        upstream_response_id=upstream_id,
        response_id_type=_stream_chunk_type(dumped),
    )
    return exception

def _raise_if_synthetic_timeout_notice(chunk: Any, request_data: Any) -> None:
    if _stream_chunk_synthetic_timeout_notice(chunk):
        raise _synthetic_timeout_notice_exception(chunk, request_data)

# A DeepSeek-V4 chat route must parse its native DSML tool-call markup into
# ``tool_calls``.  flux-code's ``-mod`` variant does not: the closing tags of
# its own dialect arrive as answer text (observed 2026-11-03 on a Codex turn,
# ``</| DSLM | invoke>`` / ``</| DSLM | calls>``), so the client renders a
# call it cannot execute and the turn stops.  These exact tags are the leak's
# signature; the model's documentation of the format is not.
_LEAKED_TOOL_CALL_MARKUP_MARKERS = (
    "</| DSLM | calls>",
    "</| DSLM | invoke>",
)

# A route trained on the Responses wire sometimes returns the request's own
# content array serialized as the answer text (observed 2026-11-03 from
# flux-code's ``-mod`` variant: ``[{"type":"text","text":"..."}]``).  The
# client renders that JSON instead of the answer, so the bridge unwraps it.
_CONTENT_ARRAY_TEXT_PREFIX = '[{"type":"text","text":"'

def _unwrap_content_array_text(text: str) -> str:
    if not isinstance(text, str):
        return text
    bare = text.strip()
    if not bare.startswith(_CONTENT_ARRAY_TEXT_PREFIX):
        return text
    try:
        parts = json.loads(bare)
    except Exception:
        return text
    if not isinstance(parts, list) or not parts:
        return text
    texts: list[str] = []
    for item in parts:
        if not isinstance(item, dict) or item.get("type") != "text":
            return text
        value = item.get("text")
        if not isinstance(value, str):
            return text
        texts.append(value)
    return "\n".join(texts)

def _text_has_leaked_tool_call_markup(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    return any(marker in text for marker in _LEAKED_TOOL_CALL_MARKUP_MARKERS)

def _stream_chunk_leaked_tool_call_markup(chunk: Any) -> bool:
    dumped = _stream_chunk_dump(chunk)
    if not isinstance(dumped, dict):
        return False
    for choice in dumped.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        for key in ("delta", "message"):
            part = choice.get(key)
            if isinstance(part, dict) and _text_has_leaked_tool_call_markup(
                part.get("content")
            ):
                return True
    for key in ("delta", "text", "output_text"):
        if _text_has_leaked_tool_call_markup(dumped.get(key)):
            return True
    return False

def _leaked_tool_call_markup_exception(chunk: Any, request_data: Any) -> Exception:
    from litellm.exceptions import APIError

    dumped = _stream_chunk_dump(chunk)
    exception = APIError(
        status_code=502,
        message=(
            "upstream leaked its native tool-call markup as answer text "
            "instead of a tool call"
        ),
        llm_provider="openai",
        model=str(dumped.get("model") or "") if isinstance(dumped, dict) else "",
    )
    if isinstance(request_data, dict):
        try:
            _routing_module._apply_current_selected_deployment_to_request(request_data)
            _routing_module._mark_exception_for_deployment_failover(
                exception, request_data
            )
        except Exception:
            pass
    _trace_module._request_route_trace(
        "upstream_tool_call_markup_leak_rejected",
        request_data,
        upstream_response_id=(
            dumped.get("id") if isinstance(dumped, dict) else None
        ),
    )
    return exception

def _raise_if_leaked_tool_call_markup(chunk: Any, request_data: Any) -> None:
    if _stream_chunk_leaked_tool_call_markup(chunk):
        raise _leaked_tool_call_markup_exception(chunk, request_data)

def _unclassified_stop_message() -> str:
    """The one sentence for a stop no branch in this module can name.

    Both wire formats return it, because the same stop may reach either client
    and the sentence, not the code, is what decides whether the turn survives.
    Pi matches ``isRetryableAssistantError``'s phrase list against the rendered
    ``<code>: <message>``, and "ended without" is on that list; Codex never
    reads the sentence and retries every code it does not recognise, which is
    why ``upstream_route_failure`` is never given a name of our own invention.
    """

    return (
        "The turn ended before the assistant answered, and the router could "
        "not classify the stop, so the stream ended without a terminal "
        "response event. The route trace for this request records the upstream "
        "status and the exception that ended it."
    )


def _sanitized_failure_wire_pair(exception: Exception) -> tuple[str, str]:
    """The wire type/code pair that agrees with a sentence already decided.

    A sanitized route failure carries the policy of the refusal it was built
    from, and the two clients read different halves of the terminal event: Pi
    the sentence, Codex the code.  The wrapper's own class says nothing about
    the cause, so the pair comes from that policy -- ``invalid_prompt`` is
    Codex's name for a stop no resend changes, and an unrecognised code would
    be retried forever.
    """

    if (
        _routing_module._recovery_policy_for_exception(exception)
        == _routing_module._RECOVERY_POLICY_ERROR
    ):
        return "invalid_request_error", "invalid_prompt"
    return "server_error", "upstream_route_failure"


def _synthesized_failed_response_event(
    request_data: dict,
    exception: Exception,
    *,
    after_visible_output: bool = False,
) -> _JSONStreamEvent:
    """Build the terminal event for a turn that ended without an answer.

    ``after_visible_output`` says the client already rendered part of this
    answer, so neither the fallback nor the recovery poll can be used: replaying
    the turn would duplicate what the reader has already seen.  A cause with its
    own classifier gets the same branch and code either way -- only the sentence
    may mention streaming -- because which way the router answers a stop has
    nothing to do with whether the client happened to render bytes first.  A
    classified stop that fell through to the unclassified branch was reported
    as one the router could not explain, and Pi's retry classifier matches none
    of that sentence, so the turn died with no resend at all.

    ``after_visible_output`` also is not a statement about the router's own
    willingness to wait: the route-recovery poll reaches this builder with the
    exception that ended its window, and that window expiring is what makes the
    stop terminal *here* -- not something the client can be told to sit through
    again.
    """
    if _routing_module._image_generation_tool_exhausted_for_request(request_data):
        _routing_module._mark_image_generation_all_deployments_unsupported(
            exception, request_data
        )
    model = _responses_execution_module._request_model_group(request_data) or request_data.get("model") or "unknown"
    is_structured_compaction = (
        _responses_request_module._request_has_structured_codex_compaction(
            request_data
        )
    )
    if is_structured_compaction:
        _routing_module._mark_real_compaction_failure_capability_unsupported(
            request_data,
            exception,
        )
        status_code = _routing_module._exception_status_code(exception)
        status_suffix = f" (HTTP {status_code})" if status_code is not None else ""
        if _routing_module._is_local_shutdown_exception(exception):
            # The structured compaction request was cut off by this worker's
            # own teardown, not by the route it selected.
            message = (
                "The router was restarting while the context compaction request "
                "was in flight, so it was cut short. Compact again."
            )
            error_type = "server_error"
            error_code = "router_restarting"
        elif _routing_module._is_codex_compaction_capability_unsupported_error(exception):
            message = str(exception) or (
                "The selected upstream route does not support encrypted Responses "
                "compaction. Codex should use its local context-checkpoint summary fallback."
            )
            error_type = "invalid_request_error"
            error_code = "upstream_compaction_unsupported"
        else:
            message = (
                "The upstream model route failed the structured context compaction "
                f"request{status_suffix}."
            )
            error_type = (
                "invalid_request_error"
                if _routing_module._is_terminal_responses_stream_failure_error(exception)
                else "server_error"
            )
            error_code = "upstream_compaction_failure"
    elif isinstance(exception, _historical_note_module.MissingAnswer):
        message = str(exception)
        error_type, error_code = "server_error", "upstream_stream_incomplete"
    elif getattr(exception, "_young_router_progress_loop_exhausted", False):
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = (
            f"{model_group} continued returning progress-only commentary after "
            "the router's recovery checkpoint. The router stopped this turn to "
            "prevent an infinite replay; review the current work and start a "
            "new turn."
        )
        error_type, error_code = "invalid_request_error", "invalid_prompt"
    elif getattr(exception, "_young_router_required_call_unanswered", False):
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        required = getattr(exception, "_young_router_required_call_choice", None)
        target = (
            f"`{required}`"
            if isinstance(required, str) and required and required != "required"
            else "a tool call"
        )
        message = (
            f"{model_group} answered in text without making {target}, which this "
            "turn requires before it can finish. The router continued the step "
            "twice and the route still returned no call, so it stopped the turn "
            "instead of replaying it forever; review the current work and start "
            "a new turn."
        )
        error_type, error_code = "invalid_request_error", "invalid_prompt"
    elif getattr(exception, "_young_router_handoff_summary_unanswered", False):
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = (
            f"{model_group} kept returning a context handoff summary instead of "
            "the user's result after the router continued the turn. The router "
            "stopped this turn to prevent an endless replay; review the current "
            "work and start a new turn."
        )
        error_type, error_code = "invalid_request_error", "invalid_prompt"
    elif getattr(exception, "_young_router_descendant_tool_loop_exhausted", False):
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = (
            f"{model_group} repeated descendant lifecycle tool calls without a "
            "changed result after the router's recovery checkpoint. The router "
            "stopped this turn to prevent an infinite replay; review the child "
            "agent state and start a new turn."
        )
        error_type, error_code = "invalid_request_error", "invalid_prompt"
    elif _routing_module._is_sanitized_upstream_route_failure_error(exception):
        # The sentence was already decided where the turn ended; choosing a new
        # one from this wrapper replaces its cause with the wrapper's own status.
        # Live 2026-11-12: the route-recovery poll's terminal event re-worded a
        # station refusal into "temporary upstream server error", so the reader
        # was told a bare 5xx while the trace still named the station.
        message = str(exception)
        error_type, error_code = _sanitized_failure_wire_pair(exception)
    elif _routing_module._is_image_generation_all_deployments_unsupported_error(
        exception
    ):
        message = _image_generation_module._image_generation_tool_unavailable_message()
        error_type = "invalid_request_error"
        error_code = "image_generation_tool_unavailable"
    elif _routing_module._is_local_shutdown_exception(exception):
        # The failure every restart used to report as `upstream_route_failure`.
        # The route is healthy; this process closed the stream while it was
        # being replaced, so the turn just needs to be sent again.
        # The replacement worker is already listening, so a resend is exactly
        # the right answer -- and it has to be worded in a way the client's
        # retry classifier recognises, or the turn dies on a restart the router
        # recovered from a moment later.  "terminated" is on that list and is
        # also the literal truth here.
        message = (
            "The router was restarting while this turn was streaming, so the "
            "turn was terminated. Send the message again."
        )
        error_type = "server_error"
        error_code = "router_restarting"
    elif _routing_module._is_upstream_relay_capacity_error(exception):
        message = _routing_module._sanitized_upstream_route_failure_message(
            model,
            exception,
            request_data,
        )
        error_type = "server_error"
        error_code = "upstream_relay_capacity"
    elif _routing_module._is_upstream_account_restricted_error(exception):
        # The route answered, and its answer is that the account paying for it
        # is restricted.  Resending the same bytes cannot change that, so the
        # stop names the account and the wire type says it is the configuration
        # that must change: ``server_error`` here is what made the client
        # reconnect five times over a request no route would accept.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = _routing_module._upstream_account_restricted_message(model_group)
        error_type = "invalid_request_error"
        error_code = "upstream_account_restricted"
    elif _routing_module._is_upstream_client_version_rejected_error(exception):
        # The route's own channel client is what is stale; the same bytes meet
        # the same answer, so this stop must not read as a retry tip.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = _routing_module._upstream_client_version_rejected_message(
            model_group
        )
        error_type = "invalid_request_error"
        error_code = "upstream_client_outdated"
    elif _routing_module._is_upstream_model_unpriced_error(exception):
        # The station's price table is the thing that has to change, so this
        # stop names it and never reads as a transport blip worth resending.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = _routing_module._upstream_model_unpriced_message(model_group)
        error_type = "invalid_request_error"
        error_code = "upstream_model_unpriced"
    elif _routing_module._is_upstream_tool_history_rejected_error(exception):
        # The route refused this replay because a tool call and its output no
        # longer pair.  The client can only fix that by starting a new task, so
        # the stop says so and uses a wire type that never invites the same
        # history to be sent again.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = _routing_module._upstream_tool_history_rejected_message(
            model_group
        )
        error_type = "invalid_request_error"
        error_code = "invalid_prompt"
    elif _routing_module._is_thinking_replay_contract_error(exception):
        # A thinking-mode route refused the replay because the reasoning text of
        # earlier turns is not in it any more.  ``reasoning_replay`` answers that
        # on the same route for a history that still carries its thinking in any
        # form; reaching here means there was nothing left to repair, and the
        # same bytes meet the same refusal.  Reading it as an unclassified stop
        # told the reader the route "produced no answer" and invited a resend of
        # exactly that history, so the turn looped on a refusal it could never
        # clear.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = _routing_module._upstream_thinking_replay_rejected_message(
            model_group
        )
        # Same pair as the deterministic siblings: a wire type that stops the
        # client and the Codex code for "no resend changes this".
        error_type = "invalid_request_error"
        error_code = "invalid_prompt"
    elif _routing_module._is_encrypted_replay_refused_error(exception):
        # Every candidate said it cannot read the signed history.  The items are
        # bound to the organization that minted them, so the reader's action is
        # a new task -- but the stop still names the cause instead of falling
        # through to the unclassified sentence, which is what the station's raw
        # envelope used to become.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = _routing_module._upstream_encrypted_replay_refused_message(
            model_group
        )
        # ``server_error`` keeps a retry possible: the same history is readable
        # on the route whose account minted it, and the session's affinity now
        # steers a resend there.  ``invalid_prompt`` would end the conversation
        # on a history the client can still get answered.
        error_type = "server_error"
        error_code = "encrypted_replay_unreadable"
    elif _routing_module._is_upstream_request_field_rejected_error(exception):
        # The route refused the *fields* this proxy sent, not the conversation:
        # an ``extra_body`` container, a ``litellm_params`` container, or one of
        # this proxy's own markers reached a payload validator.  Live session
        # 2026-11-01: an Anthropic route answered HTTP 400 ``extra_body: extra
        # inputs are not permitted`` and the reader was told the router could
        # not classify the stop, because nothing here owned that answer.  No
        # resend meets a different validator, and no codex/Pi retry phrase may
        # be attached, so the stop names the defect and stops.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = _routing_module._upstream_request_field_rejected_message(
            model_group
        )
        # ``invalid_request_error`` is the wire type that stops a client from
        # reconnecting over a body it would send again unchanged, and
        # ``invalid_prompt`` is the Codex code for "no resend changes this" --
        # every unrecognised code is retryable there, so an invented one would
        # loop the same refused payload.  The two sibling branches for a
        # deterministic refusal (body size, tool history) use the same pair.
        error_type = "invalid_request_error"
        error_code = "invalid_prompt"
    elif _routing_module._is_terminal_prompt_or_policy_error(exception):
        # A route refused the prompt itself under its own content policy.  The
        # trace has named this cause for sessions (``terminal-prompt-or-policy``)
        # and the chat-completions wire already gave it a code, but this
        # Responses branch did not exist: the stop fell through to the
        # unclassified sentence, so the client was told the router could not
        # classify a refusal whose own words say what it was.  Nothing a resend
        # changes reaches a different answer, so the wire type is the one that
        # stops the client and the sentence says what to change.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = (
            f"{model_group} refused this prompt under the route's own content "
            "policy, and no candidate route would accept it. Change the prompt "
            "or start a new task; the same text meets the same refusal."
        )
        # ``invalid_prompt`` is Codex's own name for a refusal no resend can
        # clear, and it is deliberately not one of Pi's retry phrases.
        error_type = "invalid_request_error"
        error_code = "invalid_prompt"
    elif _routing_module._is_upstream_model_not_found_error(exception):
        # The route answered 404 for the model it was asked to serve.  That is a
        # configuration change, not a transport hiccup, so it may not read as an
        # unclassified stop: the reader is told which model no route serves.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = (
            f"No candidate route serves {model_group} any more (the upstream "
            "answered that the model does not exist). Disable the stale "
            "provider route or choose another model; sending this turn again "
            "meets the same answer."
        )
        error_type = "invalid_request_error"
        error_code = "invalid_prompt"
    elif _routing_module._is_upstream_deployment_failover_error(exception):
        message = _routing_module._sanitized_upstream_route_failure_message(
            model,
            exception,
            request_data,
        )
        error_type = "server_error"
        error_code = "insufficient_quota"
    elif _routing_module._is_context_size_error(exception):
        # The conversation itself is what the upstream refused, not the route:
        # every candidate route would refuse the same bytes, so a generic
        # "route failed / retry later" sentence sends the user into a retry
        # loop the client keeps re-running.  Naming the limit is the one thing
        # the reader can act on, and ``invalid_request_error`` is what stops a
        # client from treating it as a transport hiccup worth reconnecting.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = (
            f"The upstream rejected this conversation as longer than "
            f"{model_group}'s context window on every candidate route. Compact "
            "or start a new task so the history sent upstream is smaller."
        )
        error_type = "invalid_request_error"
        # Codex classifies a `response.failed` by exact `error.code` and treats
        # every unrecognised one as retryable, so the codes on this wire are its
        # vocabulary, not ours: an unrepresentable refusal here is a turn the
        # client reconnects over.  The sentence still names our cause.
        error_code = "context_length_exceeded"
    elif _routing_module._is_upstream_incomplete_terminal_error(exception):
        # The route did not fall silent: it *ended* the turn with its own
        # terminal event and no error -- a Responses stream that reports the
        # response incomplete (or cancelled) before ``response.completed``.
        # The generic sentence this shape used to reach said the route
        # "stopped answering while this turn was streaming", which is not what
        # happened: the upstream answered with an outcome, and the reader is
        # owed that outcome plus the one action that continues the turn.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = (
            f"{model_group} ended this turn with an incomplete response of its "
            "own, so the stream ended without a terminal response event. Send "
            "the message again and it will continue on a working route."
        )
        error_type = "server_error"
        error_code = "upstream_stream_incomplete"
    elif _routing_module._is_route_cut_stream_error(exception):
        # The upstream started this answer and then closed the body before its
        # own framing finished.  The turn is over -- the bytes the client
        # already read cannot be replayed -- but the cause is knowable and it
        # belongs to the route, so the sentence names it instead of falling
        # through to the unclassified-stop branch.  That branch used to be the
        # answer here, which told the reader nothing while the same route was
        # reselected for the next request.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = (
            f"{model_group} closed the response before finishing it, so the "
            "stream ended without a terminal response event. Send the message "
            "again; the router will retry it on a route that can finish."
        )
        error_type = "server_error"
        error_code = "upstream_stream_truncated"
    elif _routing_module._is_local_stream_timeout_error(exception):
        # This worker's stall watchdog gave up on a route that had gone quiet.
        # ``after_visible_output`` is deliberately absent from this test: the
        # watchdog fires both while an answer streams and when the route never
        # produced a first event, and the recovery poll arrives here with the
        # same verdict once its window expired against a silent route.  Gating
        # on visible output left the second case -- the common one, since a
        # route that answers nothing is what the start watchdog exists for --
        # falling through to the unclassified branch, which said the router
        # could not classify a stop whose trace recorded ``stream_start_timeout``
        # exactly.  Pi matches its retry phrases against that sentence, matched
        # none, and ended a turn a resend would have served: observed as a live
        # 390s turn that died on a silent route.
        #
        # So the stop is named with its own code either way.  Both sentences
        # carry "ended without", one of the client's retry phrases, because the
        # router's wait being over says nothing about the client's next request:
        # that one is a fresh attempt whose cooled route is no longer first.
        #
        # The recovery poll does stop here rather than replaying the same silent
        # route (see ``_route_recovery_poll_keep_going``); only the sentence the
        # client reads is unaffected by that decision.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        if _routing_module._is_local_stream_start_timeout_error(exception):
            message = (
                f"{model_group} produced no response in time, so the stream "
                "ended without a terminal response event. Send the message "
                "again and it will continue on a working route."
            )
            error_code = "upstream_stream_start_timeout"
        else:
            message = (
                f"{model_group} stopped sending this response, so the stream "
                "ended without a terminal response event. Send the message "
                "again and it will continue on a working route."
            )
            error_code = "upstream_stream_idle_timeout"
        error_type = "server_error"
    elif _routing_module._request_body_size_rejected(request_data):
        # Every candidate route refused these bytes.  The rejection is the
        # request's own size, not a route outage, so the client is told what to
        # change instead of being invited to retry an identical body.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = (
            f"The upstream rejected this request body as too large for "
            f"{model_group} on every candidate route. Start a new task so the "
            "conversation sent upstream is smaller than the upstream limit."
        )
        error_type = "invalid_request_error"
        error_code = "invalid_prompt"
    elif _routing_module._is_unreadable_audio_input_error(exception):
        message = _audio_input_module.UNREADABLE_MESSAGE
        error_type, error_code = "invalid_request_error", "invalid_prompt"
    elif _routing_module._is_audio_input_unsupported_error(exception, request_data):
        message = _audio_input_module.REFUSAL_MESSAGE
        error_type, error_code = "invalid_request_error", "invalid_prompt"
    elif _routing_module._is_upstream_request_shape_rejected_error(exception):
        # The route refused the body this router (or litellm) built, and every
        # candidate route answered the same way.  Neither sentence this stop used
        # to reach was true: it was not an unclassified stop, and it was not the
        # conversation the route rejected.  A resend rebuilds the identical
        # body, so the wire type is the one that stops the client.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        if _responses_request_module._request_is_codex_compaction(request_data):
            message = f"No route for {model_group} completed the context checkpoint. The last upstream rejected the request."
        else:
            message = (
                f"{model_group} rejected the request body this router sent, on every "
                "candidate route: the route answered a request-shape refusal rather "
                "than anything about the conversation. Sending the same turn again "
                "meets the same refusal; choose another route for this model."
            )
        error_type = "invalid_request_error"
        error_code = "invalid_prompt"
    elif (
        _routing_module._is_upstream_channel_refused_error(exception)
        or _routing_module._is_upstream_model_unavailable_error(exception)
    ):
        # Retain the station's own diagnosis in the client-facing error.
        message = _routing_module._sanitized_upstream_route_failure_message(
            model,
            exception,
            request_data,
        )
        error_type = "server_error"
        error_code = "upstream_route_failure"
    elif (
        _routing_module._is_route_recovery_poll_error(exception)
        # This worker's own stall watchdog already names its cause and keeps its
        # own terminal code; reporting its verdict as an upstream drop would
        # invent a connection failure that never happened.
        and not _routing_module._is_local_stream_timeout_error(exception)
    ):
        # The route failed with a policy the router calls retryable, so the
        # cause is known even when nothing was rendered yet.
        #
        # ``after_visible_output`` used to gate this branch as well, which made
        # every such stop before the first byte -- a cooled-down pool, a route
        # that answered 5xx, a dropped connection the recovery poll finished its
        # window on -- read as the unclassified stop below.  The trace recorded
        # ``upstream-network-connectivity`` while the client was told nothing
        # could explain the stop, so Pi's classifier matched nothing and the
        # turn ended.  The sentence now always names the cause; only its second
        # clause differs, because "while the answer was streaming" is false when
        # nothing had streamed.
        #
        # The wording carries a client contract, not just a prose choice.  Pi
        # classifies a failed turn with ``isRetryableAssistantError`` in
        # ``@earendil-works/pi-ai/utils/retry.js``, which regex-matches the
        # rendered ``<code>: <message>`` against a phrase list. A sentence that
        # matches nothing ends the turn with no retry at all -- which is exactly
        # what ``upstream_route_failure`` + "could not classify the stop" did to
        # a live session. "stream ended without" is in that list and is also the
        # literal truth here, so naming the truncation this way is what lets the
        # client resend automatically instead of dropping the turn.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        if _routing_module._is_network_recovery_exception(exception):
            if after_visible_output:
                message = (
                    f"{model_group} closed this connection while the answer was "
                    "streaming, so the stream ended without a terminal response "
                    "event. Send the message again and it will continue on a "
                    "working route."
                )
            else:
                message = (
                    f"{model_group} closed the connection before this turn could "
                    "answer, so the stream ended without a terminal response "
                    "event. Send the message again and it will continue on a "
                    "working route."
                )
            error_code = "upstream_connection_dropped"
        else:
            if after_visible_output:
                message = (
                    f"{model_group} stopped answering while this turn was "
                    "streaming, so the stream ended without a terminal response "
                    "event. Send the message again and it will continue on a "
                    "working route."
                )
            else:
                message = (
                    f"{model_group} produced no answer for this turn, so the "
                    "stream ended without a terminal response event. Send the "
                    "message again and it will continue on a working route."
                )
            error_code = "upstream_stream_interrupted"
        error_type = "server_error"
    elif _routing_module._stop_cause_is_named(exception):
        # The router's own trace names this cause, but no branch above owns it.
        # Reaching here means the recovery policy already called it terminal --
        # that decision is what routes a transient cause to the poll branch --
        # so the honest sentence is a refusal, and it may not claim the router
        # could not classify a stop its trace just classified.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        message = (
            f"{model_group} refused this request on every candidate route, and "
            "the route trace for this request names the refusal. No resend "
            "changes that answer; change the route or the request before "
            "sending it again."
        )
        error_type = "invalid_request_error"
        error_code = "invalid_prompt"
    else:
        # Nothing here can name the stop, so the sentence says exactly that.
        # The generic "the route failed before an answer was available" wording
        # this branch used to carry is banned repo-wide
        # (tests/test_proxy_module_integrity.py), and the sentence may not claim
        # a cause it does not have.
        #
        # It may not end the turn either.  An unknown cause is not the same fact
        # as a refusal no resend can clear, and only Codex reads the code: every
        # code it does not recognise is retried there, while Pi reads the
        # sentence, and a sentence it matches nothing in ends the turn.  So the
        # same stop survived on one client and killed a live gpt-6.1-sol turn on
        # the other.  The truncation clause below is the literal truth (this
        # attempt produced no terminal response event) and puts the stop on the
        # retry list of both clients, which is where a stop nobody can explain
        # belongs: bounded by each client's own budget, never by a sentence that
        # reads as final.
        message = _unclassified_stop_message()
        error_type = "server_error"
        error_code = "upstream_route_failure"
    response = {
        "id": f"resp_failed_{os.getpid()}_{time.time_ns()}",
        "object": "response",
        "created_at": int(time.time()),
        "model": model,
        "status": "failed",
        "output": [],
        "error": {
            "type": error_type,
            "code": error_code,
            "message": message,
        },
    }
    event: dict[str, Any] = {
        "type": "response.failed",
        "response": response,
    }
    if isinstance(model, str):
        event["model"] = model
    terminal_event = _json_stream_event(event)
    try:
        terminal_event._young_router_terminal_failure = True  # type: ignore[attr-defined]
    except Exception:
        pass
    _register_terminal_turn_failure(request_data, exception)
    return terminal_event


def _progress_loop_exhausted_exception() -> RuntimeError:
    exception = RuntimeError(
        "progress-only response after the Codex recovery checkpoint"
    )
    exception._young_router_progress_loop_exhausted = True  # type: ignore[attr-defined]
    return exception


#: How many router continuations one required tool call may cost before the
#: turn is stated as unanswered.  The progress checkpoint reaches the model on
#: the second sample, so this lets it act on that checkpoint once before the
#: replay is stopped.
_REQUIRED_CALL_CONTINUATION_LIMIT = 2


def _required_call_unanswered_exception(choice: Optional[str]) -> RuntimeError:
    target = (
        f"`{choice}`"
        if isinstance(choice, str) and choice and choice != "required"
        else "a tool call"
    )
    exception = RuntimeError(
        f"answered without making {target} after the router continued the turn"
    )
    exception._young_router_required_call_unanswered = True  # type: ignore[attr-defined]
    exception._young_router_required_call_choice = choice  # type: ignore[attr-defined]
    return exception


#: How many consecutive handoff summaries the router keeps open before it
#: states the step as unanswered.  One continuation lets the model act on the
#: developer checkpoint; a second handoff after it means the route is stuck.
_HANDOFF_SUMMARY_CONTINUATION_LIMIT = 1


def _handoff_summary_unanswered_exception() -> RuntimeError:
    exception = RuntimeError(
        "context handoff summary returned as the answer after the router continued the turn"
    )
    exception._young_router_handoff_summary_unanswered = True  # type: ignore[attr-defined]
    return exception


def _descendant_tool_loop_exhausted_exception() -> RuntimeError:
    exception = RuntimeError(
        "descendant lifecycle tool calls made no progress after the recovery checkpoint"
    )
    exception._young_router_descendant_tool_loop_exhausted = True  # type: ignore[attr-defined]
    return exception


def _register_terminal_turn_failure(
    request_data: dict,
    exception: BaseException,
) -> None:
    """State on the turn that a terminal frame this proxy built is its ending.

    The upstream call underneath such a frame closes normally -- for the
    Responses wire because the ``response.failed`` event *is* the end of a
    well-formed stream, and on Chat/Messages because the synthesized error is
    the last frame the body carries.  LiteLLM's success callback is what reads
    that close, so without this the turn is logged as a delivered answer and
    the cooldown it just earned is cleared.

    The request dict alone is not enough: LiteLLM hands the logging callback a
    different copy of the request, so live 2026-11-19 09:18 the gateway still
    recorded a success and cleared the cooldown 0.4 s after the failure.  The
    verdict therefore also goes to the shared registry, keyed by the turn's own
    request identifiers.
    """

    if isinstance(request_data, dict):
        # Both keys, because the callback reads the exception off whichever copy
        # reaches it: the marker for this proxy's own paths, ``exception`` for
        # the record builder.
        try:
            request_data[_TERMINAL_FAILURE_REQUEST_KEY] = exception
            request_data.setdefault("exception", exception)
        except Exception:
            pass
    _routing_module._mark_terminal_failure_for_request(request_data, exception)


def _synthesized_native_stream_error_chunk(
    request_data: dict,
    exception: Exception,
    *,
    incomplete_continuation: bool = False,
) -> Any:
    """Return a terminal error in the client's native streaming format.

    The message and code come from the same classifiers the Responses event
    uses.  A hardcoded "upstream_route_failure" told a Chat Completions client
    nothing about which of the very different causes it was looking at, so an
    idle timeout, a relay channel outage, and a restart all arrived as the same
    unexplained stop at whatever text had already streamed.
    """

    model = (
        _responses_execution_module._request_model_group(request_data)
        or request_data.get("model")
    )
    error_code = _native_stream_error_code(exception, request_data)
    message = _native_stream_error_message(model, exception, request_data)
    if incomplete_continuation:
        message = f"The answer is incomplete. {message}"
    # A refusal the client can act on is not a server failure.  Labelling a
    # context-window refusal ``server_error`` is what made a client reconnect
    # and resend the same oversized history; the wire type is what stops it.
    error_type = (
        "invalid_request_error"
        if error_code
        in {
            "context_length_exceeded",
            "invalid_prompt",
            "image_generation_tool_unavailable",
            "upstream_account_restricted",
            "upstream_client_outdated",
            "upstream_model_unpriced",
        }
        else "server_error"
    )
    if _request_is_anthropic_messages_stream(request_data):
        payload = {
            "type": "error",
            "error": {
                "type": "invalid_request_error"
                if error_type == "invalid_request_error"
                else "api_error",
                "message": message,
            },
        }
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        _register_terminal_turn_failure(request_data, exception)
        return f"event: error\ndata: {encoded}\n\n".encode("utf-8")
    # A Chat event is written by LiteLLM's SSE generator as ``f"data: {chunk}"``,
    # so a plain dict reaches the client as its Python repr (``data: {'error':
    # ...}``) -- not JSON, which every Chat client refuses to parse (Cherry
    # Studio reports it as ``Invalid JSON data``).  ``_JSONStreamEvent``
    # stringifies as JSON, the same way this repo's Responses events do.
    _register_terminal_turn_failure(request_data, exception)
    return _json_stream_event(
        {
            "error": {
                "type": error_type,
                "code": error_code,
                "message": message,
            }
        }
    )

def _native_stream_error_code(
    exception: Exception,
    request_data: Optional[dict] = None,
) -> str:
    if _routing_module._is_sanitized_upstream_route_failure_error(exception):
        # The sentence is the one the router decided on; the code has to agree
        # with it.  A wrapper's own class says nothing about the cause, and a
        # transient sentence carrying a terminal code (or the reverse) makes the
        # two clients disagree about the same stop.
        return _sanitized_failure_wire_pair(exception)[1]
    if _routing_module._is_local_shutdown_exception(exception):
        return "router_restarting"
    if _routing_module._is_unreadable_audio_input_error(exception):
        return "invalid_prompt"
    if _routing_module._is_audio_input_unsupported_error(exception, request_data):
        return "invalid_prompt"
    if _routing_module._is_context_size_error(exception):
        # Codex keys its retry decision on `error.code`; these are its names.
        return "context_length_exceeded"
    if _routing_module._is_terminal_prompt_or_policy_error(exception):
        # ``invalid_prompt`` is Codex's own name for a refusal no resend
        # changes.  ``upstream_prompt_rejected`` was this router's own spelling,
        # and Codex treats every code it does not recognise as retryable, so a
        # content-policy refusal was resent until the client's budget ran out.
        return "invalid_prompt"
    if _routing_module._is_image_generation_all_deployments_unsupported_error(
        exception
    ):
        return "image_generation_tool_unavailable"
    if _routing_module._is_upstream_relay_capacity_error(exception):
        return "upstream_relay_capacity"
    if _routing_module._is_upstream_account_restricted_error(exception):
        return "upstream_account_restricted"
    if _routing_module._is_upstream_client_version_rejected_error(exception):
        # A code of its own: the route's channel client is stale, which is a
        # configuration change, not a transport hiccup worth reconnecting for.
        return "upstream_client_outdated"
    if _routing_module._is_upstream_model_unpriced_error(exception):
        # A code of its own, for the same reason: the station's missing price
        # entry is a configuration change, not a transport hiccup.
        return "upstream_model_unpriced"
    if _routing_module._is_thinking_replay_contract_error(exception):
        # The replayed thinking is gone from this history and no resend adds it
        # back, so the client must not reconnect over the same body.
        return "invalid_prompt"
    if _routing_module._is_encrypted_replay_refused_error(exception):
        # A resend can be answered by the route that minted the signed items, so
        # this stop is retryable; it still gets a code of its own so the trace
        # and the client say what the route could not read.
        return "encrypted_replay_unreadable"
    if _routing_module._is_upstream_tool_history_rejected_error(exception):
        return "invalid_prompt"
    if _routing_module._is_upstream_request_field_rejected_error(exception):
        # ``invalid_prompt`` is the Codex code for a refusal no resend changes;
        # a code of this router's own invention would be retried there forever.
        return "invalid_prompt"
    if _routing_module._is_upstream_request_shape_rejected_error(exception):
        # The same reading as the request-field branch: the body this side built
        # is what was refused, and ``invalid_prompt`` is the Codex code that
        # stops a client resending it.
        return "invalid_prompt"
    if _routing_module._is_upstream_model_not_found_error(exception):
        # A route that 404s the model is a configuration change: ``invalid_prompt``
        # is what stops Codex resending a turn no candidate can serve, and a code
        # of our own would be retried there until the budget ran out.
        return "invalid_prompt"
    if _routing_module._is_upstream_deployment_failover_error(exception):
        return "insufficient_quota"
    # The router's own timeout predicate answers for both reasons, so the
    # narrower start timeout is read first.
    if _routing_module._is_local_stream_start_timeout_error(exception):
        return "upstream_stream_start_timeout"
    if _routing_module._is_local_stream_timeout_error(exception):
        return "upstream_stream_idle_timeout"
    if getattr(exception, "stream_incomplete", False):
        return "upstream_stream_incomplete"
    if _routing_module._is_route_cut_stream_error(exception):
        return "upstream_stream_truncated"
    if _routing_module._request_body_size_rejected(request_data):
        # Every candidate route refused these bytes, so ``invalid_prompt`` is
        # the code that stops a client resending the identical body.
        return "invalid_prompt"
    return "upstream_route_failure"

def _native_stream_error_message(
    model: Optional[str],
    exception: Exception,
    request_data: dict,
) -> str:
    if _routing_module._is_sanitized_upstream_route_failure_error(exception):
        # Same contract as the Responses builder: the sentence was decided where
        # the turn ended, and re-deriving one from the wrapper loses its cause.
        original = str(exception).strip()
        if original:
            return original
    if _routing_module._is_unreadable_audio_input_error(exception):
        return _audio_input_module.UNREADABLE_MESSAGE
    if _routing_module._is_audio_input_unsupported_error(exception, request_data):
        return _audio_input_module.REFUSAL_MESSAGE
    if _routing_module._is_upstream_model_unavailable_error(exception):
        return _routing_module._sanitized_upstream_route_failure_message(
            model, exception, request_data
        )
    if _routing_module._is_local_shutdown_exception(exception):
        # Same contract as the Responses branch: the replacement is listening,
        # so the sentence has to read as the transient restart it is.
        return (
            "The router was restarting while this turn was streaming, so the "
            "turn was terminated. Send the message again."
        )
    if _routing_module._is_local_stream_start_timeout_error(exception):
        # The sentence itself has to carry a phrase Pi's retry classifier knows:
        # the Anthropic wire shape below sends only this message (no error
        # code), so a sentence that reads as advice ends the turn there even
        # though the cause is transient and the router already cooled the route.
        return (
            "The upstream model route produced no response in time, so the "
            "stream ended without a terminal response event. Send the message "
            "again or choose another model route."
        )
    if _routing_module._is_local_stream_timeout_error(exception):
        return (
            "The upstream model route stopped sending this response, so the "
            "stream ended without a terminal response event. Send the message "
            "again or choose another model route."
        )
    if _routing_module._is_upstream_channel_refused_error(exception):
        # Same contract as the Responses builder: name the station's channel and
        # keep the retry phrase; the generic transient wording would drop the
        # cause the trace already named.
        return _routing_module._sanitized_upstream_route_failure_message(
            model,
            exception,
            request_data,
        )
    if _routing_module._is_context_size_error(exception):
        # A terminal ``response.failed`` event for a context refusal is read by
        # the client as an ordinary route failure unless this event says
        # otherwise, which is what produced the endless "reconnecting 5/5"
        # loop over a request no retry can ever fit.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return (
            f"The upstream rejected this conversation as longer than "
            f"{model_group}'s context window. Compact or start a new task so "
            "the history sent upstream is smaller."
        )
    if _routing_module._is_upstream_account_restricted_error(exception):
        # Same trap as the context refusal: the refusal belongs to the account
        # behind the route, so a resent turn meets the identical answer. It is
        # stated as the configuration change it needs instead of a retry tip.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return _routing_module._upstream_account_restricted_message(model_group)
    if _routing_module._is_upstream_client_version_rejected_error(exception):
        # The route's bundled client is stale, so the same bytes meet the same
        # refusal: name the route's own problem, never a resend.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return _routing_module._upstream_client_version_rejected_message(model_group)
    if _routing_module._is_upstream_model_unpriced_error(exception):
        # Same reading: the station has no price for this model, so a resend
        # carries the identical request to the identical refusal.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return _routing_module._upstream_model_unpriced_message(model_group)
    if _routing_module._is_thinking_replay_contract_error(exception):
        # Same reading as the Responses branch: the thinking this route needs
        # back is not in the history any more, so a resend carries the same gap.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return _routing_module._upstream_thinking_replay_rejected_message(model_group)
    if _routing_module._is_encrypted_replay_refused_error(exception):
        # Same reading as the Responses branch: no candidate route could read
        # the signed items, and the client has to start a new task.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return _routing_module._upstream_encrypted_replay_refused_message(
            model_group
        )
    if _routing_module._is_upstream_tool_history_rejected_error(exception):
        # The replay cannot be repaired on the client's side by sending it
        # again: the interrupted tool call stays in the history forever.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return _routing_module._upstream_tool_history_rejected_message(model_group)
    if _routing_module._is_terminal_prompt_or_policy_error(exception):
        # The Responses branch states the same refusal for the same reason: the
        # route judged the prompt, and a resend carries the identical prompt.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return (
            f"{model_group} refused this prompt under the route's own content "
            "policy, and no candidate route would accept it. Change the prompt "
            "or start a new task; the same text meets the same refusal."
        )
    if _routing_module._is_upstream_request_shape_rejected_error(exception):
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return (
            f"{model_group} rejected the request body this router sent, on every "
            "candidate route: the route answered a request-shape refusal rather "
            "than anything about the conversation. Sending the same turn again "
            "meets the same refusal; choose another route for this model."
        )
    if _routing_module._is_upstream_model_not_found_error(exception):
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return (
            f"No candidate route serves {model_group} any more (the upstream "
            "answered that the model does not exist). Disable the stale "
            "provider route or choose another model; sending this turn again "
            "meets the same answer."
        )
    if _routing_module._is_image_generation_all_deployments_unsupported_error(
        exception
    ):
        # The wire type says ``invalid_request_error``, and the Anthropic shape
        # below carries no error code at all: this sentence is the only thing
        # that tells the reader the tool itself was refused.
        return _image_generation_module._image_generation_tool_unavailable_message()
    if getattr(exception, "empty_completion", False):
        # The route reported its own end -- nothing was cut -- but it added no
        # answer text, so telling the reader the stream "ended before it
        # reported the response as finished" describes a stop this route never
        # made.  The cause is named instead, and the retry phrase stays for the
        # same reason as below: the next attempt is a different sample.
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return (
            f"{model_group} ended this answer without adding any text. Send the "
            "message again or choose another model route."
        )
    if getattr(exception, "stream_incomplete", False):
        # Keeps the phrase the chat-completions terminal test pins, and adds the
        # one the client's retry classifier needs.  This stop is transient -- the
        # peer simply stopped mid-answer -- so letting the sentence end the turn
        # would throw away a request the next attempt can serve.
        return (
            "The upstream model route ended the stream before it reported the "
            "response as finished, so the stream ended without a terminal "
            "response event. Send the message again or choose another model route."
        )
    if _routing_module._is_route_cut_stream_error(exception):
        model_group = (
            _responses_execution_module._request_model_group(request_data)
            or request_data.get("model")
            or "the requested model"
        )
        return (
            f"{model_group} closed the response before finishing it, so the "
            "stream ended without a terminal response event. Send the message "
            "again; the router will retry it on a route that can finish."
        )
    if not _routing_module._stop_cause_is_named(exception):
        # The same stop, in the same words as the Responses event: one nobody can
        # name is not a refusal the client's own bytes earned, and the sentence it
        # reads is what decides whether the turn survives.
        return _unclassified_stop_message()
    return _routing_module._sanitized_upstream_route_failure_message(
        model,
        exception,
        request_data,
    )

# Terminal reasons that can mean "the replay carried too many items", not "the
# model cannot hold this conversation".  Live 2026-11-19 the tken relay ended a
# 311 s turn with ``response.incomplete`` and ``reason: max_messages``; the same
# payload had been served minutes earlier, so the router treats this as a
# refusal to resend smaller first, and only then as a stop.
#
# The reason alone does not say *which* cap was hit.  Both relays state
# ``max_messages`` when the model spends a whole response's item budget
# thinking, and that terminal arrives after the reasoning has been streamed:
# live 2026-11-20 thread ``01a1ee60`` was cut that way after four minutes, and
# each of those terminals was remembered as "this replay is too large".  The
# thread walked the entire ladder in one afternoon -- 5,160 items became 197
# with no reasoning left -- so the model answered blind with the same sentence,
# Codex asked again, and the next turn was cut the same way.  A mark is
# therefore only written when the route had delivered nothing before its
# terminal: a route that had already started this response was counting what it
# generated, and a shorter replay cannot clear that cap.
_UPSTREAM_INPUT_ITEM_LIMIT_REASONS = frozenset(
    {
        "max_messages",
        "max_input_items",
        "max_items",
        "too_many_messages",
        "too_many_items",
    }
)


def _incomplete_terminal_capped_generated_output(
    buffer: Optional[List[Any]],
    request_data: Optional[dict] = None,
) -> bool:
    """Whether this response had already shown the reader something.

    The frames before the terminal are the evidence.  A reasoning summary delta
    reaches the client the moment it arrives, so a cap that follows one was
    counting the items this response generated -- not the replay it was given.
    """

    if not buffer:
        return False
    for chunk in buffer[:-1]:
        if _stream_chunk_has_delivered_output(chunk, request_data):
            return True
    return False


def _responses_stream_chunk_has_generated_output(chunk: Any) -> bool:
    """Whether a Responses frame proves the route generated an output item.

    Some OpenAI-compatible relays emit reasoning as output-item lifecycle
    events (or raw reasoning deltas) without a public summary delta.  Those
    frames are still output from this response.  If the next frame is an
    ``response.incomplete``/``max_messages`` terminal, treating the request as
    an oversized replay causes the fallback path to shorten history instead of
    continuing the current turn on another route.
    """

    dumped = _stream_chunk_dump(chunk)
    if not isinstance(dumped, dict):
        return False
    chunk_type = _stream_chunk_type(dumped)
    if chunk_type in {
        "response.output_item.added",
        "response.output_item.done",
        "response.reasoning_item.added",
        "response.reasoning_item.done",
    }:
        return isinstance(dumped.get("item"), dict)
    if chunk_type.startswith("response.reasoning_"):
        delta = dumped.get("delta")
        return isinstance(delta, str) and bool(delta.strip())
    if chunk_type != "response.incomplete":
        return False
    response = dumped.get("response")
    output = response.get("output") if isinstance(response, dict) else None
    return isinstance(output, list) and any(
        isinstance(item, dict) and bool(item.get("type")) for item in output
    )


def _mark_generated_output_item_cap(
    exception: Exception,
    terminal_chunk: Any,
    *,
    delivered: bool,
) -> None:
    """Mark the route's own item budget as the cause of this stop.

    The exception builder can only look at the frames it was handed; the guards
    that saw the whole stream know whether the reader had already been shown
    output, which is the fact that separates "this response ran out of items"
    from "this replay was refused".  Only the first shape is a rate to charge
    to the route (two inside five minutes).
    """

    if not delivered:
        return
    if _responses_incomplete_terminal_reason(terminal_chunk) not in _UPSTREAM_INPUT_ITEM_LIMIT_REASONS:
        return
    try:
        exception.item_cap_cut = True  # type: ignore[attr-defined]
    except Exception:
        pass


def _responses_incomplete_stream_exception(
    reason: str,
    *,
    buffer: Optional[List[Any]] = None,
    request_data: Optional[dict] = None,
    delivered_output: Optional[bool] = None,
) -> Exception:
    terminal_chunk = buffer[-1] if buffer else None
    terminal_summary = _responses_incomplete_terminal_summary(terminal_chunk)
    terminal_exception = _stream_chunk_error_exception(terminal_chunk)
    terminal_error_text = " ".join(
        str(terminal_summary.get(key) or "").strip()
        for key in ("error_code", "error_type", "error_message", "error_detail")
        if terminal_summary.get(key)
    ).strip()
    message = f"Responses stream incomplete: {reason}"
    if terminal_error_text:
        message = f"{message}; upstream terminal error: {terminal_error_text}"
    candidate = RuntimeError(message)
    exception = candidate
    try:
        terminal_reason = str(terminal_summary.get("reason") or "")
        if terminal_reason in _UPSTREAM_INPUT_ITEM_LIMIT_REASONS:
            # The caller that watched the whole stream knows whether anything
            # reached the reader; the buffer it can hand over is often only the
            # tail.  Live 2026-11-20 11:34: a hop whose buffer held just the
            # terminal was read as a refused replay, wrote stage 3 on the
            # thread, and every later turn was cut to 422 items with no
            # reasoning -- the model then re-derived the same work for hours.
            capped_generated = (
                delivered_output
                if delivered_output is not None
                else _incomplete_terminal_capped_generated_output(buffer, request_data)
            )
            if capped_generated:
                # The cap was on what this response generated.  Saying so keeps
                # it out of the thread's ladder -- and keeps the two stops
                # distinguishable for whoever reads the trace.
                _trace_module._request_route_trace(
                    "responses_item_cap_after_delivered_output",
                    request_data,
                    reason=terminal_reason,
                    buffered_event_count=len(buffer or []),
                )
                # This route number the turn's own output, not the replay, and
                # it is the route's budget: two of these inside five minutes is
                # a route that cannot finish a long turn (measured 2026-11-20:
                # tken cut at 100 and 98 generated items while the same model
                # finished on flux/youyangai without ever stating this reason).
                try:
                    exception.item_cap_cut = True  # type: ignore[attr-defined]
                except Exception:
                    pass
            else:
                # The upstream said the replay carries too many items.  The
                # router answers that by resending a shorter history, which is a
                # different verdict from "this conversation no longer fits" --
                # Codex must not be told to compact over a cap that a shorter
                # replay clears.
                setattr(exception, _UPSTREAM_INPUT_ITEM_LIMIT_ATTR, True)
                # Record shortening only when this history actually has older
                # content the gateway can elide. A bare empty max_messages turn
                # with a short history has no content the repair can remove.
                if _request_replay_is_heavy(request_data):
                    _routing_module._remember_replay_too_large(request_data)
    except Exception:
        pass
    try:
        exception.responses_stream_incomplete = True  # type: ignore[attr-defined]
        # Routing and cooldown must treat an incomplete stream the same way
        # regardless of the client-facing protocol.  Preserve the Responses
        # marker above for its event-specific compatibility paths.
        exception.stream_incomplete = True  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        terminal_status = (
            _routing_module._exception_status_code(terminal_exception)
            if terminal_exception is not None
            else None
        )
        if terminal_status is not None:
            exception.status_code = terminal_status  # type: ignore[attr-defined]
        elif _routing_module._is_context_size_error(exception):
            exception.status_code = 400  # type: ignore[attr-defined]
    except Exception:
        pass
    if buffer is not None:
        try:
            exception.body = {  # type: ignore[attr-defined]
                "reason": reason,
                "buffered_event_types": [_stream_chunk_type(chunk) for chunk in buffer],
                "buffered_has_visible_output": any(
                    _stream_chunk_has_visible_output(chunk) for chunk in buffer
                ),
                "terminal_event": terminal_summary,
            }
        except Exception:
            pass
    return exception

def _responses_incomplete_terminal_summary(chunk: Any) -> dict[str, Any]:
    dumped = _stream_chunk_dump(chunk)
    response = dumped.get("response") if isinstance(dumped, dict) else None
    response = response if isinstance(response, dict) else {}
    error = response.get("error")
    if not isinstance(error, dict) and isinstance(dumped, dict):
        top_level_error = dumped.get("error")
        if isinstance(top_level_error, dict):
            error = top_level_error
        elif dumped.get("type") == "error":
            error = dumped
    error = error if isinstance(error, dict) else {}
    incomplete_details = response.get("incomplete_details")
    incomplete_details = (
        incomplete_details if isinstance(incomplete_details, dict) else {}
    )
    output = response.get("output")
    text_fragment, _is_done = _stream_chunk_text_fragment(dumped)
    return {
        "type": _stream_chunk_type(dumped),
        "status": _stream_chunk_response_status(dumped),
        "reason": _responses_incomplete_terminal_reason(dumped),
        "has_response_output": isinstance(output, list) and bool(output),
        "has_text_fragment": bool(text_fragment.strip()),
        "error_type": error.get("type") if isinstance(error.get("type"), str) else None,
        "error_code": error.get("code") if isinstance(error.get("code"), str) else None,
        "error_message": (
            _trace_module._sanitize_trace_text(error.get("message"), limit=800)
            if isinstance(error.get("message"), str)
            else None
        ),
        "error_detail": (
            _trace_module._sanitize_trace_text(
                error.get("detail") or incomplete_details.get("detail"),
                limit=800,
            )
            if isinstance(
                error.get("detail") or incomplete_details.get("detail"),
                str,
            )
            else None
        ),
    }

def _response_has_tool_call_activity(response: Any) -> bool:
    def walk(value: Any) -> bool:
        if value is None:
            return False
        if isinstance(value, list):
            return any(walk(item) for item in value)
        if isinstance(value, dict):
            item_type = value.get("type")
            if _stream_output_item_is_tool_call(item_type):
                return True
            for key in ("tool_calls", "function_call"):
                item = value.get(key)
                if item:
                    return True
            return any(walk(item) for item in value.values())
        if hasattr(value, "model_dump"):
            try:
                return walk(value.model_dump())
            except Exception:
                return False
        return False

    return walk(response)

def _stream_chunk_has_visible_text_output(chunk: Any) -> bool:
    # Only an item the client renders as the answer counts.  ``_response_text``
    # also returns reasoning summaries and ``reasoning_text`` blocks, so asking
    # it made a thinking-only completion look like an answer: the terminal was
    # kept as a success with no visible text, and a turn whose whole budget
    # went to thinking ended as if the model had answered nothing on purpose.
    # The predicate it replaced tried to subtract reasoning by type name and
    # still counted an empty assistant message beside it.
    if _response_carries_client_output(chunk):
        return True
    text = _responses_output_module._response_text(chunk)
    # A relay that finishes a turn early can emit a whitespace-only output
    # text.  That is not usable output: treat it the same as an empty
    # completion so the buffered-stream wrapper fails over instead of
    # forwarding a silent, message-less turn to the client.
    if not _responses_output_module._text_has_visible_content(text):
        return False
    types = [item_type.lower() for item_type in _responses_output_module._response_types(chunk)]
    return not any("reasoning" in item_type for item_type in types)

def _stream_chunk_has_visible_output(chunk: Any) -> bool:
    """Whether any frame in this chunk carries output the client can read.

    The answer is about the read, not about one frame in it: a transport read
    that carries a delta beside its own lifecycle frames has shown the reader
    that delta, and reading only the first frame of such a read is how a
    delivered answer was mistaken for a route that had produced nothing.
    """

    dumps = _stream_chunk_dumps(chunk)
    candidates = dumps if dumps else [chunk]
    for candidate in candidates:
        if _stream_chunk_has_visible_text_output(candidate):
            return True
        if _image_generation_module._response_has_image_generation_activity(candidate):
            return True
        if _response_has_tool_call_activity(candidate):
            return True
    return False

def _stream_chunk_is_public_reasoning_delta(
    chunk: Any,
    request_data: Optional[dict] = None,
) -> bool:
    """Whether this frame is thinking the client can already read.

    A reasoning summary delta is user-visible output even though it is not the
    answer: the client renders it the moment it arrives.  It is kept apart from
    ``_stream_chunk_has_visible_output`` because that predicate answers a
    different question -- "has the answer begun" -- which decides whether a route
    that produced nothing but a preamble may be replaced.
    """

    dumps = _stream_chunk_dumps(chunk)
    for visible_chunk in dumps if dumps else [chunk]:
        if not isinstance(visible_chunk, dict):
            continue
        chunk_type = _stream_chunk_type(visible_chunk)
        delta = visible_chunk.get("delta")
        if _web_search_native_module._is_public_reasoning_summary_stream_event(
            chunk_type
        ):
            if isinstance(delta, str) and delta.strip():
                return True
            if isinstance(delta, dict) and str(delta.get("thinking") or "").strip():
                return True
            continue
        if chunk_type == "response.reasoning_text.delta":
            # A Responses upstream may stream the thinking raw; the delivery
            # loop mirrors it into summary frames for a client that asked for
            # a summary.  That conversion happens downstream of the start
            # buffer, so the raw frame itself must open the window or the
            # whole block is held until the answer.
            if (
                isinstance(delta, str)
                and delta.strip()
                and _web_search_native_module._public_reasoning_is_allowed(
                    request_data
                )
            ):
                return True
            continue
        # Anthropic reports thinking as a ``content_block_delta`` whose own
        # ``delta`` is a ``thinking_delta`` carrying ``thinking``.
        if isinstance(delta, dict) and str(delta.get("thinking") or "").strip():
            return True
        # A chat-completions stream carries the same thinking in its choice
        # delta: ``reasoning_content`` (deepseek-style routes) or ``reasoning``
        # (some relays).  It is the shape a ``fallback`` route produces, so
        # leaving it out held the first twenty frames of every thinking phase
        # in the start buffer and handed the client the whole block at once --
        # the burst this predicate exists to prevent, one layer lower than the
        # Responses bridge.
        if chunk_type:
            continue
        for choice in visible_chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            choice_delta = choice.get("delta")
            if not isinstance(choice_delta, dict):
                continue
            for key in _CHAT_REASONING_DELTA_KEYS:
                value = choice_delta.get(key)
                if isinstance(value, str) and value.strip():
                    return True
    return False


_DELIVERED_TEXT_DELTA_KEYS = ("content", "text", "reasoning_content", "reasoning", "thinking")


def _stream_event_delta_is_text(chunk: Any) -> bool:
    """Whether an event-shaped frame carries text its reader can already see.

    Covers the Anthropic ``content_block_delta`` frame (its payload is a dict
    under ``delta``) and the Responses delta events (a string under ``delta``).
    """

    if not isinstance(chunk, dict):
        return False
    delta = chunk.get("delta")
    if isinstance(delta, dict):
        return any(delta.get(key) for key in _DELIVERED_TEXT_DELTA_KEYS)
    if isinstance(delta, str) and delta:
        event_type = chunk.get("type")
        if event_type == "response.output_text.delta":
            return _responses_output_module._text_has_visible_content(delta)
        return isinstance(event_type, str) and event_type.endswith(".delta")
    return False


def _stream_chunk_delivered_text_delta(chunk: Any) -> bool:
    """The positive-only fast path for ``_stream_chunk_has_delivered_output``.

    Read the delta straight off the frame instead of walking JSON: the two full
    predicates below cost about 90 microseconds per chunk, they run on every
    frame of every stream, and for the chat shape the answer is one attribute
    lookup.  False means "ask the full predicates", never "nothing was
    delivered", so an unusual shape still gets the careful answer.
    """

    choices = getattr(chunk, "choices", None)
    if choices is None and isinstance(chunk, dict):
        choices = chunk.get("choices")
    if not choices:
        return _stream_event_delta_is_text(chunk)
    for choice in choices:
        delta = choice.get("delta") if isinstance(choice, dict) else getattr(choice, "delta", None)
        if delta is None:
            continue
        for key in _DELIVERED_TEXT_DELTA_KEYS:
            value = delta.get(key) if isinstance(delta, dict) else getattr(delta, key, None)
            if value:
                return True
    return False


def _stream_chunk_has_delivered_output(
    chunk: Any,
    request_data: Optional[dict] = None,
) -> bool:
    """Whether the client has now been shown something it cannot un-see.

    Once a frame has reached the reader, neither a replay nor a silent failover
    can put the turn back the way it was, so the start buffer must stop holding
    frames and a later failure belongs to this turn.  Thinking counts: holding it
    until the first answer token is what made a whole reasoning block appear in
    one burst after the model had finished thinking.
    """

    return _stream_chunk_delivered_text_delta(
        chunk
    ) or _stream_chunk_has_visible_output(chunk) or _stream_chunk_is_public_reasoning_delta(
        chunk, request_data
    )

def _response_item_is_web_search_call(item: Any) -> bool:
    json_item = _jsonable(item)
    if not isinstance(json_item, dict):
        return False
    return json_item.get("type") == "web_search_call"

def _response_item_is_codex_compaction(item: Any) -> bool:
    """Recognize both canonical and server-reference compaction item names."""
    json_item = _jsonable(item)
    if not isinstance(json_item, dict):
        return False
    item_type = _web_search_native_module._response_item_get(
        json_item,
        "type",
    )
    return item_type in {"compaction", "compaction_summary"}

def _response_item_has_encrypted_codex_compaction(item: Any) -> bool:
    if not _response_item_is_codex_compaction(item):
        return False
    json_item = _jsonable(item)
    if not isinstance(json_item, dict):
        return False
    encrypted_content = _web_search_native_module._response_item_get(
        json_item,
        "encrypted_content",
    )
    return isinstance(encrypted_content, str) and bool(encrypted_content)

def _codex_compaction_output_is_valid(output: Any) -> bool:
    """Return whether output has exactly one encrypted item Codex can resume from."""
    if not isinstance(output, list):
        return False
    compaction_items = [
        item for item in output if _response_item_is_codex_compaction(item)
    ]
    return len(compaction_items) == 1 and _response_item_has_encrypted_codex_compaction(
        compaction_items[0]
    )

def _response_item_has_assistant_text(item: Any) -> bool:
    json_item = _jsonable(item)
    if not isinstance(json_item, dict):
        return False
    item_type = _web_search_native_module._response_item_get(json_item, "type")
    if item_type == "reasoning" or _stream_output_item_is_tool_call(item_type):
        return False
    return _responses_output_module._text_has_visible_content(
        _responses_output_module._response_text(json_item)
    )

def _responses_completed_chunk_is_web_search_only(chunk: Any) -> bool:
    if not _responses_stream_chunk_is_completed(chunk):
        return False
    dumped = _stream_chunk_dump(chunk)
    response = dumped.get("response")
    if not isinstance(response, dict):
        return False
    output = response.get("output")
    if not isinstance(output, list) or not output:
        return False
    return all(_response_item_is_web_search_call(item) for item in output)

def _responses_completed_chunk_has_route_recovery_output(
    chunk: Any,
    request_data: Optional[dict] = None,
) -> bool:
    if not _responses_stream_chunk_is_completed(chunk):
        return False
    if _responses_request_module._request_has_structured_codex_compaction(
        request_data
    ):
        dumped = _stream_chunk_dump(chunk)
        response = dumped.get("response")
        return isinstance(response, dict) and _codex_compaction_output_is_valid(
            response.get("output")
        )
    dumped = _stream_chunk_dump(chunk)
    response = dumped.get("response")
    if not isinstance(response, dict):
        return _stream_chunk_has_visible_output(dumped)
    output = response.get("output")
    if isinstance(output, list) and output:
        if any(_response_item_has_encrypted_codex_compaction(item) for item in output):
            return True
        if any(_response_item_has_assistant_text(item) for item in output):
            return True
        if all(_response_item_is_web_search_call(item) for item in output):
            return False
    return _responses_completed_chunk_has_usable_output(chunk, request_data)

def _stream_chunk_has_deliverable_route_recovery_output(
    chunk: Any,
    request_data: Optional[dict] = None,
) -> bool:
    dumped = _stream_chunk_dump(chunk)
    if _responses_request_module._request_has_structured_codex_compaction(
        request_data
    ):
        if _responses_stream_chunk_is_completed(dumped):
            return _responses_completed_chunk_has_route_recovery_output(
                dumped,
                request_data,
            )
        return False
    if _stream_chunk_type(dumped) in {"response.output_item.added", "response.output_item.done"}:
        item = dumped.get("item")
        if _response_item_is_web_search_call(item):
            return False
        return _stream_chunk_has_visible_output(chunk)
    if _stream_chunk_type(dumped) == "response.web_search_call.completed":
        return False
    if _responses_completed_chunk_is_web_search_only(dumped):
        return False
    if _stream_chunk_is_public_reasoning_delta(dumped, request_data):
        # Thinking is shown the moment it arrives, so it ends the poll's
        # buffer window exactly as it ends the ordinary start buffer's.  While
        # this predicate omitted it, a recovery poll held every summary delta
        # until the first answer token and then released the whole reasoning
        # block at once.
        return True
    if _stream_chunk_has_visible_output(chunk):
        return True
    if _responses_completed_chunk_has_route_recovery_output(dumped, request_data):
        return True
    if _responses_stream_chunk_is_incomplete_terminal(dumped):
        return True
    return False


async def _await_upstream_dispatch(
    awaitable: Any,
    request_data: dict,
    *,
    fallback_budget_seconds: float = 0.0,
) -> Any:
    """Await one upstream attempt's *dispatch*, bounded.

    The helper LiteLLM calls per hop returns the response object: for a
    streaming call that moment is exactly "the host was reached, the body was
    uploaded, and the response head arrived".  Every stream budget in this
    module starts after it, so until now nothing timed it, and an unreachable
    host was bounded only by the operating system's SYN ladder times LiteLLM's
    own retry -- 271 s on the live gateway on 2026-11-15, on a route that had
    sent and received nothing.

    The budget is ``_upstream_dispatch_budget_seconds``: the request's own
    first-event budget (120 s ordinary, 300 s for a heavy replay),
    because both clocks end at the response head.  A timeout is this proxy's
    own verdict about the route, so it is raised as the start-timeout shape the
    failover, cooldown and recovery machinery already agree on: a sibling may
    answer, the route is charged a failure, and the client is told no upstream
    event arrived rather than that its bytes were refused.

    ``fallback_budget_seconds`` is for the callers that already bounded this
    await with the first-event budget: when the budget above is disabled, that
    older bound is what should remain -- not "wait forever".
    """

    budget_seconds = _routing_module._upstream_dispatch_budget_seconds(request_data)
    if budget_seconds <= 0:
        budget_seconds = fallback_budget_seconds
    if budget_seconds <= 0:
        return await awaitable
    # Cancellation unwinds the router's selected-route ContextVar before this
    # outer budget catches its timeout. Keep the attempt's marker in the shared
    # box so that the timeout still names (and releases) the route it contacted.
    if not isinstance(_CURRENT_SELECTED_DEPLOYMENT_BOX.get(), dict):
        _CURRENT_SELECTED_DEPLOYMENT_BOX.set({})
    # Two wrong tools, both rejected by measurement rather than taste:
    #
    # ``asyncio.wait_for`` and a hand-rolled ``ensure_future`` both move the
    # dispatch into a *child task*, whose context is a copy -- so every
    # ``ContextVar`` write the attempt makes stays inside it.  This proxy keeps
    # the route that answered in one of those (``_CURRENT_SELECTED_DEPLOYMENT_BOX``),
    # and a copy silently turns "route-peer answered" into "no route identity":
    # the log row, the cooldown key and the delivery marker all lose their
    # route.  ``tests/test_hooks_streaming_compaction.py`` catches it.
    #
    # ``asyncio.timeout`` cancels the *current* task's await instead, so the
    # dispatch keeps running in the caller's own context.  It also separates the
    # two ways a ``TimeoutError`` can appear: since 3.11 ``asyncio.TimeoutError``
    # is the builtin one, and ``wait_for`` would rewrite an upstream that raised
    # its own ``TimeoutError`` into this proxy's verdict, losing the real cause.
    # ``asyncio.timeout`` raises only on its own expiry and passes an inner
    # ``TimeoutError`` through untouched.
    timeout = asyncio.timeout(budget_seconds)
    try:
        async with timeout:
            return await awaitable
    except TimeoutError:
        if timeout.expired():
            raise _stream_start_timeout_exception(
                request_data,
                start_seconds=budget_seconds,
                saw_chunk=False,
                buffered_chunks=0,
                phase=_STREAM_START_TIMEOUT_DISPATCH_PHASE,
            ) from None
        raise


def _stream_start_timeout_exception(
    request_data: dict,
    *,
    start_seconds: float,
    saw_chunk: bool,
    buffered_chunks: int,
    phase: str = _STREAM_START_TIMEOUT_FIRST_FRAME_PHASE,
) -> Exception:
    exception = TimeoutError(
        f"Young Router stream start timeout after {start_seconds:g}s without the first stream event"
    )
    try:
        setattr(exception, _STREAM_START_TIMEOUT_PHASE_ATTR, phase)
    except Exception:
        pass
    try:
        exception.status_code = 504  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        exception.body = {  # type: ignore[attr-defined]
            "reason": "stream_start_timeout",
            "phase": phase,
            "start_seconds": start_seconds,
            "saw_chunk": saw_chunk,
            "buffered_chunks": buffered_chunks,
            # The heavy budget is the request's own prefill time, so the policy
            # that reads this stop needs to know which budget expired.
            "heavy_replay": bool(
                _routing_module._request_is_heavy_replay(request_data)
            ),
        }
    except Exception:
        pass
    _routing_module._mark_exception_for_deployment_failover(exception, request_data)
    _state_module._append_recent_request(
        _routing_module._request_log_record(
            "stuck",
            {
                **(request_data or {}),
                "exception": exception,
                "stuck_reason": "stream_start_timeout",
                "stream_start_timeout_seconds": start_seconds,
                "stream_saw_chunk": saw_chunk,
                "stream_buffered_chunks": buffered_chunks,
            },
            exception,
            None,
            datetime.now(timezone.utc),
        )
    )
    _trace_module._request_route_trace(
        "stream_start_timeout", request_data,
        start_seconds=start_seconds,
        saw_chunk=saw_chunk,
        buffered_chunks=buffered_chunks,
        request=_trace_module._trace_request_summary(request_data),
        exception=_routing_module._trace_exception(exception),
    )
    return exception

def _stream_idle_timeout_exception(
    request_data: dict,
    *,
    idle_seconds: float,
    saw_chunk: bool,
) -> Exception:
    exception = TimeoutError(
        f"Young Router stream idle timeout after {idle_seconds:g}s without a new chunk"
    )
    try:
        exception.status_code = 504  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        exception.body = {  # type: ignore[attr-defined]
            "reason": "stream_idle_timeout",
            "idle_seconds": idle_seconds,
            "saw_chunk": saw_chunk,
        }
    except Exception:
        pass
    _routing_module._mark_exception_for_deployment_failover(exception, request_data)
    _state_module._append_recent_request(
        _routing_module._request_log_record(
            "stuck",
            {
                **(request_data or {}),
                "exception": exception,
                "stuck_reason": "stream_idle_timeout",
                "stream_idle_timeout_seconds": idle_seconds,
                "stream_saw_chunk": saw_chunk,
            },
            exception,
            None,
            datetime.now(timezone.utc),
        )
    )
    _trace_module._request_route_trace(
        "stream_idle_timeout", request_data,
        idle_seconds=idle_seconds,
        saw_chunk=saw_chunk,
        request=_trace_module._trace_request_summary(request_data),
        exception=_routing_module._trace_exception(exception),
    )
    return exception

def _stream_route_recovery_wait_timeout_exception(
    request_data: dict,
    *,
    timeout_seconds: float,
    buffered_chunks: int,
    selected_deployment_box: Optional[dict[str, Any]] = None,
) -> Exception:
    _routing_module._apply_current_selected_deployment_to_request(
        request_data,
        selected_box=selected_deployment_box,
    )
    if buffered_chunks > 0:
        return _stream_idle_timeout_exception(
            request_data,
            idle_seconds=timeout_seconds,
            saw_chunk=True,
        )
    return _stream_start_timeout_exception(
        request_data,
        start_seconds=timeout_seconds,
        saw_chunk=False,
        buffered_chunks=0,
    )

def _route_recovery_terminal_chunk_exception(
    chunk: Any,
    request_data: dict,
    selected_deployment_box: Optional[dict[str, Any]],
    *,
    buffer: Optional[List[Any]] = None,
) -> Optional[Exception]:
    dumped = _stream_chunk_dump(chunk)
    chunk_type = _stream_chunk_type(dumped)
    if chunk_type == "response.failed":
        exception = _responses_incomplete_stream_exception(
            "response.failed before response.completed",
            buffer=buffer or [chunk],
            request_data=request_data,
        )
    elif _responses_stream_chunk_is_incomplete_terminal(dumped):
        exception = _responses_incomplete_stream_exception(
            "terminal response event before response.completed",
            buffer=buffer,
            request_data=request_data,
        )
    else:
        return None
    # The active request still names the route that started the recovery poll.
    # Attribute a terminal event to the deployment that actually produced the
    # stream instead.  Otherwise a same-order peer which ends early is never
    # excluded: every poll reselects it and a Codex compaction can remain in
    # progress forever.
    failure_request = request_data.copy()
    _routing_module._apply_current_selected_deployment_to_request(
        failure_request,
        selected_box=selected_deployment_box,
    )
    _routing_module._mark_exception_for_deployment_failover(
        exception,
        failure_request,
    )
    _remember_audio_input_refusal(exception, failure_request)
    return exception

def _remember_audio_input_refusal(
    exception: Exception,
    request_data: Optional[dict],
) -> None:
    if not _audio_input_module.has_audio(request_data):
        return
    if not _routing_module._is_audio_input_unsupported_error(exception, request_data):
        return
    _routing_module._apply_current_selected_deployment_to_request(request_data)
    deployment_id = _responses_execution_module._failed_deployment_id(exception)
    if not deployment_id:
        deployment_id = _routing_module._deployment_id_from_request(request_data)
    if deployment_id:
        _audio_input_module.remember_refusal(
            deployment_id,
            request_data if isinstance(request_data, dict) else None,
        )


def _remember_audio_input_refusal_from_chunk(
    chunk: Any,
    request_data: Optional[dict],
) -> None:
    """Remember an audio capability refusal carried by a terminal stream event."""

    exception = _stream_chunk_error_exception(chunk)
    if exception is not None:
        _remember_audio_input_refusal(exception, request_data)

def _resolved_stream_timeout_seconds(
    request_data: dict,
    key: str,
    default_resolver: Any,
) -> float:
    """Honor an explicit per-request timeout override when present.

    Internal callers (the external web-search bridge continuations) know their
    own upstream silence profile: a reasoning model digesting a large evidence
    block can legitimately exceed the global stall budget.  An explicit
    ``stream_idle_timeout_seconds`` / ``stream_start_timeout_seconds`` entry
    wins over the global defaults; ``0.0`` keeps its existing meaning and
    disables the cap.
    """

    if isinstance(request_data, dict):
        raw = request_data.get(key)
        if raw is not None:
            try:
                explicit = float(raw)
            except (TypeError, ValueError):
                explicit = None
            if explicit is not None:
                return explicit
    return default_resolver(request_data)

def _stream_route_group(request_data: dict) -> Optional[str]:
    return _explicit_route_model_group(request_data) or _routing_module._request_public_model(request_data)


def _hedge_primary_request_id(request_data: dict) -> str | None:
    # After headers the stream layer may rebuild the selected marker. The
    # request still carries the row ID pinned by the pre-call hook.
    return _routing_module._pending_request_log_id_from_marker(
        _routing_module._selected_deployment_marker_from_box()
    ) or _routing_module._trace_request_id(request_data)


async def _dispatch_stream_hedge(
    request_data: dict,
    *,
    stage: str = "first_frame",
) -> Any:
    """Start the same turn on a sibling route, keeping the first attempt alive.

    Returns ``(response, payload)`` when a sibling answered with a head,
    ``_SIBLING_DIED`` when one was dispatched and then failed before a head,
    and ``None`` when nothing was dispatched at all. Each sibling's dispatch
    is bounded independently from the primary so a silent alternate cannot
    hold the next candidate until the heavy-replay budget expires.

    This is the hedge the first-frame wait uses: a route that has sent nothing
    looks exactly like a route that is thinking, so the answer is to *also* ask
    a sibling and let the first frame decide -- never to decide on the first
    route's behalf.  The sibling is chosen the ordinary way with this attempt's
    deployment excluded; nothing is marked failed here, because this attempt
    has not failed.
    """

    _head_hedge_request_names(request_data)
    try:
        from litellm.proxy.proxy_server import llm_router
    except Exception:
        return None
    if llm_router is None:
        return None
    method_name = _streaming_error_fallback_method_name(request_data)
    if method_name is None:
        return None
    payload = _build_streaming_error_fallback_payload(
        request_data,
        method_name=method_name,
        allow_repeated_attempt=True,
    )
    if payload is None:
        return None
    excluded = _responses_request_module._request_excluded_deployment_ids(request_data)
    # A route this turn was already refused by is not a sibling: asking it again
    # sends the same prefill to the account that just judged it (live
    # 2026-12-03 02:04: the walk had moved off a refusing order-0 relay, the
    # hedge dropped ``_target_order`` and put the turn back on that relay while
    # two older orders had never answered for this turn at all).
    excluded.update(_routing_module._refused_deployments_for_request(request_data))
    current_id = _routing_module._deployment_id_from_request(request_data)
    if not current_id:
        # Without a route to exclude the "sibling" would be the same deployment,
        # which is a second paid prefill for this route and not a hedge.
        return None
    excluded.add(current_id)
    # The marker above is where this dispatch started; the turn's own walk may
    # have moved on since (a route that refuses in a second hands the turn to
    # the next order while this timer runs).  Excluding only the starting route
    # then asks the sibling for the bytes an attempt already has in flight --
    # two prefills on one relay for one head, the same waste as the reverse
    # direction the reservation closes.  ``_remember_attempt_route`` is written
    # at every selection under this turn's names, so it names the route the
    # walk is actually on now.
    live_route = _routing_module._remembered_attempt_route(request_data) or {}
    live_deployment_id = live_route.get("deployment_id")
    if isinstance(live_deployment_id, str) and live_deployment_id.strip():
        excluded.add(live_deployment_id.strip())
    # Once the provider's endpoint and credentials are removed, dispatch by
    # the public group again. Its wire model may exist in several groups.
    payload["model"] = _stream_route_group(request_data)
    payload["_excluded_deployment_ids"] = sorted(excluded)
    payload["disable_fallbacks"] = True
    payload["num_retries"] = 0
    # The point of the hedge is the healthiest route, not the next order: a
    # slow order-0 route is exactly what the hedge is there to overtake.
    payload.pop("_target_order", None)
    hedge_metadata = _request_context_module._request_metadata_dict(
        payload, "litellm_metadata"
    ) or {}
    updated_hedge_metadata = hedge_metadata.copy()
    updated_hedge_metadata[_HEAD_HEDGE_METADATA_KEY] = True
    attempt_budget = _routing_module._stream_start_timeout_seconds_for_request(payload)
    updated_hedge_metadata["route_recovery_attempt_timeout_seconds"] = min(
        _HEAD_HEDGE_DISPATCH_TIMEOUT_SECONDS,
        attempt_budget if attempt_budget > 0 else _HEAD_HEDGE_DISPATCH_TIMEOUT_SECONDS,
    )
    updated_hedge_metadata["excluded_deployment_ids"] = sorted(excluded)
    payload["litellm_metadata"] = updated_hedge_metadata
    # The sibling picks its own origin and credentials. Copying a shaped
    # request's API key pins the primary relay's key on a different relay.
    for key in ("api_key", "api_base", "api_version", "custom_llm_provider", "litellm_params", "model_info"):
        payload.pop(key, None)
    router_method = getattr(llm_router, method_name, None)
    if router_method is None:
        return None
    if not _claim_head_hedge_race(request_data):
        # Another layer holds the sibling slot, or this turn spent its finite
        # candidate budget. A race per layer buys duplicate prefills.
        return None
    _trace_module._request_route_trace(
        "stream_hedge_start", request_data,
        stage=stage,
        excluded_deployment_ids=sorted(excluded),
    )
    primary_id = _hedge_primary_request_id(request_data)
    parent = {"request_id": primary_id, "deployment_id": current_id} if primary_id else {}
    # The turn's names travel with the selection so the route this hedge picks
    # is reserved while it is in flight; without that the turn's own walk can
    # select the same deployment and pay a second prefill for one answer (live
    # 2026-11-26, see ``_LIVE_HEAD_HEDGE_ROUTES``).
    turn_names = _head_hedge_request_names(request_data)
    selected_box: dict = {}
    if turn_names:
        selected_box[_HEAD_HEDGE_TURN_NAMES_KEY] = turn_names
    box_token = _CURRENT_SELECTED_DEPLOYMENT_BOX.set(selected_box)
    marker_token = _CURRENT_SELECTED_DEPLOYMENT.set(None)
    # Every layer this dispatch enters is inside the hedge: the router rebuilds
    # the kwargs, but it cannot leave this context.  Without this one race could
    # fan out into a race per layer (2026-11-20: three sibling dispatches of one
    # replay inside four seconds).
    hedge_token = _CURRENT_HEAD_HEDGE_ATTEMPT.set(parent)
    try:
        response = await _await_upstream_dispatch(
            router_method(**_streaming_error_fallback_dispatch_kwargs(payload)),
            payload,
            fallback_budget_seconds=_routing_module._stream_start_timeout_seconds_for_request(
                payload
            ),
        )
    except BaseException as exc:
        selected = _routing_module._apply_current_selected_deployment_to_request(
            payload, selected_box=selected_box
        )
        if selected:
            _routing_module._release_request_concurrency_slots(payload, deployment_only=True)
        if not isinstance(exc, Exception):
            if getattr(asyncio.current_task(), "_young_router_hedge_lost", False):
                # The winner cancelled this hedge: it never produced a head and
                # will get no terminal callback.  Close its row now, saying why.
                # A cancellation for any other reason (the client left, the
                # process is stopping) is not a lost race and is left to the
                # path that owns that ending.
                _settle_head_hedge_row(selected_box.get("marker"))
            raise
        if selected:
            # Progress through the candidate pool does not depend on the
            # refusal's status or wording. The next sibling must not buy this
            # deployment's failed prefill again, even when no callback ran.
            _routing_module._remember_refused_deployment(
                request_data, _routing_module._deployment_id_from_request(payload)
            )
        # A sibling that fails before returning a response has no LiteLLM
        # terminal callback either. Close its progress row while the route's
        # exception still names the attempt; otherwise it remains "sending"
        # until the stale watcher runs.
        request_id = _routing_module._pending_request_log_id_from_marker(
            selected_box.get("marker")
        )
        if request_id:
            _routing_module._settle_failed_attempt(payload, exc, request_id=request_id)
        _trace_module._request_route_trace(
            "stream_hedge_error", request_data,
            stage=stage,
            exception=_routing_module._trace_exception(exc),
        )
        # This sibling died without a head. Release the active slot so the
        # caller can advance to another candidate within the turn's budget.
        _release_head_hedge_race(request_data)
        return _SIBLING_DIED
    finally:
        # Whatever this hedge's dispatch did, its route goes back to the turn:
        # the reservation exists only while another attempt could still select
        # it alongside this prefill.
        _release_live_head_hedge_route(turn_names)
        _CURRENT_HEAD_HEDGE_ATTEMPT.reset(hedge_token)
        _CURRENT_SELECTED_DEPLOYMENT.reset(marker_token)
        _CURRENT_SELECTED_DEPLOYMENT_BOX.reset(box_token)
    marker = _routing_module._selected_deployment_marker_from_response(response) or selected_box.get("marker")
    _system_prompt_guard_module.carry_state_to_marker(payload, marker)
    _routing_module._apply_selected_deployment_marker_to_request(payload, marker)
    response = _routing_module._wrap_response_with_selected_deployment_marker(
        response,
        marker,
    )
    return response, payload


#: Model names that spell an image generator.  This is the last fallback, for
#: a spelling no installed modality table states: the cost map is asked first
#: (``model_contexts.litellm_mode``), so a family's next edition is a generator
#: here exactly as it is in the pane and the pickers.  A name is a weaker
#: signal than an explicit tool or modality, but a chat turn sent straight at
#: one of these models has no ``image_generation`` tool to detect.
_IMAGE_GENERATION_MODEL_MARKERS = (
    "gpt-image",
    "dall-e",
    "imagen",
    "flux",
    "seedream",
    "stable-diffusion",
    "sdxl",
    "qwen-image",
    "wanx",
    "kolors",
    "recraft",
)


def _request_is_image_generation(request_data: dict) -> bool:
    """Whether this turn asks a route to produce an image.

    A sibling race is only safe when losing it costs a prefill.  The image is
    the expensive, non-idempotent part of the answer: a hedge that fires before
    the image is ready asks a second route to generate one too, and cancelling
    the loser does not un-bill it.  The standalone Images API is non-streaming
    and never reaches these hedges; this covers the streaming Chat/Responses
    turns that carry an image tool, ask for the image modality, or name an
    image model directly.
    """

    if _tools_module._request_has_image_generation_tool(request_data):
        return True
    if _routing_module._request_is_standalone_image_generation(request_data):
        return True
    modalities = request_data.get("modalities")
    if isinstance(modalities, (list, tuple)) and any(
        str(value).strip().lower() == "image" for value in modalities
    ):
        return True
    model = str(request_data.get("model") or "").strip().lower()
    if model:
        # One producer answers this everywhere else -- listing, catalog and the
        # provider pane -- so a version the table has not caught up with
        # (``gemini-nano-banana-3`` beside the map's ``-2.1``) is a generator
        # here for the same reason it is one there.
        try:
            from ..core.model_contexts import litellm_mode

            if litellm_mode(model) == "image_generation":
                return True
        except Exception:
            pass
    if any(marker in model for marker in _IMAGE_GENERATION_MODEL_MARKERS):
        return True
    return "-image" in model or model.startswith("image-")


def _is_head_hedge_attempt(request_kwargs: Optional[dict] = None) -> bool:
    """Whether this dispatch is the sibling a head race asked for.

    Two readers ask this question -- the eligibility check (one hedge must not
    fan out) and the request log (a hedge is not a hop the client asked for) --
    so it is answered once, here.  The context value covers a dispatch that is
    already inside the hedge; the metadata covers a row written from a copy of
    that request after the race returned, whose context is the parent's.
    """

    if _CURRENT_HEAD_HEDGE_ATTEMPT.get() is not None:
        return True
    return _request_context_module._request_metadata_flag(
        request_kwargs,
        _HEAD_HEDGE_METADATA_KEY,
    )


def _settle_head_hedge_row(marker: Any) -> None:
    """Close the row of the cancelled route, whether primary or sibling."""
    request_id = _routing_module._pending_request_log_id_from_marker(marker)
    if request_id:
        _state_module._settle_hedge_request(request_id)


#: Set on the failure that a request repair answers.  The fallback round reads
#: it to stay on the route that was cut: the route did its job, the body asked
#: for more thinking than the route's budget allows.
_REQUEST_REPAIRED_ATTR = "_young_router_request_repaired"

#: One request repair per turn: the repaired body is a smaller version of the
#: same conversation, and repairing it again would walk the thread's context
#: down one hop at a time.  Keyed by the turn's identifiers, because the map
#: and the retry run in copies of the request.
_REPAIRED_REQUESTS: dict[str, float] = {}
_REPAIRED_LOCK = threading.Lock()
_REPAIRED_TTL_SECONDS = 6 * 60 * 60.0
_REPAIRED_LIMIT = 4096
#: Very long replays are not always many *items*: one Codex turn can contain a
#: few hundred items with more than a hundred reasoning records.  That shape
#: still spends an upstream ``max_messages`` budget on the replay plus the new
#: reasoning, so it needs the same one-time elision as a multi-thousand-item
#: history.
_REQUEST_REPAIR_MIN_ITEMS = 2000
#: The repair keeps at least this many of the newest reasoning items.  The
#: refusal ladder's 8 is enough to fit a replay under a route's cap, but a
#: repair is also where a long agentic turn continues: one capped response
#: produces ~100 reasoning items, and keeping that whole last turn's thinking
#: costs ~1 KB of text (the 9,013 old items in the live 2026-11-21 repair were
#: only 104 KB in total), so there is no reason to cut it to a fragment.
_REQUEST_REPAIR_KEEP_REASONING = 100


def _request_replay_is_heavy(request_data: Optional[dict]) -> bool:
    """Whether a Responses replay is large enough to repair after an item cap.

    Item count alone missed the live failure: 239 input items carried 167
    reasoning items and 133 KB of text, then two different routes both ended
    at ``max_messages``.  Count reasoning records as well, but keep the gate
    above one complete capped turn so ordinary short conversations stay on
    the sibling failover path.
    """

    if not isinstance(request_data, dict):
        return False
    items = request_data.get("input")
    if not isinstance(items, list):
        return False
    if len(items) >= _REQUEST_REPAIR_MIN_ITEMS:
        return True
    reasoning_count = sum(
        1
        for item in items
        if isinstance(item, dict) and item.get("type") == "reasoning"
    )
    return reasoning_count > _REQUEST_REPAIR_KEEP_REASONING


def _claim_request_repair(request_kwargs: Optional[dict]) -> bool:
    """Claim this turn's one request repair."""

    names = _routing_module._lease_identifier_candidates(request_kwargs)
    if not names:
        return True
    now = time.time()
    with _REPAIRED_LOCK:
        for name, marked_at in list(_REPAIRED_REQUESTS.items()):
            if now - marked_at > _REPAIRED_TTL_SECONDS:
                _REPAIRED_REQUESTS.pop(name, None)
        if any(name in _REPAIRED_REQUESTS for name in names):
            return False
        for name in names:
            _REPAIRED_REQUESTS[name] = now
        if len(_REPAIRED_REQUESTS) > _REPAIRED_LIMIT:
            oldest = sorted(
                _REPAIRED_REQUESTS.items(),
                key=lambda item: item[1],
            )
            for name, _marked_at in oldest[
                : len(_REPAIRED_REQUESTS)
                - _REPAIRED_LIMIT
            ]:
                _REPAIRED_REQUESTS.pop(name, None)
        return True


def _should_repair_heavy_replay_request(
    exception: Exception,
    request_data: Optional[dict],
) -> bool:
    """Whether this failure is evidence that the body is too heavy.

    A connection that died after the request was sent and a dispatch that
    spent its whole head budget are both what a relay does with a body it
    cannot prefill in time.  A host that never accepted the connection is not:
    a smaller body would not change an unreachable address.
    """

    if not isinstance(request_data, dict):
        return False
    if not _responses_request_module._request_is_responses_api(request_data):
        return False
    items = request_data.get("input")
    if not _request_replay_is_heavy(request_data) or not isinstance(items, list):
        return False
    if _routing_module._is_upstream_unreachable_error(exception):
        return False
    if _routing_module._is_upstream_input_item_limit_error(exception) or getattr(exception, "item_cap_cut", False):
        return True
    return (
        _routing_module._is_network_recovery_exception(exception)
        or _routing_module._is_local_stream_start_timeout_error(exception)
    )


def _repair_heavy_replay_request(
    request_data: Optional[dict],
    failure: Exception,
    *,
    trigger: str,
) -> bool:
    """Make a heavy replay fit the budget that just cut it.

    A relay's ``max_messages`` is a per-response item budget: a long replay plus
    the hardest reasoning tier can spend it all on thinking, and the turn ends
    without an answer.  The same weight also shows up as a dispatch that never
    gets a head before the relay closes the connection.  The route is not at
    fault, so the repair is the request: drop the oldest reasoning items while
    retaining the newest reasoning, every message and tool call, and the
    caller's effort tier.  The same route then gets the same conversation in a
    shape it can finish.

    One repair per turn, only for a genuinely long replay, and only after
    evidence that the body (not the route) was the problem: an item-cap cut
    after thinking, a connection that died mid-stream, or a dispatch that
    spent its whole budget without a head.  A cut after a tool call or answer
    text is the caller's stop, not something a shorter body can fix.
    """

    if not isinstance(request_data, dict):
        return False
    if not _responses_request_module._request_is_responses_api(request_data):
        return False
    replay_refusal = _routing_module._is_upstream_input_item_limit_error(failure)
    if (
        trigger != "item_cap"
        and not replay_refusal
        and _responses_request_module._request_already_attempted_streaming_error_fallback(
            request_data
        )
    ):
        return False
    items = request_data.get("input")
    if not _request_replay_is_heavy(request_data) or not isinstance(items, list):
        return False
    if not _claim_request_repair(request_data):
        return False

    keep_reasoning = max(
        _routing_module._replay_reasoning_elision_keep(),
        _REQUEST_REPAIR_KEEP_REASONING,
    )
    elided = _responses_request_module._responses_input_with_elided_reasoning_items(
        items,
        keep=keep_reasoning,
        allow_signed=True,
    )
    if elided is not None:
        request_data["input"] = elided
        # The dispatch budget is derived from the serialized weight and cached
        # on the request; the smaller body must not be charged for the bytes it
        # no longer carries.
        for container_key in ("litellm_metadata", "metadata"):
            container = request_data.get(container_key)
            if isinstance(container, dict):
                container.pop(
                    _responses_request_module._REPLAY_PAYLOAD_BYTES_METADATA_KEY,
                    None,
                )
    if elided is None:
        return False
    try:
        setattr(failure, _REQUEST_REPAIRED_ATTR, True)
    except Exception:
        pass
    _trace_module._request_route_trace(
        "responses_heavy_replay_request_repaired",
        request_data,
        trigger=trigger,
        before_items=len(items),
        after_items=len(elided) if elided is not None else len(items),
        kept_reasoning=keep_reasoning,
        exception=_routing_module._trace_exception(failure),
    )
    return True


# One sibling race per turn.  A turn runs the same dispatch through several
# wrapper layers, and each layer's head race has its own timer; the payload
# marker suppresses the hedge's own layers but not a *second layer of the same
# turn*, which starts its own timer over the parent's request data.  Live
# 2026-11-20: one 8,512-item replay started three sibling dispatches inside
# four seconds, every one excluding only the primary -- three full prefills for
# one head, and three copies of the same question for a relay that could not
# answer one.  The claim is keyed by the turn's identifiers rather than by a
# context value because each layer runs in a child task whose context is a
# copy; the dict is the one thing all of them share.
#
# A claim records ``[marked_at, dispatched, active]``: how many siblings this
# turn has bought, and whether one is in flight right now.  Both numbers are
# needed because they answer different questions.  ``active`` is the
# anti-fan-out invariant (one sibling at a time, whatever the layer stack).
# ``dispatched`` is the budget: a sibling that ends without a head gives its
# slot back, and without a cap the turn would keep buying prefills from a
# group that has none to sell.
_HEAD_HEDGED_REQUESTS: dict[str, list] = {}
_HEAD_HEDGED_REQUESTS_LOCK = threading.Lock()
_HEAD_HEDGED_REQUEST_TTL_SECONDS = 6 * 60 * 60.0
_HEAD_HEDGED_REQUEST_LIMIT = 4096
_HEAD_HEDGE_REQUEST_ID_KEY = "_young_router_stream_hedge_request_id"


def _head_hedge_request_names(request_kwargs: Optional[dict]) -> list[str]:
    """Keep every layer of one request under one hedge claim.

    LiteLLM can set its trace ID from a conversation header. A successful
    hedge retains its claim, so using that ID blocks later requests in the
    conversation until the claim expires. Stamp the HTTP call's identity in
    internal metadata before deployment selection and preserve it on peers.
    """

    if not isinstance(request_kwargs, dict):
        return []
    holders = [request_kwargs]
    params = request_kwargs.get("litellm_params")
    if isinstance(params, dict):
        holders.append(params)
    for holder in holders:
        for key in ("litellm_metadata", "metadata"):
            metadata = holder.get(key)
            if isinstance(metadata, dict):
                identifier = metadata.get(_HEAD_HEDGE_REQUEST_ID_KEY)
                if isinstance(identifier, str) and identifier.strip():
                    return [identifier.strip()]
    identifier = (
        _routing_module._trace_request_id(request_kwargs)
        or _routing_module._litellm_call_id(request_kwargs)
        or os.urandom(16).hex()
    )
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    request_kwargs["litellm_metadata"] = {
        **metadata, _HEAD_HEDGE_REQUEST_ID_KEY: identifier,
    }
    return [identifier]


#: Returned by a sibling dispatch that was started and then ended without a
#: response head.  ``None`` alone cannot say this: it is also what a hedge
#: returns when there was nothing to dispatch at all (no payload, no other
#: route, the claim already taken), and those must not buy a replacement.  A
#: dead sibling's race slot has been given back by the time this is returned.
_SIBLING_DIED = object()

# Bounds for a caller without a configured router. A configured group uses its
# own route count: two failed siblings do not prove its remaining routes dead.
_HEAD_HEDGE_MAX_SIBLINGS = 3
_HEAD_HEDGE_MAX_HEAD_SIBLINGS = 2
# A head hedge is an alternate route, not permission for a second route to hold
# the turn for the full heavy-replay budget. Keep its dispatch independently
# bounded so a silent candidate releases the sibling slot while the original
# route keeps its own request budget (live Codex 2026-12-18: a 9.6 MB replay's
# first hedge waited 194 s before the next route could start).
_HEAD_HEDGE_DISPATCH_TIMEOUT_SECONDS = 60.0


def _head_hedge_sibling_limit(request_kwargs: Optional[dict], *, stage: str = "first_frame") -> int:
    count = _routing_module._request_group_deployment_count(request_kwargs)
    if count is not None:
        return max(0, count - 1)
    return _HEAD_HEDGE_MAX_HEAD_SIBLINGS if stage == "head" else _HEAD_HEDGE_MAX_SIBLINGS


def _head_hedge_state_update(callback: Callable) -> Any:
    # The reconnect may land on any worker. Counts and the active claim must
    # be shared there, just like route cooldowns and concurrency leases.
    cooldown_path = _state_module._deployment_cooldown_file_path()
    if cooldown_path is None:
        with _HEAD_HEDGED_REQUESTS_LOCK:
            return callback(_HEAD_HEDGED_REQUESTS)
    path = os.path.join(os.path.dirname(cooldown_path), "stream-hedges.json")

    def update(payload: dict) -> Any:
        return callback(payload.setdefault("requests", {}))

    return _state_module._locked_json_state_update(path, update)


# The route a live head hedge is prefilling, keyed by the turn's own request
# identifiers.  A hedge buys a second *route*; selecting the deployment the
# hedge already has in flight is not a race but the same prefill bought twice
# from one upstream account.  Live 2026-11-26 06:07: the head hedge of a
# 50 KB chat turn went to the order-1 relay at 06:07:36, the walk's
# own fallback asked that same order again at 06:07:46 because nothing in its
# step knew about the race, and the station answered both copies with "all
# available accounts exhausted" -- 42 s and 52 s of duplicate prefill, then two
# more same-route replays before the order-2 route that could answer was tried.
# A reservation lives from the hedge's selection until its dispatch settles
# (win, loss, or failure), which is exactly when the losing attempt's row is
# settled; the TTL only covers a task that died with the worker, and a stale
# entry would hide a healthy route from its own turn, so it stays short.
_LIVE_HEAD_HEDGE_ROUTES: dict[str, tuple[str, float]] = {}
_LIVE_HEAD_HEDGE_ROUTES_LOCK = threading.Lock()
_LIVE_HEAD_HEDGE_ROUTE_TTL_SECONDS = 15 * 60.0
_LIVE_HEAD_HEDGE_ROUTE_LIMIT = 4096


def _reserve_live_head_hedge_route(names: Any, deployment_id: Any) -> None:
    """Reserve the route this hedge's dispatch selected for the rest of the turn.

    Called from the selection hook, so it runs for the deployment the router
    actually picked rather than for the route the hedge asked for.  A hedge
    that walks on re-reserves under the same names and thereby frees the
    deployment it just failed; one turn has at most one live hedge (the claim
    above), so the names name one reservation.
    """

    if not isinstance(names, (list, tuple)) or not names:
        return
    if not isinstance(deployment_id, str) or not deployment_id.strip():
        return
    deployment_id = deployment_id.strip()
    now = time.time()
    with _LIVE_HEAD_HEDGE_ROUTES_LOCK:
        for name, (_reserved, reserved_at) in list(_LIVE_HEAD_HEDGE_ROUTES.items()):
            if now - reserved_at > _LIVE_HEAD_HEDGE_ROUTE_TTL_SECONDS:
                _LIVE_HEAD_HEDGE_ROUTES.pop(name, None)
        for name in names:
            if isinstance(name, str) and name.strip():
                _LIVE_HEAD_HEDGE_ROUTES[name] = (deployment_id, now)
        if len(_LIVE_HEAD_HEDGE_ROUTES) > _LIVE_HEAD_HEDGE_ROUTE_LIMIT:
            oldest = sorted(
                _LIVE_HEAD_HEDGE_ROUTES.items(),
                key=lambda item: item[1][1],
            )
            for name, _entry in oldest[
                : len(_LIVE_HEAD_HEDGE_ROUTES) - _LIVE_HEAD_HEDGE_ROUTE_LIMIT
            ]:
                _LIVE_HEAD_HEDGE_ROUTES.pop(name, None)


def _release_live_head_hedge_route(names: Any) -> None:
    """Give the hedge's route back once its dispatch has settled.

    Every ending goes through here -- the hedge wins or loses the race, its
    dispatch raises, or the winner cancels it -- because an entry that outlived
    its hedge would keep a healthy route out of its own turn's later rounds.
    """

    if not isinstance(names, (list, tuple)) or not names:
        return
    with _LIVE_HEAD_HEDGE_ROUTES_LOCK:
        for name in names:
            if isinstance(name, str):
                _LIVE_HEAD_HEDGE_ROUTES.pop(name, None)


def _live_head_hedge_deployment_ids(request_kwargs: Optional[dict]) -> set[str]:
    """The routes this turn's live head hedge is already prefilling.

    A deployment filter must drop these from the turn's other attempts: the
    hedge is silent there for the same reason the attempt would be, and asking
    twice buys one relay's refusal twice.  Empty for another turn and once the
    hedge has settled.  The hedge's own dispatch reads the same set: on its
    first selection nothing is reserved yet, and a later one names the route it
    just left.
    """

    if not isinstance(request_kwargs, dict):
        return set()
    names = _head_hedge_request_names(request_kwargs)
    if not names:
        return set()
    now = time.time()
    reserved: set[str] = set()
    with _LIVE_HEAD_HEDGE_ROUTES_LOCK:
        # Only the names this turn can be known by, not the whole table: this
        # runs for every deployment selection in the process, and a turn's own
        # handful of names is the whole question it asks.
        for name in names:
            entry = _LIVE_HEAD_HEDGE_ROUTES.get(name)
            if entry is None:
                continue
            deployment_id, reserved_at = entry
            if now - reserved_at > _LIVE_HEAD_HEDGE_ROUTE_TTL_SECONDS:
                continue
            reserved.add(deployment_id)
    return reserved


def _release_head_hedge_race(request_kwargs: Optional[dict]) -> None:
    """Give this turn's race slot back after a sibling ended without a head.

    The claim exists so a turn runs one sibling *at a time*, not one sibling
    *ever*.  A dispatch that failed produced no head and no row of its own, so
    nothing about the turn is served by keeping the slot: only the next race --
    the replacement for the sibling that just died -- is blocked by it.  The
    turn's ``dispatched`` count is kept, so giving the slot back cannot buy an
    unbounded number of prefills.  A sibling that *won* keeps its claim; the
    turn is answered and no further prefill should be bought.
    """

    names = _head_hedge_request_names(request_kwargs)
    if not names:
        return
    def release(requests: dict) -> None:
        for name in names:
            entry = requests.get(name)
            if entry is not None:
                entry[2] = False

    _head_hedge_state_update(release)


def _claim_head_hedge_race(request_kwargs: Optional[dict]) -> bool:
    """Claim this turn's sibling slot; False when a race already holds it.

    Internal metadata preserves the request identity across wrapper layers,
    peer attempts and worker reconnects.
    """

    names = _head_hedge_request_names(request_kwargs)
    if not names:
        return True
    now = time.time()
    limit = _head_hedge_sibling_limit(request_kwargs)

    def claim(requests: dict) -> bool:
        for name, entry in list(requests.items()):
            if now - entry[0] > _HEAD_HEDGED_REQUEST_TTL_SECONDS:
                requests.pop(name, None)
        entries = [requests.get(name) for name in names]
        if any(entry is not None and entry[2] for entry in entries):
            return False
        dispatched = max(
            (entry[1] for entry in entries if entry is not None), default=0
        )
        if dispatched >= limit:
            return False
        for name in names:
            requests[name] = [now, dispatched + 1, True]
        if len(requests) > _HEAD_HEDGED_REQUEST_LIMIT:
            oldest = sorted(
                requests.items(), key=lambda item: item[1][0]
            )
            for name, _entry in oldest[
                : len(requests) - _HEAD_HEDGED_REQUEST_LIMIT
            ]:
                requests.pop(name, None)
        return True

    return _head_hedge_state_update(claim)


def _stream_hedge_eligible(request_data: dict) -> bool:
    """Whether this turn's first attempt may race a sibling on its own wire."""

    if not isinstance(request_data, dict):
        return False
    if request_data.get("stream") is not True:
        return False
    if request_data.get("specific_deployment") is True:
        return False
    if _request_is_image_generation(request_data):
        # A lost race would generate a second image, not a second prefill.
        return False
    if _responses_request_module._request_has_prompt_cache_key(request_data):
        # A hedge sends the same replay to another deployment, defeating the
        # cache namespace and potentially sending encrypted reasoning to an
        # account that did not mint it. Let normal route failure advance the
        # request instead of racing a warm prefix onto a cold account.
        return False
    # A Responses request rebuilt by LiteLLM may lose its endpoint/call-type
    # markers while retaining the native ``input`` body. The stream helper
    # already treats that shape as a Responses stream; using the stricter API
    # predicate here silently disabled both head and first-frame hedges for
    # long Codex replays (the request then waited on one route until timeout).
    # Native Anthropic Messages has its own dispatch method, but it is still a
    # replayable streaming wire and must participate in the same sibling race.
    if not _request_is_responses_stream(request_data) and (
        _streaming_error_fallback_method_name(request_data)
        not in {"acompletion", "anthropic_messages"}
    ):
        return False
    if _routing_module._stream_hedge_delay_seconds() <= 0:
        return False
    metadata = _request_context_module._request_metadata_dict(
        request_data, "litellm_metadata"
    ) or {}
    if _is_head_hedge_attempt(request_data):
        # This attempt *is* the hedge. One slow turn must not fan out.  The
        # context value is what makes this hold for layers LiteLLM rebuilds
        # the kwargs of; the payload marker alone was lost there on 2026-11-20
        # and one replay asked three siblings inside four seconds.
        return False
    if _responses_request_module._request_already_attempted_streaming_error_fallback(
        request_data
    ):
        return False
    if metadata.get(_ROUTE_RECOVERY_POLL_METADATA_KEY) is True:
        return False
    if _routing_module._request_group_deployment_count(request_data) == 1:
        return False
    return True


async def _head_hedge(request_data: dict) -> Any:
    primary_request = request_data.copy()
    _routing_module._apply_current_selected_deployment_to_request(primary_request)
    return await _dispatch_stream_hedge(primary_request, stage="head")


def _adopt_head_hedge_winner(
    request_data: dict,
    response: Any,
    payload: dict,
) -> None:
    """Make the sibling that answered first this turn's route.

    The winning dispatch ran in its own task, so the route it selected lives on
    the response's marker rather than in this context.  Everything downstream --
    cooldowns, exclusions, the request log's route key -- reads that identity
    from the request, so it is written back onto this turn here.
    """

    marker = _routing_module._selected_deployment_marker_from_response(response)
    if marker is None:
        marker = _routing_module._selected_deployment_request_marker(payload)
    if isinstance(marker, dict):
        _system_prompt_guard_module.carry_state_to_marker(payload, marker)
        _system_prompt_guard_module.carry_state_to_marker(request_data, marker)
        marker[_HEAD_HEDGE_METADATA_KEY] = True
        _routing_module._merge_request_routing_state_into_selected_deployment_marker(
            marker,
            payload,
        )
        _routing_module._apply_selected_deployment_marker_to_request(
            request_data,
            marker,
        )
        _CURRENT_SELECTED_DEPLOYMENT.set(marker)
        selected_box = _CURRENT_SELECTED_DEPLOYMENT_BOX.get()
        if isinstance(selected_box, dict):
            selected_box["marker"] = marker
        _system_prompt_guard_module.adopt_state_from_marker(request_data, marker)
        _routing_module._remember_attempt_route(request_data, marker)
    _trace_module._request_route_trace(
        "stream_hedge_won",
        request_data,
        stage="head",
        deployment_id=_routing_module._deployment_id_from_request(request_data),
    )


async def _await_upstream_dispatch_with_head_hedge(
    awaitable: Any,
    request_data: dict,
    *,
    fallback_budget_seconds: float = 0.0,
    per_attempt_budget: bool = False,
) -> Any:
    """Await one attempt's dispatch, racing a sibling once the delay passes.

    The first *response head* wins, not the first frame: for this gateway's
    heavy replays the head is the whole wait.  The attempt that loses is closed
    and its concurrency slot released.  If it never produced a head, the loss
    is charged as one ordinary failure -- a hung route that keeps losing must
    not keep being selected first and keep costing a duplicate prefill -- but
    it is not the turn's failure: the sibling already won it.
    """

    _head_hedge_request_names(request_data)
    delay = _routing_module._head_hedge_delay_seconds(request_data)
    budget_seconds = _routing_module._upstream_dispatch_budget_seconds(request_data)
    if budget_seconds <= 0:
        budget_seconds = fallback_budget_seconds
    if not _stream_hedge_eligible(request_data):
        if per_attempt_budget:
            return await awaitable
        return await _await_upstream_dispatch(
            awaitable, request_data, fallback_budget_seconds=fallback_budget_seconds,
        )

    # Keep the attempt's marker where this task can still read it: the primary
    # below runs in a child task, whose context is a copy.
    primary_box = _CURRENT_SELECTED_DEPLOYMENT_BOX.get()
    if not isinstance(primary_box, dict):
        primary_box = {}
        _CURRENT_SELECTED_DEPLOYMENT_BOX.set(primary_box)
    primary = asyncio.ensure_future(awaitable)
    hedge = None
    #: Every sibling this turn dispatched, in dispatch order.  ``hedge`` is only
    #: the one still in flight; the losers list below must cover the ones that
    #: already ended without a head as well, or their rows and slots leak.
    siblings: list = []
    winner = None
    primary_lost_without_a_head = False
    hedge_started = False
    client_abandoned = False
    sibling_limit = _head_hedge_sibling_limit(request_data, stage="head")
    try:
        async with asyncio.timeout(None if per_attempt_budget or budget_seconds <= 0 else budget_seconds) as timeout:
            done, _ = await asyncio.wait({primary}, timeout=delay)
            if done:
                result = primary.result()
                winner = primary
                return result
            hedge = asyncio.create_task(_head_hedge(request_data))
            siblings.append(hedge)
            siblings_started = 1
            hedge_started = True
            pending = {primary, hedge}
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if primary in done:
                    if not primary.cancelled() and primary.exception() is None:
                        winner = primary
                        return primary.result()
                if hedge is not None and hedge in done and not hedge.cancelled():
                    hedge_result = hedge.result()
                    if hedge_result is not None and hedge_result is not _SIBLING_DIED:
                        winner = hedge
                        primary_lost_without_a_head = not primary.done()
                        return hedge_result[0]
                    # The sibling ended without a head -- it failed, or there
                    # was no other route to ask -- and it took its claim with
                    # it.  A failed sibling says nothing about the primary, so
                    # the primary keeps running; but leaving it alone until its
                    # whole budget expires hides every remaining candidate.
                    # Keep advancing within this group's finite sibling pool.
                    sibling_died = hedge_result is _SIBLING_DIED
                    hedge = None
                    if (
                        sibling_died
                        and siblings_started < sibling_limit
                        and not primary.done()
                    ):
                        hedge = asyncio.create_task(_head_hedge(request_data))
                        siblings.append(hedge)
                        siblings_started += 1
                        pending.add(hedge)
            return primary.result()
    except asyncio.CancelledError:
        # A reader closing the turn cancels this await.  The hedge already
        # started, so this attempt had already missed the head-hedge trigger;
        # if it still has no head, that is the same slow-route evidence a lost
        # race gives, only without a winner.  Do not read a worker retirement
        # as the reader leaving: that ending belongs to the restart path.
        client_abandoned = not _routing_module._proxy_shutdown_in_progress()
        raise
    except TimeoutError:
        if timeout.expired():
            raise _stream_start_timeout_exception(
                request_data,
                start_seconds=budget_seconds,
                saw_chunk=False,
                buffered_chunks=0,
                phase=_STREAM_START_TIMEOUT_DISPATCH_PHASE,
            ) from None
        raise
    finally:
        primary_pending_at_cancel = not primary.done()
        losers = [
            task
            for task in [primary, *siblings]
            if task is not None and task is not winner
        ]
        for task in losers:
            if winner is not None and not task.done():
                # The race ended here, not with a client leaving: this task
                # produced no head and will get no terminal callback.  The
                # mark covers the primary too -- when the hedge wins, the
                # router itself cancels the primary, and the dispatch layer
                # that closes a cancelled attempt's row must be able to name
                # that ending instead of reading every cancellation it did not
                # start as "the client stopped" (live 2026-12-11 05:43 on the
                # gateway: two turns the hedge answered, both primary rows
                # reading 客户端已停止 next to the cooldown their losses
                # earned).
                setattr(task, "_young_router_hedge_lost", True)
            if not task.done():
                task.cancel()
        for task, result in zip(losers, await asyncio.gather(*losers, return_exceptions=True)):
            if task is primary:
                if not isinstance(result, BaseException):
                    await _close_async_iterator_safely(result)
                if winner is None or winner is not primary:
                    primary_request = request_data.copy()
                    if _routing_module._apply_current_selected_deployment_to_request(
                        primary_request, selected_box=primary_box
                    ) or _routing_module._deployment_id_from_request(primary_request):
                        _routing_module._release_request_concurrency_slots(primary_request, deployment_only=True)
                if winner is not None and winner is not primary and (
                    isinstance(result, asyncio.CancelledError)
                    or not isinstance(result, BaseException)
                ):
                    _settle_head_hedge_row(primary_box.get("marker"))
            elif result is not None and result is not _SIBLING_DIED and not isinstance(result, BaseException):
                response, payload = result
                marker = _routing_module._selected_deployment_marker_from_response(response)
                if winner is not None:
                    # This hedge answered with a head but the primary's head won
                    # first.  Its row is real, and the outcome of the race is
                    # what the row should say -- not the stale window.
                    _settle_head_hedge_row(marker)
                await _close_async_iterator_safely(response)
                _routing_module._apply_selected_deployment_marker_to_request(payload, marker)
                if _routing_module._deployment_id_from_request(payload):
                    _routing_module._release_request_concurrency_slots(payload, deployment_only=True)
        if winner is not None and winner is not primary:
            if primary_lost_without_a_head:
                _charge_lost_head_race(
                    request_data, primary_box, delay_seconds=delay
                )
            _adopt_head_hedge_winner(request_data, *winner.result())
        elif (
            winner is None
            and client_abandoned
            and hedge_started
            and primary_pending_at_cancel
        ):
            # The reader left while this route still had no head, after the
            # hedge's trigger had already passed.  The row keeps its
            # ``client_disconnect`` ending; the route gets the ordinary
            # head-race charge so two abandoned turns park it instead of
            # selecting it first forever (live 2026-12-10 03:31: the order-0
            # gemini route held 39 s without a head, then the client left).
            _charge_lost_head_race(
                request_data,
                primary_box,
                delay_seconds=delay,
                message=(
                    "young router head race abandoned after "
                    f"{delay:g}s without a response head"
                ),
                phase=_STREAM_START_TIMEOUT_HEDGE_ABANDONED_PHASE,
            )


def _charge_lost_head_race(
    request_data: dict,
    primary_box: dict,
    *,
    delay_seconds: float,
    message: Optional[str] = None,
    phase: str = _STREAM_START_TIMEOUT_HEDGE_LOSS_PHASE,
) -> None:
    """Charge a route that produced no head while a sibling's head won.

    Losing the race is not a timeout and does not end the turn, so the losing
    route is not handled by the failure path.  But a route that keeps losing
    has produced nothing for the whole hedge delay, and leaving it uncharged
    would keep it first in the next selection and keep paying a duplicate
    prefill. A confirmed loss uses the configured parallel-route threshold
    (one strike by default) and the ordinary cooldown duration.
    """

    primary_request = request_data.copy()
    if not _routing_module._apply_current_selected_deployment_to_request(
        primary_request, selected_box=primary_box
    ) and not _routing_module._deployment_id_from_request(primary_request):
        return
    exception = TimeoutError(
        message
        or f"young router head race lost after {delay_seconds:g}s without a response head"
    )
    try:
        exception.status_code = 504  # type: ignore[attr-defined]
        exception.body = {  # type: ignore[attr-defined]
            "reason": "stream_start_timeout",
            "phase": phase,
            "start_seconds": delay_seconds,
            "saw_chunk": False,
            "buffered_chunks": 0,
        }
        setattr(
            exception,
            _STREAM_START_TIMEOUT_PHASE_ATTR,
            phase,
        )
    except Exception:
        pass
    # This marks the lost hop and records the one ordinary failure; the
    # recorder inside it is the single accounting path, so calling the
    # recorder again here would charge the same race twice.  The attempt's
    # context may still hold the winner's marker (the hedge adopted it), and
    # the marker applies the context value over the request; clear it for the
    # call so the primary's box is what names the route.
    marker_token = _CURRENT_SELECTED_DEPLOYMENT.set(None)
    try:
        _routing_module._mark_exception_for_deployment_failover(
            exception, primary_request
        )
    finally:
        _CURRENT_SELECTED_DEPLOYMENT.reset(marker_token)


async def _settle_task(task: Optional["asyncio.Task[Any]"]) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _hedged_first_chunk(
    iterator: Any,
    request_data: dict,
    *,
    start_timeout_seconds: float,
) -> tuple[Any, list[Any], Optional[dict]]:
    """Read the opening frames, hedging onto a sibling once the delay passes.

    Returns the iterator the rest of this attempt must read (the first one, or
    the hedge that won), its buffered frames, and the hedge's payload when the
    hedge won -- its route identity is applied to the request there.

    The hedge is dispatched *concurrently* with this attempt: its own dispatch
    (upload plus the wait for the response head) is the same slow phase, so
    awaiting it here would stop reading the attempt that may answer first.  A
    hedge that cannot be dispatched, raises, or ends without a frame is not a
    turn failure: the first attempt is still running and the caller keeps
    waiting on it.
    """

    if not _stream_hedge_eligible(request_data):
        # One caller checks this before entering, but the helper must not race
        # an image turn if another one ever calls it directly.
        return iterator, [await iterator.__anext__()], None
    delay = _routing_module._stream_hedge_delay_seconds()
    current_deployment_id = _routing_module._deployment_id_from_request(request_data)
    primary_request = request_data.copy()
    primary_id = _hedge_primary_request_id(request_data)
    primary_attempt = _state_module._in_flight_attempt(primary_id, deployment_id=current_deployment_id)
    started_at = time.monotonic()
    chat = _streaming_error_fallback_method_name(request_data) == "acompletion"
    bridge_opening = (
        _request_uses_native_event_stream(request_data)
        and _antigravity_module.is_bridge_tool_request(request_data)
    )
    idle_seconds = _resolved_stream_timeout_seconds(
        request_data, "stream_idle_timeout_seconds", _routing_module._stream_idle_timeout_seconds_for_request,
    ) if chat else 0.0

    async def read_opening(source: Any, frames: list[Any], attempt_request: dict) -> None:
        timeout = asyncio.timeout(None)
        try:
            async with timeout:
                while True:
                    chunk = await source.__anext__()
                    frames.append(chunk)
                    if not chat or _stream_chunk_has_meaningful_delta(chunk) or _stream_chunk_is_native_terminal(chunk):
                        return
                    # A Chat relay can send just the assistant role as soon as
                    # it has a head. Keep the idle deadline for that attempt,
                    # but let output, not the role, decide the sibling race.
                    for frame in _stream_chunk_dumps(chunk):
                        error = _stream_chunk_error_exception(frame)
                        if error is not None:
                            raise error
                        if _stream_chunk_is_native_terminal(frame):
                            return
                    if len(frames) == 1 and idle_seconds > 0:
                        timeout.reschedule(asyncio.get_running_loop().time() + idle_seconds)
        except TimeoutError:
            if (source is iterator or bridge_opening) and timeout.expired():
                if not frames:
                    raise _stream_start_timeout_exception(
                        attempt_request, start_seconds=start_timeout_seconds, saw_chunk=False, buffered_chunks=0,
                    ) from None
                raise _stream_idle_timeout_exception(
                    attempt_request, idle_seconds=idle_seconds, saw_chunk=True,
                ) from None
            raise

    def remaining() -> Optional[float]:
        if start_timeout_seconds <= 0:
            return None
        return max(0.0, start_timeout_seconds - (time.monotonic() - started_at))

    primary_frames: list[Any] = []
    hedge_frames: list[Any] = []
    primary_task = asyncio.create_task(read_opening(iterator, primary_frames, request_data))
    primary_error: Optional[Exception] = None
    hedge_dispatch_task: Optional[asyncio.Task[Any]] = None
    hedge_task: Optional[asyncio.Task[Any]] = None
    hedge_iterator = None
    hedge_response = None
    hedge_payload: Optional[dict] = None
    hedge_marker: Optional[dict] = None
    hedge_handed_over = False
    hedge_dispatch_consumed = False
    hedge_lost_race = False

    async def abandon_hedge() -> None:
        nonlocal hedge_iterator, hedge_payload, hedge_task, hedge_response, hedge_marker
        await _settle_task(hedge_task)
        marker = hedge_marker or _routing_module._selected_deployment_marker_from_response(
            hedge_response
        )
        if hedge_lost_race:
            # The primary's first frame decided the race; this hedge produced
            # none and will get no terminal callback of its own.
            _settle_head_hedge_row(marker)
        if hedge_iterator is not None:
            await _close_async_iterator_safely(hedge_iterator)
        if hedge_response is not hedge_iterator:
            await _close_async_iterator_safely(hedge_response)
        if hedge_payload is not None:
            if marker is not None:
                _routing_module._apply_selected_deployment_marker_to_request(
                    hedge_payload, marker
                )
                _routing_module._release_request_concurrency_slots(
                    hedge_payload, deployment_only=True
                )
        hedge_iterator = None
        hedge_payload = None
        hedge_task = None
        hedge_response = None
        hedge_marker = None

    try:
        # Phase one: wait the hedge delay (never past this attempt's own first
        # frame budget) for the attempt that is already running.
        budget = remaining()
        first_wait = min(delay, budget) if budget is not None else delay
        if first_wait > 0:
            done, _pending = await asyncio.wait({primary_task}, timeout=first_wait)
            if done:
                primary_task.result()
                return iterator, primary_frames, None
        pending: set = {primary_task}
        siblings_started = 0
        budget = remaining()
        if budget is None or budget > 0:
            hedge_dispatch_task = asyncio.create_task(_dispatch_stream_hedge(request_data))
            siblings_started = 1
            pending.add(hedge_dispatch_task)
        while pending:
            budget = remaining()
            if budget is not None and budget <= 0:
                break
            done, _pending = await asyncio.wait(
                pending,
                return_when=asyncio.FIRST_COMPLETED,
                timeout=budget,
            )
            if not done:
                break
            if primary_task in done:
                pending.discard(primary_task)
                try:
                    primary_task.result()
                except Exception as exc:
                    if not (
                        bridge_opening
                        and pending
                        and _routing_module._is_streaming_error_fallback_eligible(exc, request_data)
                    ):
                        raise
                    # Keep waiting on the in-flight sibling when the primary
                    # produced only a role frame and then stalled.
                    primary_error = exc
                else:
                    hedge_lost_race = True
                    return iterator, primary_frames, None
            if hedge_dispatch_task is not None and hedge_dispatch_task in done:
                pending.discard(hedge_dispatch_task)
                hedge = None
                try:
                    hedge = hedge_dispatch_task.result()
                except Exception as exc:
                    _trace_module._request_route_trace(
                        "stream_hedge_error", request_data,
                        exception=_routing_module._trace_exception(exc),
                    )
                hedge_dispatch_consumed = True
                sibling_died = hedge is _SIBLING_DIED
                if hedge is None or sibling_died:
                    # Nothing to race with; the first attempt still owns the
                    # turn and its remaining budget is unchanged.  A sibling
                    # that died on the way to a response gave its slot back
                    # (see ``_release_head_hedge_race``), so the turn asks one
                    # replacement rather than waiting out its budget on a
                    # route that may never answer.
                    if primary_error is None and sibling_died and siblings_started < _head_hedge_sibling_limit(request_data):
                        budget = remaining()
                        if budget is None or budget > 0:
                            hedge_dispatch_task = asyncio.create_task(
                                _dispatch_stream_hedge(request_data)
                            )
                            siblings_started += 1
                            hedge_dispatch_consumed = False
                            pending.add(hedge_dispatch_task)
                    continue
                hedge_response, hedge_payload = hedge
                hedge_iterator = hedge_response.__aiter__()
                hedge_frames = []
                hedge_marker = (
                    _routing_module._selected_deployment_marker_from_response(hedge_response)
                    or _routing_module._selected_deployment_request_marker(hedge_payload)
                )
                context = None
                if bridge_opening:
                    context = copy_context()
                    context.run(_CURRENT_SELECTED_DEPLOYMENT.set, hedge_marker)
                    context.run(_CURRENT_SELECTED_DEPLOYMENT_BOX.set, {"marker": hedge_marker})
                hedge_task = asyncio.create_task(
                    read_opening(hedge_iterator, hedge_frames, hedge_payload), context=context,
                )
                pending.add(hedge_task)
                continue
            if hedge_task is not None and hedge_task in done:
                pending.discard(hedge_task)
                if hedge_task.cancelled():
                    await abandon_hedge()
                    continue
                hedge_error = hedge_task.exception()
                if hedge_error is None:
                    _routing_module._apply_selected_deployment_marker_to_request(
                        request_data, hedge_marker
                    )
                    if hedge_marker is not None:
                        # This task's context still names the first attempt; the
                        # frames that follow belong to the hedge, so the context
                        # has to say so as well.
                        _routing_module._remember_selected_deployment(
                            hedge_marker,
                            surface=str(hedge_marker.get("surface") or ""),
                        )
                        # Rebuilding the marker above copies route fields only.
                        # The winner owns a different log row from the parent.
                        _routing_module._remember_pending_request_log_id(
                            _routing_module._pending_request_log_id_from_marker(hedge_marker)
                        )
                    await _settle_task(primary_task)
                    await _close_async_iterator_safely(iterator)
                    _routing_module._release_request_concurrency_slots(
                        primary_request, deployment_only=True
                    )
                    if primary_error is None and primary_attempt is not None:
                        _state_module._settle_hedge_request(primary_id, attempt=primary_attempt)
                    hedge_handed_over = True
                    _trace_module._request_route_trace(
                        "stream_hedge_won", request_data,
                        stage="first_frame",
                        hedge_deployment_id=_routing_module._deployment_id_from_request(
                            hedge_payload or {}
                        ),
                        primary_deployment_id=current_deployment_id,
                    )
                    return hedge_iterator, hedge_frames, hedge_payload
                # The hedge's own failure says nothing about this turn.
                _trace_module._request_route_trace(
                    "stream_hedge_error", request_data,
                    exception=_routing_module._trace_exception(hedge_error),
                )
                if bridge_opening:
                    _state_module._close_abandoned_recent_request(
                        _routing_module._pending_request_log_id_from_marker(hedge_marker)
                    )
                await abandon_hedge()
                # It answered with a head and then died before a frame: the
                # route produced nothing for this turn, so its race slot is
                # free again (``_release_head_hedge_race``) and the turn asks
                # one replacement instead of waiting out its budget.
                _release_head_hedge_race(request_data)
                if primary_error is None and siblings_started < _head_hedge_sibling_limit(request_data):
                    budget = remaining()
                    if budget is None or budget > 0:
                        hedge_dispatch_task = asyncio.create_task(
                            _dispatch_stream_hedge(request_data)
                        )
                        siblings_started += 1
                        hedge_dispatch_consumed = False
                        pending.add(hedge_dispatch_task)
                continue
        if primary_error is not None:
            raise primary_error
        raise _stream_start_timeout_exception(
            request_data,
            start_seconds=start_timeout_seconds,
            saw_chunk=bool(primary_frames),
            buffered_chunks=len(primary_frames),
        )
    finally:
        if hedge_dispatch_task is not None and hedge_lost_race:
            # The primary delivered a frame while the sibling still had no
            # response object from which to recover its pending row's ID.
            setattr(hedge_dispatch_task, "_young_router_hedge_lost", True)
        await _settle_task(hedge_dispatch_task)
        await _settle_task(primary_task)
        if not hedge_handed_over:
            # Dispatch and the primary read may complete in the same event-loop
            # turn. The returned stream still needs closing even if the primary
            # was selected before the dispatch result was consumed.
            if (
                hedge_response is None
                and hedge_dispatch_task is not None
                and not hedge_dispatch_consumed
                and not hedge_dispatch_task.cancelled()
            ):
                try:
                    dispatched = hedge_dispatch_task.result()
                except Exception:
                    dispatched = None
                if dispatched is not None:
                    hedge_response, hedge_payload = dispatched
            await abandon_hedge()


_OPENING_SUMMARY_WAIT_SECONDS = 0.5
_OPENING_SUMMARY_MAX_FRAMES = 128


async def _guard_opening_summary(
    source: AsyncIterator[Any], request_data: dict,
) -> AsyncIterator[Any]:
    """Keep a failed preamble inside the existing uncommitted start buffer."""
    async for chunk in source:
        if _stream_chunk_type(chunk) == "response.reasoning_summary_text.delta":
            break
        yield chunk
        if _stream_chunk_has_delivered_output(chunk, request_data):
            return
    else:
        return

    # Some large replays emit a short summary followed immediately by a 500.
    # Once the first delta reaches Codex, even that summary forbids a replay.
    # Bound the whole wait, not each delta, and keep the in-flight read alive
    # when the deadline releases a healthy stream.
    held = [chunk]
    started = time.monotonic()
    deadline = started + _OPENING_SUMMARY_WAIT_SECONDS
    pending = None
    try:
        while len(held) < _OPENING_SUMMARY_MAX_FRAMES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            pending = asyncio.create_task(anext(source))
            done, _ = await asyncio.wait({pending}, timeout=remaining)
            if not done:
                break
            chunk = pending.result()
            pending = None
            kind = _stream_chunk_type(chunk)
            if kind in ("error", "response.failed") and not _is_young_router_terminal_failure_event(chunk):
                exception = _stream_chunk_priority_error_exception(chunk, request_data)
                if exception is not None:
                    raise exception
            held.append(chunk)
            if not _web_search_native_module._is_public_reasoning_summary_stream_event(kind):
                break
    except StopAsyncIteration:
        return
    except Exception:
        _trace_module._request_route_trace(
            "responses_opening_summary_discarded", request_data,
            buffered_chunks=len(held), elapsed_ms=round((time.monotonic() - started) * 1000),
        )
        raise
    else:
        for frame in held:
            yield frame
        if pending is not None:
            try:
                yield await pending
            except StopAsyncIteration:
                return
    finally:
        await _cancel_pending_read(pending)


async def _stream_with_idle_timeout(
    response: Any,
    request_data: dict,
    *,
    initial_chunk_count: int = 0,
) -> AsyncIterator[Any]:
    iterator_box = [response.__aiter__()]
    reader = _stream_with_idle_timeout_reader(
        iterator_box, request_data, initial_chunk_count=initial_chunk_count
    )
    try:
        if _request_is_responses_stream(request_data) and not _responses_request_module._request_has_structured_codex_compaction(request_data):
            async with aclosing(_without_upstream_placeholder_frames(reader, request_data)) as filtered:
                if (
                    not initial_chunk_count
                    and _codex_contract_module._is_codex_responses_request(request_data)
                    and _routing_module._request_is_heavy_replay(request_data)
                ):
                    async with aclosing(_guard_opening_summary(filtered, request_data)) as opening:
                        async for chunk in opening:
                            yield chunk
                async for chunk in filtered:
                    yield chunk
        else:
            async for chunk in reader:
                yield chunk
    finally:
        await _close_async_iterator_safely(reader)
        await _close_async_iterator_safely(iterator_box[0])


async def _without_upstream_placeholder_frames(
    source: AsyncIterator[Any], request_data: dict,
) -> AsyncIterator[Any]:
    # Filter the upstream attempt before any start buffer, recovery, or output
    # limit compatibility path can count a placeholder as a delivered answer.
    notes = _historical_note_module.StreamNotes()
    transcript = (
        _responses_transcript_module.StreamTranscript.for_replay(request_data.get("input"))
        if _codex_contract_module._is_codex_responses_request(request_data) else None
    )

    def finish():
        if transcript is not None:
            for frame, event in transcript.finish():
                yield from notes.feed(frame, event)
        yield from notes.finish()

    try:
        async for chunk in source:
            frames = _stream_chunk_dumps(chunk)
            if not frames:
                yield chunk
                continue
            for event in frames:
                frame = chunk if len(frames) == 1 else _json_stream_event(event)
                candidates = transcript.feed(frame, event) if transcript is not None else ((frame, event),)
                for frame, event in candidates:
                    response = event.get("response")
                    if isinstance(response, dict) and (
                        _responses_stream_chunk_is_completed(event) or _responses_stream_chunk_is_incomplete_terminal(event)
                    ):
                        output = response.get("output")
                        for released in notes.finish(output if isinstance(output, list) else ()):
                            yield released
                        clean = _historical_note_module.clean_response(response)
                        if clean is not response or notes.saw_note:
                            if _responses_stream_chunk_is_completed(event) and not notes.has_answer():
                                # An explicit commentary item is progress, not the
                                # final answer. Its text mirror is not a second answer.
                                remaining = clean.get("output") or []
                                has_result = any(
                                    isinstance(item, dict) and item.get("phase") != "commentary"
                                    and (_response_item_has_assistant_text(item) or _stream_output_item_is_tool_call(item.get("type")))
                                    for item in remaining
                                ) or (not remaining and bool((clean.get("output_text") or "").strip()))
                                if not has_result:
                                    raise _historical_note_module.MissingAnswer()
                        if clean is not response:
                            frame = _json_stream_event({**event, "response": clean})
                    for released in notes.feed(frame, event):
                        yield released
    except Exception:
        for released in finish():
            yield released
        raise
    finally:
        if transcript is not None and (transcript.scanner.results or transcript.control_messages):
            _trace_module._request_route_trace(
                "codex_responses_tool_transcript_removed", request_data,
                result_blocks=transcript.scanner.results,
                empty_messages=len(transcript.removed_indices) - transcript.control_messages,
                control_messages=transcript.control_messages,
            )
    for released in finish():
        yield released


async def _stream_with_idle_timeout_reader(
    iterator_box: list,
    request_data: dict,
    *,
    initial_chunk_count: int,
) -> AsyncIterator[Any]:
    idle_timeout_seconds = _resolved_stream_timeout_seconds(
        request_data,
        "stream_idle_timeout_seconds",
        _routing_module._stream_idle_timeout_seconds_for_request,
    )
    start_timeout_seconds = _resolved_stream_timeout_seconds(
        request_data,
        "stream_start_timeout_seconds",
        _routing_module._stream_start_timeout_seconds_for_request,
    )
    iterator = iterator_box[0]
    chunk_count = max(0, initial_chunk_count)
    saw_chunk = chunk_count > 0
    network_wait = False
    hedge_pending = (not saw_chunk) and _stream_hedge_eligible(request_data)
    opening_frames: deque[Any] = deque()
    idle_deadline = (
        time.monotonic() + idle_timeout_seconds
        if saw_chunk and idle_timeout_seconds > 0
        else None
    )
    while True:
        if saw_chunk:
            timeout_seconds = idle_timeout_seconds
            effective_timeout: Optional[float] = (
                max(0.0, idle_deadline - time.monotonic())
                if idle_deadline is not None and not network_wait
                else None
            )
        else:
            timeout_seconds = start_timeout_seconds
            effective_timeout = timeout_seconds if timeout_seconds > 0 else None
        read_timeout = None
        try:
            if hedge_pending:
                hedge_pending = False
                # The helper owns the delay, race and loser's cleanup, and
                # only returns frames from the selected attempt.
                iterator, frames, hedge_payload = await _hedged_first_chunk(
                    iterator,
                    request_data,
                    start_timeout_seconds=start_timeout_seconds,
                )
                iterator_box[0] = iterator
                if hedge_payload is not None:
                    _routing_module._apply_current_selected_deployment_to_request(
                        request_data,
                    )
                opening_frames.extend(frames)
                chunk = opening_frames.popleft()
            elif opening_frames:
                chunk = opening_frames.popleft()
            elif effective_timeout is not None:
                read_timeout = asyncio.timeout(effective_timeout)
                async with read_timeout:
                    chunk = await iterator.__anext__()
            else:
                chunk = await iterator.__anext__()
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            # The delivery guard can read another watchdog-wrapped iterator.
            # Its timeout already owns a stuck row and route verdict. Only this
            # read's own expiry may create a new local timeout here.
            if read_timeout is None or not read_timeout.expired():
                raise
            if not saw_chunk:
                raise _stream_start_timeout_exception(
                    request_data,
                    start_seconds=timeout_seconds,
                    saw_chunk=False,
                    buffered_chunks=chunk_count,
                ) from None
            raise _stream_idle_timeout_exception(
                request_data,
                idle_seconds=timeout_seconds,
                saw_chunk=saw_chunk,
            ) from None
        _raise_if_synthetic_timeout_notice(chunk, request_data)
        _raise_if_leaked_tool_call_markup(chunk, request_data)
        was_saw_chunk = saw_chunk
        was_network_wait = network_wait
        network_wait = _network_wait_after_chunk(network_wait, chunk)
        saw_chunk = True
        chunk_count += 1
        if not was_saw_chunk or (was_network_wait and not network_wait) or _stream_chunk_has_meaningful_delta(chunk):
            idle_deadline = (
                time.monotonic() + idle_timeout_seconds
                if idle_timeout_seconds > 0
                else None
            )
        if (
            _routing_module._FIRST_STREAM_OUTPUT_TIME_KEY not in request_data
            and any(
                _stream_chunk_has_visible_text_output(frame)
                or _stream_chunk_is_public_reasoning_delta(frame, request_data)
                for frame in _stream_chunk_dumps(chunk) or [chunk]
            )
        ):
            observed_at = datetime.now(timezone.utc)
            request_data[_routing_module._FIRST_STREAM_OUTPUT_TIME_KEY] = observed_at
            _routing_module._record_first_stream_output_time(
                request_data,
                observed_at,
            )
        yield chunk

def _should_emit_codex_responses_initial_sse_keepalive(
    request_data: Optional[dict],
) -> bool:
    return bool(
        isinstance(request_data, dict)
        and request_data.get("stream") is True
        and _responses_request_module._request_is_responses_api(request_data)
        and _responses_request_module._request_has_codex_client_evidence(request_data)
        and not _responses_request_module._request_has_structured_codex_compaction(
            request_data
        )
    )

def _codex_responses_initial_sse_keepalive() -> _JSONStreamEvent:
    # Responses clients parse every ``data:`` payload as JSON.  A bare SSE
    # comment yielded by the hook would be re-framed by the proxy as a data
    # payload (``data: : young_router ...``), aborting the client stream
    # before ``response.completed``.  Use a parseable Responses event instead.
    return _JSONStreamEvent(
        {
            "type": "response.metadata",
            "metadata": {"phase": "initial_wait"},
        }
    )

def _is_codex_responses_initial_sse_keepalive(chunk: Any) -> bool:
    if isinstance(chunk, dict) and chunk.get("type") == "response.metadata":
        metadata = chunk.get("metadata")
        return isinstance(metadata, dict) and metadata.get("phase") == "initial_wait"
    return False

async def _cancel_pending_read(task: Optional[asyncio.Task[Any]]) -> None:
    """Cancel and settle one in-flight upstream read without letting it raise."""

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

async def _yield_codex_responses_initial_keepalive_stream(
    response: Any,
    request_data: dict,
) -> AsyncIterator[Any]:
    """Open a Codex Responses SSE stream before a slow upstream first event.

    The pending upstream read is deliberately shielded while the local metadata
    event opens the downstream SSE response.  The original first-event deadline
    still applies to that same read, so a keepalive never turns an upstream
    first-event timeout into an indefinitely live stream.
    """

    iterator = _stream_with_idle_timeout(response, request_data).__aiter__()
    start_timeout_seconds = _resolved_stream_timeout_seconds(
        request_data,
        "stream_start_timeout_seconds",
        _routing_module._stream_start_timeout_seconds_for_request,
    )
    deadline = (
        time.monotonic() + start_timeout_seconds
        if start_timeout_seconds > 0
        else None
    )
    next_chunk_task: Optional[asyncio.Task[Any]] = asyncio.create_task(
        iterator.__anext__()
    )
    emitted_keepalive = False

    async def cancel_pending_read() -> None:
        nonlocal next_chunk_task
        task, next_chunk_task = next_chunk_task, None
        await _cancel_pending_read(task)

    try:
        while True:
            task = next_chunk_task
            if task is None:
                return
            if task.done():
                try:
                    first_chunk = task.result()
                except StopAsyncIteration:
                    next_chunk_task = None
                    return
                next_chunk_task = None
                break

            remaining_seconds: Optional[float] = None
            if deadline is not None:
                remaining_seconds = deadline - time.monotonic()
                if remaining_seconds <= 0:
                    await cancel_pending_read()
                    raise _stream_start_timeout_exception(
                        request_data,
                        start_seconds=start_timeout_seconds,
                        saw_chunk=False,
                        buffered_chunks=0,
                    ) from None

            wait_seconds: Optional[float]
            if emitted_keepalive:
                wait_seconds = remaining_seconds
            else:
                wait_seconds = _CODEX_RESPONSES_INITIAL_SSE_GRACE_SECONDS
                if remaining_seconds is not None:
                    wait_seconds = min(wait_seconds, remaining_seconds)

            try:
                if wait_seconds is None:
                    first_chunk = await asyncio.shield(task)
                else:
                    first_chunk = await asyncio.wait_for(
                        asyncio.shield(task),
                        timeout=wait_seconds,
                    )
            except asyncio.TimeoutError:
                if task.done():
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    await cancel_pending_read()
                    raise _stream_start_timeout_exception(
                        request_data,
                        start_seconds=start_timeout_seconds,
                        saw_chunk=False,
                        buffered_chunks=0,
                    ) from None
                if not emitted_keepalive:
                    emitted_keepalive = True
                    yield _codex_responses_initial_sse_keepalive()
                    continue
                await cancel_pending_read()
                raise _stream_start_timeout_exception(
                    request_data,
                    start_seconds=start_timeout_seconds,
                    saw_chunk=False,
                    buffered_chunks=0,
                ) from None
            except StopAsyncIteration:
                next_chunk_task = None
                return
            else:
                next_chunk_task = None
                break

        yield first_chunk
        async for chunk in iterator:
            yield chunk
    finally:
        await cancel_pending_read()
        await _close_async_iterator_safely(iterator)

def _stream_chunk_reasoning_only_text(chunk: Any) -> str:
    """Return the thinking an arriving non-Responses frame carries, if any.

    Chat Completions and Anthropic Messages name their thinking carriers
    differently from a Responses ``*.delta`` event, so the generic branch in
    ``_stream_chunk_has_meaningful_delta`` cannot read them.  A route that
    streams ``reasoning_content`` while it thinks is producing the frames a
    client renders as a live thinking block: that is stream activity, and read
    as silence it tears the turn down as ``stream_idle_timeout`` while the
    route is healthy and still working.
    """

    dumped = _stream_chunk_dump(chunk)
    if not isinstance(dumped, dict):
        return ""
    if _stream_chunk_type(dumped) == "content_block_delta":
        # Anthropic states the thinking carrier in the delta's own ``type``.
        delta = dumped.get("delta")
        if isinstance(delta, dict) and delta.get("type") in {
            "thinking_delta",
            "signature_delta",
        }:
            value = delta.get("thinking") or delta.get("signature")
            return value if isinstance(value, str) else ""
        return ""
    choices = dumped.get("choices")
    if not isinstance(choices, (list, tuple)):
        return ""
    for choice in choices:
        delta = _web_search_native_module._response_item_get(
            choice, "delta"
        )
        if not isinstance(delta, dict):
            continue
        for field in (
            "reasoning_content",
            "reasoning",
            "thinking_blocks",
            "reasoning_items",
        ):
            value = _web_search_native_module._response_item_get(
                delta, field
            )
            if isinstance(value, str):
                if value.strip():
                    return value
            elif value not in (None, "", [], {}):
                return "reasoning"
    return ""

def _stream_chunk_has_meaningful_delta(chunk: Any) -> bool:
    dumps = _stream_chunk_dumps(chunk)
    for dumped in dumps if dumps else [chunk]:
        chunk_type = _stream_chunk_type(dumped)
        if isinstance(chunk_type, str) and chunk_type.endswith(".delta"):
            delta = dumped.get("delta") if isinstance(dumped, dict) else None
            if chunk_type == "response.output_text.delta" and isinstance(delta, str):
                if _responses_output_module._text_has_visible_content(delta):
                    return True
                continue
            if isinstance(delta, str) and delta.strip():
                return True
            if delta not in (None, "", [], {}):
                return True
    if _stream_chunk_reasoning_only_text(chunk).strip():
        return True
    return _stream_chunk_has_visible_output(chunk)

async def _stream_with_selected_deployment_box(
    response: Any,
    selected_deployment_box: dict[str, Any],
) -> AsyncIterator[Any]:
    iterator = response.__aiter__()
    try:
        while True:
            selected_deployment_box_token = _CURRENT_SELECTED_DEPLOYMENT_BOX.set(
                selected_deployment_box
            )
            try:
                chunk = await iterator.__anext__()
            except StopAsyncIteration:
                return
            finally:
                _CURRENT_SELECTED_DEPLOYMENT_BOX.reset(selected_deployment_box_token)
            yield chunk
    finally:
        await _close_async_iterator_safely(iterator)

def _request_is_responses_stream(request_data: Optional[dict]) -> bool:
    return _responses_request_module._request_is_responses_api(request_data) or "input" in (request_data or {})

def _request_supports_streaming_error_fallback(request_data: Optional[dict]) -> bool:
    """Whether this is a streaming request with a route-replay payload.

    This deliberately does not inspect the client or upstream protocol.  The
    selected adapter decides which LiteLLM method emits the replay; routing,
    retry, recovery and cooldown all share this eligibility rule.
    """

    if not isinstance(request_data, dict) or request_data.get("stream") is not True:
        return False
    return request_data.get("input") is not None or request_data.get("messages") is not None

def _dsml_trace(request_data: Optional[dict], **fields: Any) -> None:
    """Record that this answer carried markup the filter rewrote.

    A Messages answer whose ``text_delta`` frames were rewritten is otherwise
    invisible: the client sees the visible half either way, so a filter that
    never ran looks exactly like a route that wrote no markup.
    """

    from . import trace as _trace_module

    try:
        _trace_module._route_trace(
            _anthropic_dsml_module.TRACE_EVENT,
            model=(request_data or {}).get("model"),
            **fields,
        )
    except Exception:
        return


def _request_is_anthropic_messages_stream(request_data: Optional[dict]) -> bool:
    if not _request_supports_streaming_error_fallback(request_data):
        return False
    if _request_is_responses_stream(request_data):
        return False
    return (
        _routing_module._request_client_surface(request_data)
        == _UPSTREAM_URL_SURFACE_ANTHROPIC
    )

def _request_uses_native_event_stream(request_data: Optional[dict]) -> bool:
    """Return true when recovery must preserve a non-Responses SSE wire form."""

    return _request_supports_streaming_error_fallback(
        request_data
    ) and not _request_is_responses_stream(request_data)

def _streaming_error_fallback_method_name(request_data: Optional[dict]) -> Optional[str]:
    request_data = request_data or {}
    if _request_is_responses_stream(request_data):
        return "aresponses"
    if "messages" in request_data:
        if _request_is_anthropic_messages_stream(request_data):
            return "anthropic_messages"
        return "acompletion"
    return None

def _model_route_slug(model: Any) -> Optional[str]:
    if not isinstance(model, str):
        return None
    text = model.strip()
    if not text:
        return None
    if "/" in text:
        text = text.rsplit("/", 1)[-1].strip()
    return text or None

def _should_prefer_selected_route_model(
    payload_model: Any,
    selected_route_model: Any,
) -> bool:
    if not isinstance(payload_model, str) or not payload_model.strip():
        return False
    if not isinstance(selected_route_model, str) or not selected_route_model.strip():
        return False
    if selected_route_model == payload_model:
        return False
    payload_slug = _model_route_slug(payload_model)
    selected_slug = _model_route_slug(selected_route_model)
    return bool(payload_slug and selected_slug and selected_slug != payload_slug)

def _build_streaming_error_fallback_payload(
    request_data: dict,
    *,
    method_name: str,
    allow_repeated_attempt: bool = False,
) -> Optional[dict]:
    if (
        not allow_repeated_attempt
        and _responses_request_module._request_already_attempted_streaming_error_fallback(request_data)
    ):
        return None

    common_keys = (
        "model",
        "tools",
        "tool_choice",
        "temperature",
        "top_p",
        "stream_timeout",
        # A replay is the same caller's silence profile, not this process's
        # default: a continuation that raised its idle budget would otherwise
        # be torn down mid-reasoning on the route that took over.
        "stream_idle_timeout_seconds",
        "stream_start_timeout_seconds",
        "api_base",
        "api_key",
        "api_version",
        "custom_llm_provider",
        "litellm_params",
        "model_info",
        "extra_body",
        "extra_headers",
        "generationConfig",
        _audio_input_module.REQUEST_REFUSALS_KEY,
    )
    responses_keys = (
        "input",
        "instructions",
        "max_output_tokens",
        "truncation",
        "text",
        "include",
        "store",
        "previous_response_id",
        "client_metadata",
        "prompt_cache_key",
        "parallel_tool_calls",
        "reasoning",
        "user",
        "service_tier",
        "seed",
        "stop",
        "response_format",
        "stream_options",
    )
    chat_completion_keys = (
        "messages",
        "n",
        "max_tokens",
        "max_completion_tokens",
        "parallel_tool_calls",
        "reasoning",
        "reasoning_effort",
        "user",
        "service_tier",
        "seed",
        "stop",
        "response_format",
        "stream_options",
        "functions",
        "function_call",
        "modalities",
        "audio",
    )
    anthropic_messages_keys = (
        "messages",
        "max_tokens",
        "stop_sequences",
        "system",
        "thinking",
        "container",
        "top_k",
        "metadata",
    )

    if method_name == "aresponses":
        method_keys = responses_keys
    elif method_name == "anthropic_messages":
        method_keys = anthropic_messages_keys
    else:
        method_keys = chat_completion_keys
    allowed_keys = common_keys + method_keys
    payload: Dict[str, Any] = {}
    for key in allowed_keys:
        if key not in request_data:
            continue
        value = _jsonable(request_data.get(key))
        if value is not None:
            payload[key] = value
    if method_name != "anthropic_messages" and "service_tier" not in payload:
        default_service_tier = (
            _codex_fast_tier_module._codex_fast_default_service_tier(request_data)
        )
        if default_service_tier is not None:
            payload["service_tier"] = default_service_tier

    litellm_metadata = _request_context_module._request_metadata_dict(request_data, "litellm_metadata") or {}
    external_web_search_payload = bool(
        litellm_metadata.get("external_web_search_continuation") is True
        or litellm_metadata.get("external_web_search_synthesis") is True
    )
    selected_route_upstream_model = (
        _responses_execution_module._request_selected_route_upstream_model(request_data)
    )
    request_model_group = _responses_execution_module._request_model_group(request_data)
    selected_model_group = (
        _responses_execution_module._request_selected_deployment_model_group(
            request_data
        )
    )
    original_model_group = _responses_execution_module._request_metadata_model_group(
        request_data
    )
    payload_model = payload.get("model")
    if external_web_search_payload:
        model_group = (
            selected_model_group
            or original_model_group
            or request_model_group
            or payload_model
        )
        if isinstance(model_group, str) and model_group.strip():
            payload["model"] = model_group
    elif not payload.get("model"):
        if isinstance(request_model_group, str) and request_model_group.strip():
            payload["model"] = request_model_group
    elif (
        isinstance(payload_model, str)
        and payload_model.strip()
        and isinstance(selected_route_upstream_model, str)
        and selected_route_upstream_model.strip()
        and selected_route_upstream_model != payload_model
        # Several public groups can share an upstream model ID.
        and payload_model != selected_model_group
        and _should_prefer_selected_route_model(
            payload_model,
            selected_route_upstream_model,
        )
        and (
            litellm_metadata.get(_RESPONSES_CHAT_BRIDGE_ORIGINAL_MODEL_GROUP_KEY)
            == payload_model
            or _routing_module._deployment_route_key_from_request(request_data)
        )
    ):
        explicit_route_model_group = _explicit_route_model_group(request_data)
        if explicit_route_model_group != payload_model:
            payload["model"] = selected_route_upstream_model

    if not payload.get("model"):
        return None
    if method_name == "aresponses" and "input" not in payload:
        return None
    if method_name in {"acompletion", "anthropic_messages"} and "messages" not in payload:
        return None
    if method_name == "anthropic_messages" and "max_tokens" not in payload:
        return None

    metadata = _request_context_module._request_metadata_dict(request_data, "metadata")
    merged_litellm_metadata = litellm_metadata.copy()
    if metadata is not None:
        merged_litellm_metadata.update(metadata)
        if (
            method_name == "anthropic_messages"
            or _responses_request_module._request_allows_upstream_metadata(request_data)
        ):
            payload["metadata"] = metadata.copy()
    bridge_header_names = {
        "x-young-router-client",
        "x-antigravity-conversation-id",
        "x-young-router-antigravity-tool-media",
    }
    for incoming_headers in _responses_request_module._incoming_request_headers(
        request_data
    ):
        carried_headers: dict[str, Any] = {}
        if isinstance(incoming_headers, dict):
            carried_headers = {
                str(key): value
                for key, value in incoming_headers.items()
                if str(key).casefold() in bridge_header_names
            }
        elif isinstance(incoming_headers, (list, tuple)):
            carried_headers = {
                str(key): value
                for key, value in incoming_headers
                if str(key).casefold() in bridge_header_names
            }
        if carried_headers:
            # The fallback is rebuilt from the request body and otherwise loses
            # the bridge identity before Antigravity's completion validator
            # runs. Keep only the bridge markers in internal metadata; they are
            # routing context, not provider parameters.
            merged_litellm_metadata.setdefault("headers", carried_headers)
            break
    for trace_key in ("request_id", "litellm_call_id", "call_id"):
        trace_value = request_data.get(trace_key)
        if isinstance(trace_value, str) and trace_value.strip():
            merged_litellm_metadata.setdefault(trace_key, trace_value)
    merged_litellm_metadata[_STREAM_ERROR_FALLBACK_METADATA_KEY] = True
    payload["litellm_metadata"] = merged_litellm_metadata
    payload["stream"] = True
    # The replay states its protocol here because routing reads this key to
    # classify the retry's client surface; the router dispatch below strips it
    # again before calling (see ``_streaming_error_fallback_dispatch_kwargs``).
    if method_name == "aresponses":
        payload.setdefault("call_type", "aresponses")
    elif method_name == "anthropic_messages":
        payload.setdefault("call_type", "anthropic_messages")
    # This fallback payload does not pass through the ordinary deployment
    # pre-call hook, so the Codex contract steps run here too.  They set the
    # lifecycle state and the tool choice; nothing is written into the prompt.
    for contract_step in _codex_contract_module.CODEX_CONTRACT_REQUEST_STEPS:
        contract_payload = contract_step(payload)
        if contract_payload is not None:
            payload = contract_payload
    compaction_payload = _responses_request_module._with_codex_compaction_controls(payload)
    if compaction_payload is not None:
        payload = compaction_payload
    if (
        method_name == "aresponses"
        and _responses_request_module._request_is_codex_compaction(payload)
    ):
        # Streaming fallback payloads do not pass through the ordinary
        # deployment pre-call hook. Reuse the same Responses surface adapter
        # so unknown gateways receive a schema-valid compaction request while
        # official/native-capable routes keep additional_tools intact.
        from . import responses_surfaces as _responses_surfaces_module

        native_client_tool_payload = (
            _responses_surfaces_module._with_responses_native_client_tool_passthrough(
                payload,
                request_data,
            )
        )
        if native_client_tool_payload is not None:
            payload = native_client_tool_payload
    extra_body_payload = _responses_request_module._with_responses_native_extra_body(payload)
    if extra_body_payload is not None:
        payload = extra_body_payload
    header_payload = _responses_request_module._with_responses_headers(
        payload,
        request_data,
    )
    if header_payload is not None:
        payload = header_payload
    return payload

def _streaming_error_fallback_dispatch_kwargs(payload: dict) -> dict:
    """The kwargs one fallback dispatch hands to the router method.

    ``call_type`` is the router's own binding, not a request field: every method
    here was built by ``factory_function(..., call_type=...)``, and the generic
    dispatch ``anthropic_messages`` goes through re-passes that same value by
    keyword.  Sending our copy as well raised ``_dispatch_generic_call_type()
    got multiple values for keyword argument 'call_type'`` before any upstream
    call was made, so the one failover that could have replaced a truncated
    Anthropic stream failed as a ``TypeError`` and the client saw the original
    truncation instead.  Routing still needs the key on the payload (it is what
    classifies the retry's client surface), so only the dispatch drops it.
    """

    return {key: value for key, value in payload.items() if key != "call_type"}

def _apply_streaming_error_fallback_constraints(
    payload: dict,
    router: Any,
    exception: Exception,
    request_data: dict,
    *,
    route_recovery_poll: bool = False,
) -> None:
    # A route that refused the *ciphertext* is not excluded: this attempt's body
    # has already been repaired, and the repaired replay belongs in the same
    # pool.  Every other exclusion in the request stays.
    repaired_route = (
        _responses_execution_module._failed_deployment_id(exception)
        if _routing_module._request_encrypted_replay_was_stripped(request_data)
        else None
    )
    if not repaired_route:
        _routing_module._sync_failed_deployment_exclusions(request_data, exception)

    def cumulative_excluded_ids() -> set[str]:
        excluded_ids = set(_CURRENT_EXCLUDED_DEPLOYMENT_IDS.get() or ())
        excluded_ids.update(
            _routing_module._exception_excluded_deployment_ids(exception)
        )
        excluded_ids.update(
            _responses_request_module._request_excluded_deployment_ids(request_data)
        )
        if repaired_route:
            excluded_ids.discard(repaired_route)
        return excluded_ids

    def preserve_cumulative_exclusions(*additional_sources: dict) -> set[str]:
        excluded_ids = cumulative_excluded_ids()
        for source in additional_sources:
            excluded_ids.update(
                _responses_request_module._request_excluded_deployment_ids(source)
            )
        if not excluded_ids:
            return excluded_ids
        serialized_excluded_ids = sorted(excluded_ids)
        request_data["_excluded_deployment_ids"] = serialized_excluded_ids
        payload["_excluded_deployment_ids"] = serialized_excluded_ids
        for container in (request_data, payload):
            metadata = container.get("litellm_metadata")
            if isinstance(metadata, dict):
                metadata = metadata.copy()
                metadata["excluded_deployment_ids"] = serialized_excluded_ids
                container["litellm_metadata"] = metadata
        _CURRENT_EXCLUDED_DEPLOYMENT_IDS.set(excluded_ids)
        return excluded_ids

    forced_target_order = _routing_module._coerce_order(
        request_data.get(_ROUTE_RECOVERY_FORCED_TARGET_ORDER_KEY)
    )
    if route_recovery_poll and forced_target_order is not None:
        payload["_target_order"] = forced_target_order
        excluded_ids = preserve_cumulative_exclusions()
        if excluded_ids:
            payload["_excluded_deployment_ids"] = sorted(excluded_ids)
        else:
            payload.pop("_excluded_deployment_ids", None)
        return

    peer_entry = _responses_execution_module._ordered_deployment_fallback_entry(router, exception, request_data)
    if peer_entry is not None:
        for key, value in peer_entry.items():
            if key != "model":
                payload[key] = value
        preserve_cumulative_exclusions(peer_entry)
        return

    def explicit_request_order() -> Optional[_RouteOrder]:
        for key in ("order", "_target_order"):
            order = _routing_module._coerce_order(request_data.get(key))
            if order is not None:
                return order
        for section_name in ("litellm_params", "model_info"):
            section = request_data.get(section_name)
            if not isinstance(section, dict):
                continue
            if "order" in section:
                order = _routing_module._coerce_order(section.get("order"))
                if order is not None:
                    return order
            order = _routing_module._order_from_route_key(section.get("route_key"))
            if order is not None:
                return order
        model_info = _request_context_module._request_model_info(request_data)
        if "order" in model_info:
            order = _routing_module._coerce_order(model_info.get("order"))
            if order is not None:
                return order
        return _routing_module._order_from_route_key(model_info.get("route_key"))

    no_deployments_available = _routing_module._is_no_deployments_available_error(exception)
    target_order = _responses_request_module._request_target_order(request_data)
    failed_order = _responses_execution_module._failed_deployment_order(exception)
    if target_order is None and failed_order is not None and not no_deployments_available:
        target_order = failed_order
    if target_order is None and not no_deployments_available:
        target_order = explicit_request_order()
    if target_order is not None:
        payload["_target_order"] = target_order

    excluded_ids = cumulative_excluded_ids()
    retry_same_deployment = _routing_module._should_retry_same_deployment_before_fallback(exception)
    failed_id = _responses_execution_module._failed_deployment_id(exception)
    if failed_id is None and not no_deployments_available and not retry_same_deployment:
        failed_id = _routing_module._deployment_id_from_request(request_data)
    if failed_id and not retry_same_deployment and not _routing_module._is_local_stream_timeout_error(exception):
        excluded_ids.add(failed_id)
    if repaired_route:
        excluded_ids.discard(repaired_route)
    if excluded_ids:
        preserve_cumulative_exclusions(
            {"_excluded_deployment_ids": sorted(excluded_ids)}
        )
    elif repaired_route:
        # The repaired body carries no verdict against the route that refused
        # the ciphertext, so the exclusion this hop inherited is dropped from
        # both containers -- otherwise the retry still cannot see that route.
        for container in (request_data, payload):
            if container.get("_excluded_deployment_ids") == [repaired_route]:
                container.pop("_excluded_deployment_ids", None)

async def _streaming_error_fallback_response(
    request_data: dict,
    exception: Exception,
    *,
    allow_repeated_attempt: bool = False,
    route_recovery_poll: bool = False,
    selected_deployment_box: Optional[dict[str, Any]] = None,
) -> Optional[tuple[Any, dict]]:
    if not isinstance(request_data, dict):
        return None
    # A streaming response can fail only when its iterator is consumed.  By
    # the time a fallback round reaches this helper the generic router has
    # already returned, so classify a real compaction 400 against the
    # selected deployment before deciding whether another route is eligible.
    if selected_deployment_box is not None:
        _routing_module._apply_current_selected_deployment_to_request(
            request_data,
            selected_box=selected_deployment_box,
        )
    _routing_module._mark_real_compaction_failure_capability_unsupported(
        request_data,
        exception,
    )
    if not _routing_module._is_streaming_error_fallback_eligible(
        exception,
        request_data,
    ):
        # One predicate owns "can a round act on this": the recovery poll uses
        # the same answer before opening its window, so the two cannot disagree
        # about a seed that produces empty rounds.
        return None

    method_name = _streaming_error_fallback_method_name(request_data)
    if method_name is None:
        return None

    if not getattr(exception, _REQUEST_REPAIRED_ATTR, False) and _should_repair_heavy_replay_request(
        exception, request_data
    ):
        # The same heavy body that spent an item budget on thinking can also
        # lose the connection before it produces a head.  Repair the request
        # and give the same route the smaller body before moving on.
        trigger = "item_cap" if getattr(exception, "item_cap_cut", False) else "network"
        _repair_heavy_replay_request(request_data, exception, trigger=trigger)
    request_repaired = getattr(exception, _REQUEST_REPAIRED_ATTR, False)
    if (
        not allow_repeated_attempt
        and not request_repaired
        and _responses_request_module._request_already_attempted_streaming_error_fallback(request_data)
    ):
        return None
    if getattr(exception, "stream_incomplete", False) and not request_repaired:
        # The stream itself consumed this deployment attempt.  It is not an
        # additional same-route retry, so proceed to the next ordered route.
        _routing_module._mark_same_deployment_retry_exhausted(exception)
    if (
        _routing_module._is_request_scoped_priority_deployment_failover_error(
            exception,
            request_data,
        )
        and not request_repaired
        and not _routing_module._should_retry_same_deployment_before_fallback(exception)
        # A refusal about the ciphertext says nothing about the route: the body
        # has just been repaired, and the repaired replay goes back to the same
        # pool.  Marking it here would exclude the route the order would pick.
        and not _routing_module._request_encrypted_replay_was_stripped(request_data)
    ):
        _routing_module._mark_exception_for_deployment_failover(exception, request_data)
    payload = _build_streaming_error_fallback_payload(
        request_data,
        method_name=method_name,
        # The one-time repair changed the body, so an inherited fallback
        # marker must not suppress its replay.  The next failure has no repair
        # grant and retains the ordinary one-shot bound.
        allow_repeated_attempt=allow_repeated_attempt or request_repaired,
    )
    if payload is None:
        return None
    exception_body = getattr(exception, "body", None)
    if route_recovery_poll:
        litellm_metadata = _request_context_module._request_metadata_dict(payload, "litellm_metadata") or {}
        updated_metadata = litellm_metadata.copy()
        updated_metadata[_ROUTE_RECOVERY_POLL_METADATA_KEY] = True
        payload["litellm_metadata"] = updated_metadata
    if isinstance(exception_body, dict) and exception_body.get("reason") == "stream_idle_timeout":
        litellm_metadata = _request_context_module._request_metadata_dict(payload, "litellm_metadata") or {}
        updated_metadata = litellm_metadata.copy()
        updated_metadata[_STREAM_IDLE_TIMEOUT_METADATA_KEY] = True
        payload["litellm_metadata"] = updated_metadata
    if isinstance(exception_body, dict) and exception_body.get("reason") == "stream_start_timeout":
        litellm_metadata = _request_context_module._request_metadata_dict(payload, "litellm_metadata") or {}
        updated_metadata = litellm_metadata.copy()
        updated_metadata[_STREAM_START_TIMEOUT_METADATA_KEY] = True
        payload["litellm_metadata"] = updated_metadata

    from litellm.proxy.proxy_server import llm_router

    if llm_router is None:
        raise RuntimeError("LiteLLM router is unavailable for streaming fallback")

    _apply_streaming_error_fallback_constraints(
        payload,
        llm_router,
        exception,
        request_data,
        route_recovery_poll=route_recovery_poll,
    )
    retry_surface = _routing_module._request_current_upstream_surface(payload)
    if (
        method_name == "aresponses"
        and retry_surface in {"openai/chat", "anthropic"}
        and not _responses_request_module._request_has_structured_codex_compaction(
            payload
        )
    ):
        from . import responses_surfaces as _responses_surfaces_module

        retry_metadata = (
            _request_context_module._request_metadata_dict(
                payload, "litellm_metadata"
            )
            or {}
        )
        _responses_surfaces_module._with_responses_chat_bridge_compatible_tools(
            payload,
            retry_metadata,
        )
        bridge_input, input_stats = (
            _responses_tools_module._responses_chat_bridge_input(
                payload.get("input"),
                payload.get("tools"),
            )
        )
        if input_stats.get("changed"):
            payload["input"] = bridge_input
        payload["litellm_metadata"] = retry_metadata
    router_method = getattr(llm_router, method_name, None)
    if router_method is None:
        raise RuntimeError(f"LiteLLM router does not support {method_name} streaming fallback")
    dispatch_kwargs = _streaming_error_fallback_dispatch_kwargs(payload)

    _trace_module._request_route_trace(
        "streaming_error_fallback_start", request_data,
        method=method_name,
        target_order=payload.get("_target_order"),
        excluded_deployment_ids=payload.get("_excluded_deployment_ids"),
        request=_trace_module._trace_request_summary(request_data),
        retry_request=_trace_module._trace_request_summary(payload, method_name=method_name),
        exception=_routing_module._trace_exception(exception),
        route_recovery_poll=route_recovery_poll,
    )
    if selected_deployment_box is None:
        selected_deployment_box = {}
    selected_deployment_box_token = _CURRENT_SELECTED_DEPLOYMENT_BOX.set(
        selected_deployment_box
    )
    try:
        stream_start_timeout_seconds = _routing_module._stream_start_timeout_seconds_for_request(
            payload,
        )
        # The retry hop dispatches through the same budget as the first one: the
        # route this round picks is just as capable of being absent, and its
        # wait for the response head ends after the same prefill.  The start
        # budget stays as the fallback for the case the dispatch budget is
        # disabled entirely.
        response = await _await_upstream_dispatch(
            router_method(**dispatch_kwargs),
            payload,
            fallback_budget_seconds=stream_start_timeout_seconds,
        )
        _routing_module._apply_current_selected_deployment_to_request(
            payload,
            selected_box=selected_deployment_box,
        )
        return response, payload
    except Exception as fallback_exception:
        _routing_module._apply_current_selected_deployment_to_request(
            payload,
            selected_box=selected_deployment_box,
        )
        if isinstance(fallback_exception, asyncio.TimeoutError):
            fallback_exception = _stream_start_timeout_exception(
                payload,
                start_seconds=stream_start_timeout_seconds,
                saw_chunk=False,
                buffered_chunks=0,
                phase=_STREAM_START_TIMEOUT_DISPATCH_PHASE,
            )
        _routing_module._mark_no_deployments_for_order_exhaustion(fallback_exception, payload)
        if _routing_module._is_request_scoped_priority_deployment_failover_error(
            fallback_exception,
            payload,
        ):
            _routing_module._mark_exception_for_deployment_failover(fallback_exception, payload)
        _trace_module._request_route_trace(
            "streaming_error_fallback_error", request_data,
            method=method_name,
            target_order=payload.get("_target_order"),
            excluded_deployment_ids=payload.get("_excluded_deployment_ids"),
            request=_trace_module._trace_request_summary(request_data),
            retry_request=_trace_module._trace_request_summary(payload, method_name=method_name),
            original_exception=_routing_module._trace_exception(exception),
            exception=_routing_module._trace_exception(fallback_exception),
            route_recovery_poll=route_recovery_poll,
        )
        raise fallback_exception
    finally:
        _CURRENT_SELECTED_DEPLOYMENT_BOX.reset(selected_deployment_box_token)

def _request_with_selected_deployment(
    request_data: dict,
    *,
    selected_box: Any,
) -> dict:
    """Name the route a fallback round actually reached, or nothing.

    A fallback round still carries the failed route on its request object, so
    crediting that request would clear the failure it just recorded. The
    selected-deployment marker holds the route the replay reached; without one
    the replay named no route of its own, so this answers with no request at
    all rather than with the failed one.
    """

    success_request = request_data.copy()
    if _routing_module._apply_current_selected_deployment_to_request(
        success_request,
        selected_box=selected_box,
    ):
        return success_request
    return {}

async def _stream_streaming_error_fallback_round(
    request_data: dict,
    exception: Exception,
    *,
    allow_repeated_attempt: bool = False,
    route_recovery_poll: bool = False,
) -> AsyncIterator[Any]:
    # This round is a new attempt in the same client turn: from here the turn's
    # outcome is whatever this route delivers.  The marker the failed attempt
    # left would otherwise make a successful replay log itself as a failure (and
    # keep its route parked).
    if isinstance(request_data, dict):
        failed_attempt = request_data.pop(_TERMINAL_FAILURE_REQUEST_KEY, None)
        # The shared registry entry deliberately stays: the failed attempt's own
        # success callback still has to find it, or the transport's normal close
        # (the proxy turned that failure into this fallback) is logged as a
        # delivered answer and clears the cooldown the failure just earned.  The
        # retry's callback compares its served route with the verdict and logs
        # its own success; see ``hook.async_log_success_event``.
        if failed_attempt is not None and request_data.get("exception") is failed_attempt:
            request_data.pop("exception", None)
        if _routing_module._is_local_stream_start_timeout_error(exception):
            # One attempt spent the heavy-replay first-event budget and produced
            # nothing.  The routes after it get the ordinary budget: the prefix
            # that earned the larger one is the same on every route, so another
            # five-minute silence is a dead route, not a slow replay.
            request_data[_START_TIMEOUT_OBSERVED_KEY] = True
    selected_deployment_box = _CURRENT_SELECTED_DEPLOYMENT_BOX.get()
    if not isinstance(selected_deployment_box, dict):
        selected_deployment_box = {}
    try:
        fallback_attempt = await _streaming_error_fallback_response(
            request_data,
            exception,
            allow_repeated_attempt=allow_repeated_attempt,
            route_recovery_poll=route_recovery_poll,
            selected_deployment_box=selected_deployment_box,
        )
        if fallback_attempt is None:
            return
        fallback_response, fallback_payload = fallback_attempt
        if getattr(
            fallback_response,
            "_young_router_terminal_failed_stream",
            False,
        ) is True:
            failed_exception = getattr(fallback_response, "exception", None)
            failed_request = getattr(fallback_response, "request_data", None)
            if isinstance(failed_exception, Exception):
                failure_request = (
                    failed_request
                    if isinstance(failed_request, dict)
                    else fallback_payload
                )
                yield _synthesized_failed_response_event(
                    failure_request,
                    failed_exception,
                )
                # The turn's client-visible terminal is a failure, and the
                # caller's request object is the one LiteLLM's own callbacks
                # hold.  Without this the replay's HTTP close still reads as a
                # delivered answer -- success row, cleared cooldown.
                if isinstance(request_data, dict):
                    request_data[_TERMINAL_FAILURE_REQUEST_KEY] = (
                        failed_exception
                    )
                return
        if not _responses_output_module._response_is_async_iterable(
            fallback_response
        ):
            fallback_response = _non_streaming_response_as_stream(
                fallback_response,
                fallback_payload,
            )
        guarded_fallback_response = _stream_with_selected_deployment_box(
            fallback_response,
            selected_deployment_box,
        )
        if _request_uses_native_event_stream(fallback_payload):
            if _antigravity_module.is_antigravity_client(fallback_payload):
                guarded_chunks = _yield_antigravity_native_stream(
                    guarded_fallback_response,
                    fallback_payload,
                    selected_deployment_box=selected_deployment_box,
                )
            else:
                guarded_chunks = _yield_native_stream_after_terminal(
                    guarded_fallback_response,
                    fallback_payload,
                    selected_deployment_box=selected_deployment_box,
                )
        else:
            guarded_chunks = _yield_guarded_original_stream(
                [],
                guarded_fallback_response,
                fallback_payload,
                synthesize_completed_on_clean_eof_after_visible_output=True,
            )
        saw_completed = False
        async for chunk in guarded_chunks:
            saw_completed = saw_completed or _responses_stream_chunk_is_completed(chunk)
            if _routing_module._apply_current_selected_deployment_to_request(
                fallback_payload,
                selected_box=selected_deployment_box,
            ):
                _routing_module._apply_current_selected_deployment_to_request(
                    request_data,
                    selected_box=selected_deployment_box,
                    update_top_level=False,
                )
            yield chunk
        # The replayed route delivered the whole answer without raising, which
        # is what makes it the route that served this request. The native
        # branch records its own success from its terminal frame.
        if saw_completed and not _request_uses_native_event_stream(fallback_payload):
            served_request = _request_with_selected_deployment(
                fallback_payload,
                selected_box=selected_deployment_box,
            )
            if served_request:
                _routing_module._record_deployment_success_for_cooldown(
                    served_request
                )
    except Exception as fallback_exception:
        fallback_request = (
            fallback_payload if "fallback_payload" in locals() else request_data
        )
        selected_route = _routing_module._apply_current_selected_deployment_to_request(
            fallback_request,
            selected_box=selected_deployment_box,
        )
        if _routing_module._is_local_stream_timeout_error(fallback_exception):
            # A stream timeout is deliberately not a cooldown verdict, but the
            # deployment has still spent this turn's attempt. Exclude that
            # selected route from the next replay so a silent sibling cannot
            # be retried forever while other configured routes wait untouched.
            failed_id = _responses_execution_module._failed_deployment_id(
                fallback_exception
            )
            if failed_id is None and selected_route:
                failed_id = _routing_module._deployment_id_from_request(
                    fallback_request
                )
            if failed_id:
                excluded = _responses_request_module._request_excluded_deployment_ids(
                    request_data
                )
                excluded.add(failed_id)
                _write_request_excluded_deployment_ids(request_data, excluded)
        # The second route can also return an iterator successfully and then
        # reject the encrypted compaction on its first/next read.  Record that
        # route-local capability failure before priority/failover classification
        # or the outer recovery loop sees the raw HTTP 400.
        _routing_module._mark_real_compaction_failure_capability_unsupported(
            fallback_request,
            fallback_exception,
        )
        _routing_module._apply_current_selected_deployment_to_request(
            request_data,
            selected_box=selected_deployment_box,
            update_top_level=False,
        )
        if (
            _routing_module._is_request_scoped_priority_deployment_failover_error(
                fallback_exception,
                fallback_request,
            )
            and (
                route_recovery_poll
                or getattr(fallback_exception, "stream_incomplete", False)
                or _routing_module._same_deployment_retries() <= 0
            )
        ):
            # An incomplete stream consumed this deployment attempt, even if
            # it emitted only buffered protocol events.  Route-recovery rounds
            # likewise own a complete attempt, and a zero retry budget must
            # advance immediately.
            _routing_module._mark_same_deployment_retry_exhausted(
                fallback_exception
            )
        if (
            _routing_module._is_request_scoped_priority_deployment_failover_error(
                fallback_exception,
                fallback_request,
            )
            and not _routing_module._should_retry_same_deployment_before_fallback(fallback_exception)
        ):
            failed_deployment_id = (
                _responses_execution_module._failed_deployment_id(fallback_exception)
                or _routing_module._deployment_id_from_request(
                    fallback_request
                )
                or _routing_module._deployment_id_from_request(request_data)
            )
            _routing_module._mark_exception_for_deployment_failover(
                fallback_exception,
                fallback_request,
            )
            _routing_module._sync_failed_deployment_exclusions(
                request_data,
                fallback_exception,
                deployment_id=failed_deployment_id,
            )
        raise fallback_exception

_ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS = 15.0
_ROUTE_RECOVERY_SSE_KEEPALIVE_MIN_DELAY_SECONDS = 1.0
_CODEX_RESPONSES_INITIAL_SSE_GRACE_SECONDS = 5.0

def _build_forced_image_generation_payload(request_data: dict, *, stream: bool) -> Optional[dict]:
    allowed_keys = (
        "model",
        "input",
        "instructions",
        "tools",
        "temperature",
        "top_p",
        "max_output_tokens",
        "parallel_tool_calls",
        "truncation",
        "reasoning",
        "text",
        "include",
        "store",
        "previous_response_id",
        "litellm_metadata",
        "user",
        "service_tier",
        "stream_timeout",
        "_target_order",
        "_excluded_deployment_ids",
        _VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY,
    )
    payload: Dict[str, Any] = {}
    for key in allowed_keys:
        if key not in request_data:
            continue
        value = _jsonable(request_data.get(key))
        if value is not None:
            payload[key] = value

    if not payload.get("model") or not _tools_module._request_has_image_generation_tool(payload):
        return None

    attempts = _image_generation_module._with_incremented_image_generation_tool_fallback_attempts(request_data)
    litellm_metadata = _request_context_module._request_metadata_dict(request_data, "litellm_metadata") or {}
    metadata = _request_context_module._request_metadata_dict(request_data, "metadata")
    merged_litellm_metadata = litellm_metadata.copy()
    if metadata is not None:
        merged_litellm_metadata.update(metadata)
        if _responses_request_module._request_allows_upstream_metadata(request_data):
            payload["metadata"] = metadata.copy()
    merged_litellm_metadata[_STREAM_FALLBACK_METADATA_KEY] = True
    merged_litellm_metadata[_IMAGE_GENERATION_TOOL_FALLBACK_ATTEMPTS_METADATA_KEY] = attempts
    payload["litellm_metadata"] = merged_litellm_metadata
    payload["stream"] = stream
    payload["tool_choice"] = {"type": "image_generation"}
    selected_deployment_id = _routing_module._deployment_id_from_request(request_data)
    excluded_deployment_ids = _responses_request_module._request_excluded_deployment_ids(
        request_data
    )
    if selected_deployment_id and selected_deployment_id not in excluded_deployment_ids:
        payload[_VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY] = [selected_deployment_id]
        selected_order = _routing_module._deployment_order_from_request(request_data)
        if selected_order is not None:
            payload["_target_order"] = selected_order
    return payload

async def _call_forced_image_generation_payload(payload: dict) -> Any:
    from litellm.proxy.proxy_server import llm_router

    if llm_router is None or not hasattr(llm_router, "aresponses"):
        raise RuntimeError("LiteLLM router is unavailable for image_generation fallback")

    return await llm_router.aresponses(**payload)

async def _stream_forced_image_generation_payload(payload: dict) -> AsyncIterator[Any]:
    fallback_response = await _call_forced_image_generation_payload(payload)
    buffer: List[Any] = []
    text = ""
    released = False
    policy_refusal = False
    async for chunk in _stream_with_idle_timeout(fallback_response, payload):
        if released:
            yield chunk
            continue
        buffer.append(chunk)
        if _image_generation_module._response_has_image_generation_activity(chunk):
            released = True
            for buffered_chunk in buffer:
                yield buffered_chunk
            buffer = []
            continue
        chunk_text = _responses_output_module._response_text(chunk)
        if chunk_text:
            text = f"{text}\n{chunk_text}" if text else chunk_text
            if _image_generation_module._response_is_image_generation_policy_refusal(
                {"output_text": text}
            ):
                policy_refusal = True
                break
            if _image_generation_module._response_is_image_generation_unavailable_refusal({"output_text": text}):
                raise _image_generation_module._image_generation_tool_runtime_fallback_exception(
                    capability_unsupported=True,
                )
    if not released:
        if policy_refusal:
            for chunk in buffer:
                yield chunk
            return
        if _image_generation_module._response_should_trigger_image_generation_fallback({"output_text": text}):
            raise _image_generation_module._image_generation_tool_runtime_fallback_exception(
                capability_unsupported=True,
            )
        for chunk in buffer:
            yield chunk

async def _empty_async_iterator() -> AsyncIterator[Any]:
    for chunk in ():
        yield chunk

def _responses_non_streaming_response_has_usable_output(
    response: Any,
    request_data: Optional[dict],
) -> bool:
    payload = _jsonable(response)
    if not isinstance(payload, dict):
        return not _responses_output_module._response_is_effectively_empty(response)
    if _responses_request_module._request_has_structured_codex_compaction(
        request_data
    ):
        return _codex_compaction_output_is_valid(payload.get("output"))
    if (
        _stream_chunk_has_visible_output(payload)
        or _responses_output_module._payload_has_tool_activity(payload)
    ):
        return True
    return False

def _completed_response_payload(response: Any, request_data: Optional[dict]) -> dict[str, Any]:
    payload = _jsonable(response)
    if not isinstance(payload, dict):
        payload = {}
    output = payload.get("output")
    text = _responses_output_module._response_text(payload) or _responses_output_module._response_text(response)
    if not isinstance(output, list) or not output:
        if _responses_output_module._text_has_visible_content(text):
            message_id = f"msg_completed_{time.time_ns()}"
            payload["output"] = [
                {
                    "id": message_id,
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": text,
                            "annotations": [],
                        }
                    ],
                }
            ]
            payload["output_text"] = text
        else:
            payload["output"] = []
    payload.setdefault("id", f"resp_completed_{os.getpid()}_{time.time_ns()}")
    payload.setdefault("object", "response")
    payload.setdefault("created_at", int(time.time()))
    payload.setdefault(
        "model",
        _routing_module._first_not_none(
            (request_data or {}).get("model"),
            _responses_execution_module._request_model_group(request_data),
            "unknown",
        ),
    )
    payload["status"] = "completed"
    # Tool-argument repair also rebuilds native terminals. Keep the reasoning
    # the request opted into, so output indexes still name the streamed items.
    payload = _web_search_native_module._sanitize_response_stream_payload(payload, request_data)
    return payload

def _stream_function_arguments_key(dumped: dict[str, Any]) -> Optional[str]:
    for key in ("item_id", "call_id", "id"):
        value = dumped.get(key)
        if isinstance(value, str) and value:
            return value
    return None

def _apply_stream_function_arguments(
    item: dict[str, Any],
    arguments_by_item_id: dict[str, str],
) -> dict[str, Any]:
    if item.get("type") != "function_call":
        return item
    item_id = _stream_output_item_key(item)
    arguments = arguments_by_item_id.get(item_id) if item_id else None
    if not isinstance(arguments, str):
        arguments = item.get("arguments")
    normalized, valid = _responses_request_module._codex_normalized_function_arguments(
        arguments,
        empty_is_object=True,
    )
    if not valid or normalized is None:
        return item
    if item.get("arguments") == normalized:
        return item
    next_item = copy.deepcopy(item)
    next_item["arguments"] = normalized
    return next_item

_STREAM_SYNTHETIC_TEXT_MAX_CHARS = 8192

class _ResponsesStreamCompletionState:
    def __init__(self, request_data: Optional[dict] = None) -> None:
        self.created_response: Optional[dict[str, Any]] = None
        self.completed_response: Optional[dict[str, Any]] = None
        self.output_by_index: dict[int, dict[str, Any]] = {}
        self.pending_by_index: dict[int, dict[str, Any]] = {}
        self.last_output_index = -1
        self.arguments_by_item_id: dict[str, str] = {}
        self.argument_parts_by_item_id: dict[str, list[str]] = {}
        self.finished_argument_item_ids: set[str] = set()
        # The call's own alias groups.  An item states both its ``id`` and its
        # ``call_id`` while the argument events name only one of them, so the
        # relation has to be remembered where it is declared or the call's
        # accumulated arguments stay under whichever key the events used.
        self._identity_aliases: dict[str, set[str]] = {}
        self.synthetic_text = ""
        self.synthetic_done_text: Optional[str] = None
        self._note_text_by_item: dict[str, str] = {}
        self._suppressed_note_item_ids: set[str] = set()
        self.model = (
            request_data.get("model")
            if isinstance((request_data or {}).get("model"), str)
            else None
        )
        self.event_count = 0

    def output_index_for(self, dumped: dict[str, Any]) -> int:
        output_index = dumped.get("output_index")
        if isinstance(output_index, int):
            return output_index
        return len(self.output_by_index) + len(self.pending_by_index)

    def remember(self, chunk: Any) -> None:
        self.event_count += 1
        dumped = _stream_chunk_dump(chunk)
        if not dumped:
            return
        chunk_type = _stream_chunk_type(dumped)

        model = dumped.get("model")
        if isinstance(model, str) and model:
            self.model = model

        if chunk_type == "response.created":
            response = dumped.get("response")
            if isinstance(response, dict):
                self.created_response = copy.deepcopy(response)
        elif chunk_type in {"response.output_item.added", "response.output_item.done"}:
            self._remember_output_item(dumped, chunk_type)
        elif chunk_type in {
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
        }:
            self._remember_function_arguments(dumped, chunk_type)
        elif _responses_stream_chunk_is_completed(dumped):
            response = dumped.get("response")
            if isinstance(response, dict):
                self.completed_response = copy.deepcopy(response)

        item_id = dumped.get("item_id") or _stream_output_item_key(dumped.get("item"))
        if isinstance(item_id, str):
            if chunk_type == "response.output_text.delta":
                self._note_text_by_item[item_id] = self._note_text_by_item.get(item_id, "") + str(dumped.get("delta") or "")
            elif chunk_type == "response.output_item.done":
                if (_historical_note_module.is_note_item(dumped.get("item"))
                        or _historical_note_module.is_note_text(self._note_text_by_item.get(item_id))):
                    self._suppressed_note_item_ids.add(item_id)

        text_fragment, is_done_text = _stream_chunk_text_fragment(dumped)
        if text_fragment:
            if is_done_text:
                self.synthetic_done_text = text_fragment
            else:
                self._append_synthetic_text(text_fragment)

    def _remember_output_item(self, dumped: dict[str, Any], chunk_type: str) -> None:
        item = dumped.get("item")
        json_item = _jsonable(item)
        if not isinstance(json_item, dict):
            return

        index = self.output_index_for(dumped)
        self.last_output_index = max(self.last_output_index, index)
        if chunk_type == "response.output_item.done":
            pending_item = self.pending_by_index.get(index)
            if isinstance(pending_item, dict):
                merged_item = copy.deepcopy(pending_item)
                merged_item.update(json_item)
                json_item = merged_item

        item_id = _stream_output_item_key(json_item)
        if item_id and json_item.get("type") == "function_call":
            argument_parts = self.argument_parts_by_item_id.get(item_id)
            existing_args = json_item.get("arguments")
            if existing_args is None:
                existing_args = json_item.get("input")
            # One call owns two identity keys: the item's ``id`` and its
            # ``call_id``.  A bridge may state the streamed arguments under
            # either, so the accumulated value is read and written through
            # every key this item answers to; a mirror that states the same
            # call under the other key is the same call, not a second one.
            identity_keys = self._identity_keys_for_item(json_item, item_id)
            accumulated = self._valid_arguments_for_keys(identity_keys)
            if argument_parts:
                accumulated = "".join(argument_parts)
            elif (
                item_id not in self.finished_argument_item_ids
                and existing_args is not None
                and existing_args != ""
            ):
                normalized_args, valid = (
                    _responses_request_module._codex_normalized_function_arguments(
                        existing_args,
                        empty_is_object=True,
                    )
                )
                if valid and normalized_args is not None:
                    accumulated = normalized_args
            if accumulated is not None:
                for identity_key in identity_keys:
                    self.arguments_by_item_id[identity_key] = accumulated

        if chunk_type == "response.output_item.done":
            self.output_by_index[index] = _apply_stream_function_arguments(
                json_item,
                self.arguments_by_item_id,
            )
            self.pending_by_index.pop(index, None)
        elif json_item.get("type") == "function_call":
            json_item.setdefault("arguments", "")
            self.pending_by_index[index] = json_item

    def _identity_keys_for_item(self, json_item: dict[str, Any], item_id: str) -> list[str]:
        """Every key this call answers to, its own ``id`` first.

        ``_stream_output_item_identity_keys`` already answers this for a tool
        call; the leading ``item_id`` keeps a non-tool item's one key.  The
        declared keys are then unified so an argument event that names one of
        them reaches the value the call owns.
        """
        declared = _stream_output_item_identity_keys(json_item)
        if not declared:
            declared = [item_id]
        elif item_id not in declared:
            declared.insert(0, item_id)
        return self._remember_identity_aliases(declared)

    def _remember_identity_aliases(self, keys: list[str]) -> list[str]:
        """Unify one call's declared keys and return the whole alias group."""
        group = {key for key in keys if isinstance(key, str) and key}
        for key in list(group):
            group |= self._identity_aliases.get(key, set())
        for key in group:
            self._identity_aliases[key] = group
        ordered = [key for key in keys if key in group]
        ordered.extend(sorted(group - set(ordered)))
        return ordered

    def _alias_identity_keys(self, keys: list[str]) -> list[str]:
        """Expand keys with whatever alias group this stream declared."""
        expanded: list[str] = []
        for key in keys:
            if key and key not in expanded:
                expanded.append(key)
        for key in list(keys):
            for alias in sorted(self._identity_aliases.get(key, ())):
                if alias and alias not in expanded:
                    expanded.append(alias)
        return expanded

    def _valid_arguments_for_keys(self, identity_keys: list[str]) -> Optional[str]:
        for identity_key in identity_keys:
            value = self.arguments_by_item_id.get(identity_key)
            if isinstance(value, str):
                return value
        return None

    def _remember_function_arguments(self, dumped: dict[str, Any], chunk_type: str) -> None:
        item_id = _stream_function_arguments_key(dumped)
        if not item_id:
            return
        # The event's own key and the call's sibling key, because a bridge may
        # state the item by ``id`` and these events by ``call_id``; a value the
        # stream delivered is the same value under either name.
        identity_keys = [item_id]
        for key_name in ("item_id", "call_id", "id"):
            value = dumped.get(key_name)
            if isinstance(value, str) and value and value not in identity_keys:
                identity_keys.append(value)
        identity_keys = self._alias_identity_keys(identity_keys)
        if chunk_type.endswith(".delta"):
            delta = dumped.get("delta")
            if isinstance(delta, str):
                for identity_key in identity_keys:
                    self.argument_parts_by_item_id.setdefault(identity_key, []).append(delta)
            return
        arguments = dumped.get("arguments")
        if not isinstance(arguments, str):
            for identity_key in identity_keys:
                parts = self.argument_parts_by_item_id.get(identity_key)
                if isinstance(parts, list):
                    arguments = "".join(parts)
                    break
        if isinstance(arguments, str):
            normalized_args, valid = (
                _responses_request_module._codex_normalized_function_arguments(
                    arguments,
                    empty_is_object=True,
                )
            )
            # Only a usable value is recorded, and only a usable value marks
            # the call finished.  A malformed value used to be stored as
            # ``None``, which then shadowed the call's other identity key and
            # made an already-streamed valid value look absent; an unusable
            # mirror states nothing, so it must not erase what the stream
            # delivered nor claim the call is done before a usable value did.
            if valid and normalized_args is not None:
                for identity_key in identity_keys:
                    self.arguments_by_item_id[identity_key] = normalized_args
                    self.finished_argument_item_ids.add(identity_key)

    def _append_synthetic_text(self, text: str) -> None:
        self.synthetic_text = (self.synthetic_text + text)[-_STREAM_SYNTHETIC_TEXT_MAX_CHARS:]

    def synthesized_text(self) -> str:
        if _responses_output_module._text_has_visible_content(self.synthetic_done_text):
            return self.synthetic_done_text
        return self.synthetic_text if _responses_output_module._text_has_visible_content(self.synthetic_text) else ""

    def completed_payload(self, request_data: Optional[dict]) -> dict[str, Any]:
        arguments_by_item_id = self.arguments_by_item_id.copy()
        for item_id, parts in self.argument_parts_by_item_id.items():
            arguments_by_item_id.setdefault(item_id, "".join(parts))

        if isinstance(self.completed_response, dict):
            completed_response = copy.deepcopy(self.completed_response)
            output = completed_response.get("output")
            if isinstance(output, list):
                completed_response["output"] = [
                    _apply_stream_function_arguments(item, arguments_by_item_id)
                    if isinstance(item, dict)
                    else item
                    for item in output
                ]
            if not completed_response.get("output") and self.output_by_index:
                completed_response["output"] = [
                    _apply_stream_function_arguments(item, arguments_by_item_id)
                    for _index, item in sorted(
                        self.output_by_index.items(),
                        key=lambda entry: entry[0],
                    )
                ]
            return _completed_response_payload(completed_response, request_data)

        response = (
            copy.deepcopy(self.created_response)
            if isinstance(self.created_response, dict)
            else {}
        )
        output_by_index = self.output_by_index.copy()
        for index, item in self.pending_by_index.items():
            output_by_index.setdefault(index, item)
        if output_by_index:
            response["output"] = [
                _apply_stream_function_arguments(item, arguments_by_item_id)
                for _index, item in sorted(output_by_index.items(), key=lambda entry: entry[0])
            ]
        else:
            text = self.synthesized_text()
            if text.strip():
                response["output_text"] = text
        return _completed_response_payload(response, request_data)

    def chunk_for_delivery(
        self,
        chunk: Any,
        request_data: Optional[dict],
    ) -> Any:
        sse_payload = _sse_stream_chunk_payload(chunk)
        dumped = (
            copy.deepcopy(sse_payload)
            if isinstance(sse_payload, dict)
            else _jsonable(chunk)
        )
        if not isinstance(dumped, dict):
            return chunk
        chunk_type = _stream_chunk_type(dumped)

        if chunk_type in {"response.output_item.added", "response.output_item.done"}:
            item = dumped.get("item")
            if not isinstance(item, dict) or item.get("type") != "function_call":
                return chunk
            output_index = self.output_index_for(dumped)
            if chunk_type == "response.output_item.added":
                normalized_item = self.pending_by_index.get(output_index, item)
                normalized_item = copy.deepcopy(normalized_item)
                # Responses clients append argument deltas to this field. Some
                # chat bridges put an empty-object placeholder here, which
                # would otherwise produce an invalid ``{}{...}`` payload.
                normalized_item["arguments"] = ""
            else:
                normalized_item = self.output_by_index.get(output_index, item)
                normalized_item = _apply_stream_function_arguments(
                    copy.deepcopy(normalized_item),
                    self.arguments_by_item_id,
                )
            dumped["item"] = normalized_item
            return _JSONStreamEvent(dumped)

        if chunk_type == "response.function_call_arguments.done":
            item_id = _stream_function_arguments_key(dumped)
            arguments = self.arguments_by_item_id.get(item_id or "")
            if isinstance(arguments, str):
                dumped["arguments"] = arguments
                return _JSONStreamEvent(dumped)
            return chunk

        if _responses_stream_chunk_is_completed(dumped):
            response = dumped.get("response")
            response_output = response.get("output") if isinstance(response, dict) else None
            known_output = list(self.output_by_index.values())
            if isinstance(response_output, list):
                known_output.extend(
                    item for item in response_output if isinstance(item, dict)
                )
            if not any(item.get("type") == "function_call" for item in known_output):
                if isinstance(response, dict) and isinstance(response.get("output"), list):
                    filtered = [item for item in response["output"] if not _historical_note_module.is_note_item(item)]
                    if filtered and len(filtered) != len(response["output"]):
                        copied = copy.deepcopy(dumped)
                        copied["response"] = {**response, "output": filtered}
                        return _JSONStreamEvent(copied)
                return chunk
            dumped["response"] = self.completed_payload(request_data)
            return _JSONStreamEvent(dumped)

        return chunk

    def suppresses(self, chunk: Any) -> bool:
        dumped = _stream_chunk_dump(chunk)
        item_id = dumped.get("item_id") or _stream_output_item_key(dumped.get("item"))
        return isinstance(item_id, str) and item_id in self._suppressed_note_item_ids

def _codex_compaction_done_item_completed_compat(
    completion_state: _ResponsesStreamCompletionState,
    request_data: dict,
    *,
    reason: str,
    exception: Optional[Exception] = None,
) -> Optional[_JSONStreamEvent]:
    """Complete a compaction stream that already delivered its encrypted item.

    Some OpenAI-compatible Responses endpoints finish remote compaction with a
    ``response.output_item.done`` compaction item and then close or stall
    without the required ``response.completed`` event.  The encrypted
    compaction item is the result Codex needs, so retrying the whole expensive
    compaction loses a valid result and can loop for minutes.  This compatibility
    path is deliberately limited to structured Codex compaction and to items
    observed in ``output_item.done`` (never merely ``output_item.added``).
    """
    if not _responses_request_module._request_has_structured_codex_compaction(
        request_data
    ):
        return None
    exception_body = getattr(exception, "body", None)
    terminal_event = (
        exception_body.get("terminal_event")
        if isinstance(exception_body, dict)
        else None
    )
    if isinstance(terminal_event, dict) and terminal_event.get("type") in {
        "error",
        "response.failed",
        "response.incomplete",
    }:
        return None

    completed_output_items = completion_state.output_by_index
    completed_items = [
        item for _index, item in sorted(completed_output_items.items())
    ]
    if not _codex_compaction_output_is_valid(completed_items):
        return None

    completed_event = _synthesized_completed_response_event(
        completed_output_items,
        completion_state.created_response,
        completion_state.model,
    )
    if completed_event is None:
        return None

    _trace_module._request_route_trace(
        "codex_compaction_missing_terminal_completed_compat", request_data,
        reason=reason,
        buffered_events=completion_state.event_count,
        completed_output_types=[
            _web_search_native_module._response_item_get(item, "type")
            for _index, item in sorted(completed_output_items.items())
        ],
        exception=(
            _routing_module._trace_exception(exception)
            if exception is not None
            else None
        ),
    )
    return completed_event

async def _close_async_iterator_safely(iterator: Any) -> None:
    aclose = getattr(iterator, "aclose", None)
    if not callable(aclose):
        return
    try:
        result = aclose()
        if inspect.isawaitable(result):
            await result
    except Exception:
        return

async def _non_streaming_response_as_stream(
    response: Any,
    request_data: dict,
) -> AsyncIterator[Any]:
    _raise_if_synthetic_timeout_notice(response, request_data)
    _raise_if_leaked_tool_call_markup(response, request_data)
    _validate_antigravity_completion([response], request_data)
    if _request_is_responses_stream(request_data):
        dumped = _stream_chunk_dump(response)
        clean = _historical_note_module.clean_response(dumped)
        if clean is not dumped:
            response = clean
        if not _responses_non_streaming_response_has_usable_output(
            response,
            request_data,
        ):
            raise _responses_incomplete_stream_exception(
                "non-streaming response without usable output",
                buffer=[response],
                request_data=request_data,
            )
        payload = _completed_response_payload(response, request_data)
        async for chunk in _web_search_native_module._external_web_search_bridge_stream(payload):
            yield chunk
        return
    yield response

async def _yield_validated_structured_codex_compaction_stream(
    buffer: List[Any],
    response: Any,
    request_data: dict,
) -> AsyncIterator[Any]:
    """Buffer a remote compaction until its required encrypted result is final."""
    events: List[Any] = []
    completion_state = _ResponsesStreamCompletionState(request_data)
    raw_tool_call_text_filter = _web_search_native_module._RawToolCallTextFilter()

    def remember(chunk: Any) -> Optional[str]:
        sanitized_chunk = _web_search_native_module._sanitize_web_search_stream_chunk(
            chunk,
            request_data,
        )
        if sanitized_chunk is None:
            return None
        sanitized_chunk = _web_search_native_module._sanitize_raw_tool_call_text_stream_chunk(
            sanitized_chunk,
            raw_tool_call_text_filter,
            request_data,
        )
        if sanitized_chunk is None:
            return None
        if _is_structured_codex_compaction_failure_chunk(sanitized_chunk):
            events.append(sanitized_chunk)
            completion_state.remember(sanitized_chunk)
            return "failed"
        chunk_exception = _stream_chunk_priority_error_exception(
            sanitized_chunk,
            request_data,
        )
        if chunk_exception is not None:
            raise chunk_exception
        events.append(sanitized_chunk)
        completion_state.remember(sanitized_chunk)
        if _responses_stream_chunk_is_incomplete_terminal(sanitized_chunk):
            raise _responses_incomplete_stream_exception(
                "terminal response event before response.completed",
                buffer=events,
                request_data=request_data,
            )
        if not _responses_stream_chunk_is_completed(sanitized_chunk):
            return None
        if not _responses_completed_chunk_has_usable_output(
            sanitized_chunk,
            request_data,
        ):
            exception = _responses_incomplete_stream_exception(
                "structured Codex compaction completed without exactly one encrypted compaction item",
                buffer=events,
                request_data=request_data,
            )
            # The upstream completed a normal Responses exchange, but not the
            # required remote-compaction protocol. Classify this narrowly as
            # a surface incompatibility so routing moves to another deployment
            # rather than retrying the same route or downgrading to Chat.
            _routing_module._mark_exception_for_upstream_surface_failover(
                exception,
                request_data,
            )
            raise exception
        return "completed"

    for chunk in buffer:
        if remember(chunk) is not None:
            for delivered_frame in _delivered_frames(events, request_data):
                yield delivered_frame
            await _close_async_iterator_safely(response)
            return

    try:
        async for chunk in _stream_with_idle_timeout(
            response,
            request_data,
            initial_chunk_count=len(buffer),
        ):
            if remember(chunk) is not None:
                for delivered_frame in _delivered_frames(events, request_data):
                    yield delivered_frame
                await _close_async_iterator_safely(response)
                return
    except Exception as exception:
        completed_compat = _codex_compaction_done_item_completed_compat(
            completion_state,
            request_data,
            reason="stream_error_after_completed_compaction_item",
            exception=exception,
        )
        if completed_compat is None:
            raise
        for delivered_frame in _delivered_frames(events, request_data):
            yield delivered_frame
        yield completed_compat
        await _close_async_iterator_safely(response)
        return

    completed_compat = _codex_compaction_done_item_completed_compat(
        completion_state,
        request_data,
        reason="clean_eof_after_completed_compaction_item",
    )
    if completed_compat is not None:
        for delivered_frame in _delivered_frames(events, request_data):
            yield delivered_frame
        yield completed_compat
        return
    raise _responses_incomplete_stream_exception(
        "stream ended before response.completed",
        buffer=events,
        request_data=request_data,
    )

async def _yield_native_stream_with_output_limit_continuation(
    buffer: List[Any],
    response: Any,
    request_data: dict,
    *,
    stream_started_at: Optional[float] = None,
    saw_visible_output: bool = False,
) -> AsyncIterator[Any]:
    """Deliver a Chat/Anthropic stream, continuing one its route cut off.

    A route that reaches its own output ceiling closes the answer -- not the
    turn -- with a terminal frame whose reason names the limit.  That frame is
    withheld and the same route is asked for the rest, so a full-document
    translation arrives as one answer instead of stopping mid-sentence.  The
    withheld frame is re-emitted only when no continuation is possible, which
    keeps a client that reads the reason (rather than the text) from being told
    an unfinished answer was finished.
    """

    finished_choice_indices: set[int] = set()
    saw_terminal = False
    success_recorded = False
    native_chunk_count = 0
    # Whether any part of the *answer* reached the client.  Thinking does
    # not count: a client renders it as a live activity block and needs no
    # reconciliation, so a route that only ever streamed thinking can still
    # be replaced by a peer.
    visible_output_delivered = saw_visible_output
    # The terminal frame this route emitted when it hit its output ceiling.
    # Held back until the answer is finished so the client is never told an
    # unfinished answer was complete.
    withheld_ceiling_terminal: Optional[Any] = None
    # The frames that close the answer the withheld ceiling frame belongs to.
    # They are withheld with it and re-emitted only when no continuation runs,
    # so the client always receives a complete terminal sequence.
    withheld_ceiling_closers: List[Any] = []
    # The terminal frame of a normal Chat stop is held briefly when usage is
    # requested. Some relays report their own 8192 ceiling as ``stop``; the
    # trailing usage frame lets us distinguish that from a natural completion.
    pending_normal_terminal: Optional[Any] = None
    # A route may close with a normal ``stop`` after spending the whole answer
    # on reasoning.  Kelivo stores that as a successful empty answer unless the
    # terminal is held back and the turn gets one bounded continuation attempt.
    continuation_requires_visible_text = False
    chat_usage_frame: Optional[Any] = None
    # Everything this answer has delivered, so a continuation resumes from the
    # end of it instead of restarting the answer.
    delivered_text_parts: List[str] = []
    # The output tokens this route reported for the answer it just ended.  A
    # route that honours ``stream_options.include_usage`` states them in a
    # trailing frame of their own, *after* the ``finish_reason`` one, so the
    # ceiling frame alone carries no count -- and a decision that could only
    # read that frame refused every route that answers a ceiling this way.
    answered_output_tokens: Optional[int] = None
    highest_anthropic_index = -1

    def remember_route_accounting(chunk: Any) -> None:
        nonlocal answered_output_tokens
        tokens = _responses_incomplete_output_tokens(chunk)
        if tokens is not None:
            answered_output_tokens = tokens

    def remember_delivered_text(chunk: Any) -> Any:
        if is_anthropic_stream:
            text = "".join(
                str((frame.get("delta") or {}).get("text") or "")
                for frame in _stream_chunk_dumps(chunk)
                if frame.get("type") == "content_block_delta"
                and isinstance(frame.get("delta"), dict)
                and frame["delta"].get("type") == "text_delta"
            )
        else:
            # Nested reasoning details can contain text too. Only the Chat
            # answer delta is a resume point the reader actually received.
            text = _responses_execution_module._chat_stream_delta_text(_stream_chunk_dump(chunk))
        if text:
            delivered_text_parts.append(text)
        return chunk

    def inspect_native_chunk(chunk: Any) -> None:
        nonlocal saw_terminal
        nonlocal success_recorded
        nonlocal native_chunk_count
        nonlocal visible_output_delivered
        nonlocal highest_anthropic_index
        native_chunk_count += 1
        if is_anthropic_stream:
            for frame in _stream_chunk_dumps(chunk):
                index = frame.get("index")
                if isinstance(index, int):
                    highest_anthropic_index = max(highest_anthropic_index, index)
        visible_output_delivered = (
            visible_output_delivered or _stream_chunk_has_visible_output(chunk)
        )
        remember_route_accounting(chunk)
        saw_terminal = saw_terminal or _native_stream_chunk_is_terminal(
            chunk,
            request_data,
            finished_choice_indices,
        )
        if saw_terminal and not success_recorded:
            _routing_module._record_deployment_success_for_cooldown(
                request_data
            )
            success_recorded = True

    # DeepSeek-V4 answers a tool request with its own markup instead of
    # ``tool_calls``.  On the Responses wire this proxy already parses that
    # markup; a Chat/Anthropic stream had no such path, so the call arrived as
    # answer text and the client rendered XML it could not execute (measured on
    # the live gateway 2026-11-16, replaying the PIK3CA thread: the answer began
    # ``\n\n<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="Bash">``).  The
    # filter holds the markup back while it streams and hands it over as real
    # tool calls once the block closes -- see ``anthropic_dsml``.
    dsml_filter = _anthropic_dsml_module.MessageStreamFilter()
    is_anthropic_stream = _request_is_anthropic_messages_stream(request_data)
    if not _request_is_responses_stream(request_data):
        _dsml_trace(
            request_data,
            stage="open",
            anthropic=is_anthropic_stream,
            surface=_routing_module._request_client_surface(request_data),
            stream=_stream_chunk_type(buffer[0]) if buffer else None,
            choices=bool(isinstance(_stream_chunk_dump(buffer[0]), dict)
                        and (_stream_chunk_dump(buffer[0]) or {}).get("choices")) if buffer else None,
        )
    # Whether the filter is looking at this answer at all is the difference
    # between "the route wrote no markup" and "nothing rewrote it", and the two
    # are indistinguishable from the client's side.  One trace per answer.
    dsml_text_frames = [0]
    dsml_yielded: dict = {}
    # Which content blocks this answer has open.  The frames a DSML block turns
    # into are appended at the end of the answer, and a client that receives a
    # ``content_block_start`` while an earlier block is still open reads the
    # earlier block as never finished -- so the text block has to be closed
    # before the call's block opens.
    dsml_open_blocks: List[int] = []

    def split_anthropic_ceiling_chunk(chunk: Any) -> List[Any]:
        """Split a coalesced Messages read when it contains an output limit.

        A socket read can contain the text delta that reaches the ceiling,
        followed by ``message_delta`` and ``message_stop``. Treating that read
        as one withheld chunk loses the text from the continuation prompt.
        Reads without a ceiling stay intact so their original wire
        representation is preserved.
        """

        if not is_anthropic_stream:
            return [chunk]
        frames = _stream_chunk_dumps(chunk)
        if len(frames) <= 1:
            return [chunk]
        if not any(
            _stream_continuation_module._native_stream_output_limit_reason(frame)
            is not None
            for frame in frames
        ):
            return [chunk]
        # A Messages stream is SSE, and the event name is part of the wire
        # protocol.  Returning dicts here would make LiteLLM's serializer emit
        # only ``data:`` lines, so clients could no longer dispatch
        # ``message_delta`` or ``message_stop``.  Keep each split frame as a
        # complete SSE block, including its ``event:`` field.
        return [_anthropic_sse_module._sse_block(frame) for frame in frames]

    def dsml_clean(chunk: Any) -> Optional[Any]:
        """The visible half of one frame, or ``None`` when it held only markup."""

        if not is_anthropic_stream:
            return chunk
        dumped = _stream_chunk_dump(chunk)
        if not isinstance(dumped, dict):
            return chunk
        if dumped.get("type") == "content_block_start":
            index = dumped.get("index")
            if isinstance(index, int) and index not in dsml_open_blocks:
                dsml_open_blocks.append(index)
            return chunk
        if dumped.get("type") == "content_block_stop":
            index = dumped.get("index")
            if index in dsml_open_blocks:
                dsml_open_blocks.remove(index)
            return chunk
        if dumped.get("type") != "content_block_delta":
            return chunk
        delta = dumped.get("delta")
        if not isinstance(delta, dict) or delta.get("type") != "text_delta":
            return chunk
        text = delta.get("text")
        if not isinstance(text, str) or not text:
            return chunk
        visible = dsml_filter.feed(text)
        dsml_text_frames[0] += 1
        if visible == text:
            return chunk
        if not visible:
            return None
        clean = dict(dumped)
        clean_delta = dict(delta)
        clean_delta["text"] = visible
        clean["delta"] = clean_delta
        return _json_stream_event(clean)

    def dsml_tool_use_events() -> List[Any]:
        """The calls the filter collected, as Messages ``tool_use`` frames."""

        events: List[Any] = []
        calls = dsml_filter.take_calls()
        if calls:
            # Close what the answer left open (the text block) before the
            # synthesized blocks begin; a client that never saw this stop keeps
            # the text block dangling while the tool call is already running.
            for open_index in list(dsml_open_blocks):
                events.append(
                    _json_stream_event(
                        {"type": "content_block_stop", "index": open_index}
                    )
                )
            dsml_open_blocks.clear()
        for call_index, call in enumerate(calls):
            # Indices the answer never used, so a client cannot confuse a
            # synthesized block with one the route wrote itself.
            index = 900 + call_index
            events.append(
                _json_stream_event(
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {
                            "type": "tool_use",
                            "id": call["id"],
                            "name": call["name"],
                            "input": {},
                        },
                    }
                )
            )
            events.append(
                _json_stream_event(
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": json.dumps(call["input"], ensure_ascii=False),
                        },
                    }
                )
            )
            events.append(
                _json_stream_event({"type": "content_block_stop", "index": index})
            )
        return events

    async def route_chunks() -> AsyncIterator[Any]:
        for chunk in buffer:
            yield chunk
        rest = _stream_with_idle_timeout(response, request_data, initial_chunk_count=len(buffer))
        async with aclosing(rest) as stream:
            async for chunk in stream:
                yield chunk

    async def deliver_route() -> AsyncIterator[Any]:
        nonlocal withheld_ceiling_terminal
        nonlocal pending_normal_terminal
        nonlocal continuation_requires_visible_text
        nonlocal native_chunk_count
        nonlocal chat_usage_frame
        can_continue = _stream_continuation_module._request_is_continuable_native_stream(request_data)
        async with aclosing(route_chunks()) as chunks:
            async for chunk in chunks:
                for frame in split_anthropic_ceiling_chunk(chunk):
                    chunk_exception = _stream_chunk_error_exception(frame)
                    if chunk_exception is not None:
                        if saw_terminal:
                            return
                        raise chunk_exception
                    dumped = _stream_chunk_dump(frame) if not is_anthropic_stream else None
                    if can_continue and dumped is not None:
                        # Optional tools are common even in an image summary.
                        # A delivered call delta, including unfinished JSON,
                        # is what makes a text continuation unsafe.
                        can_continue = not _response_has_tool_call_activity(dumped)
                    # Messages must withhold message_stop until any buffered
                    # tool markup is emitted, even if this request can't resume.
                    if (is_anthropic_stream or can_continue) and _stream_continuation_module._native_stream_output_limit_reason(
                        frame if dumped is None else dumped
                    ):
                        if not is_anthropic_stream:
                            visible, frame = _stream_continuation_module._split_chat_finish_chunk(frame)
                            if visible is not None:
                                inspect_native_chunk(visible)
                                yield remember_delivered_text(visible)
                        withheld_ceiling_terminal = frame
                        native_chunk_count += 1
                        remember_route_accounting(frame)
                        if (
                            not visible_output_delivered
                            and not _stream_chunk_has_visible_output(frame)
                        ):
                            continuation_requires_visible_text = True
                        continue
                    # A native route can spend an entire answer on private
                    # reasoning and then emit a normal ``stop``.  That frame
                    # is not a usable answer for Kelivo: hold it back and let
                    # the continuation turn the reasoning-only attempt into
                    # actual response text instead of persisting an empty
                    # success.
                    if (
                        withheld_ceiling_terminal is None
                        and can_continue
                        and _native_stream_chunk_is_terminal(
                            frame, request_data, finished_choice_indices
                        )
                        and not visible_output_delivered
                        and not _stream_chunk_has_visible_output(frame)
                    ):
                        withheld_ceiling_terminal = frame
                        continuation_requires_visible_text = True
                        native_chunk_count += 1
                        remember_route_accounting(frame)
                        continue
                    # A normal Chat terminal can be accompanied by a trailing
                    # usage frame. Hold it until that frame tells us whether
                    # this is the relay's implicit 8192-token ceiling.
                    stream_options = request_data.get("stream_options") or {}
                    if (
                        pending_normal_terminal is None
                        and not is_anthropic_stream
                        and can_continue
                        and stream_options.get("include_usage") is True
                        and (
                            visible_output_delivered
                            or _stream_chunk_has_visible_output(frame)
                        )
                        and _native_stream_chunk_is_terminal(
                            frame, request_data, finished_choice_indices
                        )
                        and _stream_continuation_module._native_stream_output_limit_reason(
                            frame
                        ) is None
                    ):
                        visible, terminal = _stream_continuation_module._split_chat_finish_chunk(frame)
                        if visible is not None:
                            inspect_native_chunk(visible)
                            yield remember_delivered_text(visible)
                        pending_normal_terminal = terminal
                        remember_route_accounting(terminal)
                        continue
                    if pending_normal_terminal is not None and dumped is not None:
                        if dumped.get("usage") and not _stream_chunk_has_delivered_output(
                            frame, request_data
                        ):
                            chat_usage_frame = frame
                            remember_route_accounting(frame)
                            continue
                    if withheld_ceiling_terminal is not None and dumped is not None:
                        # A Chat client expects final usage after the finish
                        # reason. Hold the accounting chunk until we know
                        # how many upstream calls belong to this answer.
                        if dumped.get("usage") and not _stream_chunk_has_delivered_output(frame, request_data):
                            chat_usage_frame = frame
                            remember_route_accounting(frame)
                            continue
                    if withheld_ceiling_terminal is not None and _native_stream_chunk_is_terminal(
                        frame, request_data, finished_choice_indices
                    ):
                        # A separate message_stop belongs to the withheld
                        # ceiling, while usage still needs to be read.
                        withheld_ceiling_closers.append(frame)
                        native_chunk_count += 1
                        remember_route_accounting(frame)
                        continue
                    # A file or structured request may be unsafe to extend, but
                    # a bare stop still isn't a successful answer. Replay the
                    # original request through normal failover, with all parts.
                    if not can_continue and not visible_output_delivered and not is_anthropic_stream:
                        _reject_empty_chat_stop([frame], request_data)
                    inspect_native_chunk(frame)
                    cleaned = dsml_clean(frame)
                    if cleaned is not None:
                        yielded = remember_delivered_text(cleaned)
                        kind = str(_stream_chunk_type(yielded))
                        dsml_yielded[kind] = dsml_yielded.get(kind, 0) + 1
                        yield yielded
        # The answer is over: whatever markup is still held is all there will
        # be.  Its visible tail is delivered first (an unterminated block still
        # ends the answer the route wrote), then the calls it parsed to.  They
        # go before the terminal frames, which the caller emits afterwards.
        tail = dsml_filter.drain()
        if tail:
            yield _json_stream_event(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": tail},
                }
            )
        for event in dsml_tool_use_events():
            yield event
        if pending_normal_terminal is not None:
            implicit_limit = _stream_continuation_module._native_stream_usage_is_implicit_output_limit(
                request_data,
                answered_output_tokens,
            )
            if implicit_limit:
                withheld_ceiling_terminal = pending_normal_terminal
                pending_normal_terminal = None
                native_chunk_count += 1
                remember_route_accounting(withheld_ceiling_terminal)
            else:
                inspect_native_chunk(pending_normal_terminal)
                yield pending_normal_terminal
                pending_normal_terminal = None
                if chat_usage_frame is not None:
                    yield chat_usage_frame
        if is_anthropic_stream:
            _dsml_trace(
                request_data,
                frames=dsml_text_frames[0],
                calls=len(dsml_filter.calls_parsed()),
                marker=dsml_filter.saw_marker,
                tail=len(tail),
                yielded=dsml_yielded,
            )

    try:
        async for chunk in deliver_route():
            yield chunk
    except (Exception, asyncio.CancelledError) as exception:
        if (
            isinstance(exception, asyncio.CancelledError)
            and not _routing_module._is_local_shutdown_exception(exception)
        ):
            # A cancellation that is not this worker's own teardown is the
            # runtime taking the task down for its own reasons, so it stays
            # cooperative and is never read as a finished turn.
            raise
        if _routing_module._is_local_shutdown_exception(exception):
            # The worker is being replaced.  A clean close would be read as a
            # finished turn by a client that waits for a terminal frame, so
            # state the restart and let the client resend onto the replacement.
            # The shutdown patch ends a turn the drain could not finish by
            # cancelling it (``base._retire_remaining_streams``), and the
            # cancellation surfaces here as a ``BaseException`` the error
            # branches below never see.
            yield _synthesized_native_stream_error_chunk(request_data, exception)
            return
        if saw_terminal:
            return
        if _routing_module._is_request_scoped_priority_deployment_failover_error(
            exception,
            request_data,
        ):
            _routing_module._mark_exception_for_deployment_failover(
                exception,
                request_data,
            )
        # Committing the buffered start to the client -- which the chunk
        # cap does after 20 frames -- must not cost a thinking-only turn
        # its route recovery.  An answer that was never delivered leaves
        # nothing to reconcile, so a peer route may still serve the turn;
        # a stream that already showed answer text keeps its pinned
        # behaviour and reports the failure itself.
        if visible_output_delivered:
            raise
        async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
            request_data,
            exception,
        ):
            yield fallback_chunk
        return

    if withheld_ceiling_terminal is not None:
        # The route stopped at its own ceiling.  Ask it for the rest and splice
        # the continuation into this same answer; the withheld frame is sent
        # only when there is nothing more to ask for.
        continuation_closed = False
        continuation_error: dict[str, Exception] = {}
        accounting_source = chat_usage_frame or withheld_ceiling_terminal
        initial_chat_usage = None if is_anthropic_stream else _stream_chunk_dump(accounting_source).get("usage")
        extra_chat_usage: dict = {}
        async for chunk in _stream_continuation_module._stream_native_continuation_rounds(
            request_data,
            "".join(delivered_text_parts),
            stream_idle_timeout_seconds=_resolved_stream_timeout_seconds(
                request_data,
                "stream_idle_timeout_seconds",
                _routing_module._stream_idle_timeout_seconds_for_request,
            ),
            ceiling_chunk=withheld_ceiling_terminal,
            answered_output_tokens=answered_output_tokens,
            anthropic_index_offset=highest_anthropic_index + 1,
            chat_usage=extra_chat_usage,
            continuation_error=continuation_error,
            require_visible_text=continuation_requires_visible_text,
        ):
            # The same test the continuation applies before it hands over a
            # route's closing frame: that frame is the only terminal it yields.
            if _native_stream_chunk_is_terminal(chunk, request_data, set()):
                continuation_closed = True
            yield chunk
        exception = continuation_error.get("exception")
        if (
            continuation_requires_visible_text
            and not continuation_closed
            and exception is None
        ):
            # A zero-round limit or an ineligible resume must never restore the
            # reasoning-only ``stop`` as a successful empty answer.
            exception = _native_stream_incomplete_exception(
                request_data,
                buffered_chunks=native_chunk_count,
            )
            exception.stream_incomplete = True  # type: ignore[attr-defined]
            continuation_error["exception"] = exception
        # Restore the limit frame only if the continuation was ineligible or disabled.
        if not continuation_closed and exception is None:
            if extra_chat_usage and _stream_chunk_dump(withheld_ceiling_terminal).get("usage"):
                withheld_ceiling_terminal = _stream_continuation_module._chat_chunk_with(
                    withheld_ceiling_terminal, usage=None
                )
            yield withheld_ceiling_terminal
            # The frame that closes the withheld one travels with it.  Sending
            # the ceiling alone left the client on an answer that never ended,
            # which it renders as a reply cut off at the route's output limit.
            for closer in withheld_ceiling_closers:
                yield closer
        if not is_anthropic_stream:
            if extra_chat_usage or ((continuation_closed or exception is not None) and initial_chat_usage):
                _stream_continuation_module._sum_chat_token_usage(extra_chat_usage, initial_chat_usage or {})
                options = request_data.get("stream_options") or {}
                if options.get("include_usage") and not request_data.get("_litellm_strip_stream_usage"):
                    yield _stream_continuation_module._chat_chunk_with(accounting_source, choices=[], usage=extra_chat_usage)
            elif chat_usage_frame is not None:
                yield chat_usage_frame
        if exception is not None:
            yield _synthesized_native_stream_error_chunk(
                request_data, exception, incomplete_continuation=True
            )
        return

    if not saw_terminal:
        incomplete_exception = _native_stream_incomplete_exception(
            request_data,
            buffered_chunks=native_chunk_count,
        )
        # Same rule for the stream that simply ended: the route is only
        # pinned once it has delivered part of the answer.  A clean EOF
        # after thinking alone advances to the next route instead of
        # ending the turn with a route the user never saw an answer from.
        if visible_output_delivered:
            if _routing_module._is_local_shutdown_exception(
                incomplete_exception
            ):
                # The same ending the exception branch above reports, for the
                # same reason: this body is about to close with no terminal
                # frame, and a Chat client that reads that close as a finished
                # turn keeps a half-written answer it will never be told is
                # unfinished (Cherry Studio reports it as ``Invalid response:
                # the provider response could not be processed``).  The restart
                # is the one stop that resends onto the replacement.
                yield _synthesized_native_stream_error_chunk(
                    request_data,
                    incomplete_exception,
                )
                return
            raise incomplete_exception
        async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
            request_data,
            incomplete_exception,
        ):
            yield fallback_chunk
        return

def _response_assistant_text(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    content = item.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        text = part.get("text") or part.get("output_text")
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)

def _shape_browser_complete_chunk(chunk: Any, request_data: dict) -> Any:
    """Keep CUA's completion marker out of the final-answer phase.

    The browser service closes an activity with a standalone assistant
    commentary.  A route that reports it as a final answer makes Codex end
    the turn with no user-facing answer (live 2026-12-07: a 42-minute
    research turn stopped on ``::browser-complete``).  The marker remains
    in the commentary history so the activity still closes, and a
    commentary continuation asks the model for the answer it displaced.
    """

    dumped = _stream_chunk_dump(chunk)
    if not isinstance(dumped, dict):
        return chunk
    event_type = _stream_chunk_type(dumped)
    if event_type in {"response.output_item.added", "response.output_item.done"}:
        item = dumped.get("item")
        if not isinstance(item, dict) or item.get("type") != "message":
            return chunk
        if str(item.get("role") or "").lower() != "assistant":
            return chunk
        if not _codex_contract_module.is_browser_complete_marker(
            _response_assistant_text(item)
        ):
            return chunk
        if str(item.get("phase") or "").lower() == "commentary":
            return chunk
        copied = copy.deepcopy(dumped)
        copied["item"]["phase"] = "commentary"
        return _json_stream_event(copied)
    if event_type != "response.completed":
        return chunk
    response = dumped.get("response")
    if not isinstance(response, dict):
        return chunk
    output = response.get("output")
    if not isinstance(output, list):
        output = []
    if any(
        isinstance(item, dict) and _stream_output_item_is_tool_call(item.get("type"))
        for item in output
    ):
        return chunk
    messages = [
        item
        for item in output
        if isinstance(item, dict)
        and item.get("type") == "message"
        and str(item.get("role") or "").lower() == "assistant"
        and _response_assistant_text(item).strip()
    ]
    if not messages:
        mirror = response.get("output_text")
        if not _codex_contract_module.is_browser_complete_marker(mirror):
            return chunk
        copied = copy.deepcopy(dumped)
        copied["response"]["output"] = [{
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": mirror}],
        }]
        return _shape_browser_complete_chunk(copied, request_data)
    if not all(
        _codex_contract_module.is_browser_complete_marker(
            _response_assistant_text(item)
        )
        for item in messages
    ):
        return chunk
    previous = _codex_contract_module.trailing_browser_complete_markers(request_data)
    if previous:
        # The model answered the continuation with the control marker
        # again.  Continuing again would repeat this turn forever.
        return chunk
    copied = copy.deepcopy(dumped)
    copied_response = copied["response"]
    copied_response["end_turn"] = False
    copied_response["output_text"] = _codex_contract_module.BROWSER_COMPLETE_CONTINUATION
    for item in copied_response.get("output") or []:
        if (
            isinstance(item, dict)
            and item.get("type") == "message"
            and str(item.get("role") or "").lower() == "assistant"
        ):
            item["phase"] = "commentary"
            item["status"] = "completed"
    copied_response.setdefault("output", []).append(
        _codex_contract_module.browser_complete_continuation_item(
            f"msg_browser_complete_{uuid.uuid4().hex}"
        )
    )
    _trace_module._request_route_trace(
        "codex_browser_complete_continued",
        request_data,
        previous_markers=previous,
    )
    return _json_stream_event(copied)

async def _yield_guarded_original_stream(
    buffer: List[Any],
    response: Any,
    request_data: dict,
    *,
    saw_responses_completed: bool = False,
    stream_started_at: Optional[float] = None,
    saw_visible_output: bool = False,
    reading_upstream_stream: bool = False,
    synthesize_completed_on_clean_eof_after_visible_output: bool = False,
    on_responses_completed: Optional[Callable[[], None]] = None,
    raw_tool_call_text_filter: Optional[Any] = None,
    buffer_already_sanitized: bool = False,
) -> AsyncIterator[Any]:
    if not _request_is_responses_stream(request_data):
        async for chunk in _yield_native_stream_with_output_limit_continuation(
            buffer,
            response,
            request_data,
            stream_started_at=stream_started_at,
            saw_visible_output=saw_visible_output,
        ):
            yield chunk
        return

    if _responses_request_module._request_has_structured_codex_compaction(
        request_data
    ):
        async for chunk in _yield_validated_structured_codex_compaction_stream(
            buffer,
            response,
            request_data,
        ):
            yield chunk
        return

    if _codex_contract_module.descendant_tool_loop_exhausted(request_data):
        exception = _descendant_tool_loop_exhausted_exception()
        _trace_module._request_route_trace(
            "codex_descendant_tool_loop_terminal",
            request_data,
            reason="repeated_lifecycle_tool_calls_after_recovery",
        )
        yield _synthesized_failed_response_event(request_data, exception)
        await _close_async_iterator_safely(response)
        return

    event_tail: List[Any] = []
    visible_output_seen = saw_visible_output
    # Track assistant output separately from reasoning. Even a brief
    # commentary message has reached the conversation and rules out replay;
    # reasoning alone also cannot make an empty completion a usable result.
    assistant_output_seen = False
    generated_output_seen = False
    seen_output_item_ids: set[str] = set()
    pending_tool_items: dict[str, tuple[int, dict[str, Any]]] = {}
    completed_output_items: dict[int, dict[str, Any]] = {}
    # A Responses stream reports its outcome through a terminal ``completed``
    # event rather than through LiteLLM's stream-completion callback, so this
    # branch has to name the serving route itself. Without it a Responses
    # request that answered perfectly never looks like a route that worked.
    success_recorded = False

    def record_responses_stream_success() -> None:
        nonlocal success_recorded
        if success_recorded or on_responses_completed is None:
            return
        success_recorded = True
        on_responses_completed()

    completion_state = _ResponsesStreamCompletionState(request_data)
    # The contract can only ask for a call through ``tool_choice``; a route may
    # accept the field and still answer in text.  Read the contract's own
    # requirement once, so the response side can tell that tool-free answer
    # apart from an ordinary final reply.  The requirement is only a demand
    # when this request carries it: official DeepSeek thinking and a relaxed
    # protocol fallback leave the lifecycle metadata in place but send
    # ``auto``, and holding such an answer open looped a completed turn into
    # ``invalid_prompt`` (live 2026-12-04).
    required_call_choice = _codex_contract_module.required_tool_call_choice(
        request_data
    )
    if required_call_choice is not None:
        wire_choice = _codex_contract_module.required_tool_call_choice_on_wire(
            request_data
        )
        if wire_choice is None:
            _trace_module._request_route_trace(
                "codex_required_call_unenforced",
                request_data,
                choice=required_call_choice,
                reason="tool_choice_not_on_wire",
            )
        required_call_choice = wire_choice
    saw_image_generation_activity = False
    namespace_by_name = _responses_output_module._responses_namespace_tool_map(
        request_data.get("input"),
        request_data,
    )
    custom_tool_names = _responses_output_module._responses_custom_tool_names(
        request_data.get("input"),
        request_data,
    )
    declared_lifecycle_choices = {
        name
        for name in ("list_agents", "followup_task", "wait_agent")
        if namespace_by_name.get(name) == "collaboration"
        and name in _codex_contract_module.declared_tool_names(request_data)
    }
    if required_call_choice in {"list_agents", "followup_task", "wait_agent"}:
        allowed_lifecycle_recovery_choices = (
            {required_call_choice}
            if required_call_choice in declared_lifecycle_choices
            else set()
        )
    elif required_call_choice == "required":
        allowed_lifecycle_recovery_choices = declared_lifecycle_choices
    else:
        allowed_lifecycle_recovery_choices = set()
    allowed_tool_search_recovery = (
        required_call_choice == "required"
        and _codex_contract_module.declares_tool_search(request_data)
    )
    textual_lifecycle_call_allowed = (
        bool(allowed_lifecycle_recovery_choices) or allowed_tool_search_recovery
    )

    def assistant_message_text_fragment(chunk: Any) -> Optional[str]:
        """The first visible assistant answer text carried by one frame."""

        dumped_chunk = _stream_chunk_dump(chunk)
        if not isinstance(dumped_chunk, dict):
            return None
        chunk_kind = _stream_chunk_type(dumped_chunk)
        fragment: Any = None
        if chunk_kind == "response.output_text.delta":
            fragment = dumped_chunk.get("delta")
        elif chunk_kind == "response.output_text.done":
            fragment = dumped_chunk.get("text")
        elif chunk_kind in {"response.output_item.added", "response.output_item.done"}:
            streamed_item = dumped_chunk.get("item")
            if (
                isinstance(streamed_item, dict)
                and streamed_item.get("type") == "message"
                and str(streamed_item.get("role") or "").lower() == "assistant"
            ):
                streamed_content = streamed_item.get("content")
                if isinstance(streamed_content, list):
                    fragment = "".join(
                        part.get("text", "")
                        for part in streamed_content
                        if isinstance(part, dict)
                        and isinstance(part.get("text"), str)
                    )
        elif chunk_kind == "response.completed":
            response = dumped_chunk.get("response")
            streamed_output = response.get("output") if isinstance(response, dict) else None
            if isinstance(streamed_output, list):
                fragments = []
                for streamed_item in streamed_output:
                    if (
                        isinstance(streamed_item, dict)
                        and streamed_item.get("type") == "message"
                        and str(streamed_item.get("role") or "").lower() == "assistant"
                    ):
                        streamed_content = streamed_item.get("content")
                        if isinstance(streamed_content, list):
                            fragments.append(
                                "".join(
                                    part.get("text", "")
                                    for part in streamed_content
                                    if isinstance(part, dict)
                                    and isinstance(part.get("text"), str)
                                )
                            )
                fragment = "".join(fragments)
        if isinstance(fragment, str) and fragment.strip():
            return fragment
        return None

    initial_lifecycle_fragment = next(
        (
            fragment
            for raw_chunk in buffer
            if (fragment := assistant_message_text_fragment(raw_chunk)) is not None
        ),
        None,
    )
    textual_lifecycle_call_candidate = (
        textual_lifecycle_call_allowed
        and initial_lifecycle_fragment is not None
        and initial_lifecycle_fragment.lstrip()[0] in ("[", "{", chr(96))
    )
    # A reasoning summary releases the start buffer before the model writes its
    # first answer token.  The lifecycle choice still decides whether the next
    # assistant message is a printed tool transcript, so wait for the first
    # visible answer fragment instead of treating an empty buffer as ordinary
    # prose (live 2026-12-22: reasoning arrived first and the JSON message
    # streamed straight into the thread).
    textual_lifecycle_gate_pending = (
        textual_lifecycle_call_allowed
        and initial_lifecycle_fragment is None
    )
    buffered_lifecycle_message_chunks: list[Any] = []
    lifecycle_message_item_ids: set[str] = set()
    custom_tool_item_ids: set[str] = set()
    completed_custom_tool_input_item_ids: set[str] = set()
    interrupted_tool_ids: set[str] = set()
    custom_tool_input_delta_tracker = _responses_output_module._CustomToolInputDeltaTracker()
    if raw_tool_call_text_filter is None:
        raw_tool_call_text_filter = _web_search_native_module._RawToolCallTextFilter()

    def shape_required_call_item(chunk: Any) -> Any:
        """Keep an assistant message in the commentary phase this turn needs.

        Codex records a completed assistant message without ``phase`` as the
        turn's final answer.  A required call that the route skipped is not
        that answer, so the item's opening and closing frames say commentary
        before the terminal arrives; the terminal then carries the same phase.
        """

        if required_call_choice is None:
            return chunk
        dumped = _stream_chunk_dump(chunk)
        if not isinstance(dumped, dict):
            return chunk
        if _stream_chunk_type(dumped) not in {
            "response.output_item.added",
            "response.output_item.done",
        }:
            return chunk
        item = dumped.get("item")
        if not isinstance(item, dict) or item.get("type") != "message":
            return chunk
        if str(item.get("role") or "").lower() != "assistant":
            return chunk
        if str(item.get("phase") or "").lower() == "commentary":
            return chunk
        copied = copy.deepcopy(dumped)
        copied["item"]["phase"] = "commentary"
        return _json_stream_event(copied)

    def normalize_tool_bridge_chunk(chunk: Any) -> Any:
        normalized = _responses_output_module._normalize_response_stream_tool_bridge_chunk(
            chunk,
            namespace_by_name,
            custom_tool_names,
            custom_tool_item_ids,
            custom_tool_input_delta_tracker,
        )
        if _stream_chunk_type(normalized) == "response.output_item.done":
            item = _stream_chunk_dump(normalized).get("item")
            if _unfinished_client_call(item) and _codex_contract_module._is_codex_responses_request(request_data):
                # An item can close with status incomplete. Codex dispatches
                # calls on output_item.done, before it sees the terminal.
                interrupted_tool_ids.update(_stream_output_item_identity_keys(item))
                _pop_pending_tool_item_for_item(pending_tool_items, item)
                return None
        return shape_required_call_item(normalized)

    def sanitize_visible_text_chunk(chunk: Any) -> Optional[Any]:
        return _web_search_native_module._sanitize_raw_tool_call_text_stream_chunk(
            chunk,
            raw_tool_call_text_filter,
            request_data,
        )

    def deliverable_client_chunks(chunk: Any):
        delivered = _responses_stream_chunk_for_delivery(
            completion_state.chunk_for_delivery(chunk, request_data),
            request_data,
        )
        if delivered is not None:
            delivered = _shape_browser_complete_chunk(delivered, request_data)
        if delivered is not None:
            _remember_delivered_stream_chunk(delivered, request_data)
            yield delivered

    def undeclared_tool_call_name(chunk: Any) -> Optional[str]:
        """The name of a call naming a tool this request never declared.

        The declared set is carried by the request itself, so a call outside it
        is a protocol error rather than a capability gap: the client cannot
        execute the name, and letting it through ends the turn on a call that
        nothing will ever answer.
        """

        if not _codex_contract_module.declared_tool_names(request_data):
            return None
        dumped = _stream_chunk_dump(chunk)
        if not isinstance(dumped, dict):
            return None
        chunk_type = _stream_chunk_type(dumped)
        item: Any = None
        if chunk_type in {"response.output_item.added", "response.output_item.done"}:
            item = dumped.get("item")
        elif chunk_type == "response.completed":
            return None
        elif isinstance(dumped.get("item"), dict):
            item = dumped.get("item")
        if not isinstance(item, dict) or item.get("type") != "function_call":
            return None
        name = _codex_contract_module._tool_definition_name(item)
        if name is None or not _codex_contract_module.is_undeclared_tool_call(
            request_data,
            name,
        ):
            return None
        return name

    def remember_deliverable_output(chunk: Any) -> None:
        nonlocal visible_output_seen, assistant_output_seen
        visible_output_seen = visible_output_seen or _stream_chunk_has_delivered_output(
            chunk, request_data
        )
        assistant_output_seen = assistant_output_seen or _stream_chunk_has_visible_output(chunk)

    def lifecycle_message_chunk_info(
        chunk: Any,
    ) -> tuple[bool, Optional[str]]:
        """Whether a frame belongs to the assistant message, and its text."""

        dumped = _stream_chunk_dump(chunk)
        if not isinstance(dumped, dict):
            return False, None
        kind = _stream_chunk_type(dumped)
        if kind in {"response.output_item.added", "response.output_item.done"}:
            item = dumped.get("item")
            if (
                not isinstance(item, dict)
                or item.get("type") != "message"
                or str(item.get("role") or "").lower() != "assistant"
            ):
                return False, None
            item_id = item.get("id")
            if isinstance(item_id, str) and item_id:
                lifecycle_message_item_ids.add(item_id)
            content = item.get("content")
            if isinstance(content, list):
                text = "".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict)
                    and isinstance(part.get("text"), str)
                )
                if text.strip():
                    return True, text
            return True, None
        if kind in {
            "response.output_text.delta",
            "response.output_text.done",
            "response.content_part.added",
            "response.content_part.done",
            "response.output_text.annotation.added",
        }:
            fragment: Optional[str] = None
            if kind == "response.output_text.delta":
                delta = dumped.get("delta")
                if isinstance(delta, str) and delta.strip():
                    fragment = delta
            elif kind == "response.output_text.done":
                text = dumped.get("text")
                if isinstance(text, str) and text.strip():
                    fragment = text
            elif kind in {"response.content_part.added", "response.content_part.done"}:
                part = dumped.get("part")
                if (
                    isinstance(part, dict)
                    and isinstance(part.get("text"), str)
                    and part["text"].strip()
                ):
                    fragment = part["text"]
            if kind in {"response.output_text.delta", "response.output_text.done"}:
                return True, fragment
            item_id = dumped.get("item_id")
            if isinstance(item_id, str) and item_id in lifecycle_message_item_ids:
                return True, fragment
        return False, None

    def buffer_textual_lifecycle_chunk(
        chunk: Any,
    ) -> tuple[bool, list[Any]]:
        nonlocal buffered_lifecycle_message_chunks
        nonlocal textual_lifecycle_call_candidate, textual_lifecycle_gate_pending
        if not (textual_lifecycle_call_candidate or textual_lifecycle_gate_pending):
            return False, []
        is_message_chunk, fragment = lifecycle_message_chunk_info(chunk)
        if not is_message_chunk:
            return False, []
        if textual_lifecycle_gate_pending:
            if fragment is not None:
                textual_lifecycle_gate_pending = False
                textual_lifecycle_call_candidate = (
                    fragment.lstrip()[0] in ("[", "{", chr(96))
                )
            if textual_lifecycle_gate_pending:
                buffered_lifecycle_message_chunks.append(chunk)
                return True, []
            if not textual_lifecycle_call_candidate:
                buffered_lifecycle_message_chunks.append(chunk)
                released = buffered_lifecycle_message_chunks
                buffered_lifecycle_message_chunks = []
                return False, released
        buffered_lifecycle_message_chunks.append(chunk)
        return True, []

    def release_buffered_lifecycle_message_chunks():
        """Deliver the model's own commentary after an unrepaired terminal."""

        nonlocal buffered_lifecycle_message_chunks
        released = buffered_lifecycle_message_chunks
        buffered_lifecycle_message_chunks = []
        for released_chunk in released:
            remember_deliverable_output(released_chunk)
            for delivered_chunk in deliverable_client_chunks(released_chunk):
                yield delivered_chunk

    def remember(chunk: Any, *, output_delivered: bool = True) -> None:
        nonlocal generated_output_seen, saw_image_generation_activity
        event_tail.append(chunk)
        if len(event_tail) > _STREAM_ERROR_FALLBACK_START_BUFFER_CHUNKS:
            del event_tail[0]
        completion_state.remember(chunk)
        generated_output_seen = (
            generated_output_seen
            or _responses_stream_chunk_has_generated_output(chunk)
        )
        saw_image_generation_activity = (
            saw_image_generation_activity
            or _image_generation_module._response_has_image_generation_activity(chunk)
        )
        _remember_stream_output_item_ids(
            chunk,
            seen_output_item_ids,
            pending_tool_items,
            completed_output_items,
        )
        dumped = _stream_chunk_dump(chunk)
        if output_delivered and not _responses_stream_chunk_is_incomplete_terminal(dumped):
            remember_deliverable_output(chunk)
        if _stream_chunk_type(dumped) == "response.custom_tool_call_input.done":
            item_id = dumped.get("item_id") or dumped.get("id")
            input_text = dumped.get("input")
            if isinstance(item_id, str) and item_id and isinstance(input_text, str):
                completed_custom_tool_input_item_ids.add(item_id)
                for _output_index, item in pending_tool_items.values():
                    if item_id in _stream_output_item_identity_keys(item):
                        item["input"] = input_text
        if _responses_stream_chunk_is_completed(chunk):
            _remember_completed_response_output_items(
                chunk,
                completed_output_items,
            )
    def synthesized_text() -> str:
        return completion_state.synthesized_text()

    def completed_output_is_tool_call_only() -> bool:
        return bool(completed_output_items) and all(
            _stream_output_item_is_tool_call(_web_search_native_module._response_item_get(item, "type"))
            for item in completed_output_items.values()
        )

    def completed_output_has_visible_assistant_text() -> bool:
        return any(
            _response_item_has_assistant_text(item)
            for item in completed_output_items.values()
        )

    def terminal_completed_output_items(
        *,
        allow_tool_call_only: bool = False,
    ) -> Optional[dict[int, dict[str, Any]]]:
        if not completed_output_items:
            return completed_output_items
        if completed_output_has_visible_assistant_text():
            return completed_output_items
        if completed_output_is_tool_call_only():
            if allow_tool_call_only:
                return completed_output_items
            if synthesized_text().strip():
                return {}
            return None
        if synthesized_text().strip():
            return {}
        return None

    def completed_response_has_output_items(chunk: Any) -> bool:
        """Whether this terminal states an output list with any item at all.

        A fabricated terminal that omits the answer carries a reasoning item
        (and possibly an empty message), while a relay may legitimately state a
        terminal with no output list at all.  Only the former can silently
        replace an answer the reader already saw.
        """

        dumped = _stream_chunk_dump(chunk)
        response = dumped.get("response") if isinstance(dumped, dict) else None
        output = response.get("output") if isinstance(response, dict) else None
        return isinstance(output, list) and bool(output)

    def completed_terminal_event(
        reason: str,
        *,
        allow_tool_call_only: bool = False,
    ) -> Optional[_JSONStreamEvent]:
        terminal_items = terminal_completed_output_items(
            allow_tool_call_only=allow_tool_call_only,
        )
        if terminal_items is None:
            return None
        completed = _synthesized_completed_response_event(
            terminal_items,
            completion_state.created_response,
            completion_state.model,
            fallback_text=synthesized_text(),
        )
        if completed is None:
            return None
        _trace_module._request_route_trace(
            "responses_active_stream_synthesized_completed_event", request_data,
            reason=reason,
            already_yielded_visible_output=True,
        )
        return completed

    def completed_image_generation_terminal_event(
        reason: str,
    ) -> Optional[_JSONStreamEvent]:
        if not _image_generation_module._response_has_image_generation_result_payload(
            list(completed_output_items.values())
        ):
            return None
        return completed_terminal_event(reason, allow_tool_call_only=True)

    def completed_custom_tool_terminal_events() -> list[_JSONStreamEvent]:
        if completed_output_has_visible_assistant_text() or synthesized_text().strip():
            return []
        completed_custom_tool_items = [
            item
            for item in completed_output_items.values()
            if item.get("type") == "custom_tool_call"
        ]
        if not pending_tool_items and not completed_custom_tool_items:
            return []
        if any(
            not isinstance(item.get("type"), str) or item.get("type") not in {"reasoning", "custom_tool_call"}
            for item in completed_output_items.values()
        ):
            return []
        for _output_index, item in pending_tool_items.values():
            if item.get("type") != "custom_tool_call":
                return []
            if not any(
                item_id in completed_custom_tool_input_item_ids
                for item_id in _stream_output_item_identity_keys(item)
            ):
                return []
        if pending_tool_items:
            events = _synthesized_pending_tool_completion_events(
                pending_tool_items,
                completed_output_items,
                completion_state.created_response,
                completion_state.model,
            )
        else:
            completed = _synthesized_completed_response_event(
                completed_output_items,
                completion_state.created_response,
                completion_state.model,
            )
            events = [completed] if completed is not None else []
        if events:
            _trace_module._request_route_trace(
                "responses_active_stream_synthesized_completed_event", request_data,
                reason="completed custom tool call before terminal response event",
                already_yielded_visible_output=True,
            )
        return events

    # An empty completion is this proxy's own verdict, not an upstream cut.  It
    # ends the read loop the same way, but the two must not be conflated: a cut
    # stream is evidence against the route and is quarantined on the first
    # occurrence, while an answer that spent its whole budget thinking is a
    # request that asked for too little.  Conflated, one ``max_output_tokens:
    # 16`` probe on a thinking route evicted the fastest route for five minutes,
    # and every request in that window fell to a relay seven times slower.
    empty_completion_ended_stream = False

    def reopen_the_turn_after_an_unseen_cut(failure: Exception) -> bool:
        """Retry an item-cap cut only if the client has received no output."""

        if visible_output_seen or pending_tool_items or completion_state.finished_argument_item_ids:
            return False
        if getattr(failure, "item_cap_cut", False) and _repair_heavy_replay_request(
            request_data, failure, trigger="item_cap"
        ):
            # The body, not the route, was the problem: retry the same turn --
            # and the same order-first route -- with the repaired request.  The
            # route is not charged and not excluded, and the fallback round
            # stays on it (the repair already marked the failure).
            _trace_module._request_route_trace(
                "responses_cut_before_visible_output_retried", request_data,
                exception=_routing_module._trace_exception(failure),
                request_repaired=True,
            )
            return True
        if not _routing_module._claim_thinking_only_cut_retry(request_data):
            return False
        if _routing_module._is_request_scoped_priority_deployment_failover_error(
            failure,
            request_data,
        ):
            _routing_module._mark_exception_for_deployment_failover(
                failure,
                request_data,
            )
        _trace_module._request_route_trace(
            "responses_cut_before_visible_output_retried", request_data,
            exception=_routing_module._trace_exception(failure),
        )
        return True

    def interrupted_tool_step(chunk: Any) -> Optional[list[_JSONStreamEvent]]:
        if _stream_chunk_type(chunk) != "response.incomplete":
            return None
        pending_call = any(
            item.get("type") in {"function_call", "custom_tool_call"}
            and key not in completed_custom_tool_input_item_ids
            and key not in completion_state.finished_argument_item_ids
            for key, (_, item) in pending_tool_items.items()
        )
        if not _codex_tool_output_limit(
            chunk, request_data, unfinished_call=bool(interrupted_tool_ids) or pending_call,
        ):
            return None
        return committed_incomplete_terminal_event(chunk, None, tool_cut=True)

    def committed_incomplete_terminal_event(
        chunk: Any,
        failure: Optional[Exception],
        *,
        tool_cut: bool = False,
    ) -> Optional[list[_JSONStreamEvent]]:
        """Continue an item-capped Responses step without replaying delivered data.

        A completed client tool call is returned so Codex can execute it. If
        the model was still thinking or writing, close the truncated response
        as commentary and tell Codex to continue the same request on its next
        sample. An incomplete terminal must never be forwarded as the end of
        the caller's task.
        """

        if _stream_chunk_type(_stream_chunk_dump(chunk)) != "response.incomplete":
            return None
        capped_step = tool_cut or (
            _responses_incomplete_terminal_reason(chunk)
            in _UPSTREAM_INPUT_ITEM_LIMIT_REASONS
        )
        if pending_tool_items and not capped_step:
            # A half-written tool call is not an outcome: the work it stands for
            # never started, so this turn has to be resent instead of accepted
            # as a partial answer. At an item cap, keep the stated stop and
            # leave unfinished calls out of the terminal output.
            return None
        if not capped_step and failure is not None and _routing_module._is_request_scoped_priority_deployment_failover_error(
            failure,
            request_data,
        ):
            _routing_module._mark_exception_for_deployment_failover(
                failure,
                request_data,
            )
        if capped_step:
            # This is a completed continuation step, not a failed client turn;
            # keep its route eligible while the client samples the task again.
            terminal_dump = _stream_chunk_dump(chunk)
            terminal_response = terminal_dump.get("response")
            terminal_output = (
                terminal_response.get("output")
                if isinstance(terminal_response, dict)
                else None
            )
            if isinstance(terminal_output, list):
                for index, item in enumerate(terminal_output):
                    if not isinstance(item, dict):
                        continue
                    item_type = item.get("type")
                    if _stream_output_item_is_tool_call(item_type):
                        if _unfinished_client_call(item) or interrupted_tool_ids.intersection(
                            _stream_output_item_identity_keys(item)
                        ):
                            continue
                        # A call can only be handed to the client when the
                        # upstream completed the item or explicitly finished
                        # its argument stream. Never turn a truncated JSON
                        # argument delta into an executable tool call.
                        pending_key = _pending_tool_item_key_for_item(
                            pending_tool_items, item
                        )
                        arguments_finished = any(
                            key in completion_state.finished_argument_item_ids
                            for key in _stream_output_item_identity_keys(item)
                        )
                        if item.get("status") != "completed" and not (
                            pending_key is not None and arguments_finished
                        ):
                            continue
                        item = copy.deepcopy(item)
                        item["status"] = "completed"
                        if pending_key is not None:
                            # The event builder consumes this entry to avoid
                            # sending output_item.added a second time.
                            pending_index, pending_item = pending_tool_items[pending_key]
                            item = _apply_stream_function_arguments(
                                {**pending_item, **item},
                                completion_state.arguments_by_item_id,
                            )
                            index = pending_index
                    elif item.get("status") != "completed":
                        item = copy.deepcopy(item)
                        item["status"] = "completed"
                    if item.get("type") == "message" and item.get("role") == "assistant":
                        item = copy.deepcopy(item)
                        item["phase"] = "commentary"
                        item["status"] = "completed"
                    completed_output_items.setdefault(index, copy.deepcopy(item))

                for index, item in list(completed_output_items.items()):
                    if item.get("type") == "message" and item.get("role") == "assistant":
                        updated = copy.deepcopy(item)
                        updated["phase"] = "commentary"
                        updated["status"] = "completed"
                        completed_output_items[index] = updated
                    elif item.get("type") == "reasoning":
                        updated = copy.deepcopy(item)
                        updated["status"] = "completed"
                        completed_output_items[index] = updated

            # Reaching an upstream item cap is a finished *step*, not a
            # finished agent turn. Return a completed commentary response so
            # Codex samples the same task again with this progress in history.
            # This also carries output streamed as deltas when the upstream
            # omitted its partial message from the terminal snapshot.
            has_completed_tool = any(
                item.get("status") == "completed"
                and (
                    item.get("type") in {"function_call", "custom_tool_call", "computer_call"}
                    or (
                        item.get("type") == "tool_search_call"
                        and item.get("execution") == "client"
                        and item.get("call_id")
                    )
                )
                for item in completed_output_items.values()
            )
            assistant_messages = [
                item
                for item in completed_output_items.values()
                if item.get("type") == "message"
                and item.get("role") == "assistant"
                and _response_item_has_assistant_text(item)
            ]
            trailing_progress = (
                _responses_request_module._codex_replay_trailing_progress_messages(
                    request_data
                )
            )
            if (
                trailing_progress >= _codex_contract_module._CODEX_PROGRESS_LOOP_MESSAGES
                and (not has_completed_tool or assistant_messages)
            ):
                exhausted = _progress_loop_exhausted_exception()
                _trace_module._request_route_trace(
                    "codex_progress_loop_terminal",
                    request_data,
                    reason="output_limit_after_repeated_progress" if tool_cut else "max_messages_after_repeated_progress",
                    trailing_progress_messages=trailing_progress,
                )
                return [
                    failed_terminal_event(
                        "progress-only response after recovery checkpoint",
                        exhausted,
                    )
                ]
            events: list[_JSONStreamEvent] = []
            if not has_completed_tool:
                # Preserve streamed partial text only when the terminal output
                # does not already contain it. Duplicating it in the completed
                # response makes Codex render the same progress twice.
                progress_text = "" if assistant_messages or tool_cut else synthesized_text().strip()
                continuation = (
                    "The output limit interrupted a tool call before it ran. "
                    "Continue the task with smaller calls, preserving completed work."
                    if tool_cut else
                    "The task is unfinished. Continue the original request from the progress so far without repeating completed work."
                )
                text = "\n\n".join(
                    part for part in (progress_text, continuation) if part
                )
                next_index = max(
                    completion_state.last_output_index, max(completed_output_items, default=-1)
                ) + 1
                completed_output_items[next_index] = {
                    "id": f"msg_continue_{os.getpid()}_{time.time_ns()}",
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{
                        "type": "output_text",
                        "text": text,
                        "annotations": [],
                    }],
                }
                if tool_cut:
                    # Codex continues on end_turn=false, but only records the
                    # smaller-call hint in history when the message streams.
                    events.extend(
                        _json_stream_event(event)
                        for event in _web_search_native_module._message_item_stream_events(
                            completed_output_items[next_index], next_index,
                        )
                    )
            completed = _synthesized_completed_response_event(
                completed_output_items,
                completion_state.created_response,
                completion_state.model,
                end_turn=False,
                terminal=chunk,
            )
            if completed is None:
                return None
            if has_completed_tool:
                events = _synthesized_missing_completed_tool_events(
                    completed, seen_output_item_ids, pending_tool_items,
                )
                reason = "output limit after completed client tool call" if tool_cut else "route item cap after completed client tool call"
            else:
                reason = "output limit during client tool call" if tool_cut else "route item cap; continuing unfinished agent turn"
            _trace_module._request_route_trace(
                "responses_active_stream_synthesized_completed_event", request_data,
                reason=reason, already_yielded_visible_output=visible_output_seen,
            )
            return [*events, completed]
        # Other incomplete reasons are not a completed item-cap step. Let the
        # caller retry/fail over or emit a retryable failure; never forward the
        # incomplete terminal as if it ended the task.
        return None

    def failed_terminal_event(reason: str, exception: Optional[Exception] = None) -> _JSONStreamEvent:
        failure = exception or _responses_incomplete_stream_exception(
            reason,
            buffer=event_tail,
            # The event is built here when no lower layer raised one, and the
            # constructor is where an item-cap refusal (`max_messages`) is
            # recorded against the thread.  Without the request it has no
            # thread to record, so the client's reconnect replayed the same
            # 2,000 items and every request ended this way (2026-11-20).
            request_data=request_data,
        )
        # Once part of a Responses stream has reached Codex, replaying that
        # stream could duplicate a tool call or visible output.  Keep the
        # terminal failure for this response, but quarantine the route before
        # Codex reconnects so the next attempt selects a healthy deployment.
        if _routing_module._is_request_scoped_priority_deployment_failover_error(
            failure,
            request_data,
        ):
            _routing_module._mark_exception_for_deployment_failover(
                failure,
                request_data,
            )
        _trace_module._request_route_trace(
            "responses_active_stream_failed_terminal_event", request_data,
            exception=_routing_module._trace_exception(failure),
            reason=reason,
            # The frame that ended this turn is the only evidence of *why* the
            # route cut it, and it used to live only inside a truncated
            # exception text.  Name it here: type, status, the reason the
            # upstream stated, and any error it attached.
            terminal=(
                _responses_incomplete_terminal_summary(event_tail[-1])
                if event_tail
                else None
            ),
            already_yielded_visible_output=True,
        )
        # This terminal is only built once the stream has already delivered part
        # of the answer, so the recovery poll is unavailable and the sentence
        # must say what the reader can actually do.
        return _synthesized_failed_response_event(
            request_data,
            failure,
            after_visible_output=True,
        )

    def recover_textual_lifecycle_call(chunk: Any) -> Optional[_JSONStreamEvent]:
        """Repair one exact declared lifecycle transcript under its call barrier."""

        if not textual_lifecycle_call_candidate:
            return None
        dumped = _stream_chunk_dump(chunk)
        if not isinstance(dumped, dict) or _stream_chunk_type(dumped) != "response.completed":
            return None
        response = dumped.get("response")
        output = response.get("output") if isinstance(response, dict) else None
        if not isinstance(output, list):
            return None
        assistant_items = [
            item for item in output
            if isinstance(item, dict)
            and item.get("type") == "message"
            and str(item.get("role") or "").lower() == "assistant"
        ]
        if len(assistant_items) != 1 or any(
            not isinstance(item, dict) or item.get("type") not in {"message", "reasoning"}
            for item in output
        ):
            return None
        message = assistant_items[0]
        content = message.get("content")
        if isinstance(content, str):
            text = content.strip()
        elif (
            isinstance(content, list)
            and len(content) == 1
            and isinstance(content[0], dict)
            and content[0].get("type") == "output_text"
            and isinstance(content[0].get("text"), str)
        ):
            text = content[0]["text"].strip()
        else:
            return None
        if text.startswith(chr(96) * 3) and text.endswith(chr(96) * 3):
            lines = text.splitlines()
            if len(lines) < 3:
                return None
            text = "\n".join(lines[1:-1]).strip()

        def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate JSON field")
                result[key] = value
            return result

        try:
            parsed = json.loads(text, object_pairs_hook=unique_fields)
        except (TypeError, ValueError):
            return None
        if (
            not isinstance(parsed, list)
            or len(parsed) != 1
            or not isinstance(parsed[0], dict)
            or set(parsed[0]) != {"name", "parameters"}
            or not isinstance(parsed[0].get("parameters"), dict)
        ):
            return None
        recovered_name = parsed[0].get("name")
        recovered_tool_search = (
            recovered_name == "tool_search" and allowed_tool_search_recovery
        )
        if (
            recovered_name not in allowed_lifecycle_recovery_choices
            and not recovered_tool_search
        ):
            return None
        parameters = parsed[0]["parameters"]
        if recovered_tool_search:
            if not set(parameters) <= {"query", "limit"}:
                return None
            query = parameters.get("query")
            if not isinstance(query, str) or not query.strip():
                return None
            if "limit" in parameters:
                limit = parameters["limit"]
                if (
                    isinstance(limit, bool)
                    or not isinstance(limit, int)
                    or limit <= 0
                ):
                    return None
        elif recovered_name == "list_agents":
            if parameters != {}:
                return None
        elif recovered_name == "followup_task":
            if (
                set(parameters) != {"target", "message"}
                or not all(
                    isinstance(parameters[key], str)
                    and bool(parameters[key].strip())
                    for key in ("target", "message")
                )
                or namespace_by_name.get("followup_task") != "collaboration"
            ):
                return None
        elif recovered_name != "wait_agent":
            return None

        identifier = uuid.uuid4().hex
        if recovered_tool_search:
            call_item = {
                "id": f"tsc_recovered_{identifier}",
                "type": "tool_search_call",
                "status": "completed",
                "call_id": f"call_recovered_{identifier}",
                "execution": "client",
                "arguments": copy.deepcopy(parameters),
            }
        else:
            call_item = {
                "id": f"fc_recovered_{identifier}",
                "type": "function_call",
                "status": "completed",
                "call_id": f"call_recovered_{identifier}",
                "name": recovered_name,
                "namespace": "collaboration",
                "arguments": (
                    "{}"
                    if recovered_name == "list_agents"
                    else json.dumps(
                        parameters,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                ),
            }
        replaced_output = [
            call_item if item is message else copy.deepcopy(item)
            for item in output
        ]
        modified = copy.deepcopy(dumped)
        modified_response = modified["response"]
        modified_response["output"] = replaced_output
        modified_response["status"] = "completed"
        modified_response["end_turn"] = False
        modified_response.pop("output_text", None)
        modified_response.pop("incomplete_details", None)
        completed_output_items.clear()
        for index, item in enumerate(replaced_output):
            completed_output_items[index] = copy.deepcopy(item)
        buffered_lifecycle_message_chunks.clear()
        _trace_module._request_route_trace(
            "codex_textual_lifecycle_call_recovered",
            request_data,
            choice=recovered_name,
            recovery=(
                "exact_declared_tool_search_transcript"
                if recovered_tool_search
                else "exact_repeated_declared_lifecycle_transcript"
            ),
        )
        return _json_stream_event(modified)

    def required_call_terminal(chunk: Any) -> Optional[_JSONStreamEvent]:
        """Close a text-only completed step as unfinished, or stop the replay.

        The contract asked for a tool call; a response with no call is not the
        turn's answer, even when the upstream writes a complete message.  The
        client is given the text as commentary and samples the task again.  Two
        continuations are allowed; the third request carries the progress
        checkpoint, and an answer that still skips the call is stated as
        unanswered instead of continuing forever.
        """

        if required_call_choice is None:
            return None
        dumped = _stream_chunk_dump(chunk)
        if _stream_chunk_type(dumped) != "response.completed":
            return None
        response = dumped.get("response")
        if not isinstance(response, dict):
            return None
        output = response.get("output")
        output_items = output if isinstance(output, list) else []
        if any(
            isinstance(item, dict)
            and _stream_output_item_is_tool_call(item.get("type"))
            for item in output_items
        ):
            return None
        recovered_call = recover_textual_lifecycle_call(chunk)
        if recovered_call is not None:
            record_responses_stream_success()
            return recovered_call
        assistant_items = [
            item
            for item in output_items
            if isinstance(item, dict)
            and item.get("type") == "message"
            and str(item.get("role") or "").lower() == "assistant"
        ]
        if (
            response.get("end_turn") is False
            and assistant_items
            and all(item.get("phase") == "commentary" for item in assistant_items)
        ):
            # This step already closed as unfinished commentary (an item-cap
            # continuation, for example); adding a second one would repeat the
            # same instruction in the transcript.
            return None

        trailing_progress = _codex_contract_module.required_tool_call_trailing_progress(
            request_data
        )
        assistant_messages = sum(
            1
            for item in output_items
            if isinstance(item, dict)
            and item.get("type") == "message"
            and str(item.get("role") or "").lower() == "assistant"
        )
        if trailing_progress >= _REQUIRED_CALL_CONTINUATION_LIMIT:
            exception = _required_call_unanswered_exception(required_call_choice)
            _trace_module._request_route_trace(
                "codex_required_call_terminal",
                request_data,
                choice=required_call_choice,
                tool_free_responses=trailing_progress,
                assistant_messages=assistant_messages,
                reason="required_tool_call_unanswered",
            )
            return failed_terminal_event(
                "required tool call unanswered",
                exception,
            )

        modified = copy.deepcopy(dumped)
        modified_response = modified.get("response")
        if not isinstance(modified_response, dict):
            return None
        modified_output = modified_response.get("output")
        if not isinstance(modified_output, list):
            modified_output = []
            modified_response["output"] = modified_output
        for item in modified_output:
            if not isinstance(item, dict):
                continue
            if item.get("type") != "message":
                continue
            if str(item.get("role") or "").lower() != "assistant":
                continue
            item["phase"] = "commentary"
            item["status"] = "completed"
        continuation_text = (
            _edit_replay_module.WAIT_AGENT_CONTINUATION_MESSAGE
            if required_call_choice == "wait_agent"
            else _edit_replay_module.REQUIRED_CALL_CONTINUATION_MESSAGE
        )
        modified_output.append(
            {
                "id": f"msg_required_call_{os.getpid()}_{time.time_ns()}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "phase": "commentary",
                "content": [
                    {
                        "type": "output_text",
                        "text": continuation_text,
                        "annotations": [],
                    }
                ],
            }
        )
        modified_response["status"] = "completed"
        modified_response.pop("incomplete_details", None)
        modified_response["end_turn"] = False
        _trace_module._request_route_trace(
            "codex_required_call_continuation",
            request_data,
            choice=required_call_choice,
            tool_free_responses=trailing_progress,
            assistant_messages=assistant_messages,
        )
        return _json_stream_event(modified)

    def handoff_summary_terminal(chunk: Any) -> Optional[_JSONStreamEvent]:
        """Keep a context handoff summary from ending the user's turn.

        A model occasionally closes a long tool-driven turn with the fixed
        multi-section handoff it would write for another model.  Codex records
        a phase-less assistant message as the final answer, so the task stops
        unfinished on that summary.  Treat the message as commentary and leave
        the turn open; the next request carries one developer checkpoint that
        asks the model to resume the original task.  A repeated handoff after
        that continuation is stated as unanswered instead of replaying forever.
        """

        if not _codex_contract_module._is_codex_responses_request(request_data):
            return None
        if _codex_handoff_module.latest_user_is_goal_context(request_data):
            return None
        dumped = _stream_chunk_dump(chunk)
        if _stream_chunk_type(dumped) != "response.completed":
            return None
        response_data = dumped.get("response")
        if not isinstance(response_data, dict):
            return None
        output_items = response_data.get("output")
        if not isinstance(output_items, list) or not output_items:
            return None
        if any(
            isinstance(item, dict)
            and _stream_output_item_is_tool_call(item.get("type"))
            for item in output_items
        ):
            return None
        assistant_messages = [
            item
            for item in output_items
            if isinstance(item, dict)
            and item.get("type") == "message"
            and str(item.get("role") or "").lower() == "assistant"
        ]
        if not any(
            _codex_handoff_module.is_context_handoff_summary(
                _response_assistant_text(item)
            )
            for item in assistant_messages
        ):
            return None
        if (
            response_data.get("end_turn") is False
            and assistant_messages
            and all(item.get("phase") == "commentary" for item in assistant_messages)
        ):
            # This step already closed as unfinished commentary.
            return None
        trailing = _codex_handoff_module.handoff_summary_tail_count(request_data)
        if trailing >= _HANDOFF_SUMMARY_CONTINUATION_LIMIT:
            exception = _handoff_summary_unanswered_exception()
            _trace_module._request_route_trace(
                "codex_handoff_summary_terminal",
                request_data,
                trailing_handoff_summaries=trailing,
                assistant_messages=len(assistant_messages),
                reason="handoff_summary_unanswered",
            )
            return failed_terminal_event("handoff summary unanswered", exception)

        modified = copy.deepcopy(dumped)
        modified_response = modified.get("response")
        if not isinstance(modified_response, dict):
            return None
        modified_output = modified_response.get("output")
        if not isinstance(modified_output, list):
            return None
        for item in modified_output:
            if (
                isinstance(item, dict)
                and item.get("type") == "message"
                and str(item.get("role") or "").lower() == "assistant"
            ):
                item["phase"] = "commentary"
                item["status"] = "completed"
        modified_output.append(
            {
                "id": f"msg_handoff_continue_{os.getpid()}_{time.time_ns()}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "phase": "commentary",
                "content": [
                    {
                        "type": "output_text",
                        "text": _edit_replay_module.HANDOFF_CONTINUATION_MESSAGE,
                        "annotations": [],
                    }
                ],
            }
        )
        modified_response["status"] = "completed"
        modified_response.pop("incomplete_details", None)
        modified_response["end_turn"] = False
        _trace_module._request_route_trace(
            "codex_handoff_summary_continuation",
            request_data,
            trailing_handoff_summaries=trailing,
            assistant_messages=len(assistant_messages),
        )
        return _json_stream_event(modified)

    def progress_loop_terminal(chunk: Any) -> Optional[_JSONStreamEvent]:
        """Stop a normal completed response that ignored loop recovery.

        The max-messages path already stops after a recovery checkpoint, but a
        provider can return an ordinary ``response.completed`` with another
        commentary-only message.  Treating that as a successful step lets the
        client sample the same task again forever, which is the exact loop the
        checkpoint was meant to break.
        """

        dumped = _stream_chunk_dump(chunk)
        if _stream_chunk_type(dumped) != "response.completed":
            return None
        trailing_progress = (
            _codex_contract_module.required_tool_call_trailing_progress(request_data)
        )
        if (
            trailing_progress < _codex_contract_module._CODEX_PROGRESS_LOOP_MESSAGES
            and not _codex_contract_module.progress_loop_checkpoint_present(request_data)
        ):
            return None
        response_data = dumped.get("response")
        if not isinstance(response_data, dict):
            return None
        output_items = response_data.get("output")
        if not isinstance(output_items, list):
            return None
        assistant_messages = [
            item
            for item in output_items
            if isinstance(item, dict)
            and item.get("type") == "message"
            and str(item.get("role") or "").lower() == "assistant"
        ]
        if not assistant_messages or not all(
            str(item.get("phase") or "").lower() == "commentary"
            for item in assistant_messages
        ):
            return None
        if any(
            isinstance(item, dict)
            and _stream_output_item_is_tool_call(item.get("type"))
            for item in output_items
        ):
            return None
        exhausted = _progress_loop_exhausted_exception()
        _trace_module._request_route_trace(
            "codex_progress_loop_terminal",
            request_data,
            reason="completed_commentary_after_recovery_checkpoint",
            trailing_progress_messages=trailing_progress,
        )
        return failed_terminal_event(
            "progress-only response after recovery checkpoint",
            exhausted,
        )

    for chunk in buffer:
        _web_search_native_module._mark_provider_native_web_search_event(
            request_data, chunk
        )
        sanitized_chunk = _web_search_native_module._sanitize_web_search_stream_chunk(
            chunk,
            request_data,
        )
        if sanitized_chunk is None:
            continue
        if not buffer_already_sanitized:
            sanitized_chunk = sanitize_visible_text_chunk(sanitized_chunk)
            if sanitized_chunk is None:
                continue
        chunk = normalize_tool_bridge_chunk(sanitized_chunk)
        if chunk is None:
            continue
        buffered_lifecycle_text, released_lifecycle_chunks = (
            buffer_textual_lifecycle_chunk(chunk)
        )
        remember(chunk, output_delivered=not buffered_lifecycle_text)
        if released_lifecycle_chunks:
            for released_chunk in released_lifecycle_chunks:
                remember_deliverable_output(released_chunk)
                for delivered_chunk in deliverable_client_chunks(released_chunk):
                    yield delivered_chunk
            continue
        if buffered_lifecycle_text:
            continue
        tool_step = interrupted_tool_step(chunk)
        if tool_step is not None:
            for event in tool_step:
                yield event
            await _close_async_iterator_safely(response)
            return
        completed_compat_chunk = _responses_output_limit_incomplete_as_completed_chunk(
            chunk,
            request_data,
        )
        if completed_compat_chunk is not None:
            chunk = completed_compat_chunk
            remember(chunk)
        if _responses_stream_chunk_is_completed(chunk):
            handoff_terminal = handoff_summary_terminal(chunk)
            if handoff_terminal is not None:
                for delivered_chunk in release_buffered_lifecycle_message_chunks():
                    yield delivered_chunk
                remember(handoff_terminal)
                yield handoff_terminal
                await _close_async_iterator_safely(response)
                return
            progress_terminal = progress_loop_terminal(chunk)
            if progress_terminal is not None:
                for delivered_chunk in release_buffered_lifecycle_message_chunks():
                    yield delivered_chunk
                remember(progress_terminal)
                yield progress_terminal
                await _close_async_iterator_safely(response)
                return
            required_terminal = required_call_terminal(chunk)
            if required_terminal is not None:
                for delivered_chunk in release_buffered_lifecycle_message_chunks():
                    yield delivered_chunk
                for synthetic_chunk in _synthesized_missing_completed_tool_events(
                    required_terminal,
                    seen_output_item_ids,
                    pending_tool_items,
                ):
                    remember(synthetic_chunk)
                    yield synthetic_chunk
                remember(required_terminal)
                yield required_terminal
                await _close_async_iterator_safely(response)
                return
            empty_completed = _responses_completed_chunk_is_empty(chunk, request_data)
            if empty_completed and _proxy_shutdown_in_progress():
                # The terminal was fabricated while this worker was exiting, so
                # it is not the answer's outcome.  Even an output list the
                # sanitizer has already emptied is the same fact: a clean close
                # here is a finished turn to the client, so state the restart
                # and let the turn be resent.
                yield _synthesized_failed_response_event(
                    request_data,
                    RuntimeError("router restarting"),
                )
                await _close_async_iterator_safely(response)
                return
            for delivered_chunk in release_buffered_lifecycle_message_chunks():
                yield delivered_chunk
            if empty_completed and completed_response_has_output_items(chunk):
                if not assistant_output_seen:
                    empty_completion_ended_stream = True
                    break
                # Answer text was streamed, but the fabricated terminal carries
                # none of it.  Close with what the client actually read instead
                # of handing it a completion whose output is a blank reasoning
                # item.
                completed = completed_terminal_event(
                    "empty completed response after a streamed answer"
                )
                if completed is not None:
                    remember(completed)
                    yield completed
                    await _close_async_iterator_safely(response)
                    return
                break
            if empty_completed and not assistant_output_seen:
                empty_completion_ended_stream = True
                break
            saw_responses_completed = True
            record_responses_stream_success()
            visible_output_seen = visible_output_seen or _responses_completed_chunk_has_usable_output(
                chunk,
                request_data,
            )
            for synthetic_chunk in _synthesized_missing_completed_tool_events(
                chunk,
                seen_output_item_ids,
                pending_tool_items,
            ):
                remember(synthetic_chunk)
                yield synthetic_chunk
            for delivered_chunk in deliverable_client_chunks(chunk):
                yield delivered_chunk
            await _close_async_iterator_safely(response)
            return
        elif _responses_stream_chunk_is_incomplete_terminal(chunk):
            if _is_young_router_terminal_failure_event(chunk):
                for delivered_chunk in deliverable_client_chunks(chunk):
                    yield delivered_chunk
                await _close_async_iterator_safely(response)
                return
            terminal_events = completed_custom_tool_terminal_events()
            for synthetic_chunk in terminal_events:
                remember(synthetic_chunk)
                yield synthetic_chunk
            if terminal_events:
                await _close_async_iterator_safely(response)
                return
            incomplete_reason = _responses_incomplete_terminal_reason(chunk)
            output_limit_terminal = incomplete_reason in _OUTPUT_TOKEN_LIMIT_INCOMPLETE_REASONS
            if output_limit_terminal:
                if _incomplete_stopped_below_client_budget(chunk, request_data):
                    _trace_module._request_route_trace(
                        "responses_stream_upstream_output_limit_truncated",
                        request_data,
                        reason=_responses_incomplete_terminal_reason(chunk),
                        requested_max_output_tokens=_request_output_token_budget(request_data),
                        output_tokens=_responses_incomplete_output_tokens(chunk),
                    )
                    if (
                        completed_output_has_visible_assistant_text()
                        or synthesized_text().strip()
                    ):
                        yield failed_terminal_event(
                            "upstream stopped at its own output limit below the requested budget"
                        )
                        await _close_async_iterator_safely(response)
                        return
                    raise _responses_incomplete_stream_exception(
                        "upstream stopped at its own output limit below the requested budget",
                        request_data=request_data,
                    )
                completed = completed_terminal_event(
                    "output token limit terminal response event",
                    allow_tool_call_only=True,
                )
                if completed is not None:
                    remember(completed)
                    yield completed
                    await _close_async_iterator_safely(response)
                    return
                yield failed_terminal_event(
                    "output token limit terminal response event without usable output"
                )
                await _close_async_iterator_safely(response)
                return
            if (
                incomplete_reason not in _UPSTREAM_INPUT_ITEM_LIMIT_REASONS
                and not completed_output_has_visible_assistant_text()
                and not synthesized_text().strip()
            ):
                completed = completed_terminal_event(
                    "tool-call terminal response event before response.completed",
                    allow_tool_call_only=True,
                )
                if completed is not None:
                    remember(completed)
                    yield completed
                    await _close_async_iterator_safely(response)
                    return
            generated_output = bool(
                visible_output_seen
                or generated_output_seen
                or _responses_stream_chunk_has_generated_output(chunk)
            )
            if generated_output:
                failure = _responses_incomplete_stream_exception(
                    "terminal response event before response.completed",
                    buffer=event_tail,
                    request_data=request_data,
                    delivered_output=generated_output,
                )
                if not getattr(failure, "item_cap_cut", False) and reopen_the_turn_after_an_unseen_cut(failure):
                    raise failure
                stated_outcome = committed_incomplete_terminal_event(chunk, failure)
                if stated_outcome is not None:
                    for outcome_event in stated_outcome:
                        yield outcome_event
                    await _close_async_iterator_safely(response)
                    return
                yield failed_terminal_event(
                    "terminal response event before response.completed",
                    failure,
                )
                await _close_async_iterator_safely(response)
                return
            raise _responses_incomplete_stream_exception(
                "terminal response event before response.completed",
                buffer=event_tail,
                request_data=request_data,
                delivered_output=generated_output,
            )
        undeclared_name = undeclared_tool_call_name(chunk)
        if undeclared_name is not None:
            _trace_module._request_route_trace(
                "codex_undeclared_tool_call_rejected", request_data,
                include_route_identity=True,
                tool_name=undeclared_name,
                declared_tool_names=sorted(
                    _codex_contract_module.declared_tool_names(request_data)
                ),
            )
            terminal = _json_stream_event(
                _codex_contract_module.undeclared_tool_response_event(
                    undeclared_name,
                    _stream_output_item_key(
                        _stream_chunk_dump(chunk).get("item")
                        if isinstance(_stream_chunk_dump(chunk), dict)
                        else None
                    ),
                    request_data,
                )
            )
            yield terminal
            await _close_async_iterator_safely(response)
            return
        for delivered_chunk in deliverable_client_chunks(chunk):
            yield delivered_chunk

    try:
        # The start buffer hands over its live upstream reader. Opening a new
        # filter halfway through an item loses its phase and first text parts.
        remaining = response if reading_upstream_stream else _stream_with_idle_timeout(
            response, request_data, initial_chunk_count=len(buffer)
        )
        async for chunk in remaining:
            _web_search_native_module._mark_provider_native_web_search_event(
                request_data, chunk
            )
            sanitized_chunk = _web_search_native_module._sanitize_web_search_stream_chunk(
                chunk,
                request_data,
            )
            if sanitized_chunk is None:
                continue
            sanitized_chunk = sanitize_visible_text_chunk(sanitized_chunk)
            if sanitized_chunk is None:
                continue
            chunk = normalize_tool_bridge_chunk(sanitized_chunk)
            if chunk is None:
                continue
            if _is_young_router_terminal_failure_event(chunk):
                for delivered_chunk in deliverable_client_chunks(chunk):
                    yield delivered_chunk
                await _close_async_iterator_safely(response)
                return
            chunk_exception = _stream_chunk_priority_error_exception(
                chunk,
                request_data,
            )
            if chunk_exception is not None:
                if saw_image_generation_activity:
                    completed = completed_image_generation_terminal_event(
                        "stream error after completed image generation output"
                    )
                    if completed is not None:
                        remember(completed)
                        yield completed
                        await _close_async_iterator_safely(response)
                        return
                terminal_events = completed_custom_tool_terminal_events()
                for synthetic_chunk in terminal_events:
                    remember(synthetic_chunk)
                    yield synthetic_chunk
                if terminal_events:
                    await _close_async_iterator_safely(response)
                    return
                if visible_output_seen and not saw_responses_completed:
                    yield failed_terminal_event("stream error after visible output", chunk_exception)
                    await _close_async_iterator_safely(response)
                    return
                raise chunk_exception
            buffered_lifecycle_text, released_lifecycle_chunks = (
                buffer_textual_lifecycle_chunk(chunk)
            )
            remember(chunk, output_delivered=not buffered_lifecycle_text)
            if released_lifecycle_chunks:
                for released_chunk in released_lifecycle_chunks:
                    remember_deliverable_output(released_chunk)
                    for delivered_chunk in deliverable_client_chunks(released_chunk):
                        yield delivered_chunk
                continue
            if buffered_lifecycle_text:
                continue
            tool_step = interrupted_tool_step(chunk)
            if tool_step is not None:
                for event in tool_step:
                    yield event
                await _close_async_iterator_safely(response)
                return
            completed_compat_chunk = _responses_output_limit_incomplete_as_completed_chunk(
                chunk,
                request_data,
            )
            if completed_compat_chunk is not None:
                chunk = completed_compat_chunk
                remember(chunk)
            if _responses_stream_chunk_is_completed(chunk):
                handoff_terminal = handoff_summary_terminal(chunk)
                if handoff_terminal is not None:
                    for delivered_chunk in release_buffered_lifecycle_message_chunks():
                        yield delivered_chunk
                    remember(handoff_terminal)
                    yield handoff_terminal
                    await _close_async_iterator_safely(response)
                    return
                progress_terminal = progress_loop_terminal(chunk)
                if progress_terminal is not None:
                    for delivered_chunk in release_buffered_lifecycle_message_chunks():
                        yield delivered_chunk
                    remember(progress_terminal)
                    yield progress_terminal
                    await _close_async_iterator_safely(response)
                    return
                required_terminal = required_call_terminal(chunk)
                if required_terminal is not None:
                    for delivered_chunk in release_buffered_lifecycle_message_chunks():
                        yield delivered_chunk
                    for synthetic_chunk in _synthesized_missing_completed_tool_events(
                        required_terminal,
                        seen_output_item_ids,
                        pending_tool_items,
                    ):
                        remember(synthetic_chunk)
                        yield synthetic_chunk
                    remember(required_terminal)
                    yield required_terminal
                    await _close_async_iterator_safely(response)
                    return
                empty_completed = _responses_completed_chunk_is_empty(chunk, request_data)
                if empty_completed and _proxy_shutdown_in_progress():
                    # See the buffer branch above: a terminal fabricated by this
                    # worker's own teardown must not close the turn.
                    yield _synthesized_failed_response_event(
                        request_data,
                        RuntimeError("router restarting"),
                    )
                    await _close_async_iterator_safely(response)
                    return
                for delivered_chunk in release_buffered_lifecycle_message_chunks():
                    yield delivered_chunk
                if empty_completed and completed_response_has_output_items(chunk):
                    if not assistant_output_seen:
                        empty_completion_ended_stream = True
                        break
                    completed = completed_terminal_event(
                        "empty completed response after a streamed answer"
                    )
                    if completed is not None:
                        remember(completed)
                        yield completed
                        await _close_async_iterator_safely(response)
                        return
                    break
                if empty_completed and not assistant_output_seen:
                    empty_completion_ended_stream = True
                    break
                saw_responses_completed = True
                record_responses_stream_success()
                for synthetic_chunk in _synthesized_missing_completed_tool_events(
                    chunk,
                    seen_output_item_ids,
                    pending_tool_items,
                ):
                    remember(synthetic_chunk)
                    yield synthetic_chunk
                for delivered_chunk in deliverable_client_chunks(chunk):
                    yield delivered_chunk
                await _close_async_iterator_safely(response)
                return
            elif _responses_stream_chunk_is_incomplete_terminal(chunk):
                if _is_young_router_terminal_failure_event(chunk):
                    for delivered_chunk in deliverable_client_chunks(chunk):
                        yield delivered_chunk
                    await _close_async_iterator_safely(response)
                    return
                terminal_events = completed_custom_tool_terminal_events()
                for synthetic_chunk in terminal_events:
                    remember(synthetic_chunk)
                    yield synthetic_chunk
                if terminal_events:
                    await _close_async_iterator_safely(response)
                    return
                incomplete_reason = _responses_incomplete_terminal_reason(chunk)
                output_limit_terminal = incomplete_reason in _OUTPUT_TOKEN_LIMIT_INCOMPLETE_REASONS
                if output_limit_terminal:
                    if _incomplete_stopped_below_client_budget(chunk, request_data):
                        _trace_module._request_route_trace(
                            "responses_stream_upstream_output_limit_truncated",
                            request_data,
                            reason=_responses_incomplete_terminal_reason(chunk),
                            requested_max_output_tokens=_request_output_token_budget(request_data),
                            output_tokens=_responses_incomplete_output_tokens(chunk),
                        )
                        if (
                            completed_output_has_visible_assistant_text()
                            or synthesized_text().strip()
                        ):
                            yield failed_terminal_event(
                                "upstream stopped at its own output limit below the requested budget"
                            )
                            await _close_async_iterator_safely(response)
                            return
                        raise _responses_incomplete_stream_exception(
                            "upstream stopped at its own output limit below the requested budget",
                            request_data=request_data,
                        )
                    completed = completed_terminal_event(
                        "output token limit terminal response event",
                        allow_tool_call_only=True,
                    )
                    if completed is not None:
                        remember(completed)
                        yield completed
                        await _close_async_iterator_safely(response)
                        return
                    yield failed_terminal_event(
                        "output token limit terminal response event without usable output"
                    )
                    await _close_async_iterator_safely(response)
                    return
                item_cap = incomplete_reason in _UPSTREAM_INPUT_ITEM_LIMIT_REASONS
                if (
                    not item_cap
                    and not completed_output_has_visible_assistant_text()
                    and not synthesized_text().strip()
                ):
                    completed = completed_terminal_event(
                        "tool-call terminal response event before response.completed",
                        allow_tool_call_only=True,
                    )
                    if completed is not None:
                        remember(completed)
                        yield completed
                        await _close_async_iterator_safely(response)
                        return
                terminal_has_output = _responses_stream_chunk_has_generated_output(chunk)
                if visible_output_seen or generated_output_seen or terminal_has_output:
                    failure = _responses_incomplete_stream_exception(
                        "terminal response event before response.completed",
                        buffer=event_tail,
                        request_data=request_data,
                        delivered_output=True,
                    )
                    if item_cap and not getattr(failure, "item_cap_cut", False) and reopen_the_turn_after_an_unseen_cut(failure):
                        # Charge the cut before the normal body close can be
                        # mistaken for a success on the capped route.
                        _register_terminal_turn_failure(request_data, failure)
                        async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
                            request_data,
                            failure,
                        ):
                            yield fallback_chunk
                        await _close_async_iterator_safely(response)
                        return
                    stated_outcome = committed_incomplete_terminal_event(chunk, failure)
                    if stated_outcome is not None:
                        for outcome_event in stated_outcome:
                            yield outcome_event
                        await _close_async_iterator_safely(response)
                        return
                    yield failed_terminal_event(
                        "terminal response event before response.completed",
                        failure,
                    )
                    await _close_async_iterator_safely(response)
                    return
                committed = committed_incomplete_terminal_event(
                    chunk,
                    _responses_incomplete_stream_exception(
                        "terminal response event before response.completed",
                        buffer=event_tail,
                        request_data=request_data,
                    ),
                )
                if committed is not None:
                    for outcome_event in committed:
                        yield outcome_event
                    await _close_async_iterator_safely(response)
                    return
                raise _responses_incomplete_stream_exception(
                    "terminal response event before response.completed",
                    buffer=event_tail,
                    request_data=request_data,
                )
            for delivered_chunk in deliverable_client_chunks(chunk):
                yield delivered_chunk
    except (Exception, asyncio.CancelledError) as exc:
        if isinstance(exc, asyncio.CancelledError) and not _routing_module._is_local_shutdown_exception(exc):
            # A cancellation is the runtime taking this task down for its own
            # reasons, so it stays cooperative and is never read as a finished
            # turn.  Only a cancellation that belongs to this worker's own
            # app-exit teardown is turned into a terminal below.
            raise
        if _routing_module._is_local_shutdown_exception(exc):
            # This worker is the one being replaced, so the failure says nothing
            # about any upstream and there is no route to quarantine.  Ending
            # the stream with no terminal is what the client renders as
            # ``upstream_route_failure``, which interrupts a turn the user was
            # already reading; the output that did arrive is delivered as a
            # completed response so the conversation continues instead.
            terminal_items = terminal_completed_output_items()
            synthetic_completed = _synthesized_completed_response_event(
                terminal_items,
                completion_state.created_response,
                completion_state.model,
                fallback_text=synthesized_text(),
            )
            if synthetic_completed is not None:
                remember(synthetic_completed)
                yield synthetic_completed
                await _close_async_iterator_safely(response)
                return
            # Nothing usable arrived, so there is no partial turn to keep.  A
            # clean body close is still read as a finished turn, so state the
            # restart as the retryable stop it is.
            yield _synthesized_failed_response_event(request_data, exc)
            await _close_async_iterator_safely(response)
            return
        if saw_image_generation_activity:
            completed = completed_image_generation_terminal_event(
                "stream error after completed image generation output"
            )
            if completed is not None:
                remember(completed)
                yield completed
                await _close_async_iterator_safely(response)
                return
        terminal_events = completed_custom_tool_terminal_events()
        for synthetic_chunk in terminal_events:
            remember(synthetic_chunk)
            yield synthetic_chunk
        if terminal_events:
            await _close_async_iterator_safely(response)
            return
        if isinstance(exc, _historical_note_module.MissingAnswer) and not visible_output_seen:
            if _responses_request_module._request_already_attempted_streaming_error_fallback(request_data):
                raise  # The outer fallback round owns any remaining peers.
            async for chunk in _yield_streaming_error_fallback_or_raise(request_data, exc):
                yield chunk
            await _close_async_iterator_safely(response)
            return
        if visible_output_seen and not saw_responses_completed:
            yield failed_terminal_event("stream error after visible output", exc)
            await _close_async_iterator_safely(response)
            return
        raise

    if not saw_responses_completed and saw_image_generation_activity:
        completed = completed_image_generation_terminal_event(
            "image generation output without response.completed"
        )
        if completed is not None:
            remember(completed)
            yield completed
        await _close_async_iterator_safely(response)
        return

    if not saw_responses_completed:
        terminal_events = completed_custom_tool_terminal_events()
        for synthetic_chunk in terminal_events:
            remember(synthetic_chunk)
            yield synthetic_chunk
        if terminal_events:
            await _close_async_iterator_safely(response)
            return

    if not saw_responses_completed and pending_tool_items:
        for synthetic_chunk in _synthesized_pending_tool_completion_events(
            pending_tool_items,
            completed_output_items,
            completion_state.created_response,
            completion_state.model,
        ):
            remember(synthetic_chunk)
            yield synthetic_chunk
        await _close_async_iterator_safely(response)
        return

    if not saw_responses_completed:
        if visible_output_seen:
            incomplete_exception = _responses_incomplete_stream_exception(
                (
                    "the completion carried no answer"
                    if empty_completion_ended_stream
                    else "stream ended before response.completed"
                ),
                buffer=event_tail,
                request_data=request_data,
            )
            if empty_completion_ended_stream:
                # Nothing was cut: the read loop reached its own end because
                # the answer was empty.  The client-facing code stays what it
                # was -- an empty answer still fails the turn -- but the route
                # is told not to put this on its health record, because the
                # first-strike quarantine is for a stream that was cut.
                try: incomplete_exception.empty_completion = True  # type: ignore[attr-defined]
                except Exception: pass
            if _routing_module._is_local_shutdown_exception(incomplete_exception):
                # This worker is being replaced, so the stream ended because the
                # process did -- not because any upstream refused.  Ending with
                # no terminal at all is what the client renders as
                # ``upstream_route_failure``, interrupting a turn the user was
                # already reading and asking them to send it again.  The answer
                # text that did arrive is real output, so the turn is closed the
                # way a finished one is: whatever was delivered becomes the
                # response and the conversation continues.
                terminal_items = terminal_completed_output_items()
                synthetic_completed = _synthesized_completed_response_event(
                    terminal_items,
                    completion_state.created_response,
                    completion_state.model,
                    fallback_text=synthesized_text(),
                )
                if synthetic_completed is not None:
                    remember(synthetic_completed)
                    yield synthetic_completed
                    await _close_async_iterator_safely(response)
                    return
                # The answer never began.  Closing the body without a terminal
                # is read as a finished turn by the client, which is how a
                # restart ended a main thread that still had subagents running.
                # State the restart so the turn is resent instead.
                yield _synthesized_failed_response_event(request_data, incomplete_exception)
                await _close_async_iterator_safely(response)
                return
            if reopen_the_turn_after_an_unseen_cut(incomplete_exception):
                raise incomplete_exception
            if synthesize_completed_on_clean_eof_after_visible_output:
                terminal_items = terminal_completed_output_items()
                synthetic_completed = _synthesized_completed_response_event(
                    terminal_items,
                    completion_state.created_response,
                    completion_state.model,
                    fallback_text=synthesized_text(),
                )
                # Thinking alone leaves nothing to complete, so fall through to
                # the failed terminal instead of yielding None to the client.
                if synthetic_completed is not None:
                    remember(synthetic_completed)
                    yield synthetic_completed
                    await _close_async_iterator_safely(response)
                    return
            yield failed_terminal_event(
                "stream ended before response.completed",
                incomplete_exception,
            )
            await _close_async_iterator_safely(response)
            return
        terminal_items = terminal_completed_output_items()
        synthetic_completed = (
            _synthesized_completed_response_event(
                terminal_items,
                completion_state.created_response,
                completion_state.model,
                fallback_text=synthesized_text(),
            )
            if terminal_items is not None
            else None
        )
        if synthetic_completed is not None:
            remember(synthetic_completed)
            yield synthetic_completed
            await _close_async_iterator_safely(response)
            return
        raise _responses_incomplete_stream_exception(
            "stream ended before response.completed",
            buffer=event_tail,
            request_data=request_data,
        )

def _another_candidate_route_is_configured(request_data: dict) -> bool:
    """Whether a sibling route is left for a resumed attempt.

    An empty enumeration means this process cannot list the group's deployments
    (a harness router, or a router that answers no list), not that the group has
    none: the dispatch itself is what refuses in that case, so the answer stays
    permissive exactly where the enumeration says nothing.  A group this process
    *can* enumerate and whose every route is excluded answers ``False``, and the
    caller ends the turn instead of asking the same route again -- the same
    reading as a fallback round that has no sibling left.
    """

    try:
        from litellm.proxy.proxy_server import llm_router
    except Exception:
        return True
    if llm_router is None:
        return True
    configured = _configured_deployment_ids(llm_router, request_data)
    if not configured:
        return True
    excluded = set(
        _responses_request_module._request_excluded_deployment_ids(request_data)
    )
    return bool(configured - excluded)


async def _yield_streaming_error_fallback_or_raise(
    request_data: dict,
    exception: Exception,
) -> AsyncIterator[Any]:
    # Uvicorn closes accepted connections before waiting for in-flight
    # requests during a rolling restart. Classify that teardown before any
    # failover or recovery path can quarantine a healthy deployment or turn
    # the interruption into a reconnect-triggering exception.
    if _routing_module._is_local_shutdown_exception(exception):
        # A rolling worker replacement must not close the body without a
        # terminal: a client that reads a clean end of body as a finished turn
        # ends the conversation instead of resending it.  The replacement is
        # already listening, so this is the retryable restart stop.
        if _request_is_responses_stream(request_data):
            yield _synthesized_failed_response_event(request_data, exception)
        else:
            yield _synthesized_native_stream_error_chunk(request_data, exception)
        return

    # A provider may return an async iterator successfully and raise the
    # upstream 400 only on a later iterator read. That bypasses LiteLLM's
    # generic-call exception path, so record the route-local compaction
    # capability evidence before any recovery/fallback policy is evaluated.
    _routing_module._apply_current_selected_deployment_to_request(request_data)
    _remember_audio_input_refusal(exception, request_data)
    _routing_module._mark_image_generation_tool_exhaustion(exception, request_data)
    image_tool_exhausted = _routing_module._is_image_generation_all_deployments_unsupported_error(
        exception
    ) or bool(
        (
            _request_context_module._request_metadata_dict(
                request_data, "litellm_metadata"
            )
            or {}
        ).get(_routing_module._IMAGE_GENERATION_TOOL_ALL_UNSUPPORTED_METADATA_KEY)
    )

    async def unavailable_audio_notice() -> AsyncIterator[Any]:
        already_open = request_data.get(_ANNOUNCED_FRAMES_SENT_KEY) is True
        response_id = _announced_response_id(request_data)
        unavailable = _audio_input_module.unavailable_response(
            {**request_data, "stream": True},
            response_id=response_id,
        )
        if not isinstance(unavailable, _audio_input_module.UnavailableStream):
            return
        async for chunk in unavailable:
            dumped = _stream_chunk_dump(chunk)
            chunk_type = _stream_chunk_type(dumped)
            if already_open and chunk_type in _RESPONSE_OPENING_FRAME_TYPES:
                continue
            yield chunk

    if (
        _audio_input_module.has_audio(request_data)
        and _audio_input_module.all_routes_refused(request_data)
    ):
        _trace_module._request_route_trace(
            "audio_input_unavailable",
            request_data,
            model_group=request_data.get("model"),
        )
        async for chunk in unavailable_audio_notice():
            yield chunk
        return
    if (
        (
            _routing_module._is_route_cut_stream_error(exception)
            or _routing_module._is_upstream_body_read_failure(exception)
        )
        and not _routing_module._is_network_recovery_exception(exception)
    ):
        # A body that fails while it is being read never passes through
        # LiteLLM's failure callbacks, and the wrapper that consumed it has
        # already reset the selected-route marker by the time the exception
        # arrives here.  This is the last place that can still name the route:
        # without the mark, the fallback excludes nothing and the recovery poll
        # replays the same bytes at the same deployment forever (live
        # 2026-11-18: 213 rounds, every one with a null failed_deployment_id).
        _routing_module._mark_exception_for_deployment_failover(
            exception,
            request_data,
        )
    # A route that could not decrypt this history is answering about the bytes,
    # not about itself: the same conversation is readable once the ciphertext no
    # route can read is gone.  So the repair is a resend, not a hop -- the failed
    # route goes back into the pool and the repaired body is sent again at once
    # (order decides which route that is).  Dropping the ciphertext here, before
    # the fallback and the recovery poll rebuild their requests, is what makes
    # every later hop carry the repaired body too.
    if _routing_module._strip_unreadable_encrypted_replay(request_data, exception):
        _routing_module._allow_the_failed_deployment_again(exception, request_data)
    _routing_module._mark_real_compaction_failure_capability_unsupported(
        request_data,
        exception,
    )
    is_responses_stream = _request_is_responses_stream(request_data)
    network_recovery = (
        _routing_module._is_network_recovery_exception(exception)
        and _routing_module._recovery_policy_for_exception(exception)
        != _routing_module._RECOVERY_POLICY_ERROR
    )
    supports_streaming_fallback = _request_supports_streaming_error_fallback(
        request_data
    )
    litellm_metadata = _request_context_module._request_metadata_dict(
        request_data,
        "litellm_metadata",
    ) or {}
    route_recovery_poll_payload = litellm_metadata.get(_ROUTE_RECOVERY_POLL_METADATA_KEY) is True
    if is_responses_stream and _routing_module._is_context_size_error(exception):
        raise exception
    fallback_start_buffer: List[Any] = []
    fallback_started_delivery = False
    fallback_delivered_terminal_or_visible = False
    yielded_fallback = False
    fallback_exception: Optional[Exception] = None

    async def route_recovery_chunks(exception: Exception) -> AsyncIterator[Any]:
        def with_full_route_pool(recovery_request: dict) -> dict:
            payload = recovery_request.copy()
            payload["_route_recovery_ignore_local_constraints"] = True
            return payload

        async for chunk in _stream_route_recovery_poll(
            with_full_route_pool(request_data),
            exception,
        ):
            yield chunk

    if (
        # Route recovery runs the same failover path under a keepalive-aware
        # iterator.  Start it immediately for an offline upstream so Codex
        # sees an established stream while the first replacement route is
        # probed, rather than waiting for the ordinary one-shot fallback to
        # finish or fail.
        supports_streaming_fallback
        and network_recovery
        and not route_recovery_poll_payload
        and _routing_module._recovery_max_seconds_for_request(request_data) > 0
    ):
        async for chunk in route_recovery_chunks(exception):
            yield chunk
        return

    if (
        supports_streaming_fallback
        and not route_recovery_poll_payload
        and _routing_module._recovery_max_seconds_for_request(request_data) > 0
        # A normal priority failover still needs its ordinary one-shot router
        # fallback.  Skip that call only when routing has already established
        # that the group has no eligible deployment; then the shared cooldown
        # check can keep the original stream alive without an upstream probe.
        and _routing_module._is_no_deployments_available_error(exception)
        and not (
            _audio_input_module.has_audio(request_data)
            and _audio_input_module.all_routes_refused(request_data)
        )
        and _routing_module._is_route_recovery_poll_error(exception)
        and _route_recovery_poll_cooldown_wait(
            request_data,
            ignore_constraints=True,
        )
        is not None
    ):
        async for chunk in route_recovery_chunks(exception):
            yield chunk
        return

    try:
        async for chunk in _stream_streaming_error_fallback(request_data, exception):
            if is_responses_stream and not fallback_started_delivery:
                chunk_has_visible_output = _stream_chunk_has_visible_output(chunk)
                # Thinking is shown the moment it arrives, exactly as in the
                # ordinary start buffer.  A fallback that held summary deltas
                # until the answer handed the reader the whole reasoning block
                # at once; it is delivered output, so it ends this window.
                chunk_has_public_reasoning = _stream_chunk_is_public_reasoning_delta(
                    chunk, request_data
                )
                chunk_is_completed = _responses_completed_chunk_has_usable_output(
                    chunk,
                    request_data,
                )
                chunk_is_incomplete_terminal = _responses_stream_chunk_is_incomplete_terminal(chunk)
                if not (
                    chunk_has_visible_output
                    or chunk_has_public_reasoning
                    or chunk_is_completed
                    or chunk_is_incomplete_terminal
                ):
                    fallback_start_buffer.append(chunk)
                    continue
                fallback_started_delivery = True
                for buffered_chunk in fallback_start_buffer:
                    yielded_fallback = True
                    yield buffered_chunk
                fallback_start_buffer.clear()
                fallback_delivered_terminal_or_visible = (
                    chunk_has_visible_output
                    or chunk_has_public_reasoning
                    or chunk_is_completed
                    or chunk_is_incomplete_terminal
                )
            elif is_responses_stream:
                fallback_delivered_terminal_or_visible = (
                    fallback_delivered_terminal_or_visible
                    or _stream_chunk_has_visible_output(chunk)
                    or _stream_chunk_is_public_reasoning_delta(chunk, request_data)
                    or _responses_completed_chunk_has_usable_output(chunk, request_data)
                    or _responses_stream_chunk_is_incomplete_terminal(chunk)
                )
            yielded_fallback = True
            yield chunk
    except Exception as exc:
        _remember_audio_input_refusal(exc, request_data)
        if (
            is_responses_stream
            and not fallback_delivered_terminal_or_visible
            and _audio_input_module.has_audio(request_data)
            and _audio_input_module.all_routes_refused(request_data)
        ):
            _trace_module._request_route_trace(
                "audio_input_unavailable",
                request_data,
                model_group=request_data.get("model"),
            )
            async for chunk in unavailable_audio_notice():
                yield chunk
            return
        if yielded_fallback:
            if (
                supports_streaming_fallback
                and not fallback_delivered_terminal_or_visible
                and _routing_module._recovery_max_seconds_for_request(request_data) > 0
                and _routing_module._is_route_recovery_poll_error(exc)
            ):
                _trace_module._request_route_trace(
                    "stream_fallback_route_recovery_poll", request_data,
                    request=_trace_module._trace_request_summary(request_data),
                    original_exception=_routing_module._trace_exception(exception),
                    exception=_routing_module._trace_exception(exc),
                )
                yielded_recovery = False
                recovery_exception: Optional[Exception] = None
                try:
                    async for chunk in route_recovery_chunks(exc):
                        yielded_recovery = True
                        yield chunk
                except Exception as recovery_exc:
                    if yielded_recovery:
                        raise
                    recovery_exception = recovery_exc
                if yielded_recovery:
                    return
                if recovery_exception is not None:
                    exc = recovery_exception
            if (
                is_responses_stream
                and _routing_module._is_terminal_responses_stream_failure_error(exc)
            ):
                if image_tool_exhausted:
                    _routing_module._mark_image_generation_all_deployments_unsupported(
                        exc, request_data
                    )
                _trace_module._request_route_trace(
                    "responses_stream_fallback_failed_terminal_event", request_data,
                    request=_trace_module._trace_request_summary(request_data),
                    original_exception=_routing_module._trace_exception(exception),
                    exception=_routing_module._trace_exception(exc),
                )
                yield _synthesized_failed_response_event(request_data, exc)
                return
            raise
        fallback_start_buffer.clear()
        fallback_exception = exc
    if yielded_fallback:
        return
    final_exception = fallback_exception or exception
    if image_tool_exhausted:
        _routing_module._mark_image_generation_all_deployments_unsupported(
            final_exception, request_data
        )
    all_audio_routes_refused = (
        _audio_input_module.has_audio(request_data)
        and _audio_input_module.all_routes_refused(request_data)
    )
    if _audio_input_module.has_audio(request_data):
        _trace_module._request_route_trace(
            "audio_input_route_exhaustion_decision",
            request_data,
            all_routes_refused=all_audio_routes_refused,
            blocked_deployments=sorted(_audio_input_module.blocked_deployments(request_data)),
            excluded_deployments=sorted(
                _responses_request_module._request_excluded_deployment_ids(request_data)
            ),
        )
    recovery_exception: Optional[Exception] = None
    network_recovery = network_recovery or (
        _routing_module._is_network_recovery_exception(final_exception)
        and _routing_module._recovery_policy_for_exception(final_exception)
        != _routing_module._RECOVERY_POLICY_ERROR
    )
    if (
        supports_streaming_fallback
        and not all_audio_routes_refused
        and _routing_module._recovery_max_seconds_for_request(request_data) > 0
        and (
            network_recovery
            or _routing_module._is_route_recovery_poll_error(final_exception)
        )
    ):
        yielded_recovery = False
        recovery_seed = exception if network_recovery else final_exception
        try:
            async for chunk in route_recovery_chunks(recovery_seed):
                yielded_recovery = True
                yield chunk
        except Exception as exc:
            if yielded_recovery:
                raise
            recovery_exception = exc
        if yielded_recovery:
            return
        if recovery_exception is not None:
            final_exception = recovery_exception
    if (
        network_recovery
        and not route_recovery_poll_payload
        and (
            recovery_exception is None
            or _routing_module._is_network_recovery_exception(recovery_exception)
            or _routing_module._is_route_recovery_poll_error(final_exception)
        )
    ):
        # Never turn an offline upstream into the CancelledError escape hatch
        # that asks Codex to reconnect.  The route-recovery iterator normally
        # remains open until a route succeeds; if a bridge declined recovery,
        # close quietly instead of exposing the transport exception.
        return
    if is_responses_stream and (
        _routing_module._is_request_scoped_priority_deployment_failover_error(
            final_exception,
            request_data,
        )
        or _routing_module._is_no_deployments_available_error(final_exception)
        or _routing_module._is_request_scoped_priority_deployment_failover_error(
            exception,
            request_data,
        )
        or _routing_module._is_no_deployments_available_error(exception)
    ):
        if route_recovery_poll_payload:
            raise final_exception
        _trace_module._request_route_trace(
            "responses_stream_failed_terminal_event", request_data,
            request=_trace_module._trace_request_summary(request_data),
            original_exception=_routing_module._trace_exception(exception),
            exception=_routing_module._trace_exception(final_exception),
        )
        yield _synthesized_failed_response_event(request_data, final_exception)
        return
    if _routing_module._is_no_deployments_available_error(
        fallback_exception or exception
    ) or _routing_module._is_no_deployments_available_error(exception):
        _routing_module._raise_retryable_stream_disconnect(
            request_data,
            original_exception=exception,
            fallback_exception=fallback_exception,
        )
    raise exception

async def _yield_antigravity_tool_stream(
    response: Any,
    request_data: dict,
) -> AsyncIterator[Any]:
    # Forward each meaningful delta immediately; the bridge turns tool_call
    # fragments into Gemini partialArgs. Only a failure before any meaningful
    # output can still be moved to another route.
    delivered = False
    try:
        async with aclosing(_yield_antigravity_native_stream(
            response,
            request_data,
        )) as stream:
            async for chunk in stream:
                if (
                    _stream_chunk_has_visible_output(chunk)
                    or _stream_chunk_has_meaningful_delta(chunk)
                ):
                    delivered = True
                yield chunk
        return
    except Exception as exception:
        if delivered or not _routing_module._is_streaming_error_fallback_eligible(exception, request_data):
            raise

        from litellm.proxy.proxy_server import llm_router

        failed_id = (
            _responses_execution_module._failed_deployment_id(exception)
            or _routing_module._deployment_id_from_request(request_data)
        )
        if llm_router is None or not failed_id:
            raise
        excluded = _responses_request_module._request_excluded_deployment_ids(request_data) | {failed_id}
        excluded.update(_routing_module._refused_deployments_for_request(request_data))
        excluded.update(_CURRENT_EXCLUDED_DEPLOYMENT_IDS.get() or ())
        excluded.update(_routing_module._exception_excluded_deployment_ids(exception))
        if not _configured_deployment_ids(llm_router, request_data) - excluded:
            raise

        # A stalled sample has spent this deployment's attempt. Try the
        # remaining routes without reopening the failed one in recovery polls.
        _routing_module._mark_same_deployment_retry_exhausted(exception)
        _write_request_excluded_deployment_ids(request_data, excluded)
        try:
            async with aclosing(_stream_streaming_error_fallback(request_data, exception)) as fallback:
                async for chunk in fallback:
                    if (
                        _stream_chunk_has_visible_output(chunk)
                        or _stream_chunk_has_meaningful_delta(chunk)
                    ):
                        delivered = True
                    yield chunk
        except Exception as fallback_error:
            if delivered or not _routing_module._is_no_deployments_available_error(fallback_error):
                raise
        if not delivered:
            raise


def _build_system_prompt_retry_payload(
    request_data: dict,
    state: dict,
    *,
    stream: bool,
) -> dict:
    method_name = "acompletion"
    payload = _build_streaming_error_fallback_payload(
        request_data,
        method_name=method_name,
        allow_repeated_attempt=True,
    )
    if payload is None:
        raise RuntimeError("system prompt retry payload could not be built")
    retry_messages = _system_prompt_guard_module.inject_system_prompt_for_retry(
        request_data.get("messages"),
        state,
    )
    if retry_messages is None:
        raise RuntimeError("system prompt retry messages could not be built")
    retry_state = _system_prompt_guard_module.retry_state(state)
    payload["messages"] = retry_messages
    model_group = state.get("model_group")
    if isinstance(model_group, str) and model_group.strip():
        payload["model"] = model_group.strip()
    _system_prompt_guard_module.update_request_state(payload, retry_state)
    metadata = dict(payload.get("litellm_metadata") or {})
    metadata.pop(_STREAM_ERROR_FALLBACK_METADATA_KEY, None)
    deployment_id = (
        _routing_module._deployment_id_from_request(request_data)
        or state.get("deployment_id")
    )
    if deployment_id:
        metadata[_SURFACE_TARGET_DEPLOYMENT_ID_KEY] = deployment_id
    payload["litellm_metadata"] = metadata
    if deployment_id:
        payload[_SURFACE_TARGET_DEPLOYMENT_ID_KEY] = deployment_id
        excluded = _responses_request_module._request_excluded_deployment_ids(payload)
        excluded.discard(deployment_id)
        _write_request_excluded_deployment_ids(payload, excluded)
        metadata = dict(payload.get("litellm_metadata") or {})
        metadata[_SURFACE_TARGET_DEPLOYMENT_ID_KEY] = deployment_id
        payload["litellm_metadata"] = metadata
    payload["stream"] = stream
    if not stream:
        payload.pop("stream_options", None)
    return payload


async def _dispatch_system_prompt_retry(
    request_data: dict,
    state: dict,
) -> tuple[Any, dict, dict]:
    method_name = "acompletion"
    payload = _build_system_prompt_retry_payload(
        request_data,
        state,
        stream=True,
    )
    deployment_id = (
        _routing_module._deployment_id_from_request(request_data)
        or state.get("deployment_id")
    )

    from litellm.proxy.proxy_server import llm_router

    if llm_router is None or not callable(getattr(llm_router, method_name, None)):
        raise RuntimeError("LiteLLM router is unavailable for system prompt retry")
    dispatch_kwargs = _streaming_error_fallback_dispatch_kwargs(payload)
    selected_deployment_box: dict[str, Any] = {}
    box_token = _CURRENT_SELECTED_DEPLOYMENT_BOX.set(selected_deployment_box)
    try:
        _trace_module._request_route_trace(
            "system_prompt_retry_start",
            request_data,
            method=method_name,
            target_deployment_id=deployment_id,
        )
        stream_start_timeout_seconds = (
            _routing_module._stream_start_timeout_seconds_for_request(payload)
        )
        response = await _await_upstream_dispatch(
            getattr(llm_router, method_name)(**dispatch_kwargs),
            payload,
            fallback_budget_seconds=stream_start_timeout_seconds,
        )
        if not _responses_output_module._response_is_async_iterable(response):
            response = _non_streaming_response_as_stream(response, payload)
        _routing_module._apply_current_selected_deployment_to_request(
            payload,
            selected_box=selected_deployment_box,
        )
        return response, payload, selected_deployment_box
    finally:
        _CURRENT_SELECTED_DEPLOYMENT_BOX.reset(box_token)


async def _call_system_prompt_retry_non_streaming(
    request_data: dict,
    state: dict,
) -> Any:
    from litellm.proxy.proxy_server import llm_router

    if llm_router is None or not callable(getattr(llm_router, "acompletion", None)):
        raise RuntimeError("LiteLLM router is unavailable for system prompt retry")
    payload = _build_system_prompt_retry_payload(
        request_data,
        state,
        stream=False,
    )
    dispatch_kwargs = _streaming_error_fallback_dispatch_kwargs(payload)
    selected_deployment_box: dict[str, Any] = {}
    box_token = _CURRENT_SELECTED_DEPLOYMENT_BOX.set(selected_deployment_box)
    try:
        _trace_module._request_route_trace(
            "system_prompt_retry_start",
            request_data,
            method="acompletion",
            target_deployment_id=(
                _routing_module._deployment_id_from_request(request_data)
                or state.get("deployment_id")
            ),
            stream=False,
        )
        response = await llm_router.acompletion(**dispatch_kwargs)
        _routing_module._apply_current_selected_deployment_to_request(
            payload,
            selected_box=selected_deployment_box,
        )
        return response
    finally:
        _CURRENT_SELECTED_DEPLOYMENT_BOX.reset(box_token)


async def _verify_system_prompt_non_streaming_response(
    response: Any,
    request_data: dict,
) -> Any:
    state = _system_prompt_guard_module.state_for_request(request_data)
    if not isinstance(state, dict):
        return response
    marker = state.get("marker")
    if not isinstance(marker, str) or not marker:
        return response
    if state.get("injected") is True:
        return response
    visible_text = _system_prompt_guard_module.response_visible_text(response)
    if not visible_text.strip():
        return response
    deployment_id = _routing_module._deployment_id_from_request(request_data)
    status = _system_prompt_guard_module.marker_status(visible_text, marker)
    if status == "present":
        _trace_module._request_route_trace(
            "system_prompt_marker_present",
            request_data,
            deployment_id=deployment_id,
            injected=False,
            stream=False,
        )
        stripped, _ = _system_prompt_guard_module.strip_marker_from_response(
            response,
            marker,
        )
        return stripped

    _trace_module._request_route_trace(
        "system_prompt_marker_missing",
        request_data,
        deployment_id=deployment_id,
        injected=False,
        retrying=True,
        stream=False,
    )
    retry_response = await _call_system_prompt_retry_non_streaming(
        request_data,
        state,
    )
    retry_visible_text = _system_prompt_guard_module.response_visible_text(
        retry_response
    )
    retry_status = _system_prompt_guard_module.marker_status(
        retry_visible_text,
        marker,
    )
    if retry_status == "present":
        _trace_module._request_route_trace(
            "system_prompt_marker_present",
            request_data,
            deployment_id=deployment_id,
            injected=True,
            stream=False,
        )
        stripped, _ = _system_prompt_guard_module.strip_marker_from_response(
            retry_response,
            marker,
        )
        return stripped
    if retry_visible_text.strip():
        _trace_module._request_route_trace(
            "system_prompt_marker_missing",
            request_data,
            deployment_id=deployment_id,
            injected=True,
            retrying=False,
            stream=False,
        )
    return retry_response


async def _yield_system_prompt_verified_attempt(
    response: Any,
    request_data: dict,
    state: dict,
    *,
    allow_retry: bool,
) -> AsyncIterator[Any]:
    marker = state.get("marker")
    if not isinstance(marker, str) or not marker:
        async for chunk in _stream_with_idle_timeout(response, request_data):
            yield chunk
        return
    stream = _stream_with_idle_timeout(response, request_data)
    buffered: list[Any] = []
    visible_text = ""
    status = "pending"
    try:
        async for chunk in stream:
            buffered.append(chunk)
            fragment = _system_prompt_guard_module.chat_chunk_visible_text(chunk)
            if not fragment:
                continue
            visible_text += fragment
            status = _system_prompt_guard_module.marker_status(visible_text, marker)
            if status in {"present", "absent"}:
                break
    except BaseException:
        await _close_async_iterator_safely(stream)
        raise

    deployment_id = _routing_module._deployment_id_from_request(request_data)
    if status == "present":
        _trace_module._request_route_trace(
            "system_prompt_marker_present",
            request_data,
            deployment_id=deployment_id,
            injected=state.get("injected") is True,
        )
        removal_count, strip_more_leading_whitespace = (
            _system_prompt_guard_module.marker_prefix_length(visible_text, marker)
        )
        remaining = removal_count
        for buffered_chunk in buffered:
            if remaining:
                trimmed_chunk, remaining = (
                    _system_prompt_guard_module.trim_chat_chunk_prefix(
                        buffered_chunk,
                        remaining,
                    )
                )
                yield trimmed_chunk
            else:
                yield buffered_chunk
        strip_leading_whitespace = strip_more_leading_whitespace
        try:
            async for chunk in stream:
                if strip_leading_whitespace:
                    fragment = _system_prompt_guard_module.chat_chunk_visible_text(chunk)
                    if fragment:
                        leading = len(fragment) - len(fragment.lstrip(" \t\r\n"))
                        if leading:
                            chunk, _ = _system_prompt_guard_module.trim_chat_chunk_prefix(
                                chunk,
                                leading,
                            )
                            fragment = fragment[leading:]
                        if fragment:
                            strip_leading_whitespace = False
                yield chunk
        finally:
            await _close_async_iterator_safely(stream)
        return

    if status == "absent":
        _trace_module._request_route_trace(
            "system_prompt_marker_missing",
            request_data,
            deployment_id=deployment_id,
            injected=state.get("injected") is True,
            retrying=allow_retry and state.get("injected") is not True,
        )
        if allow_retry and state.get("injected") is not True:
            await _close_async_iterator_safely(stream)
            retry_response, _retry_payload, selected_deployment_box = (
                await _dispatch_system_prompt_retry(request_data, state)
            )
            retry_state = _system_prompt_guard_module.retry_state(state)
            guarded_retry_response = _stream_with_selected_deployment_box(
                retry_response,
                selected_deployment_box,
            )
            async for retry_chunk in _yield_system_prompt_verified_attempt(
                guarded_retry_response,
                request_data,
                retry_state,
                allow_retry=False,
            ):
                yield retry_chunk
            return
        for buffered_chunk in buffered:
            yield buffered_chunk
        try:
            async for chunk in stream:
                yield chunk
        finally:
            await _close_async_iterator_safely(stream)
        return

    for buffered_chunk in buffered:
        yield buffered_chunk
    await _close_async_iterator_safely(stream)


async def _yield_system_prompt_verified_stream(
    response: Any,
    request_data: dict,
) -> AsyncIterator[Any]:
    state = _system_prompt_guard_module.state_for_request(request_data)
    if not isinstance(state, dict) or not isinstance(state.get("marker"), str):
        async for chunk in _stream_with_idle_timeout(response, request_data):
            yield chunk
        return
    async for chunk in _yield_system_prompt_verified_attempt(
        response,
        request_data,
        state,
        allow_retry=state.get("injected") is not True,
    ):
        yield chunk


async def _yield_start_buffered_stream_with_error_fallback(
    response: Any,
    request_data: dict,
) -> AsyncIterator[Any]:
    if not _responses_output_module._response_is_async_iterable(response):
        try:
            async for chunk in _non_streaming_response_as_stream(response, request_data):
                yield chunk
        except Exception as exception:
            async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
                request_data,
                exception,
            ):
                yield fallback_chunk
        return
    if _routing_module._is_route_recovery_stream_response(response):
        async for chunk in response:
            yield chunk
        return
    if _routing_module._is_failed_responses_stream_response(response):
        async for chunk in response:
            yield chunk
        return
    if (
        _request_uses_native_event_stream(request_data)
        and not _request_is_anthropic_messages_stream(request_data)
        and _antigravity_module.is_bridge_tool_request(request_data)
    ):
        async with aclosing(_yield_antigravity_tool_stream(response, request_data)) as stream:
            async for chunk in stream:
                yield chunk
        return
    if _responses_request_module._request_has_structured_codex_compaction(
        request_data
    ):
        try:
            async for chunk in _yield_validated_structured_codex_compaction_stream(
                [],
                response,
                request_data,
            ):
                yield chunk
        except Exception as exception:
            if _routing_module._is_request_scoped_priority_deployment_failover_error(
                exception,
                request_data,
            ):
                _routing_module._mark_exception_for_deployment_failover(
                    exception,
                    request_data,
                )
            async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
                request_data,
                exception,
            ):
                yield fallback_chunk
        return

    buffer: List[Any] = []
    is_responses_stream = _request_is_responses_stream(request_data)
    saw_responses_completed = False
    saw_visible_output = False
    saw_delivered_output = False
    generated_output_seen = False
    stream_exhausted = True
    empty_completion_ended_stream = False
    stream_started_at = time.monotonic()
    completion_state = _ResponsesStreamCompletionState(request_data)
    raw_tool_call_text_filter = _web_search_native_module._RawToolCallTextFilter()

    # The turn is opened here, not by the upstream: see
    # ``_response_opening_events`` for the measurement behind it.
    if is_responses_stream and not request_data.get(_ANNOUNCED_FRAMES_SENT_KEY):
        request_data[_ANNOUNCED_FRAMES_SENT_KEY] = True
        for opening_event in _response_opening_events(request_data, completion_state):
            yield opening_event

    stream = None
    try:
        if _system_prompt_guard_module.state_for_request(request_data) is not None:
            stream = _yield_system_prompt_verified_stream(response, request_data)
        elif _should_emit_codex_responses_initial_sse_keepalive(request_data):
            stream = _yield_codex_responses_initial_keepalive_stream(
                response,
                request_data,
            )
        else:
            stream = _stream_with_idle_timeout(response, request_data)
        async for chunk in stream:
            _web_search_native_module._mark_provider_native_web_search_event(
                request_data, chunk
            )
            sanitized_chunk = _web_search_native_module._sanitize_web_search_stream_chunk(
                chunk,
                request_data,
            )
            if sanitized_chunk is None:
                continue
            sanitized_chunk = _web_search_native_module._sanitize_raw_tool_call_text_stream_chunk(
                sanitized_chunk,
                raw_tool_call_text_filter,
                request_data,
            )
            if sanitized_chunk is None:
                continue
            chunk = sanitized_chunk
            if _is_route_recovery_sse_keepalive(chunk):
                yield chunk
                continue
            if not saw_visible_output and _stream_chunk_type(chunk) == "response.output_text.delta":
                text_frame = _stream_chunk_dump(chunk)
                # Ignore unattached padding. A blank prefix within an item
                # may be Markdown indentation or the start of a paragraph.
                if (
                    not text_frame.get("item_id") and text_frame.get("output_index") is None
                    and not _responses_output_module._text_has_visible_content(text_frame.get("delta"))
                ):
                    continue
            if _is_young_router_terminal_failure_event(chunk):
                for delivered_frame in _delivered_frames(
                    [*buffer, chunk],
                    request_data,
                ):
                    yield delivered_frame
                await _close_async_iterator_safely(stream)
                return
            chunk_exception = _stream_chunk_priority_error_exception(
                chunk,
                request_data,
            )
            if chunk_exception is not None:
                async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
                    request_data,
                    chunk_exception,
                ):
                    yield fallback_chunk
                return
            if is_responses_stream:
                if _codex_tool_output_limit(chunk, request_data):
                    # The snapshot can be the first frame naming the cut call.
                    # Let the same step handler see it before status promotion.
                    buffer.append(chunk)
                    stream_exhausted = False
                    break
                completed_compat_chunk = _responses_output_limit_incomplete_as_completed_chunk(
                    chunk,
                    request_data,
                )
                if completed_compat_chunk is not None:
                    chunk = completed_compat_chunk
            buffer.append(chunk)
            if is_responses_stream:
                completion_state.remember(chunk)
                generated_output_seen = (
                    generated_output_seen
                    or _responses_stream_chunk_has_generated_output(chunk)
                )
            saw_visible_output = saw_visible_output or _stream_chunk_has_visible_output(chunk)
            # The start buffer exists so a route that fails before showing
            # anything can be replaced without the reader noticing.  Thinking is
            # shown, so it ends that window: holding it back until the first
            # answer token made a whole reasoning block arrive at once, after the
            # model had already finished thinking.
            saw_delivered_output = saw_delivered_output or (
                _stream_chunk_is_public_reasoning_delta(chunk, request_data)
            )
            if is_responses_stream:
                if _responses_stream_chunk_is_completed(chunk):
                    if _responses_completed_chunk_is_empty(chunk, request_data) and not saw_visible_output:
                        empty_completion_ended_stream = True
                        break
                    saw_responses_completed = True
                    saw_visible_output = saw_visible_output or _responses_completed_chunk_has_usable_output(
                        chunk,
                        request_data,
                    )
                elif _responses_stream_chunk_is_incomplete_terminal(chunk):
                    completed_compat_chunk = (
                        _responses_output_limit_terminal_state_as_completed_chunk(
                            chunk,
                            completion_state,
                            request_data,
                        )
                    )
                    if completed_compat_chunk is not None:
                        for delivered_frame in _delivered_frames(
                            buffer[:-1],
                            request_data,
                        ):
                            yield delivered_frame
                        yield completed_compat_chunk
                        await _close_async_iterator_safely(stream)
                        return
                    output_limit_terminal = (
                        _responses_incomplete_terminal_reason(chunk)
                        in _OUTPUT_TOKEN_LIMIT_INCOMPLETE_REASONS
                    )
                    generated_output = bool(
                        saw_visible_output
                        or saw_delivered_output
                        or generated_output_seen
                        or _responses_stream_chunk_has_generated_output(chunk)
                    )
                    incomplete_exception = _responses_incomplete_stream_exception(
                        "terminal response event before response.completed",
                        buffer=buffer,
                        request_data=request_data,
                        delivered_output=generated_output,
                    )
                    _mark_generated_output_item_cap(
                        incomplete_exception,
                        chunk,
                        delivered=generated_output,
                    )
                    if output_limit_terminal:
                        _trace_module._request_route_trace(
                            "responses_stream_output_limit_fallback_start", request_data,
                            request=_trace_module._trace_request_summary(request_data),
                            exception=_routing_module._trace_exception(incomplete_exception),
                        )
                        async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
                            request_data,
                            incomplete_exception,
                        ):
                            yield fallback_chunk
                        await _close_async_iterator_safely(stream)
                        return
                    if (
                        _responses_incomplete_terminal_reason(chunk)
                        in _UPSTREAM_INPUT_ITEM_LIMIT_REASONS
                        and generated_output
                    ):
                        # This attempt already streamed part of the response.
                        # Give the buffered response to the terminal handler so
                        # it can close the capped step as commentary; do not
                        # replay it on another route and duplicate its output.
                        async for delivered_chunk in _yield_guarded_original_stream(
                            buffer,
                            stream,
                            request_data,
                            stream_started_at=stream_started_at,
                            reading_upstream_stream=True,
                            raw_tool_call_text_filter=raw_tool_call_text_filter,
                            buffer_already_sanitized=True,
                        ):
                            yield delivered_chunk
                        await _close_async_iterator_safely(stream)
                        return
                    if (
                        _responses_incomplete_terminal_reason(chunk)
                        in _UPSTREAM_INPUT_ITEM_LIMIT_REASONS
                        and not generated_output
                    ):
                        heavy_replay = _should_repair_heavy_replay_request(
                            incomplete_exception,
                            request_data,
                        )
                        _trace_module._request_route_trace(
                            "responses_empty_item_cap_decision",
                            request_data,
                            reason=_responses_incomplete_terminal_reason(chunk),
                            heavy_replay=heavy_replay,
                            generated_output=generated_output,
                            saw_visible_output=saw_visible_output,
                            saw_delivered_output=saw_delivered_output,
                            buffered_event_count=len(buffer),
                        )
                        if not heavy_replay:
                            # A short replay that produced no item is still an
                            # unfinished step. There is no history repair to try,
                            # so let Codex sample the task again.
                            completed = _synthesized_completed_response_event(
                                {},
                                completion_state.created_response,
                                completion_state.model,
                                fallback_text=(
                                    "The task is unfinished. Continue the original request "
                                    "from the progress so far without repeating completed work."
                                ),
                                fallback_phase="commentary",
                                end_turn=False,
                                terminal=chunk,
                            )
                            if completed is not None:
                                yield completed
                            await _close_async_iterator_safely(stream)
                            return
                    async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
                        request_data,
                        incomplete_exception,
                    ):
                        yield fallback_chunk
                    return
            if (
                saw_visible_output
                or saw_delivered_output
                or saw_responses_completed
                or (
                    len(buffer) >= _STREAM_ERROR_FALLBACK_START_BUFFER_CHUNKS
                    and not is_responses_stream
                )
            ):
                # Which frame ends the start buffer decides whether a thinking
                # block can stream at all, and "the reader saw nothing for the
                # whole reasoning phase" is otherwise indistinguishable from a
                # slow route in the trace.
                _trace_module._request_route_trace(
                    "responses_start_buffer_released", request_data,
                    released_by=_stream_chunk_type(chunk),
                    buffered_chunks=len(buffer),
                    buffered_types=[
                        chunk_type
                        for chunk_type in dict.fromkeys(
                            _stream_chunk_type(buffered) for buffered in buffer
                        )
                    ][:12],
                    answer_started=saw_visible_output,
                    thinking_seen=saw_delivered_output,
                )
                stream_exhausted = False
                break
    except Exception as exc:
        completed_compat = _codex_compaction_done_item_completed_compat(
            completion_state,
            request_data,
            reason="stream_error_after_completed_compaction_item",
            exception=exc,
        )
        if completed_compat is not None:
            for delivered_frame in _delivered_frames(buffer, request_data):
                yield delivered_frame
            yield completed_compat
            await _close_async_iterator_safely(response)
            return
        if _routing_module._is_request_scoped_priority_deployment_failover_error(
            exc,
            request_data,
        ):
            _routing_module._mark_exception_for_deployment_failover(
                exc,
                request_data,
            )
        async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
            request_data,
            exc,
        ):
            yield fallback_chunk
        return
    finally:
        if stream_exhausted and stream is not None:
            await _close_async_iterator_safely(stream)

    if is_responses_stream and stream_exhausted and not saw_responses_completed:
        completed_compat = _codex_compaction_done_item_completed_compat(
            completion_state,
            request_data,
            reason="clean_eof_after_completed_compaction_item",
        )
        if completed_compat is not None:
            for delivered_frame in _delivered_frames(buffer, request_data):
                yield delivered_frame
            yield completed_compat
            return
        incomplete_exception = _responses_incomplete_stream_exception(
            (
                "the completion carried no answer"
                if empty_completion_ended_stream
                else "stream ended before response.completed"
            ),
            buffer=buffer,
            request_data=request_data,
        )
        async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
            request_data,
            incomplete_exception,
        ):
            yield fallback_chunk
        return

    if not is_responses_stream and stream_exhausted:
        finished_choice_indices: set[int] = set()
        saw_native_terminal = any(
            _native_stream_chunk_is_terminal(
                chunk,
                request_data,
                finished_choice_indices,
            )
            for chunk in buffer
        )
        if not saw_native_terminal:
            incomplete_exception = _native_stream_incomplete_exception(
                request_data,
                buffered_chunks=len(buffer),
            )
            async for fallback_chunk in _yield_streaming_error_fallback_or_raise(
                request_data,
                incomplete_exception,
            ):
                yield fallback_chunk
            return

    try:
        async for chunk in _yield_guarded_original_stream(
            buffer,
            stream,
            request_data,
            saw_responses_completed=saw_responses_completed,
            stream_started_at=stream_started_at,
            reading_upstream_stream=True,
            saw_visible_output=saw_visible_output and not is_responses_stream,
            raw_tool_call_text_filter=raw_tool_call_text_filter,
            buffer_already_sanitized=True,
            on_responses_completed=(
                lambda: _routing_module._record_deployment_success_for_cooldown(
                    request_data
                )
            ),
        ):
            yield chunk
    finally:
        await _close_async_iterator_safely(stream)

# The recovery conversation moved to young_router.proxy.streaming_recovery; the
# names stay importable here so every caller keeps its one entry point.
from .streaming_recovery import (  # noqa: E402
    _anthropic_messages_stream_chunk_is_terminal,
    _chat_completions_stream_chunk_is_terminal,
    _configured_deployment_ids,
    _configured_deployment_orders,
    _is_route_recovery_sse_keepalive,
    _network_wait_after_chunk,
    _native_stream_chunk_is_terminal,
    _native_stream_incomplete_exception,
    _reject_empty_chat_stop,
    _next_configured_order,
    _reset_route_exhaustion_retry_state,
    _route_recovery_cooldown_wait_delay,
    _route_recovery_exhausted_order,
    _route_recovery_next_poll_order,
    _route_recovery_poll_cooldown_wait,
    _route_recovery_poll_keep_going,
    _route_recovery_sse_keepalive,
    _sleep_route_recovery_poll_interval,
    _stream_keepalive_chunk,
    _stream_native_route_recovery_poll_attempt,
    _stream_route_recovery_poll,
    _stream_route_recovery_poll_attempt,
    _stream_streaming_error_fallback,
    _validate_antigravity_completion,
    _yield_downstream_keepalive_stream,
    _yield_antigravity_native_stream,
    _yield_native_stream_after_terminal,
    _write_request_excluded_deployment_ids,
)
