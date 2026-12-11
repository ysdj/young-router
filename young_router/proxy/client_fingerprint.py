"""The client identity a route demands, remembered for the next few requests.

A relay can gate a group on the *client* rather than on the bytes: it answers
``this group only allows Claude Code clients`` and serves nothing else, however
valid the request is.  Nothing in a replay can change that verdict, so every
turn pays the same refusal on that route and is answered by a sibling -- the
route is in the group, ordered first, and never usable.

The verdict is a property of the route, so it is remembered for that route for
a short window (``YOUNG_ROUTER_CLIENT_FINGERPRINT_TTL_SECONDS``, ten minutes by
default) and the marks that client sends are added to later attempts on it.
Only the marks a gate actually reads are supplied:

- ``User-Agent: claude-cli/...``, ``x-app: cli`` and ``anthropic-beta:
  claude-code-...`` on the wire;
- a first ``system`` block carrying the billing header that client sends, and
  ``metadata.user_id`` as the JSON string it sends -- two body fields a gate
  reads, neither of which is an instruction.

The marks are added only where the client sent none, so a real Claude Code turn
is unchanged.  Nothing is invented on the way out of the proxy for any other
route: a mark exists only after that route itself refused, and it expires.

The memory is shared through the deployment state document, because the worker
that saw the refusal is not the one that serves the next request.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any, Mapping, Optional

from .. import claude_client as _claude_client_module
from . import request_context as _request_context_module
from . import state as _state_module
from . import trace as _trace_module
from .base import (
    _CLIENT_FINGERPRINT_TTL_SECONDS_ENV,
    _CLIENT_FINGERPRINT_TTL_SECONDS_DEFAULT,
)

# The marks are the client's, and the bench that measures a Claude group sends
# the same ones.  They live in ``young_router.claude_client`` so neither side
# can drift from the other; these names stay as this module's own reading of
# that table.
CLAUDE_CODE = _claude_client_module.CLAUDE_CODE
CLAUDE_CODE_USER_AGENT = _claude_client_module.CLAUDE_CODE_USER_AGENT
CLAUDE_CODE_APP_HEADER = _claude_client_module.CLAUDE_CODE_APP_HEADER
CLAUDE_CODE_BETA = _claude_client_module.CLAUDE_CODE_BETA
CLAUDE_CODE_BILLING_HEADER = _claude_client_module.CLAUDE_CODE_BILLING_HEADER

#: The markers a gate states.  A capacity answer ("no available accounts") is
#: not one of them: the same body says both, so the client clause is the one
#: that decides whether adapting the request can change the verdict.
_GATE_MARKERS = _claude_client_module.GATE_MARKERS

#: Internal metadata a request carries for LiteLLM.  A dict holding one of these
#: is the router's own metadata, not the client's Anthropic ``metadata`` field.
_ROUTER_METADATA_KEYS = _claude_client_module.ROUTER_METADATA_KEYS

_MARKS_LOCK = threading.Lock()
_MARKS: dict[str, dict[str, Any]] = {}


def ttl_seconds() -> float:
    """How long one route's demand is remembered. 0 disables the memory."""

    value = os.getenv(_CLIENT_FINGERPRINT_TTL_SECONDS_ENV, "").strip()
    if not value:
        return _CLIENT_FINGERPRINT_TTL_SECONDS_DEFAULT
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return _CLIENT_FINGERPRINT_TTL_SECONDS_DEFAULT
    return max(0.0, parsed)


def _statement(exception: Exception) -> str:
    parts = [str(exception)]
    body = getattr(exception, "body", None)
    if isinstance(body, (Mapping, str)):
        parts.append(str(body))
    response = getattr(exception, "response", None)
    text = getattr(response, "text", None)
    if isinstance(text, str):
        parts.append(text)
    return " ".join(part for part in parts if part).lower()


def demands_client_identity(exception: Exception) -> bool:
    """Whether this refusal is the route gating on the client that called it."""

    text = _statement(exception)
    return bool(text) and any(marker in text for marker in _GATE_MARKERS)


def _state_map(payload: dict[str, Any]) -> dict[str, Any]:
    payload.setdefault("schema_version", 1)
    marks = payload.setdefault("client_fingerprint", {})
    if not isinstance(marks, dict):
        marks = {}
        payload["client_fingerprint"] = marks
    return marks


