"""Codex request/response contracts and request-local loop recovery.

Three Codex behaviours used to be requested by appending text to the request's
``instructions``: which tool names exist, that a root must account for its
descendants before finishing, and that a progress message is not a turn
outcome.  Prose is advisory, so each one could be ignored -- and the descendant
rule could be over-applied, spending a fresh conversation's first answer on an
inventory of an empty tree.

Each rule has a determinate carrier in the wire protocol instead, and those are
what this module builds:

* The declared tool set is request data.  A call naming a tool outside it is
  caught on the response side, where the answer is a fact rather than a hope.
* The descendant barrier is a lifecycle state machine.  Its request half is
  ``tool_choice``; an OpenAI-compatible route may accept that field and still
  answer in text, so the response half keeps such a tool-free answer in the
  commentary phase and, after bounded continuations, states the turn as
  unanswered instead of recording a final reply.  A route that refuses the
  forced choice (official DeepSeek thinking, a relaxed protocol fallback)
  never sent that demand, so a text answer there is the final reply.
* A tool-free progress message is only a turn outcome because the client
  records it as one. Where the replay already proves a turn ended that way,
  ``tool_choice`` holds the next response open; after a repeated progress
  response, a developer checkpoint survives providers that only support
  automatic choice.
* Repeated identical results or literal edits that repeatedly return to a prior
  value are a no-progress loop. The next request receives a recovery checkpoint
  while keeping the normal tool surface available, so the model can inspect the
  current state and finish the original task. Two calls that alternate without
  new results can also earn a reminder to change approach and keep working.

Request-side helpers return ``None`` when the request does not need the
adaptation, so the ordered step lists in :mod:`young_router.proxy.hook` and
:mod:`young_router.proxy.responses_execution` can run them unchanged.
"""

from __future__ import annotations

import os
import hashlib
import json
import re
import sys
import sqlite3
import threading
import time
from contextvars import ContextVar
from urllib.parse import SplitResult, urlsplit

from .. import runtime_store as _runtime_store_module
from ..core.runtime_settings_schema import (
    ALTERNATING_TOOL_LOOP_HINT_DEFAULT,
    ALTERNATING_TOOL_LOOP_HINT_KEY,
)
from . import request_context as _request_context_module
from . import codex_edit_replay as _edit_replay
from . import codex_handoff as _handoff_module
from .codex_edit_replay import (
    ALTERNATING_TOOL_LOOP_HINT as _ALTERNATING_TOOL_LOOP_HINT,
    LOOP_RECOVERY_MESSAGE as _LOOP_RECOVERY_MESSAGE,
    PROGRESS_LOOP_RECOVERY_MESSAGE as _PROGRESS_LOOP_RECOVERY_MESSAGE,
)
from .base import (
    Any,
    Optional,
    _CURRENT_UPSTREAM_URL_SURFACE_KEY,
    _UPSTREAM_URL_SURFACE_ANTHROPIC,
    _UPSTREAM_URL_SURFACE_OPENAI_CHAT,
    _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES,
)

from . import routing as _routing_module
from . import codex_workspace as _workspace


# ``responses_request`` imports this module's step list, so the request-side
# helpers are resolved lazily: importing either module first stays safe.
class _ResponsesRequestModuleProxy:
    def __getattr__(self, name: str) -> Any:
        from . import responses_request

        return getattr(responses_request, name)


_responses_request_module = _ResponsesRequestModuleProxy()


def _metadata_key() -> str:
    return _responses_request_module._CODEX_DESCENDANT_CLEANUP_METADATA_KEY


def _tool_definition_name(tool: Any) -> Optional[str]:
    return _responses_request_module._codex_tool_definition_name(tool)


_CODEX_DESCENDANT_CLEANUP_ENV = "YOUNG_ROUTER_CODEX_DESCENDANT_CLEANUP"
_CODEX_COMMENTARY_DISCIPLINE_ENV = "YOUNG_ROUTER_CODEX_COMMENTARY_DISCIPLINE"
_INJECTED_TOOL_CHOICE_KEY = "codex_contract_injected_tool_choice"
# The deployment hook injects ``tool_choice`` onto a shallow copy. The proxy
# stream still reads the client body, whose choice stays ``auto``, so a
# remembered id is the only way the response half can tell that *this* attempt
# asked for the call. A missing id means nothing was remembered. ``None`` is
# not stored: forgetting deletes the id, which is what a route that refused
# the forced choice must do before its text answer is allowed to end the turn.
_DESCENDANT_WIRE_CHOICE_BY_REQUEST: dict[str, str] = {}
_DESCENDANT_WIRE_CHOICE_LOCK = threading.Lock()
_DESCENDANT_WIRE_CHOICE_LIMIT = 1024


def _descendant_wire_choice_request_id(request_kwargs: Optional[dict]) -> Optional[str]:
    if not isinstance(request_kwargs, dict):
        return None
    request_id = _routing_module._trace_request_id(request_kwargs)
    if isinstance(request_id, str) and request_id.strip():
        return request_id.strip()
    return None


def _remember_descendant_wire_choice(request_kwargs: dict, choice: str) -> None:
    """Record the call the deployment copy will actually send."""

    request_id = _descendant_wire_choice_request_id(request_kwargs)
    if request_id is None or not isinstance(choice, str) or not choice.strip():
        return
    with _DESCENDANT_WIRE_CHOICE_LOCK:
        _DESCENDANT_WIRE_CHOICE_BY_REQUEST[request_id] = choice.strip()
        if len(_DESCENDANT_WIRE_CHOICE_BY_REQUEST) > _DESCENDANT_WIRE_CHOICE_LIMIT:
            oldest = next(iter(_DESCENDANT_WIRE_CHOICE_BY_REQUEST))
            _DESCENDANT_WIRE_CHOICE_BY_REQUEST.pop(oldest, None)


def _forget_descendant_wire_choice(request_kwargs: Optional[dict]) -> None:
    """Drop a remembered call once this attempt no longer sends it."""

    request_id = _descendant_wire_choice_request_id(request_kwargs)
    if request_id is None:
        return
    with _DESCENDANT_WIRE_CHOICE_LOCK:
        _DESCENDANT_WIRE_CHOICE_BY_REQUEST.pop(request_id, None)


def _remembered_descendant_wire_choice(request_kwargs: Optional[dict]) -> Optional[str]:
    request_id = _descendant_wire_choice_request_id(request_kwargs)
    if request_id is None:
        return None
    with _DESCENDANT_WIRE_CHOICE_LOCK:
        choice = _DESCENDANT_WIRE_CHOICE_BY_REQUEST.get(request_id)
    return choice if isinstance(choice, str) and choice.strip() else None

#: How many trailing tool-free progress messages make a replay a loop rather
#: than a continuation.  One is the ordinary shape: the client recorded the
#: previous turn's progress sentence and asks the model to pick the work back
#: up.  The second one means the model answered that continuation with another
#: progress sentence, and the client will ask again forever (2026-11-19: one
#: Codex turn spent an hour and forty-two minutes emitting them).
_CODEX_PROGRESS_LOOP_MESSAGES = 2

# Descendant lifecycle calls are allowed to repeat while a child is genuinely
# running, but unchanged snapshots cannot drive an unbounded Codex replay. Five
# identical serial results earn one recovery checkpoint; ten are terminal.
_CODEX_DESCENDANT_TOOL_LOOP_THRESHOLD = 5
_CODEX_DESCENDANT_TOOL_LOOP_EXHAUSTED_THRESHOLD = 10


def descendant_tool_loop_exhausted(request_kwargs: Optional[dict]) -> bool:
    if not isinstance(request_kwargs, dict) or not _is_codex_responses_request(request_kwargs):
        return False
    evidence = _responses_request_module._codex_replay_tool_loop_evidence(
        request_kwargs,
        detect_alternating=False,
    )
    return (
        evidence.tail_tool
        in (_responses_request_module._CODEX_DESCENDANT_LIFECYCLE_TOOLS | {"list_agents"})
        and max(
            evidence.active_repeated_pairs,
            evidence.active_lifecycle_repeated_pairs,
        ) >= _CODEX_DESCENDANT_TOOL_LOOP_EXHAUSTED_THRESHOLD
    )

