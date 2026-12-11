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
  current state and finish the original task.

Request-side helpers return ``None`` when the request does not need the
adaptation, so the ordered step lists in :mod:`young_router.proxy.hook` and
:mod:`young_router.proxy.responses_execution` can run them unchanged.
"""

from __future__ import annotations

import os
import re
import sys
from urllib.parse import SplitResult, urlsplit

from . import request_context as _request_context_module
from .codex_edit_replay import (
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

#: How many trailing tool-free progress messages make a replay a loop rather
#: than a continuation.  One is the ordinary shape: the client recorded the
#: previous turn's progress sentence and asks the model to pick the work back
#: up.  The second one means the model answered that continuation with another
#: progress sentence, and the client will ask again forever (2026-11-19: one
#: Codex turn spent an hour and forty-two minutes emitting them).
_CODEX_PROGRESS_LOOP_MESSAGES = 2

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

    # A protocol fallback reaches this step again after the surface adapter
    # deliberately relaxed a named choice the upstream rejected, so the barrier
    # keeps its state but does not re-inject the refused choice.
    if (
        not _routing_module._protocol_fallback_relax_tool_choice(request_kwargs)
        and not _deepseek_thinking_rejects_forced_choice(request_kwargs)
        and request_kwargs.get("tool_choice") in (None, "auto")
    ):
        # Snapshot recovery has one valid action; a generic ``required`` lets
        # the model pick an unrelated tool and repeat the same turn.
        required_tool_choice: Any = "required"
        if runtime_state in {"snapshot_missing", "snapshot_invalidated"}:
            required_tool_choice = {"type": "function", "name": "list_agents"}
        if request_kwargs.get("tool_choice") != required_tool_choice:
            modified_kwargs = _with_injected_tool_choice(modified_kwargs, required_tool_choice)
            changed = True

    return modified_kwargs if changed else None


def required_tool_call_choice(request_kwargs: dict) -> Optional[str]:
    """The descendant call this root still owes, or ``None``.

    Only the descendant lifecycle state is a fact about the turn: a root with an
    unresolved tree cannot finish, so a tool-free message is never its answer.
    The progress-only tail is evidence of a loop rather than proof that the
    task is unfinished, so it is not enforced here.

    The snapshot states name ``list_agents`` because that is the only recovery
    action; an active tree accepts any call.  The caller's own forced choice is
    not part of this contract and is never reported here.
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
        if request_choice_name and request_choice_name != "list_agents":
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
        return None
    if state in {"snapshot_missing", "snapshot_invalidated"}:
        return "list_agents"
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
                return None
            if kind in {"required", "any"}:
                return "required"
            return value
        if isinstance(choice, dict):
            kind = str(choice.get("type") or "").strip().casefold()
            if kind in {"auto", "none"}:
                return None
            if kind in {"required", "any"}:
                return "required"
            name = _responses_request_module._codex_tool_choice_name(choice)
            if isinstance(name, str) and name.strip():
                return name.strip()
        return None
    return None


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

    modified_kwargs = _with_injected_tool_choice(checkpointed_kwargs, "required")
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
        forced_tool_choice="required",
    )
    return modified_kwargs


def with_repeated_tool_loop_contract(request_kwargs: dict) -> Optional[dict]:
    """Steer a stuck sample, without deciding that the user's task is over."""

    items = request_kwargs.get("input")
    if not isinstance(items, list) or not items or not _is_codex_responses_request(request_kwargs):
        return None
    # A caller or the agent lifecycle can require a particular next action.
    # Repetition does not give the router authority to change that choice.
    for fields in (request_kwargs, request_kwargs.get("extra_body"), request_kwargs.get("litellm_params")):
        if isinstance(fields, dict) and fields.get("tool_choice") not in (None, "auto"):
            return None
    evidence = _responses_request_module._codex_replay_tool_loop_evidence(request_kwargs)
    patch_context_failure = bool(
        _responses_request_module._codex_replay_apply_patch_context_failure(request_kwargs)
    )
    if not evidence.confirmed and not patch_context_failure:
        return None
    if evidence.tail_tool in (_responses_request_module._CODEX_DESCENDANT_LIFECYCLE_TOOLS | {"list_agents"}):
        if _responses_request_module._codex_descendant_cleanup_runtime_state(request_kwargs) is not None:
            return None

    from . import trace as _trace_module

    _trace_module._request_route_trace(
        "codex_tool_loop_recovery", request_kwargs,
        repeated_tool_pairs=evidence.repeated_pairs, edit_revisits=evidence.edit_revisits,
        recovery_reason=("apply_patch_context_failure" if patch_context_failure else "repeated_tool_loop"),
    )
    note = {
        "type": "message", "role": "developer",
        "content": [{"type": "input_text", "text": _LOOP_RECOVERY_MESSAGE}],
    }
    return {**request_kwargs, "input": [*items, note]}


# The protocol-layer replacements for the three former prompt steps, in the
# order the request passes through them.
CODEX_CONTRACT_REQUEST_STEPS = (
    _restore_unsupported_injected_tool_choice,
    with_tool_registry_contract,
    with_descendant_cleanup_barrier,
    with_progress_message_contract,
    with_repeated_tool_loop_contract,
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
    "is_browser_complete_marker",
    "browser_complete_continuation_item",
    "trailing_browser_complete_markers",
]