def _clean_mark(state: Any, *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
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
    if cleaned.get("profile") != CLAUDE_CODE:
        cleaned["profile"] = CLAUDE_CODE
    return cleaned


def _sync_from_shared_locked(marks: dict[str, Any], now: float) -> None:
    shared: dict[str, dict[str, Any]] = {}
    for cache_key, state in list(marks.items()):
        cleaned = _clean_mark(state, now=now)
        if cleaned is None:
            marks.pop(cache_key, None)
            continue
        shared[cache_key] = cleaned
        marks[cache_key] = cleaned
    with _MARKS_LOCK:
        _MARKS.clear()
        _MARKS.update({key: value.copy() for key, value in shared.items()})


def _update_shared(callback: Any, *, read_only: bool = False) -> Any:
    path = _state_module._deployment_cooldown_file_path()
    if not path:
        return None

    def update(payload: dict[str, Any]) -> Any:
        now = time.time()
        marks = _state_map(payload)
        _sync_from_shared_locked(marks, now)
        result = callback(marks, now)
        _sync_from_shared_locked(marks, now)
        return result, now

    try:
        return _state_module._locked_json_state_update(path, update, read_only=read_only)
    except (OSError, sqlite3.Error):
        return None


def _route_keys(request_kwargs: Optional[dict]) -> list[str]:
    from . import routing as _routing_module

    return _routing_module._deployment_cooldown_keys_from_request(request_kwargs)


def _route_key_for(
    deployment_id: Optional[str],
    route_key: Optional[str],
) -> Optional[str]:
    from . import routing as _routing_module

    return _routing_module._deployment_cooldown_key(
        deployment_id=deployment_id,
        route_key=route_key,
    )


def remember(exception: Exception, request_kwargs: Optional[dict]) -> bool:
    """Record that this route demands a client identity.

    Returns whether the refusal was one of these verdicts.  The mark is written
    even when the memory is disabled, so the caller can still treat the failure
    as a client gate; only the expiry is skipped.
    """

    if not isinstance(request_kwargs, dict):
        return False
    if not demands_client_identity(exception):
        return False
    from . import responses_execution as _responses_execution_module

    deployment_id = _responses_execution_module._failed_deployment_id(
        exception
    ) or _request_deployment_id(request_kwargs)
    route_key = _responses_execution_module._failed_deployment_route_key(
        exception
    ) or _request_route_key(request_kwargs)
    cache_key = _route_key_for(deployment_id, route_key)
    if not cache_key:
        return False
    ttl = ttl_seconds()
    now = time.time()
    state = {
        "deployment_id": deployment_id,
        "route_key": route_key,
        "profile": CLAUDE_CODE,
        "detected_at": now,
        "expires_at": now + ttl if ttl > 0 else 0.0,
    }
    if ttl <= 0:
        return True

    def record(marks: dict[str, Any], _now: float) -> None:
        marks[cache_key] = dict(state)

    if _update_shared(record) is None:
        with _MARKS_LOCK:
            _MARKS[cache_key] = dict(state)
    _trace_module._route_trace(
        "client_fingerprint_recorded",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        deployment_id=deployment_id,
        route_key=route_key,
        profile=CLAUDE_CODE,
        expires_in_seconds=ttl,
    )
    return True


def _request_deployment_id(request_kwargs: Optional[dict]) -> Optional[str]:
    from . import routing as _routing_module

    return _routing_module._deployment_id_from_request(request_kwargs)


def _request_route_key(request_kwargs: Optional[dict]) -> Optional[str]:
    from . import routing as _routing_module

    return _routing_module._deployment_route_key_from_request(request_kwargs)


def _trace_request_id(request_kwargs: Optional[dict]) -> Optional[str]:
    from . import routing as _routing_module

    return _routing_module._trace_request_id(request_kwargs)


def _trace_session_context(request_kwargs: Optional[dict]) -> Any:
    from . import routing as _routing_module

    return _routing_module._trace_session_context(request_kwargs)


def active_mark(request_kwargs: Optional[dict]) -> Optional[dict[str, Any]]:
    """The unexpired demand for the route this attempt was routed to."""

    if ttl_seconds() <= 0:
        return None
    keys = _route_keys(request_kwargs)
    if not keys:
        return None
    now = time.time()
    with _MARKS_LOCK:
        for cache_key in keys:
            cleaned = _clean_mark(_MARKS.get(cache_key), now=now)
            if cleaned is not None:
                return cleaned

    def read(marks: dict[str, Any], read_now: float) -> Optional[dict[str, Any]]:
        for cache_key in keys:
            cleaned = _clean_mark(marks.get(cache_key), now=read_now)
            if cleaned is not None:
                return cleaned
        return None

    result = _update_shared(read, read_only=True)
    if isinstance(result, tuple):
        return result[0] if isinstance(result[0], dict) else None
    return None


def _header_key(headers: Mapping[str, Any], name: str) -> Optional[str]:
    lowered = name.lower()
    for key in headers:
        if str(key).lower() == lowered:
            return str(key)
    return None


def _merge_beta_value(existing: Any) -> Optional[str]:
    values: list[str] = []
    if isinstance(existing, str):
        values = [part.strip() for part in existing.split(",") if part.strip()]
    if CLAUDE_CODE_BETA in values:
        return None
    values.append(CLAUDE_CODE_BETA)
    return ",".join(values)


def _marks_headers(existing: Mapping[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    user_agent_key = _header_key(existing, "User-Agent")
    user_agent = str(existing.get(user_agent_key)) if user_agent_key else ""
    if "claude-cli/" not in user_agent.lower() and "claude-code/" not in user_agent.lower():
        headers[user_agent_key or "User-Agent"] = CLAUDE_CODE_USER_AGENT
    if _header_key(existing, "x-app") is None:
        headers["x-app"] = CLAUDE_CODE_APP_HEADER
    beta_key = _header_key(existing, "anthropic-beta")
    beta = _merge_beta_value(existing.get(beta_key) if beta_key else None)
    if beta is not None:
        headers[beta_key or "anthropic-beta"] = beta
    return headers


def _client_metadata(metadata: Any) -> tuple[bool, dict[str, Any]]:
    """Whether ``metadata`` is the client's own Anthropic field, and its value.

    ``None``/absent is the client's field with nothing in it: an Anthropic
    request may carry ``metadata`` and this client sent none.  A dict holding
    the router's own keys is LiteLLM's metadata and is never rewritten.
    """

    if metadata is None:
        return True, {}
    if not isinstance(metadata, dict):
        return False, {}
    if any(key in metadata for key in _ROUTER_METADATA_KEYS):
        return False, {}
    return True, dict(metadata)


def _user_id_json() -> str:
    return _claude_client_module.user_id_json()


def _with_body_marks(request_kwargs: dict) -> tuple[dict[str, Any], list[str]]:
    """Supplies the two body fields a gate reads, where the client sent none."""

    marks: list[str] = []
    modified = request_kwargs
    system = request_kwargs.get("system")
    has_system = (
        (isinstance(system, str) and system.strip())
        or (isinstance(system, list) and len(system) > 0)
    )
    if not has_system:
        modified = dict(modified)
        modified["system"] = [{"type": "text", "text": CLAUDE_CODE_BILLING_HEADER}]
        marks.append("system")
    is_client_metadata, metadata = _client_metadata(request_kwargs.get("metadata"))
    if is_client_metadata:
        user_id = metadata.get("user_id")
        if not isinstance(user_id, str) or not user_id.strip().startswith("{"):
            metadata["user_id"] = _user_id_json()
            modified = dict(modified) if modified is request_kwargs else modified
            modified["metadata"] = metadata
            marks.append("metadata")
    return modified, marks


def with_marks(
    request_kwargs: Optional[dict],
    *,
    anthropic_wire: bool,
) -> Optional[dict]:
    """Add this route's demanded client marks to one attempt.

    ``None`` means the request is unchanged: no remembered demand, or every mark
    the gate reads was already the client's own.
    """

    if not isinstance(request_kwargs, dict):
        return None
    mark = active_mark(request_kwargs)
    if mark is None:
        return None
    existing_headers = request_kwargs.get("extra_headers")
    merged_headers = dict(existing_headers) if isinstance(existing_headers, dict) else {}
    header_marks = _marks_headers(merged_headers)
    merged_headers.update(header_marks)
    modified: Optional[dict] = None
    if header_marks:
        modified = dict(request_kwargs)
        modified["extra_headers"] = merged_headers
    body_marks: list[str] = []
    if anthropic_wire:
        base = modified if modified is not None else request_kwargs
        body_base, body_marks = _with_body_marks(base)
        if body_marks:
            modified = body_base
    if modified is None:
        return None
    _trace_module._route_trace(
        "client_fingerprint_applied",
        request_id=_trace_request_id(request_kwargs),
        session=_trace_session_context(request_kwargs),
        deployment_id=mark.get("deployment_id"),
        route_key=mark.get("route_key"),
        profile=mark.get("profile"),
        header_marks=sorted(header_marks),
        body_marks=body_marks,
        anthropic_wire=anthropic_wire,
    )
    return modified


__all__ = [
    "CLAUDE_CODE",
    "active_mark",
    "demands_client_identity",
    "remember",
    "ttl_seconds",
    "with_marks",
]