_INTERRUPTED_DESCENDANT_RECOVERY_MESSAGE = (
    "A previously running child agent was interrupted when this Codex session "
    "stopped. Resume the existing child with collaboration.followup_task using "
    "its exact agent path and ask it to continue its original assignment. "
    "Then call list_agents again and collect the child's result before answering. "
    "Do not create a duplicate child with spawn_agent."
)


def _with_interrupted_descendant_recovery(
    request_kwargs: dict,
) -> Optional[dict]:
    items = request_kwargs.get("input")
    if not isinstance(items, list):
        return None
    if any(
        isinstance(item, dict)
        and str(item.get("role") or "").casefold() == "developer"
        and _responses_request_module._codex_message_text(item)
        == _INTERRUPTED_DESCENDANT_RECOVERY_MESSAGE
        for item in items
    ):
        return None
    modified = request_kwargs.copy()
    modified["input"] = [
        *items,
        {
            "type": "message",
            "role": "developer",
            "content": [
                {
                    "type": "input_text",
                    "text": _INTERRUPTED_DESCENDANT_RECOVERY_MESSAGE,
                }
            ],
        },
    ]
    return modified

# Chat/Antigravity carries the same tool transcript as Responses, but under
# ``messages[].tool_calls`` / ``role=tool``.  Keep the recovery threshold and
# the explicit patch-context cues in this module so both wires share one loop
# contract instead of letting the Chat bridge replay a broken edit forever.
_CHAT_TOOL_LOOP_FAILURE_MARKERS = (
    "no edits were applied",
    "target content not found",
    "target content does not match",
    "context mismatch",
    "patch failed",
    "does not apply",
    "failed to find",
    "could not find",
)

# LiteLLM can rebuild a Chat request between deployment attempts and drop the
# injected system message while preserving its internal metadata.  Keep the
# recovery decision request-scoped so a sibling route cannot inject the same
# checkpoint again and again.
_CHAT_TOOL_LOOP_RECOVERY_METADATA_KEY = "codex_chat_tool_loop_recovery"
_CHAT_TOOL_LOOP_RECOVERY_REQUEST_ID: ContextVar[Optional[str]] = ContextVar(
    "young_router_chat_tool_loop_recovery_request_id",
    default=None,
)
_CHAT_TOOL_LOOP_RECOVERY_REQUESTS: dict[str, float] = {}
_CHAT_TOOL_LOOP_RECOVERY_REQUESTS_LOCK = threading.Lock()
_CHAT_TOOL_LOOP_RECOVERY_REQUEST_TTL_SECONDS = 4 * 60 * 60

#: The CUA browser service closes an activity with this standalone assistant
#: commentary.  It is not the turn's answer; Codex only records it as a final
#: answer when the route sends it in that phase (live 2026-12-07: a long
#: research turn ended with only this marker).  The router keeps it in the
#: commentary phase and asks the model for the real answer instead.
BROWSER_COMPLETE_CONTINUATION = (
    "The browser activity is complete. Continue the original request and "
    "provide the final answer to the user."
)
_BROWSER_COMPLETE_MARKER = re.compile(
    r"^\s*::browser-complete\{.*\}\s*$",
    re.DOTALL,
)


def is_browser_complete_marker(text: Any) -> bool:
    """Whether ``text`` is only the CUA activity-completion marker."""

    return bool(isinstance(text, str) and _BROWSER_COMPLETE_MARKER.match(text))


def browser_complete_continuation_item(item_id: str) -> dict[str, Any]:
    """A commentary message that asks for the answer the marker displaced."""

    return {
        "id": item_id,
        "type": "message",
        "status": "completed",
        "role": "assistant",
        "phase": "commentary",
        "content": [{
            "type": "output_text",
            "text": BROWSER_COMPLETE_CONTINUATION,
            "annotations": [],
        }],
    }


def _request_message_text(item: Any) -> str:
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
        text = part.get("text") or part.get("input_text") or part.get("output_text")
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


def trailing_browser_complete_markers(request_kwargs: dict) -> int:
    """How many marker-only assistant messages the replay already holds.

    One continuation is allowed.  A second marker means the model answered
    the continuation with the control marker again; another sample would
    repeat the same turn forever, so the caller must not continue it.
    """

    if not isinstance(request_kwargs, dict):
        return 0
    items = request_kwargs.get("input")
    if not isinstance(items, list):
        return 0
    count = 0
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message" and str(item.get("role") or "").lower() == "assistant":
            if is_browser_complete_marker(_request_message_text(item)):
                count += 1
                continue
            if _request_message_text(item).strip():
                break
            continue
        if item.get("type") in {
            "function_call", "custom_tool_call", "computer_call", "tool_search_call",
        }:
            break
    return count


# A call whose arguments name a tool the request never declared is answered
# with this code so the turn ends as a stated protocol fact.
UNDECLARED_TOOL_CODE = "young_router_undeclared_tool"


def _is_codex_responses_request(request_kwargs: Optional[dict]) -> bool:
    """Whether this request is a Codex client's Responses turn."""

    if not _responses_request_module._request_has_responses_shape(request_kwargs):
        return False
    if _responses_request_module._request_is_codex_compaction(request_kwargs):
        return False
    return _responses_request_module._request_has_codex_client_evidence(request_kwargs)


def declared_tool_names(request_kwargs: Optional[dict]) -> set[str]:
    """The complete tool surface this request declares, namespaces included."""

    return _responses_request_module._codex_declared_tool_names(request_kwargs)


def declares_tool_search(request_kwargs: Optional[dict]) -> bool:
    """Whether this request declares the client's deferred tool search."""

    return _responses_request_module._codex_declares_tool_search(request_kwargs)


def is_undeclared_tool_call(request_kwargs: Optional[dict], tool_name: Any) -> bool:
    """Whether a returned call names a tool this request never declared.

    The declared set is the contract; a name outside it cannot be executed by
    the client, so the call is a protocol error rather than a capability gap.
    """

    if not isinstance(tool_name, str) or not tool_name.strip():
        return False
    if not _is_codex_responses_request(request_kwargs):
        return False
    declared = declared_tool_names(request_kwargs)
    if not declared:
        return False
    return tool_name.strip() not in declared


def with_tool_registry_contract(
    request_kwargs: dict,
) -> Optional[dict]:
    """State the declared tool surface without writing prose into ``instructions``.

    The registry is already carried by the request's ``additional_tools``
    items, which the client sends and the model reads.  Nothing has to be
    appended to make the set knowable; the enforcement lives in
    :func:`is_undeclared_tool_call` and the response-side answer below.
    """

    del request_kwargs
    return None


def _request_targets_official_deepseek(request_kwargs: dict) -> bool:
    params = request_kwargs.get("litellm_params")
    api_base = params.get("api_base") if isinstance(params, dict) else None
    if not isinstance(api_base, str):
        api_base = _responses_request_module._request_api_base(request_kwargs)
    if api_base:
        return _responses_request_module._api_base_host(api_base) == "api.deepseek.com"
    params = params if isinstance(params, dict) else {}
    model = params.get("model") or request_kwargs.get("model")
    provider = params.get("custom_llm_provider") or request_kwargs.get("custom_llm_provider")
    if not (provider == "deepseek" or isinstance(model, str) and model.startswith("deepseek/")):
        return False
    configured_base = (
        getattr(sys.modules.get("litellm"), "api_base", None)
        or os.getenv("DEEPSEEK_API_BASE", "")
    )
    if configured_base:
        return _responses_request_module._api_base_host(configured_base) == "api.deepseek.com"
    return True


