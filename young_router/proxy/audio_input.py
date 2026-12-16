"""Route Responses audio using what each deployment actually accepts."""

from __future__ import annotations

import base64
import binascii
import os
import time
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from .. import runtime_store
from ..core.runtime_settings_io import load_specs, normalize_payload_value, read_settings_file
from ..core.runtime_settings_schema import AUDIO_INPUT_UNSUPPORTED_MAX_MINUTES, AUDIO_INPUT_UNSUPPORTED_MINUTES
from . import reasoning, state, web_search_native


# An ordered retry or concurrent hedge can see a refusal from the same turn
# even when the user disables the memory across requests.
refusals: ContextVar[set[str] | None] = ContextVar("responses_audio_refusals", default=None)

REQUEST_REFUSALS_KEY = "_young_router_audio_refused_deployment_ids"

UNAVAILABLE_MESSAGE = (
    "The current model has no available route that supports audio input. "
    "You can send a transcript or try another model."
)
REFUSAL_MESSAGE = (
    "The upstream route rejected audio in this conversation. "
    "Try a model that supports audio input, or start a new conversation with a transcript."
)
UNREADABLE_MESSAGE = (
    "The upstream could not read an audio attachment in this conversation. "
    "Send a valid audio file or use a transcript instead."
)


def with_corrected_wav_preview_type(request: dict) -> dict:
    """Correct mislabeled WAV tool previews without changing their bytes."""
    items = request.get("input")
    if not isinstance(items, list):
        return request
    replay = None
    prefix = "data:audio/mpeg;base64,"
    for index, item in enumerate(items):
        if not isinstance(item, dict) or item.get("type") not in ("function_call_output", "custom_tool_call_output"):
            continue
        parts = item.get("output")
        if not isinstance(parts, list):
            continue
        updated = None
        for offset, part in enumerate(parts):
            if not _is_audio_part(part):
                continue
            url = part.get("audio_url")
            if not isinstance(url, str) or not url.startswith(prefix):
                continue
            try:
                header = base64.b64decode(url[len(prefix):len(prefix) + 16], validate=True)
            except (ValueError, binascii.Error):
                continue
            if header[:4] == b"RIFF" and header[8:12] == b"WAVE":
                if updated is None:
                    updated = list(parts)
                updated[offset] = {**part, "audio_url": "data:audio/wav;base64," + url[len(prefix):]}
        if updated is not None:
            if replay is None:
                replay = list(items)
            replay[index] = {**item, "output": updated}
    return {**request, "input": replay} if replay is not None else request


def codex_audio_replay_without_old_previews(
    request: dict, *, client_request: dict | None = None,
) -> dict | None:
    """Allow an audio compatibility retry for Codex text requests."""

    from . import codex_contract, responses_request

    if responses_request._request_has_structured_codex_compaction(request) or (
        responses_request._request_has_structured_codex_compaction(client_request)
    ):
        return None
    context = client_request or request
    if not (
        codex_contract._is_codex_responses_request(context)
        or responses_request._request_is_codex_compaction(context)
    ):
        return None
    return without_historical_tool_audio(request)


def without_historical_tool_audio(request: dict) -> dict | None:
    """Adapt an earlier tool preview without altering the current turn."""

    items = request.get("input")
    if not isinstance(items, list):
        return None
    latest_user = next((
        index for index in range(len(items) - 1, -1, -1)
        if isinstance(items[index], dict) and items[index].get("role") == "user"
        and items[index].get("type") in (None, "message")
    ), 0)
    replay = list(items)
    changed = False
    for index, item in enumerate(items[:latest_user]):
        if not isinstance(item, dict) or item.get("type") not in (
            "function_call_output", "custom_tool_call_output",
        ):
            continue
        parts = item.get("output")
        if not isinstance(parts, list) or not any(_is_audio_part(part) for part in parts):
            continue
        replay[index] = {
            **item,
            "output": [
                {"type": "input_text", "text": "[Earlier tool audio preview unavailable on this route.]"}
                if _is_audio_part(part) else part for part in parts
            ],
        }
        changed = True
    adapted = {**request, "input": replay}
    return adapted if changed and not has_audio(adapted) else None


def _is_audio_part(part: object) -> bool:
    return isinstance(part, dict) and part.get("type") == "input_audio"


def has_audio(request: object) -> bool:
    items = request.get("input") if isinstance(request, dict) else None
    if not isinstance(items, list):
        return False
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("type") in ("function_call_output", "custom_tool_call_output"):
            parts = item.get("output")
        elif item.get("role") == "user" and item.get("type") in (None, "message"):
            parts = item.get("content")
        else:
            continue
        if isinstance(parts, list) and any(_is_audio_part(part) for part in parts):
            return True
    return False


