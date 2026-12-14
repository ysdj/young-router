"""Route Responses audio using what each deployment actually accepts."""

from __future__ import annotations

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

UNAVAILABLE_MESSAGE = (
    "The current model has no available route that supports audio input. "
    "You can send a transcript or try another model."
)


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
        if isinstance(parts, list) and any(
            isinstance(part, dict) and part.get("type") == "input_audio" for part in parts
        ):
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


def blocked_deployments() -> set[str]:
    blocked = set(refusals.get() or ())
    path = _memory_path()
    ttl = _memory_seconds() if path else 0
    if ttl:
        cutoff = time.time() - ttl
        blocked.update(
            deployment_id for deployment_id, refused_at in runtime_store.read_document(path).items()
            if refused_at > cutoff
        )
    return blocked


def remember_refusal(deployment_id: str) -> None:
    current = refusals.get()
    if current is not None:
        if deployment_id in current:
            return
        current.add(deployment_id)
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


def unavailable_response(request: dict) -> dict | UnavailableStream:
    response = {
        "id": f"resp_{uuid4().hex}",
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