def _tool_choice_upstream_surface(request_kwargs: dict, call_type: Any = None) -> str:
    surface = _routing_module._request_current_upstream_surface(request_kwargs)
    if surface == _UPSTREAM_URL_SURFACE_ANTHROPIC:
        return surface
    if request_kwargs.get("use_chat_completions_api") is True:
        return _UPSTREAM_URL_SURFACE_OPENAI_CHAT
    if surface:
        return surface
    if call_type is not None:
        request_kwargs = {
            **request_kwargs,
            "call_type": getattr(call_type, "value", call_type),
        }
    return _routing_module._request_client_surface(request_kwargs)


def _deepseek_thinking_rejects_forced_choice(request_kwargs: dict) -> bool:
    """Whether the selected official DeepSeek wire rejects a forced choice."""

    if not _request_targets_official_deepseek(request_kwargs):
        return False
    params = request_kwargs.get("litellm_params")
    for container in (request_kwargs.get("extra_body"), request_kwargs, params):
        if not isinstance(container, dict):
            continue
        thinking = container.get("thinking")
        if isinstance(thinking, dict):
            if thinking.get("type") == "enabled":
                return True
            if thinking.get("type") == "disabled":
                return False
    # Chat uses the native thinking switch. A Responses effort of none only
    # disables thinking when the selected call is actually sent as Responses.
    if _tool_choice_upstream_surface(request_kwargs) == _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES:
        reasoning = request_kwargs.get("reasoning")
        if isinstance(reasoning, dict) and reasoning.get("effort") == "none":
            return False
    return True


def _deepseek_forced_tool_choice(request_kwargs: dict) -> Any:
    # OpenAI's extra body is merged into the provider body last. It can also
    # supply the choice when the client SDK leaves the top-level field empty.
    extra = request_kwargs.get("extra_body")
    params = request_kwargs.get("litellm_params")
    for container in (extra, request_kwargs, params):
        if not isinstance(container, dict) or container.get("tool_choice") is None:
            continue
        choice = container["tool_choice"]
        kind = choice.get("type") if isinstance(choice, dict) else choice
        if kind in ("required", "any") or (
            kind in ("function", "tool", "custom")
            and _responses_request_module._codex_tool_choice_name(choice)
        ):
            return choice
        break
    return None


def _with_deepseek_thinking_passthrough(request_kwargs: dict, surface: str) -> dict:
    """Keep the native Chat thinking switch through LiteLLM's OpenAI adapter."""

    thinking = request_kwargs.get("thinking")
    if surface != _UPSTREAM_URL_SURFACE_OPENAI_CHAT or not isinstance(thinking, dict):
        return request_kwargs
    extra = request_kwargs.get("extra_body")
    if isinstance(extra, dict) and "thinking" in extra:
        return request_kwargs
    updated = request_kwargs.copy()
    updated["extra_body"] = {**(extra if isinstance(extra, dict) else {}), "thinking": thinking}
    return updated


def _with_deepseek_automatic_tool_choice(request_kwargs: dict, surface: str) -> dict:
    """Adapt a forced choice without altering the request's thinking settings."""

    _forget_descendant_wire_choice(request_kwargs)
    updated = request_kwargs.copy()
    updated["tool_choice"] = (
        {"type": "auto"} if surface == _UPSTREAM_URL_SURFACE_ANTHROPIC else "auto"
    )
    updated.pop("function_call", None)
    for key in ("litellm_params", "extra_body"):
        nested = updated.get(key)
        if isinstance(nested, dict) and ("tool_choice" in nested or "function_call" in nested):
            updated[key] = {
                name: value
                for name, value in nested.items()
                if name not in ("tool_choice", "function_call")
            }
    return _with_deepseek_thinking_passthrough(updated, surface)


def _tool_choice_refusal_endpoint(exception: Exception) -> Optional[SplitResult]:
    # LiteLLM's Responses error wrapper uses an OpenAI base URL as a stub. The
    # original HTTP failure can still carry the endpoint in the exception chain.
    seen = set()
    error = exception
    while isinstance(error, Exception) and id(error) not in seen:
        seen.add(id(error))
        request = getattr(error, "request", None)
        url = getattr(request, "url", None)
        if url is not None and getattr(request, "method", None) == "POST":
            endpoint = urlsplit(str(url))
            stub = (endpoint.hostname, endpoint.path.rstrip("/"))
            if stub not in {("api.openai.com", "/v1"), ("docs.litellm.ai", "/docs")}:
                return endpoint
        error = error.__cause__ or error.__context__
    return None


def _deepseek_tool_choice_retry_kwargs(
    exception: Exception, request_kwargs: dict, call_type: Any
) -> Optional[dict]:
    if not _routing_module._is_thinking_tool_choice_unsupported_error(exception):
        return None
    if _deepseek_forced_tool_choice(request_kwargs) is None:
        return None

    endpoint = _tool_choice_refusal_endpoint(exception)
    if endpoint and endpoint.hostname != "api.deepseek.com":
        return None
    if endpoint is None and not _request_targets_official_deepseek(request_kwargs):
        return None

    expected_surface = _tool_choice_upstream_surface(request_kwargs, call_type)
    surface = expected_surface
    path = endpoint.path.rstrip("/") if endpoint else ""
    if path.endswith("/responses"):
        surface = _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES
    elif path.endswith("/chat/completions"):
        surface = _UPSTREAM_URL_SURFACE_OPENAI_CHAT
    elif path.endswith("/messages"):
        surface = _UPSTREAM_URL_SURFACE_ANTHROPIC
    updated = _with_deepseek_automatic_tool_choice(request_kwargs, surface)
    if surface and surface != expected_surface:
        updated[_CURRENT_UPSTREAM_URL_SURFACE_KEY] = surface
    return updated


async def _call_with_tool_choice_compat(
    call: Any, request_kwargs: dict, call_type: Any = None, *, prepare_retry: Any = None
) -> Any:
    """Repair a rejected combination before any upstream response is delivered."""

    if _request_targets_official_deepseek(request_kwargs):
        request_kwargs = _with_deepseek_thinking_passthrough(
            request_kwargs, _tool_choice_upstream_surface(request_kwargs, call_type)
        )
    if (
        _deepseek_forced_tool_choice(request_kwargs) is not None
        and _deepseek_thinking_rejects_forced_choice(request_kwargs)
    ):
        request_kwargs = _with_deepseek_automatic_tool_choice(
            request_kwargs, _tool_choice_upstream_surface(request_kwargs, call_type)
        )
        from . import trace as _trace_module

        _trace_module._request_route_trace(
            "deepseek_forced_tool_choice_adapted", request_kwargs, automatic=True
        )

    try:
        return await call(**request_kwargs)
    except Exception as exc:
        failed_request = prepare_retry(request_kwargs) if prepare_retry is not None else request_kwargs
        if failed_request is None:
            raise
        retry = _deepseek_tool_choice_retry_kwargs(exc, failed_request, call_type)
        retry_event = "deepseek_forced_tool_choice_repaired"
        if retry is None and call_type == "acompletion":
            from .responses_execution import _forced_tool_choice_auto_retry_kwargs

            retry = _forced_tool_choice_auto_retry_kwargs(
                exc, failed_request, request_kwargs
            )
            retry_event = "forced_tool_choice_auto_retry_start"
        if retry is None:
            raise
        from . import trace as _trace_module

        _trace_module._request_route_trace(
            retry_event, retry, automatic=True, include_route_identity=True
        )
        return await call(**retry)


def _injected_wire_choice_name(choice: Any) -> Optional[str]:
    if isinstance(choice, str):
        value = choice.strip()
        if value.casefold() in {"required", "any"}:
            return "required"
        return value or None
    name = _responses_request_module._codex_tool_choice_name(choice)
    return name.strip() if isinstance(name, str) and name.strip() else None