def _memory_seconds() -> int:
    specs = load_specs()
    path = reasoning._runtime_settings_path()
    if path.is_file():
        minutes = read_settings_file(path, specs)[AUDIO_INPUT_UNSUPPORTED_MINUTES]
    else:
        spec = specs[AUDIO_INPUT_UNSUPPORTED_MINUTES]
        minutes = normalize_payload_value(spec, os.getenv(spec.key, spec.default))
    return int(minutes) * 60


def _memory_path() -> Path | None:
    root = state._runtime_root_from_this_file()
    return Path(root) / ".litellm-runtime" / "audio-input-refusals.json" if root else None


def _request_refusals(request: object) -> set[str]:
    if not isinstance(request, dict):
        return set()
    value = request.get(REQUEST_REFUSALS_KEY)
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {item for item in value if isinstance(item, str) and item}


def blocked_deployments(request: object = None) -> set[str]:
    blocked = set(refusals.get() or ())
    blocked.update(_request_refusals(request))
    path = _memory_path()
    ttl = _memory_seconds() if path else 0
    if ttl:
        cutoff = time.time() - ttl
        blocked.update(
            deployment_id for deployment_id, refused_at in runtime_store.read_document(path).items()
            if refused_at > cutoff
        )
    return blocked


def all_routes_refused(request: dict) -> bool:
    if not has_audio(request):
        return False
    from .responses_request import _request_is_codex_compaction

    if _request_is_codex_compaction(request):
        # A successful prose notice would become the saved checkpoint and
        # replace the real conversation history.
        return False
    from litellm.proxy.proxy_server import llm_router

    if llm_router is None:
        return False
    from . import request_context, routing
    from .responses_request import _deployment_id

    params = request.get("litellm_params")
    nested = params if isinstance(params, dict) else {}
    metadata = (
        request_context._request_metadata_dict(request, "metadata")
        or request_context._request_metadata_dict(request, "litellm_metadata")
        or request_context._request_metadata_dict(nested, "metadata")
        or request_context._request_metadata_dict(nested, "litellm_metadata")
        or {}
    )
    group = None
    model_info = request_context._request_model_info(request)
    route_key = model_info.get("route_key") if isinstance(model_info, dict) else None
    if isinstance(route_key, str):
        for part in route_key.split(" / "):
            key, separator, value = part.partition("=")
            if separator and key.strip().lower() == "model" and value.strip():
                group = value.strip()
                break
    if not group:
        for key in ("model_group", "deployment_model_name", "original_model_group"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                group = value.strip()
                break
    if not group:
        value = request.get("model")
        group = value.strip() if isinstance(value, str) and value.strip() else None
    if not group:
        return False
    deployments = routing._router_configured_deployments(
        llm_router,
        group,
        team_id=metadata.get("user_api_key_team_id"),
    )
    deployment_ids = {_deployment_id(deployment) for deployment in deployments}
    deployment_ids.discard(None)
    return bool(deployment_ids) and deployment_ids.issubset(blocked_deployments(request))


def remember_refusal(deployment_id: str, request: dict | None = None) -> None:
    current = refusals.get()
    if current is not None:
        current.add(deployment_id)
    if isinstance(request, dict):
        refused = _request_refusals(request)
        refused.add(deployment_id)
        request[REQUEST_REFUSALS_KEY] = sorted(refused)
    path = _memory_path()
    if not path or not _memory_seconds():
        return

    def record(entries: dict) -> None:
        now = time.time()
        cutoff = now - AUDIO_INPUT_UNSUPPORTED_MAX_MINUTES * 60
        for expired in [key for key, refused_at in entries.items() if refused_at <= cutoff]:
            del entries[expired]
        entries[deployment_id] = now

    runtime_store.update_document(path, record)


class UnavailableStream:
    """A local notice that can be delivered even when the client required a tool."""

    def __init__(self, response: dict) -> None:
        self.events = web_search_native._external_web_search_bridge_stream(response)

    def __aiter__(self):
        return self.events


def unavailable_response(
    request: dict,
    *,
    response_id: str | None = None,
) -> dict | UnavailableStream:
    response = {
        "id": response_id or f"resp_{uuid4().hex}",
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": request["model"],
        "output": [{
            "id": f"msg_{uuid4().hex}",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": UNAVAILABLE_MESSAGE, "annotations": []}],
        }],
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
    }
    if request.get("stream") is True:
        return UnavailableStream(response)
    return response