def _with_injected_tool_choice(request_kwargs: dict, choice: Any) -> dict:
    """Remember the caller's choice when a Codex contract replaces it."""

    modified = request_kwargs.copy()
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    metadata = metadata.copy()
    previous = metadata.get(_INJECTED_TOOL_CHOICE_KEY)
    if not isinstance(previous, dict):
        metadata[_INJECTED_TOOL_CHOICE_KEY] = {
            "present": "tool_choice" in request_kwargs,
            "original": request_kwargs.get("tool_choice"),
            "injected": choice,
        }
    else:
        metadata[_INJECTED_TOOL_CHOICE_KEY] = {**previous, "injected": choice}
    modified["litellm_metadata"] = metadata
    modified["tool_choice"] = choice
    litellm_params = request_kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        modified["litellm_params"] = {**litellm_params, "tool_choice": choice}
    remembered_choice = _injected_wire_choice_name(choice)
    if remembered_choice is not None:
        _remember_descendant_wire_choice(request_kwargs, remembered_choice)
    return modified


def _has_injected_tool_choice(request_kwargs: dict) -> bool:
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    injected = metadata.get(_INJECTED_TOOL_CHOICE_KEY)
    if not isinstance(injected, dict) or injected.get("original") not in (None, "auto"):
        return False
    current = request_kwargs.get("tool_choice")
    original_injection = injected.get("injected")
    current_name = _responses_request_module._codex_tool_choice_name(current)
    injected_name = _responses_request_module._codex_tool_choice_name(original_injection)
    return current == original_injection or bool(
        current_name and current_name == injected_name
    )


def _restore_unsupported_injected_tool_choice(request_kwargs: dict) -> Optional[dict]:
    """Undo an earlier contract injection after selecting an incompatible wire."""

    if not _deepseek_thinking_rejects_forced_choice(request_kwargs):
        return None
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    if not _has_injected_tool_choice(request_kwargs):
        return None
    injected = metadata[_INJECTED_TOOL_CHOICE_KEY]
    modified = request_kwargs.copy()
    if injected.get("present"):
        modified["tool_choice"] = injected.get("original")
    else:
        modified.pop("tool_choice", None)
    metadata = metadata.copy()
    metadata.pop(_INJECTED_TOOL_CHOICE_KEY, None)
    modified["litellm_metadata"] = metadata
    return modified


def with_descendant_cleanup_barrier(
    request_kwargs: dict,
) -> Optional[dict]:
    """Hold a root turn open with ``tool_choice`` while its tree is unresolved.

    The barrier itself is the metadata state machine
    (``_codex_descendant_cleanup_runtime_state``): it answers whether this root
    still owes an account of its descendants.  When it does, the one
    enforceable half is the named ``tool_choice`` that makes the next response
    a call; the rule text was never what stopped a model from finishing early.
    """

    if not _routing_module._env_bool(_CODEX_DESCENDANT_CLEANUP_ENV, True):
        return None
    if not _is_codex_responses_request(request_kwargs):
        return None

    runtime_state = _responses_request_module._codex_descendant_cleanup_runtime_state(request_kwargs)
    if runtime_state is None:
        # This attempt does not owe a call. A previous pass of the same
        # request id may have remembered one before the body was shortened.
        _forget_descendant_wire_choice(request_kwargs)
        return None

    modified_kwargs = request_kwargs.copy()
    changed = False

    metadata = (
        _request_context_module._request_metadata_dict(
            request_kwargs,
            "litellm_metadata",
        )
        or {}
    )
    state_metadata = {"state": runtime_state, "tool_call_required": True}
    if metadata.get(_metadata_key()) != state_metadata:
        next_metadata = metadata.copy()
        next_metadata[_metadata_key()] = state_metadata
        modified_kwargs["litellm_metadata"] = next_metadata
        changed = True

    if runtime_state == "interrupted_descendants":
        recovered = _with_interrupted_descendant_recovery(modified_kwargs)
        if recovered is not None:
            modified_kwargs = recovered
            changed = True

    # A protocol fallback reaches this step again after the surface adapter
    # deliberately relaxed a named choice the upstream rejected, so the barrier
    # keeps its state but does not re-inject the refused choice.
    wire_refused = (
        _routing_module._protocol_fallback_relax_tool_choice(request_kwargs)
        or _deepseek_thinking_rejects_forced_choice(request_kwargs)
    )
    if (
        not wire_refused
        and request_kwargs.get("tool_choice") in (None, "auto")
    ):
        # Snapshot recovery has one valid action; a generic ``required`` lets
        # the model pick an unrelated tool and repeat the same turn.
        required_tool_choice: Any = "required"
        remembered_choice = "required"
        if runtime_state in {"snapshot_missing", "snapshot_invalidated"}:
            required_tool_choice = {"type": "function", "name": "list_agents"}
            remembered_choice = "list_agents"
        elif runtime_state == "interrupted_descendants":
            required_tool_choice = {"type": "function", "name": "followup_task"}
            remembered_choice = "followup_task"
        elif runtime_state == "awaiting_descendant_result":
            if "wait_agent" in _responses_request_module._codex_declared_tool_names(
                request_kwargs
            ):
                required_tool_choice = {"type": "function", "name": "wait_agent"}
                remembered_choice = "wait_agent"
        if request_kwargs.get("tool_choice") != required_tool_choice:
            modified_kwargs = _with_injected_tool_choice(modified_kwargs, required_tool_choice)
            changed = True
        # The returned copy is what the upstream sees. The response stream is
        # handed the client body, which still says ``auto`` (live 2026-12-22:
        # root spawned three children, printed ``list_agents`` as text, and
        # the turn ended because the stream could not see this injection).
        _remember_descendant_wire_choice(request_kwargs, remembered_choice)
    elif wire_refused:
        _forget_descendant_wire_choice(request_kwargs)

    return modified_kwargs if changed else None


def required_tool_call_choice(request_kwargs: dict) -> Optional[str]:
    """The descendant call this root still owes, or ``None``.

    Only the descendant lifecycle state is a fact about the turn: a root with an
    unresolved tree cannot finish, so a tool-free message is never its answer.
    The progress-only tail is evidence of a loop rather than proof that the
    task is unfinished, so it is not enforced here.

    Missing or stale snapshots require ``list_agents``; an interrupted child
    requires ``followup_task``; an active tree accepts any call. The caller's
    own forced choice is not part of this contract and is never reported here.
    """

    if not _is_codex_responses_request(request_kwargs):
        return None
    # The client's own choice is not the router's to override.  A named call
    # other than the snapshot recovery, or an explicit ``none``, means the
    # client asked this turn not to call that tool; a text answer is then its
    # own decision, not a lost required call.
    request_choice = request_kwargs.get("tool_choice")
    if isinstance(request_choice, str):
        if request_choice.strip().casefold() not in {"", "auto", "required"}:
            return None
    elif isinstance(request_choice, dict):
        request_choice_type = str(request_choice.get("type") or "").strip().casefold()
        if request_choice_type == "none":
            return None
        request_choice_name = _responses_request_module._codex_tool_choice_name(
            request_choice
        )
        if request_choice_name and request_choice_name not in {
            "list_agents", "followup_task", "wait_agent"
        }:
            return None
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    descendant = metadata.get(_metadata_key())
    if isinstance(descendant, dict) and descendant.get("tool_call_required") is True:
        state = descendant.get("state")
    else:
        # A Responses tool adapter or a stream fallback can rebuild the request
        # that reaches the deployment, leaving the outer request without the
        # metadata the pre-call step wrote.  The replay still states the same
        # lifecycle fact, so read the state from it instead of letting the
        # answer end the turn.
        state = _responses_request_module._codex_descendant_cleanup_runtime_state(
            request_kwargs
        )
    if state is None:
        # A request-side progress barrier may have been written onto a
        # deployment copy while the stream still holds the client's body.
        # The attempt-level carrier is authoritative for this response.
        remembered_choice = _remembered_descendant_wire_choice(request_kwargs)
        if remembered_choice in {"required", "list_agents", "followup_task", "wait_agent"}:
            return remembered_choice
        return None
    if state in {"snapshot_missing", "snapshot_invalidated"}:
        return "list_agents"
    if state == "interrupted_descendants":
        return "followup_task"
    if state == "awaiting_descendant_result":
        if "wait_agent" in _responses_request_module._codex_declared_tool_names(
            request_kwargs
        ):
            return "wait_agent"
        return "required"
    return "required"


def required_tool_call_choice_on_wire(request_kwargs: dict) -> Optional[str]:
    """The call this request actually asks for, or ``None`` when it asks none.

    :func:`required_tool_call_choice` states what the descendant lifecycle
    still owes; this states whether *this* request carries that demand.  The
    two are not the same fact: official DeepSeek thinking refuses named and
    required choices, and a protocol fallback deliberately relaxes one after
    that refusal, so both leave the lifecycle metadata in place while the
    request on the wire says ``auto``.  Reading that state as an ignored
    required call converted a completed answer into ``invalid_prompt`` (live
    2026-12-04: the root interrupted its last child, answered in text, and the
    router failed the turn over a call it never asked for).

    The deployment hook writes the injected choice onto a copy the stream
    never sees, so an ``auto`` on the client body is not proof the wire asked
    for nothing.  A choice remembered for this request id is the copy's
    choice; forgetting it is how a refused wire stays ``auto``.
    """

    if not isinstance(request_kwargs, dict):
        return None
    # The Chat bridge and the surface adapter move the choice between the
    # top-level field and the provider body, so read the same containers the
    # DeepSeek forced-choice helper reads, in the same precedence order.
    for container in (
        request_kwargs,
        request_kwargs.get("extra_body"),
        request_kwargs.get("litellm_params"),
    ):
        if not isinstance(container, dict) or container.get("tool_choice") is None:
            continue
        choice = container.get("tool_choice")
        if isinstance(choice, str):
            value = choice.strip()
            kind = value.casefold()
            if kind in {"", "auto", "none"}:
                return _remembered_descendant_wire_choice(request_kwargs)
            if kind in {"required", "any"}:
                return "required"
            return value
        if isinstance(choice, dict):
            kind = str(choice.get("type") or "").strip().casefold()
            if kind in {"auto", "none"}:
                return _remembered_descendant_wire_choice(request_kwargs)
            if kind in {"required", "any"}:
                return "required"
            name = _responses_request_module._codex_tool_choice_name(choice)
            if isinstance(name, str) and name.strip():
                return name.strip()
        return _remembered_descendant_wire_choice(request_kwargs)
    return _remembered_descendant_wire_choice(request_kwargs)


def required_tool_call_trailing_progress(request_kwargs: dict) -> int:
    """How many tool-free assistant responses this turn already replayed.

    Codex keeps the model's commentary message in history but not a
    terminal-only continuation, so this tail is the number of ignored samples
    that led to the current response.  It is what bounds the router's own
    continuations.
    """

    return _responses_request_module._codex_replay_trailing_progress_messages(
        request_kwargs
    )


# The string ``reasoning`` spelling and the block's ``effort`` name the same
# ladder, so one set decides for both whether thinking was asked for: a split
# here flips the progress barrier with the spelling alone.
_THINKING_OFF_VALUES = frozenset({"", "none", "off", "null", "false", "minimal"})


def _request_thinks(request_kwargs: dict) -> bool:
    """Whether this turn asks the model to think before it answers.

    Any ``reasoning`` block with an effort or a summary is that request; an
    explicit off value is not.
    """

    reasoning = request_kwargs.get("reasoning")
    if isinstance(reasoning, str):
        return reasoning.strip().casefold() not in _THINKING_OFF_VALUES
    if isinstance(reasoning, dict):
        effort = reasoning.get("effort")
        if isinstance(effort, str) and effort.strip().casefold() not in _THINKING_OFF_VALUES:
            return True
        summary = reasoning.get("summary")
        if isinstance(summary, str) and summary.strip().casefold() not in _THINKING_OFF_VALUES:
            return True
        return False
    summary = request_kwargs.get("model_reasoning_summary")
    if isinstance(summary, str):
        return summary.strip().casefold() not in _THINKING_OFF_VALUES
    return False


def _progress_loop_checkpoint_present(request_kwargs: dict) -> bool:
    """Whether this user turn already carries the progress-loop checkpoint."""

    input_value = request_kwargs.get("input")
    if not isinstance(input_value, list):
        return False
    latest_user = -1
    for index, item in enumerate(input_value):
        if isinstance(item, dict) and str(item.get("role") or "").lower() == "user":
            latest_user = index
    for item in input_value[latest_user + 1 :]:
        if (
            isinstance(item, dict)
            and str(item.get("role") or "").lower() == "developer"
            and _responses_request_module._codex_message_text(item)
            == _PROGRESS_LOOP_RECOVERY_MESSAGE
        ):
            return True
    return False


def progress_loop_checkpoint_present(request_kwargs: dict) -> bool:
    """Whether this replay already carries the progress-loop checkpoint."""

    return _progress_loop_checkpoint_present(request_kwargs)


def _with_progress_loop_checkpoint(request_kwargs: dict) -> Optional[dict]:
    """Append one developer checkpoint to the current Codex replay."""

    if _progress_loop_checkpoint_present(request_kwargs):
        return None
    input_value = request_kwargs.get("input")
    if not isinstance(input_value, list):
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["input"] = [
        *input_value,
        {
            "type": "message",
            "role": "developer",
            "content": [
                {"type": "input_text", "text": _PROGRESS_LOOP_RECOVERY_MESSAGE}
            ],
        },
    ]
    return modified_kwargs


def _codex_textual_lifecycle_call(
    request_kwargs: dict,
) -> Optional[tuple[str, dict[str, Any]]]:
    """Read one exact one-entry lifecycle transcript from the assistant tail.

    Some fallback models print a one-entry ``[{name, parameters}]`` object
    instead of emitting a Responses tool item. Request-side callers use only
    its declared lifecycle name to ask the provider for a fresh structured
    call. The response side may repair one exact call under its active barrier.
    Multi-entry transcripts are excluded so a printed history cannot be
    promoted.
    """

    items = request_kwargs.get("input")
    if not isinstance(items, list):
        return None
    allowed = {
        "list_agents", "followup_task", "wait_agent", "interrupt_agent",
        "spawn_agent",
    }
    declared = _responses_request_module._codex_declared_tool_names(request_kwargs)
    if not allowed.intersection(declared):
        return None
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        if str(item.get("role") or "").casefold() != "assistant":
            break
        text = _responses_request_module._codex_message_text(item).strip()
        if not text:
            continue
        if text.startswith("```") and text.endswith("```"):
            lines = text.splitlines()
            if len(lines) >= 3:
                text = "\n".join(lines[1:-1]).strip()
        if len(text) > 2048:
            return None
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return None
        entries = parsed if isinstance(parsed, list) else [parsed]
        if len(entries) != 1 or not isinstance(entries[0], dict):
            return None
        entry = entries[0]
        name = entry.get("name")
        if (
            not isinstance(name, str)
            or name not in allowed
            or name not in declared
            or not isinstance(entry.get("parameters"), dict)
        ):
            return None
        return name, entry["parameters"]
    return None


def _codex_textual_lifecycle_tool_choice(request_kwargs: dict) -> Optional[str]:
    parsed = _codex_textual_lifecycle_call(request_kwargs)
    return parsed[0] if parsed is not None else None


def with_progress_message_contract(
    request_kwargs: dict,
) -> Optional[dict]:
    """Hold a turn open that a previous tool-free response would have ended.

    A progress message only ends the turn because the client records it as the
    turn's outcome.  Where the replay already proves that happened,
    ``tool_choice`` is the half that still holds: it makes the next response a
    call, which is a continuation by the client's own protocol.

    The official DeepSeek thinking API accepts automatic choice but rejects
    required or named choices. On that route the model chooses whether to call
    a tool, so this request-side barrier cannot enforce a call; a repeated
    progress tail still receives a developer checkpoint that survives the
    automatic-choice retry.
    """

    if not _routing_module._env_bool(_CODEX_COMMENTARY_DISCIPLINE_ENV, True):
        return None
    if not _is_codex_responses_request(request_kwargs):
        return None
    # A request that declares no tool cannot make a call instead of talking.
    if not _responses_request_module._codex_declared_tool_names(request_kwargs):
        return None
    trailing_progress = (
        _responses_request_module._codex_replay_trailing_progress_messages(
            request_kwargs
        )
    )
    if trailing_progress < 1:
        return None
    if (
        request_kwargs.get("tool_choice") not in (None, "auto")
        and not _has_injected_tool_choice(request_kwargs)
    ):
        return None
    thinking = _request_thinks(request_kwargs)
    if thinking and trailing_progress < _CODEX_PROGRESS_LOOP_MESSAGES:
        return None

    protocol_fallback_relaxed = _routing_module._protocol_fallback_relax_tool_choice(
        request_kwargs
    )
    forced_choice_unsupported = _deepseek_thinking_rejects_forced_choice(
        request_kwargs
    )
    if forced_choice_unsupported and not thinking and not protocol_fallback_relaxed:
        # Preserve the existing DeepSeek non-thinking behavior: the endpoint's
        # capability probe says a forced choice is unavailable, but this
        # request has not yet shown the repeated-tail failure that warrants a
        # checkpoint.
        return None
    textual_choice = _codex_textual_lifecycle_tool_choice(request_kwargs)
    lifecycle_choice = required_tool_call_choice(request_kwargs)
    checkpointed_kwargs = request_kwargs
    if trailing_progress >= _CODEX_PROGRESS_LOOP_MESSAGES:
        checkpoint = _with_progress_loop_checkpoint(request_kwargs)
        if checkpoint is not None:
            checkpointed_kwargs = checkpoint
        if protocol_fallback_relaxed or forced_choice_unsupported:
            if checkpoint is None:
                return None
            from . import trace as _trace_module

            _trace_module._request_route_trace(
                "codex_progress_loop_recovery",
                request_kwargs,
                trailing_progress_messages=trailing_progress,
                thinking=thinking,
                forced_tool_choice="auto",
            )
            return checkpoint
    elif protocol_fallback_relaxed or forced_choice_unsupported:
        return None

    effective_choice = (
        textual_choice
        if textual_choice is not None and lifecycle_choice in (None, "required")
        else lifecycle_choice
    )
    forced_choice: Any = (
        {"type": "function", "name": effective_choice}
        if effective_choice not in (None, "required")
        else "required"
    )
    # LiteLLM's fallback Responses adapter can retain the original request
    # object for its provider payload even after accepting this returned copy.
    # Mirror only this progress barrier's internal wire choice so the named
    # call reaches the provider and the response hook sees the same attempt.
    modified_kwargs = _with_injected_tool_choice(checkpointed_kwargs, forced_choice)
    request_kwargs["tool_choice"] = forced_choice
    if isinstance(modified_kwargs.get("litellm_metadata"), dict):
        request_kwargs["litellm_metadata"] = modified_kwargs["litellm_metadata"]
    for carrier in (request_kwargs, modified_kwargs):
        extra_body = carrier.get("extra_body")
        extra_body = extra_body.copy() if isinstance(extra_body, dict) else {}
        extra_body["tool_choice"] = forced_choice
        carrier["extra_body"] = extra_body
        litellm_params = carrier.get("litellm_params")
        if isinstance(litellm_params, dict):
            litellm_params = litellm_params.copy()
            litellm_params["tool_choice"] = forced_choice
            carrier["litellm_params"] = litellm_params
    # The request summary is taken before the deployment pre-call hook runs, so
    # a metadata flag written here would never appear in a trace.  The event is
    # what makes an injected ``required`` tell itself apart from a client's own
    # choice later.  Imported here because ``trace`` imports the callers of
    # this module at import time.
    from . import trace as _trace_module

    _trace_module._request_route_trace(
        "codex_progress_barrier",
        request_kwargs,
        trailing_progress_messages=trailing_progress,
        thinking=thinking,
        forced_tool_choice=effective_choice or "required",
    )
    return modified_kwargs


def _alternating_tool_loop_hint_enabled() -> bool:
    return _routing_module._env_bool(
        ALTERNATING_TOOL_LOOP_HINT_KEY,
        ALTERNATING_TOOL_LOOP_HINT_DEFAULT == "1",
    )


def _handoff_continuation_checkpoint_present(request_kwargs: dict) -> bool:
    input_value = request_kwargs.get("input")
    if not isinstance(input_value, list):
        return False
    latest_user = -1
    for index, item in enumerate(input_value):
        if isinstance(item, dict) and str(item.get("role") or "").lower() == "user":
            latest_user = index
    for item in input_value[latest_user + 1 :]:
        if (
            isinstance(item, dict)
            and str(item.get("role") or "").lower() == "developer"
            and _responses_request_module._codex_message_text(item)
            == _edit_replay.HANDOFF_CONTINUATION_MESSAGE
        ):
            return True
    return False


def with_handoff_summary_contract(request_kwargs: dict) -> Optional[dict]:
    """Tell a continued turn to resume after a context handoff summary.

    A model can answer a long tool-driven Codex turn with the numbered handoff
    it would write for another model instead of the user's result.  The
    response side keeps that message as commentary and leaves the turn open;
    this checkpoint gives the next sample the explicit instruction to continue
    the original task, and only for a request that still carries the handoff
    summary in its current assistant tail.
    """

    if not _is_codex_responses_request(request_kwargs):
        return None
    if _handoff_module.latest_user_is_goal_context(request_kwargs):
        return None
    if not _responses_request_module._codex_declared_tool_names(request_kwargs):
        return None
    if _handoff_continuation_checkpoint_present(request_kwargs):
        return None
    input_value = request_kwargs.get("input")
    if not isinstance(input_value, list) or not input_value:
        return None
    trailing = _handoff_module.handoff_summary_tail_count(request_kwargs)
    if trailing < 1:
        return None
    note = {
        "type": "message",
        "role": "developer",
        "content": [
            {
                "type": "input_text",
                "text": _edit_replay.HANDOFF_CONTINUATION_MESSAGE,
            }
        ],
    }
    from . import trace as _trace_module

    _trace_module._request_route_trace(
        "codex_handoff_summary_checkpoint",
        request_kwargs,
        trailing_handoff_summaries=trailing,
    )
    return {**request_kwargs, "input": [*input_value, note]}


def with_repeated_tool_loop_contract(request_kwargs: dict) -> Optional[dict]:
    """Steer a stuck sample, without deciding that the user's task is over."""

    messages = request_kwargs.get("messages")
    if "input" not in request_kwargs and isinstance(messages, list) and messages:
        return _with_chat_repeated_tool_loop_contract(request_kwargs, messages)

    items = request_kwargs.get("input")
    if not isinstance(items, list) or not items:
        return None
    codex_client = _is_codex_responses_request(request_kwargs)
    detect_alternating = _alternating_tool_loop_hint_enabled()
    if not codex_client and (
        not detect_alternating
        or _responses_request_module._request_is_codex_compaction(request_kwargs)
    ):
        return None
    # A caller's explicit choice still wins. The only exception is a choice
    # injected by the descendant barrier when the repeated tail is itself a
    # lifecycle call; that narrow case needs the dedicated loop guard below.
    injected_choice = any(
        _has_injected_tool_choice(fields)
        for fields in (
            request_kwargs,
            request_kwargs.get("extra_body"),
            request_kwargs.get("litellm_params"),
        )
        if isinstance(fields, dict)
    )
    explicit_choice = any(
        isinstance(fields, dict)
        and fields.get("tool_choice") not in (None, "auto")
        for fields in (
            request_kwargs,
            request_kwargs.get("extra_body"),
            request_kwargs.get("litellm_params"),
        )
    )
    evidence = _responses_request_module._codex_replay_tool_loop_evidence(
        request_kwargs, detect_alternating=detect_alternating,
    )
    lifecycle_tools = _responses_request_module._CODEX_DESCENDANT_LIFECYCLE_TOOLS | {
        "list_agents"
    }
    lifecycle_loop = evidence.tail_tool in lifecycle_tools
    if explicit_choice and not (injected_choice and lifecycle_loop):
        return None
    patch_context_failure = codex_client and (
        _responses_request_module._codex_replay_apply_patch_context_failure(request_kwargs)
    )
    from . import trace as _trace_module
    if patch_context_failure:
        reason = "apply_patch_context_failure"
    elif codex_client and lifecycle_loop:
        if max(
            evidence.active_repeated_pairs,
            evidence.active_lifecycle_repeated_pairs,
        ) < _CODEX_DESCENDANT_TOOL_LOOP_THRESHOLD:
            return None
        if max(
            evidence.active_repeated_pairs,
            evidence.active_lifecycle_repeated_pairs,
        ) >= _CODEX_DESCENDANT_TOOL_LOOP_EXHAUSTED_THRESHOLD:
            return None
        reason = "descendant_lifecycle_tool_loop"
    elif codex_client and evidence.confirmed:
        reason = "repeated_tool_loop"
    elif evidence.new_alternating_loop and _responses_request_module._codex_declared_tool_names(request_kwargs):
        reason = "alternating_tool_loop"
    else:
        return None

    _trace_module._request_route_trace(
        "codex_tool_loop_recovery", request_kwargs,
        repeated_tool_pairs=evidence.repeated_pairs, edit_revisits=evidence.edit_revisits,
        recovery_reason=reason,
    )
    note_text = (
        _ALTERNATING_TOOL_LOOP_HINT if reason == "alternating_tool_loop" else _LOOP_RECOVERY_MESSAGE
    )
    note = {
        "type": "message", "role": "developer",
        "content": [{"type": "input_text", "text": note_text}],
    }
    return {**request_kwargs, "input": [*items, note]}


def _chat_replay_as_responses_items(messages: list[Any]) -> list[dict[str, Any]]:
    """Project a Chat tool transcript onto the shared loop evidence shape."""

    projected: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").strip().lower()
        if role in {"user", "system", "developer"}:
            projected.append({"type": "message", "role": role, "content": message.get("content")})
            continue
        if role == "assistant":
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                for offset, call in enumerate(tool_calls):
                    if not isinstance(call, dict):
                        continue
                    function = call.get("function")
                    if not isinstance(function, dict):
                        function = {}
                    call_id = call.get("id") or f"chat-call-{len(projected)}-{offset}"
                    projected.append(
                        {
                            "type": "function_call",
                            "call_id": call_id,
                            "name": function.get("name"),
                            "arguments": function.get("arguments", ""),
                            "status": "completed",
                        }
                    )
            elif isinstance(message.get("content"), str) and message["content"].strip():
                projected.append({"type": "message", "role": "assistant", "content": message["content"]})
            continue
        if role == "tool":
            call_id = message.get("tool_call_id")
            if isinstance(call_id, str) and call_id:
                projected.append(
                    {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": message.get("content", ""),
                        "status": "completed",
                    }
                )
    return projected


def _chat_tool_loop_failure_count(messages: list[Any]) -> int:
    count = 0
    for message in messages:
        if not isinstance(message, dict) or str(message.get("role") or "").lower() != "tool":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict)
            )
        text = str(content or "").casefold()
        if any(marker in text for marker in _CHAT_TOOL_LOOP_FAILURE_MARKERS):
            count += 1
    return count


def _chat_loop_checkpoint_present(messages: list[Any]) -> bool:
    recovery_messages = _edit_replay.LOOP_RECOVERY_MESSAGES
    for message in messages:
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").strip().lower() not in {"system", "developer"}:
            continue
        content = message.get("content")
        if isinstance(content, str) and any(text in content for text in recovery_messages):
            return True
        if isinstance(content, list) and any(
            isinstance(part, dict)
            and any(text in str(part.get("text") or "") for text in recovery_messages)
            for part in content
        ):
            return True
    return False


def _chat_loop_transcript_key(request_kwargs: dict) -> Optional[str]:
    """Hash the Chat body so a rebuilt worker gets the same fallback key."""

    messages = request_kwargs.get("messages")
    if not isinstance(messages, list):
        return None
    session_id = None
    try:
        session_id = _routing_module._trace_session_context(request_kwargs).get("id")
    except Exception:
        session_id = None
    try:
        transcript = json.dumps(
            messages,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    except Exception:
        transcript = repr(messages).encode("utf-8", "replace")
    digest = hashlib.sha256(transcript).hexdigest()
    prefix = f"session:{session_id}:" if session_id else "messages:"
    return f"{prefix}{digest}"


def _chat_loop_recovery_keys(request_kwargs: dict) -> list[str]:
    """Return all aliases a worker may use for this retrying Chat turn.

    Request log ids can be absent or allocated per deployment attempt. Hash the
    exact Chat transcript (and the conversation id when available) so every
    worker derives the same key from the bytes LiteLLM retries.
    """

    if not isinstance(request_kwargs, dict):
        return []
    containers: list[dict] = [request_kwargs]
    for key in ("litellm_params", "litellm_metadata", "metadata"):
        nested = request_kwargs.get(key)
        if isinstance(nested, dict):
            containers.append(nested)
            for inner in ("litellm_metadata", "metadata"):
                deeper = nested.get(inner)
                if isinstance(deeper, dict):
                    containers.append(deeper)

    keys: list[str] = []
    # LiteLLM's trace id names the whole logical request, including retries and
    # hedge workers. Prefer it whenever present so two fresh HTTP requests
    # carrying the same transcript do not share the fallback transcript key.
    for container in containers:
        value = container.get("litellm_trace_id")
        if isinstance(value, str) and value.strip():
            keys.append(f"trace:{value.strip()}")
            break
    transcript_key = _chat_loop_transcript_key(request_kwargs)
    if transcript_key:
        keys.append(transcript_key)
    if not keys:
        fallback = _routing_module._trace_request_id(request_kwargs)
        if fallback:
            keys.append(fallback)
    return list(dict.fromkeys(keys))


def _chat_loop_recovery_marked(request_kwargs: dict) -> bool:
    """Whether this request has already received the Chat recovery checkpoint."""

    if request_kwargs.get(_CHAT_TOOL_LOOP_RECOVERY_METADATA_KEY) is True:
        return True
    if _request_context_module._request_metadata_flag(
        request_kwargs,
        _CHAT_TOOL_LOOP_RECOVERY_METADATA_KEY,
    ):
        return True
    request_ids = _chat_loop_recovery_keys(request_kwargs)
    if request_ids and any(
        request_id == _CHAT_TOOL_LOOP_RECOVERY_REQUEST_ID.get()
        for request_id in request_ids
    ):
        return True
    if not request_ids:
        return False
    now = time.monotonic()
    with _CHAT_TOOL_LOOP_RECOVERY_REQUESTS_LOCK:
        expired = [
            key
            for key, marked_at in _CHAT_TOOL_LOOP_RECOVERY_REQUESTS.items()
            if now - marked_at >= _CHAT_TOOL_LOOP_RECOVERY_REQUEST_TTL_SECONDS
        ]
        for key in expired:
            _CHAT_TOOL_LOOP_RECOVERY_REQUESTS.pop(key, None)
        return any(
            request_id in _CHAT_TOOL_LOOP_RECOVERY_REQUESTS
            for request_id in request_ids
        )


def _chat_loop_recovery_state_path() -> Optional[str]:
    runtime_root = (
        os.getenv("LITELLM_RUNTIME_ROOT", "").strip()
        or os.getenv("YOUNG_ROUTER_HOME", "").strip()
    )
    if not runtime_root:
        return None
    return os.path.join(
        os.path.expanduser(runtime_root),
        ".litellm-runtime",
        "chat-tool-loop-recovery.json",
    )


def _claim_chat_loop_recovery(request_kwargs: dict) -> bool:
    """Claim the one Chat recovery checkpoint across proxy worker processes."""

    request_ids = _chat_loop_recovery_keys(request_kwargs)
    if not request_ids:
        return True
    now = time.time()
    path = _chat_loop_recovery_state_path()
    if path:
        try:
            def update(payload: dict[str, Any]) -> bool:
                entries = payload.get("requests")
                if not isinstance(entries, dict):
                    entries = {}
                for key, marked_at in list(entries.items()):
                    try:
                        stale = now - float(marked_at) >= _CHAT_TOOL_LOOP_RECOVERY_REQUEST_TTL_SECONDS
                    except (TypeError, ValueError):
                        stale = True
                    if stale:
                        entries.pop(key, None)
                already = any(key in entries for key in request_ids)
                if not already:
                    for key in request_ids:
                        entries[key] = now
                payload["requests"] = entries
                return already

            return not bool(_runtime_store_module.update_document(path, update))
        except (OSError, sqlite3.Error, ValueError, TypeError):
            pass

    with _CHAT_TOOL_LOOP_RECOVERY_REQUESTS_LOCK:
        if any(key in _CHAT_TOOL_LOOP_RECOVERY_REQUESTS for key in request_ids):
            return False
        marked_at = time.monotonic()
        for key in request_ids:
            _CHAT_TOOL_LOOP_RECOVERY_REQUESTS[key] = marked_at
    return True


def _with_chat_loop_checkpoint(
    request_kwargs: dict,
    messages: list[Any],
    checkpoint: str = _LOOP_RECOVERY_MESSAGE,
) -> dict:
    """Add one provider-neutral recovery checkpoint to a Chat replay.

    A system message is kept at the front because several OpenAI-compatible
    relays reject a developer/system item appended after tool results.  The
    marker is stable, so a rebuilt request cannot stack the same checkpoint.
    """

    next_messages = [dict(message) if isinstance(message, dict) else message for message in messages]
    for index, message in enumerate(next_messages):
        if not isinstance(message, dict) or str(message.get("role") or "").lower() != "system":
            continue
        content = message.get("content")
        updated = dict(message)
        if isinstance(content, str):
            updated["content"] = f"{checkpoint}\n\n{content}"
        elif isinstance(content, list):
            updated["content"] = [{"type": "text", "text": checkpoint}, *content]
        else:
            updated["content"] = checkpoint
        next_messages[index] = updated
        break
    else:
        next_messages.insert(0, {"role": "system", "content": checkpoint})
    modified_kwargs = {**request_kwargs, "messages": next_messages}
    modified_kwargs[_CHAT_TOOL_LOOP_RECOVERY_METADATA_KEY] = True
    metadata = (
        _request_context_module._request_metadata_dict(
            modified_kwargs,
            "litellm_metadata",
        )
        or {}
    )
    metadata = metadata.copy()
    metadata[_CHAT_TOOL_LOOP_RECOVERY_METADATA_KEY] = True
    modified_kwargs["litellm_metadata"] = metadata
    request_ids = _chat_loop_recovery_keys(request_kwargs)
    request_id = next(iter(request_ids), None)
    if request_id:
        _CHAT_TOOL_LOOP_RECOVERY_REQUEST_ID.set(request_id)
        with _CHAT_TOOL_LOOP_RECOVERY_REQUESTS_LOCK:
            marked_at = time.monotonic()
            for key in request_ids:
                _CHAT_TOOL_LOOP_RECOVERY_REQUESTS[key] = marked_at
            if len(_CHAT_TOOL_LOOP_RECOVERY_REQUESTS) > 1024:
                oldest = min(
                    _CHAT_TOOL_LOOP_RECOVERY_REQUESTS,
                    key=_CHAT_TOOL_LOOP_RECOVERY_REQUESTS.get,
                )
                _CHAT_TOOL_LOOP_RECOVERY_REQUESTS.pop(oldest, None)
    return modified_kwargs


def _with_chat_repeated_tool_loop_contract(
    request_kwargs: dict,
    messages: list[Any],
) -> Optional[dict]:
    """Remind the model when a native Chat transcript shows a tool loop."""

    if _chat_loop_recovery_marked(request_kwargs) or _chat_loop_checkpoint_present(messages):
        return None
    if not request_kwargs.get("tools"):
        return None
    for fields in (request_kwargs, request_kwargs.get("extra_body"), request_kwargs.get("litellm_params")):
        if isinstance(fields, dict) and fields.get("tool_choice") not in (None, "auto"):
            return None
    projected = _chat_replay_as_responses_items(messages)
    if not projected:
        return None
    evidence = _responses_request_module._codex_replay_tool_loop_evidence(
        {"input": projected, "messages": messages},
        detect_alternating=_alternating_tool_loop_hint_enabled(),
    )
    failure_count = _chat_tool_loop_failure_count(messages)
    if failure_count >= 2:
        reason = "chat_patch_context_failure"
    elif evidence.confirmed:
        reason = "repeated_tool_loop"
    elif evidence.new_alternating_loop:
        reason = "alternating_tool_loop"
    else:
        return None
    if not _claim_chat_loop_recovery(request_kwargs):
        return None

    from . import trace as _trace_module

    _trace_module._request_route_trace(
        "chat_tool_loop_recovery",
        request_kwargs,
        repeated_tool_pairs=evidence.repeated_pairs,
        patch_context_failures=failure_count,
        recovery_reason=reason,
    )
    return _with_chat_loop_checkpoint(
        request_kwargs,
        messages,
        _ALTERNATING_TOOL_LOOP_HINT if reason == "alternating_tool_loop" else _LOOP_RECOVERY_MESSAGE,
    )


# The protocol-layer replacements for the three former prompt steps, in the
# order the request passes through them.
CODEX_CONTRACT_REQUEST_STEPS = (
    _restore_unsupported_injected_tool_choice,
    with_tool_registry_contract,
    with_descendant_cleanup_barrier,
    with_progress_message_contract,
    with_repeated_tool_loop_contract,
    with_handoff_summary_contract,
    _workspace.with_tool_receipt,
)


def undeclared_tool_response_event(
    tool_name: str,
    call_id: Any,
    request_data: Optional[dict] = None,
) -> dict[str, Any]:
    """The terminal answer for a call naming a tool this request never declared."""

    message = (
        f"The model called `{tool_name}`, which this request never declared. "
        "The declared tool set is fixed by the request itself, so the call "
        "cannot be executed."
    )
    return {
        "type": "response.failed",
        "response": {
            "id": f"resp_{UNDECLARED_TOOL_CODE}",
            "status": "failed",
            "error": {
                "code": UNDECLARED_TOOL_CODE,
                "message": message,
                "tool_name": tool_name,
                "call_id": call_id,
            },
            "output": [],
        },
    }


__all__ = [
    "CODEX_CONTRACT_REQUEST_STEPS",
    "UNDECLARED_TOOL_CODE",
    "declared_tool_names",
    "declares_tool_search",
    "is_undeclared_tool_call",
    "required_tool_call_choice",
    "required_tool_call_choice_on_wire",
    "required_tool_call_trailing_progress",
    "progress_loop_checkpoint_present",
    "undeclared_tool_response_event",
    "with_descendant_cleanup_barrier",
    "with_progress_message_contract",
    "with_repeated_tool_loop_contract",
    "with_tool_registry_contract",
    "with_handoff_summary_contract",
    "is_browser_complete_marker",
    "browser_complete_continuation_item",
    "trailing_browser_complete_markers",
]
