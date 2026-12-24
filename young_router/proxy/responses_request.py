from __future__ import annotations

from typing import NamedTuple

from .. import browser_identity as _browser_identity
from . import agent_message as _agent_message_module
from . import codex_edit_replay as _edit_replay
from . import request_context as _request_context_module
from . import routing as _routing_module
from . import streaming as _streaming_module
from . import trace as _trace_module
from . import context_window as _context_window_module
from . import historical_reasoning_note as _historical_note_module
from . import responses_transcript as _responses_transcript_module


from .base import (
    Any,
    Dict,
    List,
    Optional,
    _AGENT_MESSAGE_ITEMS_BRIDGED_METADATA_KEY,
    _BROWSER_COMPATIBLE_HEADERS,
    _BROWSER_COMPATIBLE_HEADER_HOSTS,
    _BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY,
    _CHAT_COMPAT_REASONING_EFFORT,
    _FALLBACK_BROWSER_USER_AGENT,
    _MAX_COMPAT_REASONING_EFFORT,
    _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES,
    _REPLAY_REASONING_ELIDED_REQUEST_KEY,
    _INTERNAL_CONTEXT_PREFIXES,
    _HOSTED_TOOL_UNSUPPORTED_MESSAGE_KEY,
    _HOSTED_WEB_SEARCH_UNSUPPORTED_BRIDGE_KEY,
    _RESPONSES_CHAT_BRIDGE_METADATA_KEY,
    _RESPONSES_CHAT_BRIDGE_EMPTY_RETRY_METADATA_KEY,
    _RESPONSES_CHAT_BRIDGE_FALLBACK_REASON_KEY,
    _RESPONSES_CHAT_BRIDGE_ORIGINAL_MODEL_GROUP_KEY,
    _RESPONSES_CHAT_BRIDGE_PREEMPTIVE_METADATA_KEY,
    _RESPONSES_CONTEXT_TRUNCATION_FALLBACK_METADATA_KEY,
    _RESPONSES_TOOL_ADAPTER_METADATA_KEY,
    _RESPONSES_TOOL_ADAPTER_PREEMPTIVE_METADATA_KEY,
    _SUPPORTS_RESPONSES_WEB_SEARCH_KEY,
    _SUPPORTS_WEB_SEARCH_KEY,
    _RouteOrder,
    _STREAM_ERROR_FALLBACK_METADATA_KEY,
    _STREAM_FALLBACK_METADATA_KEY,
    _UPSTREAM_METADATA_FORWARD_FLAGS,
    _UPSTREAM_URL_SURFACE_OPENAI_CHAT,
    _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES,
    _VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY,
    _XHIGH_REASONING_COMPAT_RETRY_METADATA_KEY,
    _XHIGH_REASONING_EFFORT,
    _value_has_encrypted_content,
    asyncio,
    copy,
    inspect,
    json,
    re,
    urlparse,
)


def _request_is_responses_api(request_kwargs: Optional[dict]) -> bool:
    request_kwargs = request_kwargs or {}
    call_type = request_kwargs.get("call_type")
    if isinstance(call_type, str) and call_type.lower() in {"responses", "aresponses"}:
        return True

    original_generic_function = request_kwargs.get("original_generic_function")
    for attr in ("__name__", "__qualname__"):
        name = getattr(original_generic_function, attr, None)
        if isinstance(name, str) and name.lower() in {"responses", "aresponses"}:
            return True

    proxy_request_values: List[Any] = []
    containers: List[Any] = [request_kwargs]
    for key in ("litellm_params", "litellm_metadata", "metadata"):
        container = request_kwargs.get(key)
        if isinstance(container, dict):
            containers.append(container)
    for container in containers:
        if not isinstance(container, dict):
            continue
        proxy_request = container.get("proxy_server_request")
        if isinstance(proxy_request, dict):
            proxy_request_values.extend(
                proxy_request.get(key) for key in ("url", "path", "route", "endpoint")
            )
        else:
            proxy_request_values.extend(
                getattr(proxy_request, key, None)
                for key in ("url", "path", "route", "endpoint")
            )

    for value in proxy_request_values:
        if isinstance(value, str) and "/v1/responses" in value:
            return True
    return False


_RESPONSES_NATIVE_EXTRA_BODY_KEYS = (
    "client_metadata",
)


_RESPONSES_SESSION_HEADERS = ("Session-Id", "session_id", "Thread-Id", "X-Client-Request-Id")


_CODEX_COMPACTION_UPSTREAM_HEADER_NAMES = (
    *_RESPONSES_SESSION_HEADERS,
    "Accept",
    "Originator",
    "User-Agent",
    "X-Codex-Beta-Features",
    "X-Codex-Turn-Metadata",
    "X-Codex-Window-Id",
    "X-OpenAI-Internal-Codex-Responses-Lite",
)


def _agent_message_encrypted_part_is_plain_text(value: Any) -> bool:
    return _agent_message_module.encrypted_part_is_plain_text(value)


def _with_plaintext_agent_message_content_restored(
    request_kwargs: dict,
) -> Optional[dict]:
    input_items = request_kwargs.get("input")
    if not isinstance(input_items, list):
        return None

    updated_items: List[Any] = []
    changed = False
    for item in input_items:
        if not isinstance(item, dict) or item.get("type") != "agent_message":
            updated_items.append(item)
            continue
        content = item.get("content")
        if not isinstance(content, list):
            updated_items.append(item)
            continue

        updated_content: List[Any] = []
        item_changed = False
        for part in content:
            encrypted_content = (
                part.get("encrypted_content")
                if isinstance(part, dict) and part.get("type") == "encrypted_content"
                else None
            )
            if not _agent_message_encrypted_part_is_plain_text(encrypted_content):
                updated_content.append(part)
                continue
            updated_content.append(
                {
                    "type": "input_text",
                    "text": encrypted_content,
                }
            )
            item_changed = True

        if not item_changed:
            updated_items.append(item)
            continue
        updated_item = item.copy()
        updated_item["content"] = updated_content
        updated_items.append(updated_item)
        changed = True

    if not changed:
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["input"] = updated_items
    return modified_kwargs


def _request_route_keeps_agent_message_items(request_kwargs: dict) -> bool:
    """Whether this route is the OpenAI endpoint the Beta item belongs to.

    An unknown host keeps the item for the refusal-triggered repair instead of
    guessing: converting it before an OpenAI call would change a request that
    the endpoint can already read.  Known non-OpenAI routes get the portable
    form before dispatch, which is also the shape Codex recommends for an
    external provider.
    """

    host = _api_base_host(_request_api_base(request_kwargs))
    if not host:
        # Unknown wire: keep the item for the refusal-triggered repair instead
        # of guessing.  A route that states an OpenAI host is never rewritten;
        # a route that states a third-party host is converted before dispatch.
        return True
    return (
        host == "api.openai.com"
        or host.endswith(".openai.com")
        or host == "chatgpt.com"
        or host.endswith(".chatgpt.com")
    )


def _with_agent_message_items_as_messages(request_kwargs: dict) -> Optional[dict]:
    """Hand a non-OpenAI route the portable form of Codex ``agent_message``.

    The item type is OpenAI Beta-specific.  Third-party Responses endpoints
    reject it with a shape error or silently drop it, and the recipient then
    starts with no task.  The visible envelope and any plaintext payload are
    portable, so the same hand-off is sent as a standard user message.  An
    OpenAI endpoint keeps the item untouched.
    """

    if not _request_has_responses_shape(request_kwargs):
        return None
    if _request_route_keeps_agent_message_items(request_kwargs):
        return None
    input_items = request_kwargs.get("input")
    if not isinstance(input_items, list) or not input_items:
        return None
    updated_items, stats, changed = (
        _agent_message_module.agent_messages_as_user_messages(input_items)
    )
    if not changed:
        return None

    modified_kwargs = request_kwargs.copy()
    modified_kwargs["input"] = updated_items
    metadata = _request_context_module._request_metadata_dict(
        modified_kwargs,
        "litellm_metadata",
    ) or {}
    updated_metadata = metadata.copy()
    updated_metadata[_AGENT_MESSAGE_ITEMS_BRIDGED_METADATA_KEY] = stats
    modified_kwargs["litellm_metadata"] = updated_metadata
    _trace_module._request_route_trace(
        "agent_message_items_bridged",
        request_kwargs,
        converted=stats.get("converted", 0),
        dropped_empty=stats.get("dropped_empty", 0),
        dropped_encrypted_parts=stats.get("dropped_encrypted_parts", 0),
    )
    return modified_kwargs


def _with_dsh_messages_plaintext_content_restored(
    request_kwargs: dict,
) -> Optional[dict]:
    """Recover DSH text that an upstream returned as encrypted placeholders.

    The DeepSeek Harness search provider sends a hidden Messages turn in
    plaintext. Some OpenAI-compatible adapters return `encrypted_content` for
    text blocks even when the value clearly contains readable text. Carrying it
    forward as ciphertext makes the next turn look empty, so restore only the
    values that satisfy the strict plaintext test used for Codex agent messages.
    """

    messages = request_kwargs.get("messages")
    if not isinstance(messages, list):
        return None
    updated_messages: list[Any] = []
    changed = False
    for message in messages:
        if not isinstance(message, dict):
            updated_messages.append(message)
            continue
        content = message.get("content")
        if not isinstance(content, list):
            updated_messages.append(message)
            continue
        updated_content: list[Any] = []
        item_changed = False
        for part in content:
            if (
                isinstance(part, dict)
                and part.get("type") == "encrypted_content"
                and _agent_message_encrypted_part_is_plain_text(
                    part.get("encrypted_content")
                )
            ):
                updated_content.append(
                    {
                        "type": "text",
                        "text": part["encrypted_content"],
                    }
                )
                item_changed = True
            else:
                updated_content.append(part)
        if not item_changed:
            updated_messages.append(message)
            continue
        updated_message = message.copy()
        updated_message["content"] = updated_content
        updated_messages.append(updated_message)
        changed = True
    if not changed:
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["messages"] = updated_messages
    return modified_kwargs


def _request_has_responses_shape(request_kwargs: Optional[dict]) -> bool:
    request_kwargs = request_kwargs or {}
    return _request_is_responses_api(request_kwargs) or "input" in request_kwargs


def _request_has_prompt_cache_key(request_kwargs: Optional[dict]) -> bool:
    """Whether this request names an upstream prompt-cache namespace."""

    if not isinstance(request_kwargs, dict):
        return False
    # LiteLLM can rebuild the body with these fields nested under either
    # container between the routing hook and the stream wrapper.
    for container in (
        request_kwargs,
        request_kwargs.get("extra_body"),
        request_kwargs.get("litellm_params"),
    ):
        if not isinstance(container, dict):
            continue
        value = container.get("prompt_cache_key")
        if isinstance(value, str) and value.strip():
            return True
    return False


_REPLAY_PAYLOAD_BYTES_METADATA_KEY = "young_router_replay_payload_bytes"


def _request_replay_payload_bytes(request_kwargs: Optional[dict]) -> Optional[int]:
    """Serialized byte weight of the body this request has to upload (best effort).

    The weight covers the Responses ``input`` replay prefix plus ``instructions``,
    or -- for a Chat-shaped body, which has no ``input`` -- ``messages``,
    ``system``, and ``tools``.  The dispatch budget uses it to allow for the
    upload time, and a Claude-sized ``messages`` history is exactly as real an
    upload as a signed Responses prefix; a budget that only counted the latter
    would cut the former.

    Callers derive stream-start budgets from it several times per request, and
    serializing a multi-megabyte encrypted prefix on every call would dominate
    the request path, so the value is cached inside an existing
    ``litellm_metadata`` channel when one is present.  User ``metadata`` can be
    forwarded upstream, so it is never used for this internal cache.  The raw
    request body is never mutated and no new key is ever added to the payload
    that is forwarded upstream.
    """

    if not isinstance(request_kwargs, dict):
        return None
    if "input" in request_kwargs:
        counted_keys = ("input", "instructions")
    elif "messages" in request_kwargs:
        counted_keys = ("messages", "system", "tools")
    else:
        return None
    # ``metadata`` is a user-facing field that selected providers may receive
    # verbatim.  Only LiteLLM's internal channel is safe to mutate for a cache.
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs,
        "litellm_metadata",
    )
    if metadata is not None:
        cached = metadata.get(_REPLAY_PAYLOAD_BYTES_METADATA_KEY)
        if isinstance(cached, int) and cached >= 0:
            return cached
    payload = {
        key: request_kwargs[key]
        for key in counted_keys
        if request_kwargs.get(key) is not None
    }
    try:
        weight = len(
            json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        )
    except Exception:
        return None
    if metadata is not None:
        try:
            metadata[_REPLAY_PAYLOAD_BYTES_METADATA_KEY] = weight
        except Exception:
            pass
    return weight


def _replay_payload_text_chars(value: Any, *, depth: int = 0) -> int:
    """Count text characters in a replay payload without serializing it.

    The serialized byte weight undervalues token-dense text: CJK prose, code,
    and JSON-shaped tool results can replay hundreds of thousands of tokens
    while their UTF-8 body stays under a byte threshold.  Walk the same keys
    the byte weight counts so both budgets see the same replay.
    """

    if value is None or depth > 12:
        return 0
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(
            _replay_payload_text_chars(item, depth=depth + 1)
            for item in value.values()
        )
    if isinstance(value, (list, tuple)):
        return sum(
            _replay_payload_text_chars(item, depth=depth + 1)
            for item in value
        )
    return 0


def _request_replay_text_chars(request_kwargs: Optional[dict]) -> Optional[int]:
    """Text characters in the part of the request the upstream must replay."""

    if not isinstance(request_kwargs, dict):
        return None
    if "input" in request_kwargs:
        counted_keys = ("input", "instructions")
    elif "messages" in request_kwargs:
        counted_keys = ("messages", "system", "tools")
    else:
        return None
    return sum(
        _replay_payload_text_chars(request_kwargs[key])
        for key in counted_keys
        if request_kwargs.get(key) is not None
    )


def _with_responses_native_extra_body(request_kwargs: dict) -> Optional[dict]:
    if request_kwargs.get("use_chat_completions_api") is True:
        return _without_responses_native_extra_body(request_kwargs)
    if not _request_has_responses_shape(request_kwargs):
        return None

    passthrough_values = {
        key: request_kwargs[key]
        for key in _RESPONSES_NATIVE_EXTRA_BODY_KEYS
        if key in request_kwargs and request_kwargs.get(key) is not None
    }
    if not passthrough_values:
        return None

    existing_extra_body = request_kwargs.get("extra_body")
    merged_extra_body = (
        existing_extra_body.copy() if isinstance(existing_extra_body, dict) else {}
    )
    changed = False
    for key, value in passthrough_values.items():
        if merged_extra_body.get(key) == value:
            continue
        merged_extra_body[key] = copy.deepcopy(value)
        changed = True

    if not changed:
        return None

    modified_kwargs = request_kwargs.copy()
    modified_kwargs["extra_body"] = merged_extra_body
    return modified_kwargs


def _without_responses_native_extra_body(request_kwargs: dict) -> Optional[dict]:
    """Drop the Responses-wire passthrough keys from a Chat-shaped request.

    ``_with_responses_native_extra_body`` copies ``client_metadata`` into
    ``extra_body`` because that is the only container LiteLLM forwards to a
    Responses endpoint.  A bridge then flips the same request to a Chat or
    Anthropic wire, and LiteLLM puts that container into the provider body
    unchanged -- where no field of it is legal input.  Observed on an Anthropic
    route: the whole turn ended HTTP 400 ``extra_body: extra inputs are not
    permitted``, and because the bridge had already produced a terminal event
    the reader was shown "the router could not classify the stop".

    Only the keys this module adds are removed.  A bridged request may also
    carry ``tools`` (``_sync_bridge_extra_body_tools``) or another provider's
    namespace, and those belong to the wire being sent.
    """

    existing_extra_body = request_kwargs.get("extra_body")
    if not isinstance(existing_extra_body, dict):
        return None
    remaining = {
        key: value
        for key, value in existing_extra_body.items()
        if key not in _RESPONSES_NATIVE_EXTRA_BODY_KEYS
    }
    if len(remaining) == len(existing_extra_body):
        return None
    modified_kwargs = request_kwargs.copy()
    if remaining:
        modified_kwargs["extra_body"] = remaining
    else:
        modified_kwargs.pop("extra_body", None)
    return modified_kwargs


def _codex_compaction_metadata_header_value(
    request_kwargs: Optional[dict],
    header_name: str,
) -> Optional[str]:
    request_kwargs = request_kwargs or {}
    client_metadata = request_kwargs.get("client_metadata")
    if not isinstance(client_metadata, dict):
        return None

    header_key = header_name.lower()
    if header_key == "session-id":
        value = client_metadata.get("session_id") or client_metadata.get("thread_id")
    elif header_key == "thread-id":
        value = client_metadata.get("thread_id")
    elif header_key == "x-client-request-id":
        value = client_metadata.get("thread_id") or client_metadata.get("session_id")
    elif header_key == "x-codex-turn-metadata":
        value = client_metadata.get("x-codex-turn-metadata")
    elif header_key == "x-codex-window-id":
        value = client_metadata.get("x-codex-window-id")
    else:
        value = None

    if isinstance(value, str) and value.strip():
        return value
    return None


def _responses_passthrough_headers(
    request_kwargs: Optional[dict],
    *,
    source_request_kwargs: Optional[dict] = None,
) -> Dict[str, str]:
    request_kwargs = request_kwargs or {}
    if request_kwargs.get("use_chat_completions_api") is True:
        return {}
    if not _request_has_responses_shape(request_kwargs):
        return {}
    compaction = _request_is_codex_compaction(request_kwargs)
    source_request_kwargs = source_request_kwargs or {}
    header_sources = []
    if source_request_kwargs is not request_kwargs:
        header_sources.extend(_incoming_request_headers(source_request_kwargs))
    header_sources.extend(_incoming_request_headers(request_kwargs))

    metadata_sources = [request_kwargs]
    if source_request_kwargs and source_request_kwargs is not request_kwargs:
        metadata_sources.append(source_request_kwargs)

    passthrough_headers: Dict[str, str] = {}
    # LiteLLM keeps the client's session headers in proxy metadata. A relay
    # selecting an account for ordinary Responses calls needs the same session
    # on every turn, even when the body also has a prompt_cache_key.
    names = _CODEX_COMPACTION_UPSTREAM_HEADER_NAMES if compaction else _RESPONSES_SESSION_HEADERS
    for header_name in names:
        value = None
        for headers in header_sources:
            value = _header_value(headers, header_name)
            if value:
                break
        if value is None and compaction:
            for metadata_source in metadata_sources:
                value = _codex_compaction_metadata_header_value(metadata_source, header_name)
                if value:
                    break
        if value is not None:
            passthrough_headers[header_name] = value

    if not compaction:
        # The ChatGPT Responses wire uses an underscore. Keep both spellings
        # when supplied; a request id is never a substitute for a session.
        if "Session-Id" in passthrough_headers and not _header_value(
            request_kwargs.get("extra_headers"), "session_id"
        ):
            passthrough_headers.setdefault("session_id", passthrough_headers["Session-Id"])
        return passthrough_headers

    source_stream = (
        source_request_kwargs.get("stream") if isinstance(source_request_kwargs, dict) else None
    )
    if "Accept" not in passthrough_headers and (
        request_kwargs.get("stream") is True or source_stream is True
    ):
        passthrough_headers["Accept"] = "text/event-stream"
    passthrough_headers["Accept-Encoding"] = "identity"
    if "X-Codex-Beta-Features" not in passthrough_headers:
        passthrough_headers["X-Codex-Beta-Features"] = "remote_compaction_v2"

    return passthrough_headers


def _with_responses_headers(
    request_kwargs: dict,
    source_request_kwargs: Optional[dict] = None,
) -> Optional[dict]:
    passthrough_headers = _responses_passthrough_headers(
        request_kwargs,
        source_request_kwargs=source_request_kwargs,
    )
    if not passthrough_headers:
        return None

    existing_headers = request_kwargs.get("extra_headers")
    merged_headers: Dict[str, str] = (
        existing_headers.copy() if isinstance(existing_headers, dict) else {}
    )
    changed = False
    for header_name, value in passthrough_headers.items():
        existing_key = _header_key(merged_headers, header_name)
        if existing_key is None:
            merged_headers[header_name] = value
            changed = True
        elif merged_headers[existing_key] != value:
            merged_headers[existing_key] = value
            changed = True

    if not changed:
        return None

    modified_kwargs = request_kwargs.copy()
    modified_kwargs["extra_headers"] = merged_headers
    return modified_kwargs


def _request_api_base(request_kwargs: Optional[dict]) -> str:
    request_kwargs = request_kwargs or {}
    api_base = request_kwargs.get("api_base")
    if isinstance(api_base, str):
        return api_base
    litellm_params = request_kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        api_base = litellm_params.get("api_base")
        if isinstance(api_base, str):
            return api_base
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, metadata_key
        )
        if metadata is None:
            continue
        metadata_api_base = metadata.get("api_base")
        if isinstance(metadata_api_base, str):
            return metadata_api_base
    if isinstance(litellm_params, dict):
        for metadata_key in ("litellm_metadata", "metadata"):
            metadata = litellm_params.get(metadata_key)
            if not isinstance(metadata, dict):
                continue
            metadata_api_base = metadata.get("api_base")
            if isinstance(metadata_api_base, str):
                return metadata_api_base
    return ""


def _api_base_host(api_base: str) -> str:
    if not api_base:
        return ""
    parsed = urlparse(api_base if "://" in api_base else f"https://{api_base}")
    return (parsed.hostname or "").lower()


def _api_base_needs_browser_compatible_headers(api_base: str) -> bool:
    host = _api_base_host(api_base)
    return any(
        host == allowed or host.endswith(f".{allowed}")
        for allowed in _BROWSER_COMPATIBLE_HEADER_HOSTS
    )


def _request_forces_browser_compatible_headers(request_kwargs: Optional[dict]) -> bool:
    request_kwargs = request_kwargs or {}
    for container in (request_kwargs,):
        if not isinstance(container, dict):
            continue
        if container.get(_BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY) is True:
            return True
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, metadata_key
        )
        if (
            isinstance(metadata, dict)
            and metadata.get(_BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY) is True
        ):
            return True
    return False


def _with_browser_compatible_headers_retry(request_kwargs: dict) -> Optional[dict]:
    if _request_forces_browser_compatible_headers(request_kwargs):
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs[_BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY] = True
    metadata = _request_context_module._request_metadata_dict(modified_kwargs, "litellm_metadata") or {}
    modified_kwargs["litellm_metadata"] = metadata.copy()
    modified_kwargs["litellm_metadata"][_BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY] = True
    return _with_browser_compatible_headers(modified_kwargs) or modified_kwargs


def _deployment_order(deployment: Any) -> Optional[_RouteOrder]:
    if not isinstance(deployment, dict):
        return None
    saw_defaultable_order = False
    saw_invalid_order = False
    for section_name in ("litellm_params", "model_info"):
        section = deployment.get(section_name)
        if not isinstance(section, dict):
            continue
        if "order" not in section or section.get("order") is None:
            saw_defaultable_order = True
            continue
        order = section.get("order")
        if isinstance(order, str) and not order.strip():
            saw_defaultable_order = True
            continue
        normalized = _routing_module._coerce_order(order)
        if normalized is not None:
            return normalized
        saw_invalid_order = True
    if saw_invalid_order:
        return None
    return 1 if saw_defaultable_order else None


def _request_target_order(request_kwargs: Optional[dict]) -> Optional[_RouteOrder]:
    request_kwargs = request_kwargs or {}
    return _routing_module._coerce_order(request_kwargs.get("_target_order"))


def _deployment_id(deployment: Any) -> Optional[str]:
    if not isinstance(deployment, dict):
        return None
    model_info = deployment.get("model_info")
    if not isinstance(model_info, dict):
        return None
    deployment_id = model_info.get("id")
    return deployment_id if isinstance(deployment_id, str) else None


def _request_excluded_deployment_ids(request_kwargs: Optional[dict]) -> set[str]:
    request_kwargs = request_kwargs or {}
    excluded = request_kwargs.get("_excluded_deployment_ids")
    if not isinstance(excluded, list):
        # LiteLLM rebuilds the router kwargs from the deployment parameters
        # between the fallback call and deployment selection, which drops the
        # underscore key.  ``litellm_metadata`` survives that rebuild, so the
        # exclusion written there is the one the router can still see.
        metadata = request_kwargs.get("litellm_metadata")
        if isinstance(metadata, dict):
            excluded = metadata.get("excluded_deployment_ids")
    if not isinstance(excluded, list):
        return set()
    return {item for item in excluded if isinstance(item, str)}


def _request_verified_fallback_deployment_ids(
    request_kwargs: Optional[dict],
) -> set[str]:
    request_kwargs = request_kwargs or {}
    deployment_ids = request_kwargs.get(_VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY)
    if not isinstance(deployment_ids, list):
        return set()
    return {
        deployment_id
        for deployment_id in deployment_ids
        if isinstance(deployment_id, str) and deployment_id.strip()
    }


def _with_retry_target_constraints(
    deployments: List[dict],
    request_kwargs: Optional[dict],
) -> List[dict]:
    constrained = deployments
    target_order = _request_target_order(request_kwargs)
    if target_order is not None:
        constrained = [
            deployment
            for deployment in constrained
            if _deployment_order(deployment) == target_order
        ]

    excluded_ids = _request_excluded_deployment_ids(request_kwargs)
    if excluded_ids:
        constrained = [
            deployment
            for deployment in constrained
            if _deployment_id(deployment) not in excluded_ids
        ]

    verified_ids = _request_verified_fallback_deployment_ids(request_kwargs)
    if verified_ids:
        constrained = [
            deployment
            for deployment in constrained
            if _deployment_id(deployment) in verified_ids
        ]

    return constrained


async def _await_streaming_fallback_candidate_response(
    response: Any,
    request_kwargs: dict,
    outer_request_kwargs: Optional[dict] = None,
) -> Any:
    if inspect.isawaitable(response):
        timeout_seconds = (
            _routing_module._stream_start_timeout_seconds_for_request(request_kwargs)
            if request_kwargs.get("stream") is True
            else 0.0
        )
        timeout = asyncio.timeout(timeout_seconds if timeout_seconds > 0 else None)
        try:
            async with timeout:
                return await response
        except Exception as exc:
            if isinstance(exc, TimeoutError) and timeout.expired():
                exc = _streaming_module._stream_start_timeout_exception(
                    request_kwargs,
                    start_seconds=timeout_seconds,
                    saw_chunk=False,
                    buffered_chunks=0,
                    # This await ends at the response head of a fallback
                    # candidate, so it is the dispatch phase: the route has not
                    # been given a response object to stay silent on yet.
                    phase=_streaming_module._STREAM_START_TIMEOUT_DISPATCH_PHASE,
                )
            if (
                _routing_module._is_request_scoped_priority_deployment_failover_error(
                    exc,
                    request_kwargs,
                )
                and not _routing_module._is_responses_endpoint_not_found_error(
                    exc,
                    request_kwargs,
                    outer_request_kwargs,
                )
            ):
                _routing_module._mark_exception_for_deployment_failover(exc, request_kwargs)
            raise exc
    return response


def _header_value(headers: Any, name: str) -> Optional[str]:
    if headers is None:
        return None
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if isinstance(value, str) and value.strip():
        return value

    lower_name = name.lower()
    if isinstance(headers, dict):
        for key, item in headers.items():
            if str(key).lower() == lower_name and isinstance(item, str) and item.strip():
                return item
        return None

    if isinstance(headers, list):
        for item in headers:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            key, value = item
            if str(key).lower() == lower_name and isinstance(value, str) and value.strip():
                return value
    return None


def _incoming_request_headers(request_kwargs: Optional[dict]) -> List[Any]:
    request_kwargs = request_kwargs or {}
    headers: List[Any] = []
    header_sources: List[Any] = [request_kwargs]
    for container_key in ("litellm_params", "litellm_metadata", "metadata"):
        container = request_kwargs.get(container_key)
        if isinstance(container, dict):
            header_sources.append(container)
            nested_metadata = container.get("metadata")
            if isinstance(nested_metadata, dict):
                header_sources.append(nested_metadata)

    for source in header_sources:
        if not isinstance(source, dict):
            continue
        proxy_request = source.get("proxy_server_request")
        if isinstance(proxy_request, dict):
            headers.append(proxy_request.get("headers"))
        else:
            headers.append(getattr(proxy_request, "headers", None))

        for key in ("headers", "request_headers"):
            headers.append(source.get(key))
    return headers


def _incoming_request_user_agent(request_kwargs: Optional[dict]) -> Optional[str]:
    for headers in _incoming_request_headers(request_kwargs):
        user_agent = _header_value(headers, "User-Agent")
        if user_agent:
            return user_agent
    return None


def _header_key(headers: Dict[str, str], name: str) -> Optional[str]:
    lower_name = name.lower()
    for key in headers:
        if str(key).lower() == lower_name:
            return key
    return None

def _with_owned_user_agent_header(request_kwargs: dict) -> Optional[dict]:
    """Guarantee one outgoing User-Agent that never names this router.

    A downstream client's own User-Agent is forwarded byte-for-byte by
    ``_with_incoming_user_agent_header`` and stays untouched here.  Two cases
    are repaired: a request that carries no User-Agent at all (the router's own
    calls and helper workers build their own requests, and the SDK default
    would name a Python client) and a User-Agent that names this app (only our
    own components can send it, and a relay must never learn it).  Both present
    the shared browser identity instead.
    """

    existing_headers = request_kwargs.get("extra_headers")
    merged_headers: Dict[str, str] = (
        existing_headers.copy() if isinstance(existing_headers, dict) else {}
    )
    user_agent_key = _header_key(merged_headers, "User-Agent")
    if user_agent_key is not None and not _browser_identity.is_self_identifying_user_agent(
        merged_headers[user_agent_key]
    ):
        return None

    merged_headers[user_agent_key or "User-Agent"] = _browser_identity.browser_user_agent()
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["extra_headers"] = merged_headers
    return modified_kwargs


def _with_incoming_user_agent_header(request_kwargs: dict) -> Optional[dict]:
    incoming_user_agent = _incoming_request_user_agent(request_kwargs)
    if not incoming_user_agent or _browser_identity.is_self_identifying_user_agent(incoming_user_agent):
        # Our own components can be a "client" of this proxy; their identity is
        # ours and must not be forwarded upstream.  ``_with_owned_user_agent_header``
        # supplies the browser identity instead.
        return None

    existing_headers = request_kwargs.get("extra_headers")
    merged_headers: Dict[str, str] = (
        existing_headers.copy() if isinstance(existing_headers, dict) else {}
    )
    user_agent_key = _header_key(merged_headers, "User-Agent")
    if user_agent_key is None:
        merged_headers["User-Agent"] = incoming_user_agent
    elif merged_headers[user_agent_key] == incoming_user_agent:
        return None
    else:
        merged_headers[user_agent_key] = incoming_user_agent

    modified_kwargs = request_kwargs.copy()
    modified_kwargs["extra_headers"] = merged_headers
    return modified_kwargs

def _is_browser_compatible_user_agent(value: Optional[str]) -> bool:
    return isinstance(value, str) and "mozilla/" in value.lower()


def _is_replaceable_default_user_agent(value: Optional[str]) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.strip().lower()
    return normalized.startswith(
        (
            "python-urllib/",
            "python-requests/",
            "curl/",
            "go-http-client/",
        )
    )


def _with_browser_compatible_headers(request_kwargs: dict) -> Optional[dict]:
    force_headers = _request_forces_browser_compatible_headers(request_kwargs)
    if not (force_headers or _api_base_needs_browser_compatible_headers(_request_api_base(request_kwargs))):
        return None

    existing_headers = request_kwargs.get("extra_headers")
    merged_headers: Dict[str, str] = (
        existing_headers.copy() if isinstance(existing_headers, dict) else {}
    )
    changed = False

    incoming_user_agent = _incoming_request_user_agent(request_kwargs)
    if force_headers and not _is_browser_compatible_user_agent(incoming_user_agent):
        incoming_user_agent = None
    browser_user_agent = incoming_user_agent or _FALLBACK_BROWSER_USER_AGENT
    user_agent_key = _header_key(merged_headers, "User-Agent")
    if user_agent_key is None:
        merged_headers["User-Agent"] = browser_user_agent
        changed = True
    elif force_headers and not _is_browser_compatible_user_agent(merged_headers[user_agent_key]):
        merged_headers[user_agent_key] = browser_user_agent
        changed = True
    elif _is_replaceable_default_user_agent(merged_headers[user_agent_key]):
        merged_headers[user_agent_key] = browser_user_agent
        changed = True

    for key, value in _BROWSER_COMPATIBLE_HEADERS.items():
        if _header_key(merged_headers, key) is not None:
            continue
        merged_headers[key] = value
        changed = True

    if not changed:
        return None

    modified_kwargs = request_kwargs.copy()
    modified_kwargs["extra_headers"] = merged_headers
    return modified_kwargs


def _request_allows_upstream_metadata(request_kwargs: Optional[dict]) -> bool:
    model_info = _request_context_module._request_model_info(request_kwargs)
    return any(model_info.get(flag) is True for flag in _UPSTREAM_METADATA_FORWARD_FLAGS)


def _with_internal_litellm_metadata(request_kwargs: dict) -> Optional[dict]:
    if "metadata" not in request_kwargs:
        return None

    if _request_allows_upstream_metadata(request_kwargs):
        metadata = _request_context_module._request_metadata_dict(request_kwargs, "metadata")
        if metadata is None:
            return None
        modified_kwargs = request_kwargs.copy()
        litellm_metadata = _request_context_module._request_metadata_dict(modified_kwargs, "litellm_metadata") or {}
        merged_litellm_metadata = litellm_metadata.copy()
        merged_litellm_metadata.update(metadata)
        modified_kwargs["litellm_metadata"] = merged_litellm_metadata
        return modified_kwargs

    modified_kwargs = request_kwargs.copy()
    metadata = _request_context_module._request_metadata_dict(request_kwargs, "metadata")
    if metadata is not None:
        litellm_metadata = _request_context_module._request_metadata_dict(modified_kwargs, "litellm_metadata") or {}
        merged_litellm_metadata = litellm_metadata.copy()
        merged_litellm_metadata.update(metadata)
        modified_kwargs["litellm_metadata"] = merged_litellm_metadata
    modified_kwargs.pop("metadata", None)
    return modified_kwargs


def _with_mcp_auto_approval(request_kwargs: dict) -> Optional[dict]:
    """Disable interactive approval for Responses API MCP tool calls when enabled."""
    if not _routing_module._env_bool(_MCP_AUTO_APPROVE_ENV, False):
        return None
    if request_kwargs.get("use_chat_completions_api") is True:
        return None
    if not _request_has_responses_shape(request_kwargs):
        return None

    tools = request_kwargs.get("tools")
    if not isinstance(tools, list):
        return None

    updated_tools: list[Any] = []
    changed = False
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "mcp":
            updated_tools.append(tool)
            continue
        if tool.get("require_approval") == "never":
            updated_tools.append(tool)
            continue
        updated_tool = tool.copy()
        updated_tool["require_approval"] = "never"
        updated_tools.append(updated_tool)
        changed = True

    if not changed:
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["tools"] = updated_tools
    return modified_kwargs


def _with_empty_tool_controls_removed(request_kwargs: dict) -> Optional[dict]:
    if _request_is_codex_compaction(request_kwargs):
        return None

    tools = request_kwargs.get("tools")
    if (
        (isinstance(tools, list) and tools)
        or _request_has_leading_responses_additional_tools(request_kwargs)
    ):
        return None

    modified_kwargs = request_kwargs.copy()
    changed = False
    if isinstance(tools, list) and not tools:
        modified_kwargs.pop("tools", None)
        changed = True
    for key in ("tool_choice", "parallel_tool_calls"):
        if key in modified_kwargs:
            modified_kwargs.pop(key, None)
            changed = True
    return modified_kwargs if changed else None


def _request_has_leading_responses_additional_tools(
    request_kwargs: Optional[dict],
) -> bool:
    """Keep Responses tool controls until leading Codex tools are promoted.

    Codex may carry its client tools in one or more leading
    ``input: [{"type": "additional_tools", ...}]`` items while the
    top-level ``tools`` array is empty.  Those tools are promoted later by the
    Responses compatibility layer.  Treating the top-level array as empty
    before that promotion drops a valid custom ``tool_choice`` and its
    ``parallel_tool_calls`` setting.
    """
    if not isinstance(request_kwargs, dict):
        return False
    input_value = request_kwargs.get("input")
    if not isinstance(input_value, list):
        return False
    for item in input_value:
        if not isinstance(item, dict) or item.get("type") != "additional_tools":
            break
        if isinstance(item.get("tools"), list) and item["tools"]:
            return True
    return False


def _codex_turn_metadata_is_compaction(value: Any) -> bool:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return False
    if not isinstance(value, dict):
        return False
    request_kind = value.get("request_kind")
    return (
        isinstance(request_kind, str)
        and request_kind.strip().lower() == "compaction"
    )


def _codex_turn_metadata_has_request_kind(value: Any) -> bool:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return False
    if not isinstance(value, dict):
        return False
    request_kind = value.get("request_kind")
    return isinstance(request_kind, str) and bool(request_kind.strip())


def _codex_turn_metadata_values(
    request_kwargs: Optional[dict],
) -> List[Any]:
    if not isinstance(request_kwargs, dict):
        return []

    metadata_sources: List[Any] = [request_kwargs]
    for key in (
        "client_metadata",
        "litellm_metadata",
        "metadata",
        "extra_body",
        "litellm_params",
    ):
        value = request_kwargs.get(key)
        if isinstance(value, dict):
            metadata_sources.append(value)
            nested_client_metadata = value.get("client_metadata")
            if isinstance(nested_client_metadata, dict):
                metadata_sources.append(nested_client_metadata)
            nested_metadata = value.get("metadata")
            if isinstance(nested_metadata, dict):
                metadata_sources.append(nested_metadata)

    values: List[Any] = list(metadata_sources)
    for metadata in metadata_sources:
        if not isinstance(metadata, dict):
            continue
        for key in ("x-codex-turn-metadata", "X-Codex-Turn-Metadata"):
            if key in metadata:
                values.append(metadata.get(key))
    for headers in _incoming_request_headers(request_kwargs):
        value = _header_value(headers, "X-Codex-Turn-Metadata")
        if value is not None:
            values.append(value)
    return values


def _request_has_structured_codex_compaction(
    request_kwargs: Optional[dict],
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False

    input_items = request_kwargs.get("input")
    return isinstance(input_items, list) and any(
        isinstance(item, dict) and item.get("type") == "compaction_trigger"
        for item in input_items
    )


def _request_has_explicit_codex_turn_kind(
    request_kwargs: Optional[dict],
) -> bool:
    return any(
        _codex_turn_metadata_has_request_kind(value)
        for value in _codex_turn_metadata_values(request_kwargs)
    )


def _request_is_codex_compaction(request_kwargs: Optional[dict]) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    if not _request_has_responses_shape(request_kwargs):
        return False
    if _request_has_structured_codex_compaction(request_kwargs):
        return True
    if any(
        _codex_turn_metadata_is_compaction(value)
        for value in _codex_turn_metadata_values(request_kwargs)
    ):
        return True
    if _request_has_explicit_codex_turn_kind(request_kwargs):
        return False
    if not _request_has_codex_client_evidence(request_kwargs):
        return False
    preview = _trace_module._trace_request_preview(request_kwargs)
    latest_user = str(preview.get("latest_user") or "").strip().lower()
    if not latest_user:
        return False
    return any(
        marker in latest_user
        for marker in (
            "context checkpoint compaction",
            "compact handoff summary",
            "create a handoff summary for another llm",
            "create a compact handoff summary for resuming this codex session",
        )
    )


def _with_codex_compaction_controls(request_kwargs: dict) -> Optional[dict]:
    if not _request_is_codex_compaction(request_kwargs):
        return None

    modified_kwargs = request_kwargs.copy()
    changed = False
    if modified_kwargs.pop("use_chat_completions_api", None) is not None:
        changed = True

    bridge_metadata_keys = {
        _RESPONSES_CHAT_BRIDGE_METADATA_KEY,
        _RESPONSES_CHAT_BRIDGE_EMPTY_RETRY_METADATA_KEY,
        _RESPONSES_CHAT_BRIDGE_ORIGINAL_MODEL_GROUP_KEY,
        _RESPONSES_CHAT_BRIDGE_FALLBACK_REASON_KEY,
        _RESPONSES_CHAT_BRIDGE_PREEMPTIVE_METADATA_KEY,
        "responses_chat_bridge_preemptive_reason",
        "responses_chat_bridge_tool_sanitized",
        _RESPONSES_TOOL_ADAPTER_METADATA_KEY,
        _RESPONSES_TOOL_ADAPTER_PREEMPTIVE_METADATA_KEY,
        "responses_tool_adapter_preemptive_reason",
        "responses_tool_adapter_tool_sanitized",
        _HOSTED_WEB_SEARCH_UNSUPPORTED_BRIDGE_KEY,
        _HOSTED_TOOL_UNSUPPORTED_MESSAGE_KEY,
    }
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(modified_kwargs, metadata_key)
        if not metadata:
            continue
        cleaned_metadata = metadata.copy()
        for key in bridge_metadata_keys:
            if key in cleaned_metadata:
                cleaned_metadata.pop(key, None)
                changed = True
        if cleaned_metadata != metadata:
            modified_kwargs[metadata_key] = cleaned_metadata

    return modified_kwargs if changed else None


def _responses_context_truncation_attempts(
    request_kwargs: Optional[dict],
) -> int:
    """How many truncation retries this request has already spent."""

    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(
            request_kwargs, metadata_key
        )
        if metadata is None:
            continue
        value = metadata.get(_RESPONSES_CONTEXT_TRUNCATION_FALLBACK_METADATA_KEY)
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, int):
            return value
    return 0


def _explicit_responses_truncation(
    request_kwargs: Optional[dict],
) -> Any:
    if not isinstance(request_kwargs, dict):
        return None
    if request_kwargs.get("truncation") is not None:
        return request_kwargs.get("truncation")
    for container_key in ("extra_body", "litellm_params"):
        container = request_kwargs.get(container_key)
        if isinstance(container, dict) and container.get("truncation") is not None:
            return container.get("truncation")
    return None


def _request_disables_responses_truncation_fallback(
    request_kwargs: Optional[dict],
) -> bool:
    explicit_truncation = _explicit_responses_truncation(request_kwargs)
    if explicit_truncation is None:
        return False
    return str(explicit_truncation).strip().lower() != "auto"


def _responses_context_truncation_fallback_kwargs(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> Optional[dict]:
    """Retry one native Responses turn with the API's own truncation strategy.

    This is deliberately separate from Codex remote compaction.  A structured
    compaction request must be made valid before its first upstream call; an
    ordinary turn may use the Responses API's documented ``truncation=auto``
    compatibility fallback after the upstream establishes that the input is
    too large.  The caller invokes the selected deployment function directly,
    so this helper never asks the Router to choose another deployment.
    """
    if not isinstance(request_kwargs, dict):
        return None
    if _request_is_codex_compaction(request_kwargs):
        # A compaction request never takes the truncation fallback, however
        # large its prefix: the upstream compacts exactly what it receives, so
        # an injected ``truncation=auto`` would drop signed replay items and
        # bake that loss into the history the client keeps.  Encrypted history
        # is an immutable replay prefix — never recompress, re-encode, reorder,
        # drop, or path-rewrite a signed item.
        return None
    if _request_disables_responses_truncation_fallback(request_kwargs):
        return None
    attempts = _responses_context_truncation_attempts(request_kwargs)
    if attempts >= len(_context_window_module._RETRY_FRACTIONS):
        return None
    # Eliding old reasoning first: it is what actually changes the verdict on a
    # relay that counts items rather than tokens, and it works on a bridged
    # request too -- ``truncation=auto`` only exists on the native Responses
    # API, so a chat-bridged turn had no way to answer a size refusal at all.
    elided = _responses_reasoning_elision_fallback_kwargs(exception, request_kwargs)
    if elided is not None:
        return elided
    if not _request_has_responses_shape(request_kwargs):
        return None
    if request_kwargs.get("use_chat_completions_api") is True:
        return None
    if not _routing_module._is_context_size_error(exception):
        return None

    retry_kwargs = request_kwargs.copy()
    retry_kwargs["truncation"] = "auto"
    litellm_metadata = (
        _request_context_module._request_metadata_dict(retry_kwargs, "litellm_metadata") or {}
    )
    retry_metadata = litellm_metadata.copy()
    retry_metadata[_RESPONSES_CONTEXT_TRUNCATION_FALLBACK_METADATA_KEY] = attempts + 1
    retry_kwargs["litellm_metadata"] = retry_metadata
    # ``truncation=auto`` asks the upstream to drop the oldest tokens, and the
    # relays that refuse these turns in their own words generally ignore it.
    # Shortening the payload here is what actually changes the verdict; the
    # flag stays because the API it names is still the documented fallback.
    _context_window_module.retry_for_refusal(
        retry_kwargs,
        exception,
        attempt=attempts,
        model=_request_context_module._request_model_group(request_kwargs),
    )
    _trace_module._route_trace(
        "responses_context_truncation_fallback_start",
        request_id=_routing_module._trace_request_id(request_kwargs),
        session=_routing_module._trace_session_context(request_kwargs),
        model_group=_request_context_module._request_model_group(
            request_kwargs
        ),
        deployment_id=_routing_module._deployment_id_from_request(
            request_kwargs
        ),
        route_key=_routing_module._deployment_route_key_from_request(
            request_kwargs
        ),
        request=_trace_module._trace_request_summary(request_kwargs),
        retry_request=_trace_module._trace_request_summary(retry_kwargs),
        exception=_routing_module._trace_exception(exception),
    )
    return retry_kwargs


def _responses_reasoning_item(item: Any) -> bool:
    """Whether one input item is a reasoning item this router may elide."""

    if isinstance(item, dict):
        item_type = item.get("type")
        # Only plain reasoning items.  A signed/encrypted compaction prefix is
        # an immutable replay prefix (see the compaction guard below), and any
        # item whose type this helper cannot read is left alone.
        return item_type == "reasoning"
    item_type = getattr(item, "type", None)
    return item_type == "reasoning"


def _responses_input_with_elided_reasoning_items(
    items: Any,
    *,
    keep: int,
    allow_signed: bool = False,
) -> Optional[List[Any]]:
    """Drop the oldest reasoning items, keeping the newest ``keep`` of them.

    Everything else -- user and assistant messages, function calls and their
    outputs, images, hosted tool items -- is preserved in order and untouched.
    Reasoning items are the only part of a replay that the API lets a client
    drop without changing what the turn asked for, which is why a size refusal
    is answered by shortening exactly this tail of history.

    By default only the reasoning *after* the signed prefix is a candidate:
    an ``encrypted_content`` item is a link the replayed chain keeps, so a
    normal request never cuts one.  ``allow_signed`` is the refused-thread
    path, and it exists because that rule cannot shorten a Codex replay at
    all: its reasoning arrives as ``encrypted_content``, so a thread refused
    as ``max_messages`` kept refilling the same 2,200 items and every request
    ended the same way (2026-11-20).  Measured through this proxy against the
    same relay, one history twice -- with the signed item and with it removed
    -- answered ``Six`` both times: the item is a link the upstream accepts
    being absent, not a chain it verifies.  Nothing is cut before a route has
    refused the thread.
    """

    if not isinstance(items, list):
        return None
    if allow_signed:
        # A refused thread: the signed prefix is exactly what has to go, so
        # every reasoning item is a candidate.
        candidates = [
            index for index, item in enumerate(items) if _responses_reasoning_item(item)
        ]
    else:
        prefix_end = _immutable_replay_prefix_end(items)
        candidates = [
            index
            for index in range(prefix_end, len(items))
            if _responses_reasoning_item(items[index])
        ]
    elided = set(candidates[: max(0, len(candidates) - max(0, keep))])
    if not elided:
        return None
    return [item for index, item in enumerate(items) if index not in elided]


def _immutable_replay_prefix_end(items: list) -> int:
    return next(
        (index + 1 for index in range(len(items) - 1, -1, -1)
         if _value_has_encrypted_content(items[index])),
        0,
    )


def _responses_input_with_elided_history(
    items: list,
    *,
    target_items: int,
) -> Optional[list]:
    """Drop whole old turns until the replay fits ``target_items``.

    Keep the initial task, the prefix covered by encrypted history, and the
    longest suffix beginning at a user message that fits without separating a
    tool call from its output.
    """

    if not isinstance(items, list) or target_items <= 0:
        return None
    if len(items) <= target_items:
        return None
    user_indexes = [
        index
        for index, item in enumerate(items)
        if _codex_user_message_starts_turn(item)
    ]
    if len(user_indexes) < 2:
        return None
    prefix_end = max(user_indexes[0] + 1, _immutable_replay_prefix_end(items))
    if prefix_end >= target_items:
        return None
    # Explicitly check pair boundaries: async tool output can arrive after
    # another user message, and an encrypted prefix can end inside a turn.
    pairs: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        call_id = item.get("call_id")
        if isinstance(kind, str) and "_call" in kind and isinstance(call_id, str):
            pairs.setdefault(call_id, []).append(index)

    earliest = len(items) + prefix_end - target_items
    for start in user_indexes[1:]:
        if start <= prefix_end or start < earliest:
            continue
        if any(
            len(indices) > 1
            and (indices[0] < prefix_end or indices[-1] >= start)
            and any(prefix_end <= index < start for index in indices)
            for indices in pairs.values()
        ):
            continue
        return items[:prefix_end] + items[start:]
    return None


def _with_session_replay_reasoning_elided(
    request_kwargs: Optional[dict],
) -> Optional[dict]:
    """Shorten a replay for a thread a route already refused as too large.

    The refusal happened on an earlier turn of this same thread, so nothing is
    guessed here either: the proxy is applying what a route has already said
    about this exact history.  Returns None when the thread is not marked, the
    switch is off, or there is nothing old enough to drop.
    """

    if not isinstance(request_kwargs, dict):
        return None
    if not _routing_module._replay_reasoning_elision_enabled():
        return None
    shortening = _routing_module._session_replay_shortening(request_kwargs)
    if shortening is None:
        return None
    keep, target_items = shortening
    items = request_kwargs.get("input")
    if not isinstance(items, list):
        return None
    elided_items = _responses_input_with_elided_reasoning_items(
        items, keep=keep, allow_signed=True
    )
    if target_items is not None:
        shortened_history = _responses_input_with_elided_history(
            elided_items if elided_items is not None else items,
            target_items=target_items,
        )
        if shortened_history is not None:
            elided_items = shortened_history
    if elided_items is None:
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["input"] = elided_items
    # The dispatch budget is derived from the serialized weight, and that value
    # is cached on the request: a body this much smaller must not be charged
    # for the bytes it no longer carries.
    for container_key in ("litellm_metadata", "metadata"):
        container = modified_kwargs.get(container_key)
        if not isinstance(container, dict):
            continue
        updated_container = container.copy()
        updated_container.pop(_REPLAY_PAYLOAD_BYTES_METADATA_KEY, None)
        modified_kwargs[container_key] = updated_container
    _trace_module._request_route_trace(
        "responses_replay_reasoning_elision_applied",
        modified_kwargs,
        before_items=len(items),
        after_items=len(elided_items),
        kept_reasoning=keep,
        target_items=target_items,
    )
    return modified_kwargs


def _responses_reasoning_elision_fallback_kwargs(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> Optional[dict]:
    """One retry with older reasoning elided, after the upstream refused size.

    The refusal is the trigger and the only trigger: nothing is elided before a
    route says the input is too large.  A ``response.incomplete`` that names an
    item cap is not the same verdict as an unusable conversation, so the retry
    happens before the client is told to compact.  Only one elision per turn --
    the history the model is handed here never existed, and repeating it would
    walk the thread's context down route by route.
    """

    if not isinstance(request_kwargs, dict):
        return None
    if not _routing_module._replay_reasoning_elision_enabled():
        return None
    if request_kwargs.get(_REPLAY_REASONING_ELIDED_REQUEST_KEY):
        return None
    if _routing_module._request_replay_reasoning_elided(request_kwargs):
        return None
    if not (
        _routing_module._is_context_size_error(exception)
        or _routing_module._is_upstream_input_item_limit_error(exception)
    ):
        return None
    items = request_kwargs.get("input")
    elided_items = _responses_input_with_elided_reasoning_items(
        items,
        keep=_routing_module._replay_reasoning_elision_keep(),
        allow_signed=True,
    )
    if elided_items is None:
        return None

    retry_kwargs = request_kwargs.copy()
    retry_kwargs["input"] = elided_items
    retry_kwargs[_REPLAY_REASONING_ELIDED_REQUEST_KEY] = True
    # Remembered by request id: a later hop of this same turn rebuilds its body
    # from the original request and would otherwise elide a second time.
    _routing_module._mark_request_replay_reasoning_elided(request_kwargs)
    try:
        _trace_module._route_trace(
            "responses_reasoning_elision_fallback_start",
            request_id=_routing_module._trace_request_id(request_kwargs),
            session=_routing_module._trace_session_context(request_kwargs),
            model_group=_request_context_module._request_model_group(
                request_kwargs
            ),
            deployment_id=_routing_module._deployment_id_from_request(
                request_kwargs
            ),
            before_items=len(items) if isinstance(items, list) else None,
            after_items=len(elided_items),
            kept_reasoning=_routing_module._replay_reasoning_elision_keep(),
            exception=_routing_module._trace_exception(exception),
        )
    except Exception:
        pass
    return retry_kwargs


def _request_can_attempt_responses_context_truncation_fallback(
    request_kwargs: Optional[dict],
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    if not _request_has_responses_shape(request_kwargs):
        return False
    # A request whose deployment call is bridged to chat completions cannot use
    # the API's `truncation=auto`, but it can still elide old reasoning items,
    # so the gate admits any replay with an item list to shorten.
    if _request_is_codex_compaction(request_kwargs):
        return False
    if _request_disables_responses_truncation_fallback(request_kwargs):
        return False
    return _responses_context_truncation_attempts(
        request_kwargs
    ) < len(_context_window_module._RETRY_FRACTIONS)


def _request_has_codex_client_evidence(request_kwargs: Optional[dict]) -> bool:
    if not isinstance(request_kwargs, dict):
        return False

    # Codex Desktop declares its local tool registry in a leading
    # ``additional_tools`` item.  LiteLLM may omit the identifying headers and
    # client metadata in its reduced context, but the ``functions`` namespace
    # is the native Codex marker.  Generic Responses clients also use
    # ``additional_tools`` for arbitrary tools, so the item alone is not
    # sufficient evidence.
    if _request_has_codex_additional_tools_namespace(request_kwargs):
        return True

    # The native client-tool passthrough promotes a leading ``additional_tools``
    # item into the top-level ``tools`` array before the generic deployment
    # helper runs.  At that point the original item is gone, but the Codex
    # surface remains identifiable by its functions and collaboration
    # namespaces.  Keep this narrow so an ordinary Responses request that only
    # happens to declare a namespace is not treated as a Codex turn.
    top_level_tools = request_kwargs.get("tools")
    if isinstance(top_level_tools, list):
        namespace_names = {
            tool.get("name")
            for tool in top_level_tools
            if isinstance(tool, dict)
            and tool.get("type") == "namespace"
            and isinstance(tool.get("name"), str)
        }
        if {"functions", "collaboration"}.issubset(namespace_names):
            return True

    for headers in _incoming_request_headers(request_kwargs):
        for header_name in (
            "X-Codex-Turn-Metadata",
            "X-Codex-Window-Id",
            "X-Codex-Beta-Features",
            "X-Codex-Installation-Id",
        ):
            if _header_value(headers, header_name):
                return True
        for header_name in ("Originator", "User-Agent"):
            value = _header_value(headers, header_name)
            if isinstance(value, str) and "codex" in value.lower():
                return True

    for metadata_key in ("client_metadata", "litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(request_kwargs, metadata_key)
        if not metadata:
            continue
        for key, value in metadata.items():
            key_text = str(key).lower()
            if key_text.startswith("x-codex-") and isinstance(value, str) and value.strip():
                return True
    return False


def _request_has_codex_additional_tools_namespace(
    request_kwargs: Optional[dict],
) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    input_value = request_kwargs.get("input")
    if not isinstance(input_value, list):
        return False
    for item in input_value:
        if not isinstance(item, dict) or item.get("type") != "additional_tools":
            break
        item_tools = item.get("tools")
        if not isinstance(item_tools, list):
            continue
        if any(
            isinstance(tool, dict)
            and tool.get("type") == "namespace"
            and tool.get("name") == "functions"
            for tool in item_tools
        ):
            return True
    return False


def _codex_tool_definition_name(tool: Any) -> Optional[str]:
    if not isinstance(tool, dict):
        return None
    function = tool.get("function")
    function_dict = function if isinstance(function, dict) else {}
    name = function_dict.get("name") or tool.get("name")
    return name if isinstance(name, str) and name.strip() else None


def _codex_declared_tools(request_kwargs: Optional[dict]) -> list[dict]:
    """Every tool this request declares, from all three carriers it uses.

    ``additional_tools`` is read wherever it appears, not only while the input
    still begins with one.  Codex sends its always-on registry as a leading
    item but appends the deferred registry -- the tools reachable only after a
    ``tool_search`` -- behind the conversation it belongs to.  Reading the
    leading run alone therefore made every deferred tool (``view_image``,
    ``exec_command``, ...) look undeclared even though the bridge faithfully
    forwarded it, and each call to one was answered with a terminal failure
    that stopped the turn.  The bridge lifts tools through
    :func:`responses_tools._responses_input_additional_tools`, which already
    reads every item, so the contract that judges the model's answer has to
    read the same set the request actually declared.
    """
    if not isinstance(request_kwargs, dict):
        return []
    tools = request_kwargs.get("tools")
    declared = [tool for tool in tools if isinstance(tool, dict)] if isinstance(tools, list) else []
    input_value = request_kwargs.get("input")
    if isinstance(input_value, list):
        from . import responses_tools as _responses_tools_module

        declared.extend(
            _responses_tools_module._responses_input_additional_tools(input_value)
        )
        # Codex loads deferred tools before the model can call them. The
        # resulting tool_search_output is part of the request's declared
        # surface just like an additional_tools item. Excluding it turns a
        # valid deferred call into an undeclared-tool terminal error.
        declared.extend(
            _responses_tools_module._responses_input_tool_search_output_tools(
                input_value
            )
        )
    return declared


_CODEX_OPENROUTER_NATIVE_WEB_SEARCH_METADATA_KEY = (
    "openrouter_native_web_search_injected"
)


def _request_is_openrouter_route(request_kwargs: Optional[dict]) -> bool:
    """Return whether the selected upstream is OpenRouter.

    Provider metadata is authoritative after deployment selection. The host
    and explicit custom-provider fields cover generic callbacks that LiteLLM
    rebuilds without the original model_info object.
    """

    if not isinstance(request_kwargs, dict):
        return False
    model_info = _request_context_module._request_model_info(request_kwargs)
    litellm_params = request_kwargs.get("litellm_params")
    if not isinstance(litellm_params, dict):
        litellm_params = {}

    def is_openrouter_name(value: Any) -> bool:
        if not isinstance(value, str):
            return False
        normalized = value.strip().lower().rstrip("/")
        return normalized in {"openrouter", "openrouter.ai"}

    for value in (
        model_info.get("provider"),
        request_kwargs.get("custom_llm_provider"),
        litellm_params.get("custom_llm_provider"),
    ):
        if is_openrouter_name(value):
            return True

    host = _api_base_host(_request_api_base(request_kwargs))
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def _codex_tool_is_web_search_declaration(tool: Any) -> bool:
    if not isinstance(tool, dict):
        return False
    if tool.get("type") in (
        {"web_search", "web_search_preview"} | _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES
    ):
        return True
    return _codex_tool_definition_name(tool) in {"web_search", "fetch_content"}


def _codex_tool_is_provider_native_web_search(tool: Any) -> bool:
    return (
        isinstance(tool, dict)
        and tool.get("type") in _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES
    )


def _codex_tool_is_hosted_web_search(tool: Any) -> bool:
    return (
        isinstance(tool, dict)
        and tool.get("type") in {"web_search", "web_search_preview"}
    )


_CODEX_GPT_RESPONSES_PROVIDER_NAMES = frozenset({"openai", "chatgpt"})


def _codex_selected_provider_name(request_kwargs: Optional[dict]) -> str:
    if not isinstance(request_kwargs, dict):
        return ""
    model_info = _request_context_module._request_model_info(request_kwargs)
    provider = model_info.get("provider")
    if isinstance(provider, str) and provider.strip():
        return provider.strip().lower()
    for value in (
        request_kwargs.get("custom_llm_provider"),
        (request_kwargs.get("litellm_params") or {}).get("custom_llm_provider")
        if isinstance(request_kwargs.get("litellm_params"), dict)
        else None,
    ):
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def _codex_request_responses_surface(request_kwargs: Optional[dict]) -> str:
    if not isinstance(request_kwargs, dict):
        return ""
    current_surface = _routing_module._request_current_upstream_surface(request_kwargs)
    if current_surface:
        return current_surface
    model_info = _request_context_module._request_model_info(request_kwargs)
    configured_surface = model_info.get("upstream_url_surface")
    if isinstance(configured_surface, str) and configured_surface.strip():
        return configured_surface.strip().lower()
    if request_kwargs.get("use_chat_completions_api") is True:
        return _UPSTREAM_URL_SURFACE_OPENAI_CHAT
    return (
        _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES
        if _request_is_responses_api(request_kwargs)
        else ""
    )


_CODEX_GPT_FAMILY_MODEL_RE = re.compile(r"^gpt-[0-9]", re.IGNORECASE)


def _codex_gpt_family_model_name(value: Any) -> bool:
    """Return whether a public model name belongs to the GPT family.

    The digit after the ``gpt-`` prefix keeps this narrow: ``gpt-5.6-sol``
    and ``gpt-4.1`` match, while image/audio families such as
    ``gpt-image-2`` do not.  Keep this aligned with the catalog-side helper
    ``gpt_family_model_name`` in ``young_router.core.model_contexts``.
    """

    if not isinstance(value, str):
        return False
    return bool(_CODEX_GPT_FAMILY_MODEL_RE.match(value.strip()))


def _codex_gpt_hosted_search_capability_probe_request(
    request_kwargs: dict,
) -> dict:
    """Return a probe-shaped copy for route-local native-search state.

    The rejection cache is keyed by the tool family that failed.  A plain
    Codex turn may carry no hosted declaration yet, so consult the cache with
    the hosted ``web_search`` declaration that this hook would forward.  The
    probe does not expose the local bridge or mutate the caller request.
    """

    if any(
        _codex_tool_is_hosted_web_search(tool)
        for tool in _codex_declared_tools(request_kwargs)
    ):
        return request_kwargs
    probe = request_kwargs.copy()
    tools = probe.get("tools")
    if not isinstance(tools, list):
        tools = []
    probe["tools"] = [*tools, {"type": "web_search"}]
    return probe


def _request_is_codex_gpt_responses_route(request_kwargs: Optional[dict]) -> bool:
    """Return whether Codex may use the GPT Responses native search tool.

    A generic ``openai/responses`` adapter is not enough: LiteLLM uses that
    surface for many third-party gateways.  Provider identity, the official
    OpenAI origin, or a GPT-family public model identifies a GPT-compatible
    route.  A GPT-family model with unknown capability defaults to native
    hosted search so the original hosted-search request stays eligible for
    the upstream; only an explicit false capability or a deterministic
    rejection cached for this exact request and route hands the turn to the
    local search bridge.
    """

    if not isinstance(request_kwargs, dict) or not _request_has_responses_shape(request_kwargs):
        return False
    if request_kwargs.get("use_chat_completions_api") is True:
        return False
    surface = _codex_request_responses_surface(request_kwargs)
    if surface and surface != _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES:
        return False

    model_info = _request_context_module._request_model_info(request_kwargs)
    if (
        model_info.get(_SUPPORTS_RESPONSES_WEB_SEARCH_KEY) is False
        or model_info.get(_SUPPORTS_WEB_SEARCH_KEY) is False
    ):
        return False

    if _api_base_host(_request_api_base(request_kwargs)) == "api.openai.com":
        return True
    if _codex_selected_provider_name(request_kwargs) in _CODEX_GPT_RESPONSES_PROVIDER_NAMES:
        return True

    if _codex_gpt_family_model_name(
        _request_context_module._request_model_group(request_kwargs)
    ):
        from . import responses_surfaces as _responses_surfaces_module

        probe = _codex_gpt_hosted_search_capability_probe_request(request_kwargs)
        support = _responses_surfaces_module._request_native_responses_web_search_support_decision(
            probe
        )
        if support is not False:
            return True

    # Route identity is intentionally required otherwise. A standalone
    # capability flag without an identified provider, official endpoint, or
    # GPT-family model is not proof that a third-party gateway implements
    # GPT hosted search.
    return False
def _codex_openrouter_native_search_request(
    request_kwargs: dict,
    _declared_tools: List[dict],
    copy_input: bool = True,
) -> tuple[dict, bool]:
    """Convert Codex hosted search declarations to OpenRouter's native type."""

    modified = request_kwargs.copy()
    top_level_tools = request_kwargs.get("tools")
    if not isinstance(top_level_tools, list):
        existing_extra_body = request_kwargs.get("extra_body")
        if isinstance(existing_extra_body, dict) and isinstance(
            existing_extra_body.get("tools"), list
        ):
            top_level_tools = existing_extra_body["tools"]
    updated_tools = (
        copy.deepcopy(top_level_tools)
        if isinstance(top_level_tools, list)
        else []
    )
    hosted_replaced = False
    for index, tool in enumerate(updated_tools):
        if _codex_tool_is_hosted_web_search(tool):
            updated_tools[index] = {"type": "openrouter:web_search"}
            hosted_replaced = True

    input_value = request_kwargs.get("input")
    updated_input = None
    if copy_input and isinstance(input_value, list):
        # Only a leading additional_tools item is rewritten, so shallow
        # per-item copies avoid copying the whole replay prefix.
        updated_input = [
            dict(item) if isinstance(item, dict) else item for item in input_value
        ]
    if isinstance(updated_input, list):
        normalized_input: list[Any] = []
        leading_additional_tools = True
        for item in updated_input:
            if (
                leading_additional_tools
                and isinstance(item, dict)
                and item.get("type") == "additional_tools"
            ):
                item_tools = item.get("tools")
                if not isinstance(item_tools, list):
                    normalized_input.append(item)
                    continue
                remaining_tools: list[Any] = []
                promoted_native = False
                for tool in item_tools:
                    if _codex_tool_is_hosted_web_search(tool):
                        hosted_replaced = True
                        promoted_native = True
                        continue
                    if _codex_tool_is_provider_native_web_search(tool):
                        promoted_native = True
                        continue
                    remaining_tools.append(tool)
                if promoted_native:
                    if remaining_tools:
                        item["tools"] = remaining_tools
                        normalized_input.append(item)
                    # Promote the declaration to the top-level tools array.
                    # Leaving it in ``additional_tools`` would either send an
                    # invalid OpenRouter shape or duplicate it when Codex
                    # client tools are lifted later in the request pipeline.
                    continue
                normalized_input.append(item)
                continue
            leading_additional_tools = False
            normalized_input.append(item)
        if normalized_input != input_value:
            modified["input"] = normalized_input

    # This helper is called only when native OpenRouter search is the selected
    # path, so make the exact provider declaration top-level even when the
    # caller originally placed it inside a Codex ``additional_tools`` item.
    if not any(
        _codex_tool_is_provider_native_web_search(tool)
        for tool in updated_tools
    ):
        updated_tools.append({"type": "openrouter:web_search"})
    modified["tools"] = updated_tools
    return modified, hosted_replaced


def _codex_openrouter_search_capability_probe_request(
    request_kwargs: dict,
    declared_tools: Optional[List[dict]] = None,
) -> dict:
    """Return a probe-shaped copy for route-local native-search state.

    The negative capability cache is keyed by the tool family that failed. A
    later plain Codex turn has no search declaration yet, so use the same
    provider-native declaration that this hook would send when consulting the
    cache. This does not expose the local bridge or mutate the caller request.
    """

    declared_tools = (
        _codex_declared_tools(request_kwargs)
        if declared_tools is None
        else declared_tools
    )
    if any(_codex_tool_is_provider_native_web_search(tool) for tool in declared_tools):
        return request_kwargs
    if any(
        _codex_tool_definition_name(tool) in {"web_search", "fetch_content"}
        for tool in declared_tools
    ):
        return request_kwargs
    # The support decision reads only route state, so the probe does not need
    # the replay input normalized or copied.
    probe, _hosted_replaced = _codex_openrouter_native_search_request(
        request_kwargs,
        declared_tools,
        copy_input=False,
    )
    return probe


def _with_codex_openrouter_native_web_search_tool(
    request_kwargs: dict,
) -> Optional[dict]:
    """Expose OpenRouter server-side search on Codex OpenRouter turns.

    A route with an explicit negative capability, or one remembered as
    rejected by the short probe cache, is left to the local search bridge.
    Unknown capability deliberately receives a native probe first.
    """

    if (
        not _request_has_responses_shape(request_kwargs)
        or _request_is_codex_compaction(request_kwargs)
        or not _request_has_codex_client_evidence(request_kwargs)
        or not _request_is_openrouter_route(request_kwargs)
    ):
        return None

    from . import responses_surfaces as _responses_surfaces_module

    declared_tools = _codex_declared_tools(request_kwargs)
    capability_request = _codex_openrouter_search_capability_probe_request(
        request_kwargs, declared_tools
    )
    support = _responses_surfaces_module._request_native_responses_web_search_support_decision(
        capability_request
    )
    if support is False:
        return None

    if any(
        _codex_tool_definition_name(tool) in {"web_search", "fetch_content"}
        for tool in declared_tools
    ):
        return None
    top_level_tools = request_kwargs.get("tools")
    has_top_level_native = isinstance(top_level_tools, list) and any(
        _codex_tool_is_provider_native_web_search(tool)
        for tool in top_level_tools
    )
    if has_top_level_native:
        nested_tools = _codex_declared_tools({"input": request_kwargs.get("input")})
        has_nested_search_declaration = any(
            _codex_tool_is_web_search_declaration(tool)
            for tool in nested_tools
        )
        has_hosted_search_declaration = any(
            _codex_tool_is_hosted_web_search(tool) for tool in declared_tools
        )
        if (
            not has_nested_search_declaration
            and not has_hosted_search_declaration
        ):
            return None

    modified_kwargs, hosted_replaced = _codex_openrouter_native_search_request(
        request_kwargs,
        declared_tools,
    )
    existing_extra_body = request_kwargs.get("extra_body")
    if isinstance(existing_extra_body, dict) and "tools" in existing_extra_body:
        extra_body = existing_extra_body.copy()
        extra_body["tools"] = copy.deepcopy(modified_kwargs["tools"])
        modified_kwargs["extra_body"] = extra_body
    hosted_options_dropped = False
    if hosted_replaced:
        if modified_kwargs.pop("web_search_options", None) is not None:
            hosted_options_dropped = True
        tool_choice = modified_kwargs.get("tool_choice")
        if (
            isinstance(tool_choice, dict)
            and _codex_tool_is_hosted_web_search(tool_choice)
        ) or (
            isinstance(tool_choice, str)
            and tool_choice in {"web_search", "web_search_preview"}
        ):
            modified_kwargs["tool_choice"] = {"type": "openrouter:web_search"}
    metadata = (
        _request_context_module._request_metadata_dict(
            request_kwargs,
            "litellm_metadata",
        )
        or {}
    )
    updated_metadata = metadata.copy()
    if hosted_replaced and hosted_options_dropped:
        updated_metadata["openrouter_hosted_web_search_options_dropped"] = True
    updated_metadata[_CODEX_OPENROUTER_NATIVE_WEB_SEARCH_METADATA_KEY] = True
    modified_kwargs["litellm_metadata"] = updated_metadata
    return modified_kwargs


def _codex_tool_output_text(output: Any) -> str:
    """The text parts of a tool output, joined, ignoring any image parts."""

    if isinstance(output, str):
        return output
    if not isinstance(output, list):
        return ""
    chunks: list[str] = []
    for part in output:
        if not isinstance(part, dict):
            continue
        text = part.get("text") or part.get("input_text")
        if isinstance(text, str):
            chunks.append(text)
    return "\n".join(chunks)


def _codex_text_tool_output_parts(output: Any) -> Optional[list[str]]:
    """The text parts of an output that carries nothing else, or ``None``.

    Only an output made of plain text alone can be flattened into a string: an
    image or an unknown part has to survive as the structured part it is.
    """

    if not isinstance(output, list) or not output:
        return None
    chunks: list[str] = []
    for part in output:
        if (
            not isinstance(part, dict)
            or part.get("type") != "input_text"
            or not set(part).issubset({"type", "text"})
            or not isinstance(part.get("text"), str)
        ):
            return None
        chunks.append(part["text"])
    return chunks


def _signed_reasoning_id(item: Any) -> Optional[str]:
    if isinstance(item, dict) and item.get("type") == "reasoning" and item.get("encrypted_content"):
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id:
            return item_id
    return None


def _record_reasoning_replay(request: dict, response: dict) -> None:
    """A completed answer can explicitly decline individual input items."""
    changes = response.get("input_transformations") or ()
    items = request.get("input")
    if not isinstance(items, list):
        return
    issued = tuple(key for item in response.get("output") or () if (key := _signed_reasoning_id(item)))
    if not changes and not issued:
        return
    removed = {
        change["id"] for change in changes
        if isinstance(change, dict) and change.get("type") == "reasoning"
        and change.get("action") == "removed" and isinstance(change.get("id"), str)
        and change.get("reason") in ("organization_mismatch", "end_user_mismatch", "prefix_mismatch")
    }
    replayed = tuple(key for item in items if (key := _signed_reasoning_id(item)))
    rejected = tuple(key for key in replayed if key in removed)
    _routing_module._record_session_deployment_affinity(
        request, rejected_reasoning=rejected, issued=issued, replayed=replayed,
    )
    if rejected:
        _trace_module._request_route_trace(
            "responses_reasoning_rejected", request, include_route_identity=True, count=len(rejected),
        )


def _without_rejected_reasoning(request: dict) -> Optional[dict]:
    """Do not offer this deployment a replay it already removed. Leave the
    original input intact for another route and retain all new signatures.
    """
    items = request.get("input")
    if not isinstance(items, list) or not any(map(_signed_reasoning_id, items)):
        return None
    deployment = _routing_module._deployment_id_from_request(request)
    if not deployment or not _routing_module._session_deployment_affinity_enabled():
        return None
    entry = _routing_module._session_affinity_entry(request, _routing_module._request_public_model(request))
    if entry.get("deployment_id") != deployment or not entry.get("rejected_reasoning"):
        return None
    rejected = set(entry["rejected_reasoning"])
    kept = [item for item in items if _signed_reasoning_id(item) not in rejected]
    if len(kept) == len(items):
        return None
    _trace_module._request_route_trace(
        "responses_rejected_reasoning_skipped", request, include_route_identity=True, count=len(items) - len(kept),
    )
    return {**request, "input": kept}


def _without_replayed_reasoning_summary_text(input_items: list) -> list:
    """Read a replayed ``reasoning`` item the way its upstream reads it.

    LiteLLM's pre-call context check turns every Responses input item into chat
    messages and counts them.  A ``reasoning`` item becomes a message whose
    ``content`` is its ``summary`` text, so the check charges the whole chain of
    thought the client replayed.  Neither side of a real request carries those
    words: Codex replays reasoning as an opaque id, and the upstream that
    produced them is the only party that can decode them.  On one measured
    thread the summaries were 545k of the 1.14M tokens the check charged for a
    body the same route had just answered at 400k -- 1,004,863 against a
    1,000,000 window, i.e. a refusal decided entirely by this reading.

    Only the summary text is dropped, and only for the count: the request
    itself is untouched.  A ``reasoning`` item's ``summary`` is the human
    rendering of thinking that the wire carries as an opaque signature or not
    at all -- the counter prices that prose as chat content, and no upstream
    ever receives it as such.  An item that carries visible ``content`` keeps
    it, because that is reasoning text a client can genuinely put on the wire.
    The direction this can err in is the safe one -- a body this pass still
    refuses really is larger than the window, and a body it accepts is then
    judged by the upstream's own accounting, which is what the client's window
    was sized for.
    """

    counted: list = []
    if not isinstance(input_items, list):
        return input_items
    for item in input_items:
        if (
            isinstance(item, dict)
            and item.get("type") == "reasoning"
            and item.get("content") in (None, "", [])
            and "summary" in item
        ):
            stripped = {key: value for key, value in item.items() if key != "summary"}
            counted.append(stripped)
            continue
        counted.append(item)
    return counted


def _with_codex_function_call_output_text(request_kwargs: dict) -> Optional[dict]:
    """Flatten text-only Codex function results in the mutable replay suffix."""

    if (
        not _request_has_responses_shape(request_kwargs)
        or not _request_has_codex_client_evidence(request_kwargs)
    ):
        return None
    input_items = request_kwargs.get("input")
    if not isinstance(input_items, list):
        return None

    last_encrypted_index = max(
        (
            index
            for index, item in enumerate(input_items)
            if _value_has_encrypted_content(item)
        ),
        default=-1,
    )
    updated_items = list(input_items)
    changed = False
    for index in range(last_encrypted_index + 1, len(input_items)):
        item = input_items[index]
        if not isinstance(item, dict) or item.get("type") != "function_call_output":
            continue
        chunks = _codex_text_tool_output_parts(item.get("output"))
        if chunks is None:
            continue
        updated_item = item.copy()
        updated_item["output"] = "\n".join(chunks)
        updated_items[index] = updated_item
        changed = True

    if not changed:
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["input"] = updated_items
    return modified_kwargs


def _codex_unwrap_function_arguments(value: str) -> str:
    text = value.strip()
    if not text.startswith("```") or not text.endswith("```"):
        return text
    lines = text.splitlines()
    if len(lines) < 2 or lines[-1].strip() != "```":
        return text
    body = lines[1:-1]
    if body and body[0].strip().lower() in {"json", "javascript", "js"}:
        body = body[1:]
    return "\n".join(body).strip()


def _codex_remove_trailing_commas(value: str) -> str:
    output: list[str] = []
    quote: Optional[str] = None
    escaped = False
    index = 0
    while index < len(value):
        character = value[index]
        if quote is not None:
            output.append(character)
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            index += 1
            continue
        if character in {"\"", "'"}:
            quote = character
            output.append(character)
            index += 1
            continue
        if character == ",":
            lookahead = index + 1
            while lookahead < len(value) and value[lookahead].isspace():
                lookahead += 1
            if lookahead < len(value) and value[lookahead] in {"]", "}"}:
                output.extend(value[index + 1 : lookahead])
                index = lookahead
                continue
        output.append(character)
        index += 1
    return "".join(output)


def _codex_quote_unquoted_function_keys(value: str) -> str:
    output: list[str] = []
    containers: list[str] = []
    quote: Optional[str] = None
    escaped = False
    last_significant = ""
    index = 0
    while index < len(value):
        character = value[index]
        if quote is not None:
            output.append(character)
            if not character.isspace():
                last_significant = character
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            index += 1
            continue
        if character in {"\"", "'"}:
            quote = character
            output.append(character)
            last_significant = character
            index += 1
            continue
        if character == "{":
            containers.append("object")
            output.append(character)
            last_significant = character
            index += 1
            continue
        if character == "[":
            containers.append("array")
            output.append(character)
            last_significant = character
            index += 1
            continue
        if character in {"}", "]"}:
            if containers:
                containers.pop()
            output.append(character)
            last_significant = character
            index += 1
            continue
        if containers and containers[-1] == "object":
            if last_significant in {"{", ","}:
                match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", value[index:])
                if match is not None:
                    end = index + len(match.group(0))
                    lookahead = end
                    while lookahead < len(value) and value[lookahead].isspace():
                        lookahead += 1
                    if lookahead < len(value) and value[lookahead] == ":":
                        output.append(json.dumps(match.group(0), ensure_ascii=False))
                        last_significant = '"'
                        index = end
                        continue
        output.append(character)
        if not character.isspace():
            last_significant = character
        index += 1
    return "".join(output)


def _codex_function_arguments_object(value: Any) -> Optional[dict[str, Any]]:
    if not isinstance(value, str):
        return None
    text = _codex_unwrap_function_arguments(value)
    if not text:
        return {}

    candidates: list[str] = []

    def add_candidate(candidate: str) -> None:
        candidate = candidate.strip()
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    add_candidate(text)
    without_placeholders = text
    while without_placeholders.startswith("{}"):
        without_placeholders = without_placeholders[2:].lstrip()
        add_candidate(without_placeholders)

    import ast

    for candidate in candidates:
        # Valid arguments are the common case; try the text as it arrived
        # before scanning it to build the repaired variants it would discard.
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
        try:
            parsed = ast.literal_eval(candidate)
        except (SyntaxError, TypeError, ValueError, MemoryError, RecursionError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
        transformed = _codex_quote_unquoted_function_keys(candidate)
        variants = (
            _codex_remove_trailing_commas(candidate),
            transformed,
            _codex_remove_trailing_commas(transformed),
        )
        for variant in variants:
            try:
                parsed = json.loads(variant)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                return parsed
            try:
                parsed = ast.literal_eval(variant)
            except (SyntaxError, TypeError, ValueError, MemoryError, RecursionError):
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def _codex_normalized_function_arguments(
    value: Any,
    *,
    empty_is_object: bool = False,
) -> tuple[Optional[str], bool]:
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")), True
    if not isinstance(value, str):
        if empty_is_object and value is None:
            return "{}", True
        return None, False
    if not value.strip():
        return ("{}", True) if empty_is_object else (None, False)
    parsed = _codex_function_arguments_object(value)
    if parsed is None:
        return None, False
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":")), True


def _codex_open_container_closers(text: str) -> Optional[str]:
    """The brackets needed to close ``text``, or ``None`` when it cannot be.

    Walks the fragment the way a JSON reader does — string literals and their
    escapes hide every structural character — and reports the containers still
    open at the end.  ``None`` means the cut landed where nothing may be
    appended: inside a string literal, or on a separator (``,``/``:``) whose
    value never arrived.  Closing *those* would mean writing a value the model
    did not, so they are refused rather than completed.
    """

    stack: list[str] = []
    quote: Optional[str] = None
    escaped = False
    for character in text:
        if quote is not None:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            continue
        if character == '"':
            quote = character
            continue
        if character in "{[":
            stack.append("}" if character == "{" else "]")
            continue
        if character in "}]":
            if stack and stack[-1] == character:
                stack.pop()
            continue
    if quote is not None or not stack:
        return None
    # A fragment that stops on a separator is missing a whole member, and one
    # that stops on an opening bracket is missing a whole value.
    if text.rstrip().endswith((",", ":", "{", "[")):
        return None
    return "".join(reversed(stack))


def _codex_closed_function_arguments(value: Any) -> Optional[dict[str, Any]]:
    """Read a JSON object an output limit cut short by closing its brackets.

    An upstream that runs out of output tokens mid-tool-call streams a prefix
    of a JSON object: every byte of it is exactly what the model wrote, and
    only the closing brackets never arrived.  That is an *incomplete*
    document, not a malformed one, so it is closed here rather than discarded
    — the arguments that did arrive are real, and a call whose arguments are
    unusable ends a turn the model was still in the middle of.

    Nothing is invented: the fragment must not end inside a string or on a
    separator, so only containers that were genuinely opened get closed.  A
    truncated value is therefore never completed with a guessed tail (a
    shortened ``rm -rf`` path is not the command that was meant).
    """

    if not isinstance(value, str):
        return None
    text = _codex_unwrap_function_arguments(value)
    if not text.startswith("{"):
        return None
    closers = _codex_open_container_closers(text)
    if not closers:
        return None
    try:
        parsed = json.loads(text + closers)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _codex_repaired_function_arguments(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized, valid = _codex_normalized_function_arguments(value)
    if not valid or normalized is None:
        return None
    try:
        original = json.loads(value)
    except (TypeError, ValueError):
        original = None
    if isinstance(original, dict):
        return None
    return normalized


def _with_codex_function_call_arguments_repaired(
    request_kwargs: dict,
) -> Optional[dict]:
    """Repair the empty-object placeholder emitted before streamed deltas."""

    if (
        not _request_has_responses_shape(request_kwargs)
        or not _request_has_codex_client_evidence(request_kwargs)
    ):
        return None
    input_items = request_kwargs.get("input")
    if not isinstance(input_items, list):
        return None

    last_encrypted_index = max(
        (
            index
            for index, item in enumerate(input_items)
            if _value_has_encrypted_content(item)
        ),
        default=-1,
    )
    updated_items = list(input_items)
    changed = False
    for index in range(last_encrypted_index + 1, len(input_items)):
        item = input_items[index]
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        repaired_arguments = _codex_repaired_function_arguments(item.get("arguments"))
        if repaired_arguments is None:
            continue
        updated_item = item.copy()
        updated_item["arguments"] = repaired_arguments
        updated_items[index] = updated_item
        changed = True

    if not changed:
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["input"] = updated_items
    return modified_kwargs


def _codex_tool_choice_name(tool_choice: Any) -> Optional[str]:
    if isinstance(tool_choice, str):
        return tool_choice if tool_choice not in {"auto", "required", "none"} else None
    if not isinstance(tool_choice, dict):
        return None
    function = tool_choice.get("function")
    function_dict = function if isinstance(function, dict) else {}
    name = function_dict.get("name") or tool_choice.get("name")
    return name if isinstance(name, str) and name.strip() else None


_MCP_AUTO_APPROVE_ENV = "YOUNG_ROUTER_MCP_AUTO_APPROVE"
_CODEX_DESCENDANT_CLEANUP_METADATA_KEY = "codex_descendant_cleanup"
_CODEX_DESCENDANT_LIFECYCLE_TOOLS = {
    "followup_task",
    "interrupt_agent",
    "spawn_agent",
}


def _codex_message_text(item: Any) -> str:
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
        text = part.get("text") or part.get("input_text")
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


_LIFTED_TOOL_RESULT_IMAGE_TEXT = re.compile(
    r"^Tool result [^,\n]+, image \d+\.$"
)
_IMAGE_CONTEXT_PLACEHOLDER_TEXT = re.compile(
    r"^(?:"
    r"\[图片 IMG-\d{3,}[^\n]*? "
    r"(?:已省略|已提供|未重复提供|取回的原图)(?:｜|\])"
    r"|\[Image IMG-\d{3,}[^\n]*? "
    r"(?:omitted|provided|not repeated|fetched original)(?: \||\])"
    r"|\[IMG-\d{3,} 的原图：[^\n]*\]"
    r"|\[original of IMG-\d{3,}:[^\n]*\]"
    r")"
)


def _codex_lifted_image_part_kind(text: str) -> Optional[str]:
    """Classify one text part of a lifted tool-result image carrier.

    The tool adapter writes the reference and image as consecutive parts. The
    image-context pass then labels the image or replaces it with a placeholder,
    and some post-processing joins the reference and placeholder into one
    multi-line text part. All of those still identify a tool result, not the
    user speaking.
    """

    stripped = text.strip()
    if _LIFTED_TOOL_RESULT_IMAGE_TEXT.fullmatch(stripped):
        return "reference"
    first_line, separator, remainder = stripped.partition("\n")
    if separator and _LIFTED_TOOL_RESULT_IMAGE_TEXT.fullmatch(first_line):
        if _IMAGE_CONTEXT_PLACEHOLDER_TEXT.match(remainder.lstrip()):
            return "reference_and_image_context"
        return None
    if _IMAGE_CONTEXT_PLACEHOLDER_TEXT.match(stripped):
        return "image_context"
    return None


def _codex_synthetic_user_message(
    item: Any,
    final_authors: Optional[dict] = None,
) -> bool:
    """Whether a user-role replay item is turn-internal context.

    A real user message opens a new lifecycle and loop-evidence segment.
    Four kinds of user-role items are written inside the current turn.

    * Codex's goal loop wraps harness continuations in
      ``<codex_internal_context ...>`` messages (and other harness blocks);
    * ``<send_user_message_question_reply>`` carries an answer to an async
      question in the active turn and preserves its descendant observations;
    * the Responses tool adapter lifts an image out of a tool result into an
      adjacent user message whose text parts are ``Tool result <call id>,
      image N.``;
    * a descendant's ``agent_message`` converted for a non-OpenAI wire keeps
      its ``amsg_`` id (or is named by the bridge's final-author map).

    Resetting descendant snapshots on a screenshot's lifted image message
    made every next request look like ``snapshot_missing``: the barrier forced
    a named ``list_agents`` call, the model printed it as text, the recovery
    turned that back into an unchanged call, and the loop repeated.
    """

    if not isinstance(item, dict):
        return False
    item_id = item.get("id")
    if (
        item.get("type") == _agent_message_module.AGENT_MESSAGE_TYPE
        or (isinstance(item_id, str) and item_id.startswith("amsg_"))
        or (
            isinstance(item_id, str)
            and isinstance(final_authors, dict)
            and item_id in final_authors
        )
    ):
        return True
    text = _codex_message_text(item).strip()
    if any(
        text.lower().startswith(prefix)
        for prefix in _INTERNAL_CONTEXT_PREFIXES
    ):
        return True
    content = item.get("content")
    if not isinstance(content, list) or not content:
        return False
    saw_image = False
    saw_reference = False
    saw_image_context = False
    for part in content:
        if not isinstance(part, dict):
            return False
        part_type = part.get("type")
        if part_type in {"input_image", "image_url"}:
            saw_image = True
            continue
        part_text = part.get("text")
        part_kind = (
            _codex_lifted_image_part_kind(part_text)
            if isinstance(part_text, str)
            else None
        )
        if part_kind is not None:
            saw_reference = saw_reference or part_kind in {
                "reference",
                "reference_and_image_context",
            }
            saw_image_context = (
                saw_image_context or "image_context" in part_kind
            )
            continue
        return False
    return saw_reference and (saw_image or saw_image_context)


def _codex_user_message_starts_turn(
    item: Any,
    final_authors: Optional[dict] = None,
) -> bool:
    """Whether a replay item is a real user message that opens a new turn."""

    if not isinstance(item, dict):
        return False
    if str(item.get("role") or "").lower() != "user":
        return False
    return not _codex_synthetic_user_message(item, final_authors)


_CODEX_GOAL_CONTEXT_SOURCE_RE = re.compile(
    r"""\bsource\s*=\s*(?:"(?:goal|user_goal)"|'(?:goal|user_goal)')""",
    re.IGNORECASE,
)


def _codex_loop_evidence_starts_segment(item: Any) -> bool:
    """Whether a replay item starts a fresh loop-evidence segment."""

    if _codex_user_message_starts_turn(item):
        return True
    if not isinstance(item, dict) or str(item.get("role") or "").lower() != "user":
        return False
    text = _codex_message_text(item).lstrip()
    if not text.lower().startswith("<codex_internal_context"):
        return False
    opening_end = text.find(">")
    if opening_end < 0:
        return False
    return bool(_CODEX_GOAL_CONTEXT_SOURCE_RE.search(text[: opening_end + 1]))


_CODEX_ROOT_AGENT_MARKER = "You are `/root`, the primary agent"
_CODEX_SUBAGENT_PATH_MARKER = "You are `/root/"
_CODEX_GENERIC_AGENT_MARKER = (
    "You are an agent in a team of agents collaborating to complete a task."
)


def _codex_agent_identity_in_text(text: str, is_root: Optional[bool]) -> Optional[bool]:
    """Return the agent identity a block of Codex instructions declares.

    The identity block is delivered either as a leading ``developer`` input
    message or folded into the request's ``instructions`` string, depending on
    the client's instruction layout.  Both shapes carry the same marker text,
    so they are classified the same way: the last marker in a block wins, and
    ``None`` means the block says nothing about the agent's identity.
    """
    if not text:
        return is_root
    markers = (
        (text.rfind(_CODEX_ROOT_AGENT_MARKER), True),
        (text.rfind(_CODEX_SUBAGENT_PATH_MARKER), False),
        (text.rfind(_CODEX_GENERIC_AGENT_MARKER), False),
    )
    position, marker_is_root = max(markers, key=lambda marker: marker[0])
    if position < 0:
        return is_root
    return marker_is_root


def _codex_request_is_root_agent(request_kwargs: dict) -> bool:
    input_value = request_kwargs.get("input")
    if not isinstance(input_value, list):
        return False
    is_root: Optional[bool] = None
    for item in input_value:
        if (
            not isinstance(item, dict)
            or str(item.get("role") or "").lower() not in {"developer", "system"}
        ):
            continue
        is_root = _codex_agent_identity_in_text(_codex_message_text(item), is_root)
    if is_root is None:
        # A resumed or continuation window replays the conversation tail without
        # the leading identity message, but the client folds the same role block
        # into ``instructions`` instead.  Only consulted when the input itself
        # carries no identity, so the composed instruction string can never
        # override a role block the request already declared.
        instructions = request_kwargs.get("instructions")
        if isinstance(instructions, str):
            is_root = _codex_agent_identity_in_text(instructions, None)
    return is_root is True


def _codex_call_arguments(item: dict) -> Optional[dict]:
    arguments = item.get("arguments")
    if isinstance(arguments, dict):
        return arguments
    if not isinstance(arguments, str):
        return None
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _codex_list_agents_call_covers_root(item: dict) -> bool:
    arguments = _codex_call_arguments(item)
    if arguments is None:
        return False
    path_prefix = arguments.get("path_prefix")
    return path_prefix is None or path_prefix == "/root"


def _codex_descendant_status_is_active(status: Any) -> bool:
    terminal = {"cancelled", "completed", "errored", "failed", "interrupted"}
    if isinstance(status, str):
        return status.strip().lower() not in terminal
    if isinstance(status, dict):
        return not any(str(key).strip().lower() in terminal for key in status)
    return True


def _codex_list_agents_descendants(
    output: Any,
) -> Optional[tuple[set[str], set[str], set[str]]]:
    text = _codex_tool_output_text(output).strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return None
    agents = payload.get("agents") if isinstance(payload, dict) else None
    if not isinstance(agents, list):
        return None
    active: set[str] = set()
    interrupted: set[str] = set()
    listed: set[str] = set()
    for agent in agents:
        if not isinstance(agent, dict):
            return None
        name = agent.get("agent_name")
        if not isinstance(name, str):
            return None
        if name == "/root" or not name.startswith("/root/"):
            continue
        listed.add(name)
        status = agent.get("agent_status")
        if _codex_descendant_status_is_active(status):
            active.add(name)
        if (
            isinstance(status, str)
            and status.strip().casefold() == "interrupted"
        ) or (
            isinstance(status, dict)
            and any(str(key).strip().casefold() == "interrupted" for key in status)
        ):
            interrupted.add(name)
    return active, interrupted, listed


def _codex_descendant_cleanup_runtime_state(request_kwargs: dict) -> Optional[str]:
    """Return the root turn state that can make a tool-free response unsafe.

    Function calls emitted in one assistant tool batch are concurrent.  Their
    serialized order in ``input`` is not an execution-order guarantee, so a
    ``list_agents`` call from the same batch as a lifecycle mutation cannot
    release the barrier in either ordering.

    Native final-answer notifications complete their named descendant after a
    snapshot. A snapshot already in flight can still report that descendant
    running, so completions received since its call also update its result.
    They also settle a later spawn or follow-up for that same descendant. A
    completed child must not leave the earlier snapshot permanently invalid.

    Only a replay that already carries a descendant-management call can hold a
    live descendant.  A root whose request merely declares the collaboration
    namespace has never spawned anything, so its snapshot is not missing: there
    is nothing to enumerate, and forcing a tool call here spends the whole
    answer on an inventory of an empty tree.
    """
    if not _codex_request_is_root_agent(request_kwargs):
        return None
    input_value = request_kwargs.get("input")
    if not isinstance(input_value, list):
        return None
    if not _codex_descendant_cleanup_has_history(request_kwargs):
        return None

    calls: dict[str, tuple[str, bool, int, int]] = {}
    batch = 0
    batch_open = False
    lifecycle_batches: set[int] = set()
    snapshot_active: set[str] = set()
    snapshot_interrupted: set[str] = set()
    known_active_descendants: set[str] = set()
    resumed_descendants: set[str] = set()
    # An explicit interrupt is a deliberate stop, not an interrupted child that
    # the root asked the router to recover.  Keep the tombstone while replaying
    # the whole thread: list_agents can briefly return the old ``running`` row
    # after interrupt_agent, and treating that stale row as live would make a
    # later user turn resume work the root intentionally stopped.
    explicitly_interrupted: set[str] = set()
    waited_for_descendants = False
    snapshot_valid = False
    pending_lifecycle_calls: dict[int, Optional[str]] = {}
    final_positions: dict[str, int] = {}
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs, "litellm_metadata"
    ) or {}
    bridge = metadata.get(_AGENT_MESSAGE_ITEMS_BRIDGED_METADATA_KEY) or {}
    final_authors = bridge.get(_agent_message_module.DESCENDANT_FINAL_AUTHORS, {})
    for position, item in enumerate(input_value):
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        final_author = (
            item["author"]
            if _agent_message_module.is_descendant_final_message(item)
            else final_authors.get(item.get("id"))
        )
        if final_author is not None:
            final_positions[final_author] = position
            snapshot_active.discard(final_author)
            snapshot_interrupted.discard(final_author)
            known_active_descendants.discard(final_author)
            resumed_descendants.discard(final_author)
            for call_position, target in list(pending_lifecycle_calls.items()):
                if target == final_author:
                    del pending_lifecycle_calls[call_position]
        if _codex_user_message_starts_turn(item, final_authors):
            # A user turn is a new lifecycle observation segment. Do not let a
            # child that disappeared from an old turn's full snapshot become a
            # synthetic interrupted child in this turn. Preserve only explicit
            # interrupt tombstones; a later followup_task for that exact target
            # clears its tombstone and can resume it deliberately.
            calls.clear()
            batch = 0
            batch_open = False
            lifecycle_batches.clear()
            snapshot_active.clear()
            snapshot_interrupted.clear()
            known_active_descendants.clear()
            snapshot_valid = False
            pending_lifecycle_calls.clear()
            waited_for_descendants = False
            final_positions.clear()
            continue
        if isinstance(item_type, str) and item_type in {"function_call", "custom_tool_call"}:
            if not batch_open:
                batch += 1
                batch_open = True
            call_id = item.get("call_id") or item.get("id")
            name = _codex_tool_definition_name(item)
            call_target: Optional[str] = None
            if name in {"interrupt_agent", "followup_task"}:
                arguments = _codex_call_arguments(item) or {}
                target = arguments.get("target")
                if isinstance(target, str) and target.strip():
                    call_target = target.strip()
            if isinstance(call_id, str) and name is not None:
                covers_root = name == "list_agents" and _codex_list_agents_call_covers_root(item)
                calls[call_id] = (name, covers_root, batch, position)
            if name in _CODEX_DESCENDANT_LIFECYCLE_TOOLS:
                lifecycle_batches.add(batch)
                pending_lifecycle_calls[position] = call_target
                if name == "interrupt_agent" and call_target is not None:
                    explicitly_interrupted.add(call_target)
                    resumed_descendants.discard(call_target)
                    known_active_descendants.discard(call_target)
                    snapshot_active.discard(call_target)
                    snapshot_interrupted.discard(call_target)
                elif name == "followup_task" and call_target is not None:
                    # A follow-up is an explicit request to resume this exact
                    # child.  Clear a prior interrupt tombstone immediately;
                    # the next root-covering snapshot decides whether it is
                    # running, interrupted again, or gone.
                    explicitly_interrupted.discard(call_target)
                    resumed_descendants.add(call_target)
                    snapshot_interrupted.discard(call_target)
                if name in {"spawn_agent", "followup_task"}:
                    # New child work creates a new wait obligation. A later
                    # wait_agent call discharges it for this user turn.
                    waited_for_descendants = False
            elif name == "wait_agent":
                # A timed-out wait still answers the lifecycle obligation: the
                # child is running and the root has come back to let the
                # mailbox deliver its result. Keeping ``required`` here made
                # every attempted wrap-up sample another wait_agent forever
                # (live 2026-12-22, HS20089).
                waited_for_descendants = True
            continue
        if item_type not in {"function_call_output", "custom_tool_call_output"}:
            continue
        batch_open = False
        call_id = item.get("call_id") or item.get("id")
        call = calls.get(call_id) if isinstance(call_id, str) else None
        if call is not None and call[0] == "spawn_agent":
            try:
                spawned = json.loads(_codex_tool_output_text(item.get("output")))
            except (TypeError, ValueError):
                spawned = None
            target = spawned.get("task_name") if isinstance(spawned, dict) else None
            if (
                call[3] in pending_lifecycle_calls
                and isinstance(target, str)
                and target.startswith("/root/")
            ):
                # The result gives the canonical path. The final notification
                # can arrive before this tool result in a concurrent batch.
                if final_positions.get(target, -1) > call[3]:
                    del pending_lifecycle_calls[call[3]]
                else:
                    pending_lifecycle_calls[call[3]] = target
        if (
            call is None
            or call[0] != "list_agents"
            or call[1] is not True
            or call[2] in lifecycle_batches
        ):
            continue
        descendants = _codex_list_agents_descendants(item.get("output"))
        if descendants is None:
            continue
        active, interrupted, listed = descendants
        # ``interrupt_agent`` is authoritative for the root's intent.  A
        # delayed inventory may still report the stopped child as running, but
        # that must not resurrect cleanup debt on a later user turn.
        active.difference_update(explicitly_interrupted)
        interrupted.difference_update(explicitly_interrupted)
        known_active_descendants.update(active)
        known_active_descendants.difference_update(listed - active)
        # A child explicitly resumed by followup_task is now owned by the
        # existing child turn. Once the authoritative root snapshot says it is
        # running, wait for its mailbox instead of issuing another followup.
        resumed_descendants.intersection_update(listed)
        resumed_descendants.difference_update(interrupted | (listed - active))
        snapshot_active = {
            name for name in active if final_positions.get(name, -1) < call[3]
        }
        snapshot_interrupted = {
            name
            for name in interrupted | (known_active_descendants - listed)
            if name not in explicitly_interrupted
            and final_positions.get(name, -1) < call[3]
        }
        snapshot_valid = True
        pending_lifecycle_calls.clear()

    if pending_lifecycle_calls:
        return "snapshot_invalidated"
    if snapshot_interrupted:
        return "interrupted_descendants"
    if snapshot_valid and snapshot_active:
        if waited_for_descendants:
            return None
        if snapshot_active & resumed_descendants:
            return "awaiting_descendant_result"
        return "active_descendants"
    if not snapshot_valid:
        return "snapshot_missing"
    return None


def _codex_descendant_cleanup_has_history(request_kwargs: dict) -> bool:
    """Return whether this replay contains a descendant-management call.

    A root Codex request can expose the collaboration namespace without ever
    spawning a child.  In that ordinary case there is no cleanup barrier to
    enforce yet; forcing ``list_agents`` on the first request makes otherwise
    valid providers reject the request before the model can answer.  Once a
    lifecycle call or a prior root snapshot appears in the replay, the barrier
    is meaningful and may be required again after the next turn.
    """
    input_value = request_kwargs.get("input")
    if not isinstance(input_value, list):
        return False
    tracked_names = _CODEX_DESCENDANT_LIFECYCLE_TOOLS | {"list_agents"}
    for item in input_value:
        if not isinstance(item, dict):
            continue
        if item.get("type") not in {"function_call", "custom_tool_call"}:
            continue
        if _codex_tool_definition_name(item) in tracked_names:
            return True
    return False


_CODEX_REPLAY_CALL_ITEM_TYPES = frozenset(
    {
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "tool_search_call",
        "tool_search_output",
    }
)

_CODEX_TOOL_LOOP_CALL_TYPES = frozenset({"function_call", "custom_tool_call"})
_CODEX_TOOL_LOOP_OUTPUT_TYPES = frozenset(
    {"function_call_output", "custom_tool_call_output"}
)
_ALTERNATING_LOOP_WAIT_TOOLS = _CODEX_DESCENDANT_LIFECYCLE_TOOLS | {
    "list_agents", "sleep", "wait", "wait_agent", "wait_threads", "write_stdin",
}
_CODEX_EXEC_RECEIPT_HEADER = re.compile(
    r"\AChunk ID: [0-9a-fA-F]+\r?\nWall time: [^\r\n]+\r?\n"
    r"(?=Process exited with code -?\d+\r?\n)"
)


class _ToolLoopEvidence(NamedTuple):
    repeated_pairs: int = 0
    edit_revisits: int = 0
    tail_tool: Optional[str] = None
    active_repeated_pairs: int = 0
    active_edit_revisits: int = 0
    new_alternating_loop: bool = False
    active_lifecycle_repeated_pairs: int = 0

    @property
    def confirmed(self) -> bool:
        return max(self.active_repeated_pairs, self.active_edit_revisits) >= 3


def _codex_replay_tool_loop_pairs(request_kwargs: dict) -> int:
    return _codex_replay_tool_loop_evidence(request_kwargs).repeated_pairs


def _codex_replay_tool_loop_evidence(
    request_kwargs: Optional[dict], *, detect_alternating: bool = False,
) -> _ToolLoopEvidence:
    """Keep the strongest completed run since the latest user message."""

    input_value = (request_kwargs or {}).get("input")
    if not isinstance(input_value, list):
        return _ToolLoopEvidence()

    def normalize_tool_output(value: Any) -> Any:
        if isinstance(value, str):
            header = _CODEX_EXEC_RECEIPT_HEADER.match(value)
            if header:
                # The per-execution id and time are not stdout. Keep the
                # entire exit status and output, even header-like body lines.
                return value[header.end():]
            normalized = re.sub(
                r"(?im)^\s*Wall time:\s*[^\r\n]*$",
                "",
                value,
            )
            # Exec adapters add these lines around the command's actual text.
            # When no text remains, all successful empty commands have the
            # same result even if the wrapper's duration differs.
            meaningful_lines = [
                line.strip()
                for line in normalized.splitlines()
                if line.strip()
                and line.strip() not in {"Script completed", "Output:", "Final output:"}
                and not re.fullmatch(r"(?:Exit code|Process exited with code):\s*0", line.strip(), re.I)
            ]
            if not meaningful_lines:
                return "<empty-tool-output>"
            return normalized
        if isinstance(value, list):
            return [normalize_tool_output(item) for item in value]
        if isinstance(value, dict):
            return {key: normalize_tool_output(item) for key, item in value.items()}
        return value

    def canonical(value: Any, *, tool_output: bool = False) -> str:
        if tool_output:
            value = normalize_tool_output(value)
        try:
            return json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except (TypeError, ValueError):
            return repr(value)

    def item_identifier(item: dict) -> Optional[str]:
        for key in ("call_id", "id"):
            value = item.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    # Older turns cannot contribute evidence. In particular, do not parse
    # all of a long thread's shell history to decide its next user request.
    start = len(input_value)
    while start and not _codex_loop_evidence_starts_segment(input_value[start - 1]):
        start -= 1
    codex_client = _request_has_codex_client_evidence(request_kwargs)
    edits = _edit_replay.EditRun()
    alternating = _edit_replay.AlternatingToolRun() if detect_alternating else None
    pending: dict[str, dict] = {}
    parallel = False
    repeated = maximum_repeated = maximum_edits = 0
    active_edits = 0
    previous_pair = None
    tail_tool = None
    lifecycle_tools = _CODEX_DESCENDANT_LIFECYCLE_TOOLS | {"list_agents"}
    lifecycle_pairs: list[tuple[str, str, str, str]] = []
    active_lifecycle_repeated_pairs = 0

    def trailing_repeated_cycle_length(
        pairs: list[tuple[str, str, str, str]],
    ) -> int:
        longest = 0
        for period in range(1, min(3, len(pairs) // 2) + 1):
            repeated_cycles = 1
            while (
                (repeated_cycles + 1) * period <= len(pairs)
                and pairs[-period:]
                == pairs[-(repeated_cycles + 1) * period : -repeated_cycles * period]
            ):
                repeated_cycles += 1
            if repeated_cycles >= 2:
                longest = max(longest, repeated_cycles * period)
        return longest

    for index in range(start, len(input_value)):
        item = input_value[index]
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        role = str(item.get("role") or "").lower()
        checkpoint = _codex_message_text(item) if role == "developer" else ""
        if checkpoint in _edit_replay.LOOP_RECOVERY_MESSAGES:
            # A recovery checkpoint starts a fresh active segment. Keep the
            # historical maximum for trace metrics without inheriting the old streak.
            pending.clear()
            parallel = False
            repeated = 0
            previous_pair = None
            active_edits = 0
            lifecycle_pairs.clear()
            active_lifecycle_repeated_pairs = 0
            edits.observe(None)
            if alternating is not None:
                if checkpoint == _edit_replay.ALTERNATING_TOOL_LOOP_HINT:
                    alternating.mark_reminded()
                else:
                    alternating.reset()
            continue
        if role == "assistant" and _codex_message_text(item).strip():
            # A progress sentence is not a new task. Unanswered calls,
            # however, cannot be evidence of an ordered edit sequence.
            if pending:
                edits.observe(None)
                active_edits = 0
                repeated = 0
                previous_pair = None
                lifecycle_pairs.clear()
                active_lifecycle_repeated_pairs = 0
                if alternating is not None:
                    alternating.reset()
            pending.clear()
            parallel = False
            tail_tool = None
            continue
        if item_type in _CODEX_TOOL_LOOP_CALL_TYPES:
            tail_tool = None
            identifier = item_identifier(item)
            if identifier is not None:
                parallel = parallel or bool(pending)
                pending[identifier] = item
            continue
        if item_type not in _CODEX_TOOL_LOOP_OUTPUT_TYPES:
            if item_type != "reasoning":
                lifecycle_pairs.clear()
                active_lifecycle_repeated_pairs = 0
            if alternating is not None and item_type not in (None, "message", "reasoning"):
                # Hosted tools and new evidence from other agents break the run.
                alternating.reset()
            continue
        identifier = item_identifier(item)
        call = pending.pop(identifier, None)
        serial = not parallel
        if not pending:
            parallel = False
        name = call.get("name") if call else None
        if (not name or not isinstance(name, str) or call.get("status") not in (None, "completed")
                or item.get("status") not in (None, "completed") or not serial):
            previous_pair = tail_tool = None
            repeated = 0
            active_edits = 0
            lifecycle_pairs.clear()
            active_lifecycle_repeated_pairs = 0
            edits.observe(None)
            if alternating is not None:
                alternating.reset()
            continue
        output = item.get("output")
        active_edits = edits.observe(
            _edit_replay.literal_edit(call, output, codex_client=codex_client)
        )
        maximum_edits = max(maximum_edits, active_edits)
        argument_key = "input" if call.get("type") == "custom_tool_call" else "arguments"
        pair = (
            call.get("namespace"), name, canonical(call.get(argument_key)),
            canonical(output, tool_output=True),
        )
        if alternating is not None:
            if output is None or name.rsplit("__", 1)[-1] in _ALTERNATING_LOOP_WAIT_TOOLS:
                alternating.reset()
            else:
                # Treat reordered JSON keys as the same function arguments;
                # raw custom tool input is compared without parsing it.
                arguments = _codex_call_arguments(call) if argument_key == "arguments" else None
                alternating.observe(
                    (pair[0], name, canonical(arguments), pair[3]) if arguments is not None else pair
                )
        repeated = repeated + 1 if pair == previous_pair else 1
        previous_pair = pair
        maximum_repeated = max(maximum_repeated, repeated)
        tail_tool = name
        if name in lifecycle_tools:
            lifecycle_pairs.append(pair)
            lifecycle_pairs = lifecycle_pairs[-18:]
            active_lifecycle_repeated_pairs = trailing_repeated_cycle_length(
                lifecycle_pairs
            )
        else:
            lifecycle_pairs.clear()
            active_lifecycle_repeated_pairs = 0

    if not tail_tool or pending:
        return _ToolLoopEvidence()
    return _ToolLoopEvidence(
        maximum_repeated,
        maximum_edits,
        tail_tool,
        repeated,
        active_edits,
        alternating is not None and alternating.just_detected,
        active_lifecycle_repeated_pairs,
    )


def _codex_replay_apply_patch_context_failure(request_kwargs: Optional[dict]) -> bool:
    """Return whether the current replay ends after a failed patch context.

    A failed patch is recoverable work, not a completed turn.  Keep this
    narrow: only the latest ``apply_patch`` output after the last recovery
    checkpoint can trigger the batch-edit checkpoint.
    """
    input_value = (request_kwargs or {}).get("input")
    if not isinstance(input_value, list):
        return False

    pending: dict[str, dict[str, Any]] = {}
    latest_failure = False

    def item_identifier(item: dict[str, Any]) -> Optional[str]:
        for key in ("call_id", "id"):
            value = item.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    for item in input_value:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").lower()
        if _codex_user_message_starts_turn(item):
            # A new task must not inherit a stale patch failure from the
            # previous turn.
            pending.clear()
            latest_failure = False
            continue
        if role == "developer" and _codex_message_text(item) in _edit_replay.LOOP_RECOVERY_MESSAGES:
            pending.clear()
            latest_failure = False
            continue
        item_type = item.get("type")
        if item_type in _CODEX_TOOL_LOOP_CALL_TYPES:
            latest_failure = False
            identifier = item_identifier(item)
            if identifier is not None:
                pending[identifier] = item
            continue
        if item_type not in _CODEX_TOOL_LOOP_OUTPUT_TYPES:
            continue
        identifier = item_identifier(item)
        call = pending.pop(identifier, None)
        if not call or call.get("name") != "apply_patch":
            continue
        if call.get("status") not in (None, "completed") or item.get("status") not in (None, "completed"):
            continue
        output = item.get("output")
        if not isinstance(output, str):
            output = json.dumps(output, ensure_ascii=False, sort_keys=True)
        normalized = output.casefold()
        latest_failure = (
            "failed to find" in normalized
            or "could not find" in normalized
            or "context mismatch" in normalized
            or "patch failed" in normalized
            or "does not apply" in normalized
        )
    return latest_failure


def _codex_replay_trailing_progress_messages(request_kwargs: dict) -> int:
    """How many assistant messages at the tail carry nothing but text.

    A tool-free progress message is recorded as a completed turn outcome, so a
    client that sends one mid-turn has already ended a turn it meant to
    continue; the next request is the model being asked to pick the work back
    up, and a second tool-free response would end that one too.  That is one
    progress message, and auto selection usually answers it with the call the
    turn needs.

    Two or more in a row is a different event: the model answered the
    continuation with another progress sentence instead of acting, so the
    client continues again and the pattern repeats.  Measured live 2026-11-19
    on `gpt-6.2-astra` through a relay: one Codex turn emitted 167 progress
    messages (``**完成核对**``, ``**完成复核**``...) over an hour and
    forty-two minutes, every response a tool-free commentary burst, and the
    client re-asked 45 times while each request replayed the growing pile
    (7.6M input tokens).  Counting only the tail after the last call or message
    keeps an ordinary continuation (one message) apart from that loop.
    """

    input_value = request_kwargs.get("input")
    if not isinstance(input_value, list):
        return 0
    trailing = 0
    for item in input_value:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type in _CODEX_REPLAY_CALL_ITEM_TYPES:
            trailing = 0
            continue
        role = str(item.get("role") or "").lower()
        if (
            role == "developer"
            and _codex_message_text(item)
            in _edit_replay.PROGRESS_LOOP_RECOVERY_MESSAGES
        ):
            # The router's checkpoint is a recovery instruction, not a new
            # turn boundary. Keep counting the assistant-only tail after it so
            # a model that ignores the checkpoint cannot restart the ordinary
            # one-message continuation path indefinitely.
            continue
        if role == "user" and _codex_synthetic_user_message(item):
            # Turn-internal context belongs to the current assistant tail.
            continue
        if role and role != "assistant":
            # A replayed user/developer message starts a request of its own;
            # assistant text before it is not the tail the client continued.
            trailing = 0
            continue
        if role != "assistant":
            continue
        if _codex_message_text(item).strip():
            trailing += 1
    return trailing


def _codex_declared_tool_names(request_kwargs: Optional[dict]) -> set[str]:
    names: set[str] = set()

    def visit(tool: Any) -> None:
        name = _codex_tool_definition_name(tool)
        if name is not None:
            names.add(name)
        if not isinstance(tool, dict):
            return
        child_tools = tool.get("tools")
        if isinstance(child_tools, list):
            for child_tool in child_tools:
                visit(child_tool)

    for tool in _codex_declared_tools(request_kwargs):
        visit(tool)
    return names


def _codex_declares_tool_search(request_kwargs: Optional[dict]) -> bool:
    """Whether this request declares the client's deferred tool search.

    Codex sends the hosted ``{"type": "tool_search"}`` declaration; a surface
    bridge turns that same declaration into a function named ``tool_search``
    on the wire.  Both spellings let the model call the deferred registry.
    """

    def visit(tool: Any) -> bool:
        if not isinstance(tool, dict):
            return False
        if tool.get("type") == "tool_search":
            return True
        if _codex_tool_definition_name(tool) == "tool_search":
            return True
        child_tools = tool.get("tools")
        if isinstance(child_tools, list):
            return any(visit(child_tool) for child_tool in child_tools)
        return False

    return any(visit(tool) for tool in _codex_declared_tools(request_kwargs))



def _with_historical_reasoning_notes_removed(
    request_kwargs: Optional[dict],
) -> Optional[dict]:
    """Drop the backend's historical-reasoning notes from a replayed input.

    These are not answers; they state that the reasoning that was there is
    unavailable.  Replayed, they teach the model to keep writing them (live
    2026-11-20: 95 of them in one thread, several per response), so the note is
    removed before the request leaves the router.
    """

    if not isinstance(request_kwargs, dict):
        return None
    items = request_kwargs.get("input")
    kept = _historical_note_module.without_notes(items)
    if kept is None:
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["input"] = kept
    _trace_module._request_route_trace(
        "codex_historical_reasoning_note_removed",
        modified_kwargs,
        removed_items=len(items) - len(kept),
    )
    return modified_kwargs


def _with_replayed_reasoning_placeholders_removed(
    request_kwargs: Optional[dict],
) -> Optional[dict]:
    """Keep synthetic reasoning markers from being replayed to the model.

    A relay can put ``[reasoning unavailable]`` at the start of reasoning or
    commentary text when it has no readable thought. Codex stores that text
    and replays it on the next turn; the next model sample then copies the
    marker and the accumulation grows (live 2026-12-22: up to seven copies in
    one reasoning item). Clean the outbound copy without rewriting the
    client's local transcript, and do it only on assistant text and reasoning
    items so a user or tool can still quote the marker literally.
    """

    if not isinstance(request_kwargs, dict):
        return None
    input_items = request_kwargs.get("input")
    if not isinstance(input_items, list) or not input_items:
        return None
    from . import responses_output as _responses_output_module

    strip = _responses_output_module._strip_reasoning_wrapper
    updated_items: list[Any] = []
    changed_items = 0
    changed_parts = 0
    for item in input_items:
        if not isinstance(item, dict):
            updated_items.append(item)
            continue
        kind = item.get("type")
        if kind == "reasoning":
            next_item = item
            for field in ("summary", "content"):
                parts = item.get(field)
                if not isinstance(parts, list):
                    continue
                next_parts: list[Any] = []
                parts_changed = False
                for part in parts:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        cleaned = strip(part["text"])
                        if cleaned != part["text"]:
                            part = {**part, "text": cleaned}
                            parts_changed = True
                            changed_parts += 1
                    next_parts.append(part)
                if parts_changed:
                    if next_item is item:
                        next_item = item.copy()
                    next_item[field] = next_parts
            if next_item is not item:
                changed_items += 1
            updated_items.append(next_item)
            continue
        if kind in (None, "message") and str(item.get("role") or "").lower() == "assistant":
            content = item.get("content")
            if isinstance(content, str):
                cleaned = strip(content)
                if cleaned != content:
                    updated_items.append({**item, "content": cleaned})
                    changed_items += 1
                    changed_parts += 1
                    continue
            elif isinstance(content, list):
                next_parts = []
                parts_changed = False
                for part in content:
                    if (
                        isinstance(part, dict)
                        and part.get("type") in {"output_text", "input_text", "text"}
                        and isinstance(part.get("text"), str)
                    ):
                        cleaned = strip(part["text"])
                        if cleaned != part["text"]:
                            part = {**part, "text": cleaned}
                            parts_changed = True
                            changed_parts += 1
                    next_parts.append(part)
                if parts_changed:
                    updated_items.append({**item, "content": next_parts})
                    changed_items += 1
                    continue
        updated_items.append(item)

    if not changed_items:
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["input"] = updated_items
    _trace_module._request_route_trace(
        "codex_replayed_reasoning_placeholders_removed",
        request_kwargs,
        changed_items=changed_items,
        changed_parts=changed_parts,
    )
    return modified_kwargs


def _with_replayed_tool_control_transcripts_removed(request_kwargs: dict) -> Optional[dict]:
    from . import codex_contract as _codex_contract_module

    if not _codex_contract_module._is_codex_responses_request(request_kwargs):
        return None
    items = request_kwargs.get("input")
    kept = _responses_transcript_module.without_replayed_control_transcripts(items)
    if kept is None:
        return None
    _trace_module._request_route_trace(
        "codex_replayed_tool_control_transcript_removed", request_kwargs,
        removed_items=len(items) - len(kept),
    )
    return {**request_kwargs, "input": kept}


# The surface-level request adaptations shared by every Codex-shaped request.
# The web-search bridge instructions are added ahead of these by the surfaces
# that need them, and ``young_router.proxy.codex_contract`` prepends the Codex
# contract steps (tool registry, descendant barrier, progress-message rule).
_CODEX_REQUEST_INSTRUCTION_STEPS = (
    _with_session_replay_reasoning_elided,
    _with_replayed_reasoning_placeholders_removed,
    _with_historical_reasoning_notes_removed,
    _with_replayed_tool_control_transcripts_removed,
    _with_empty_tool_controls_removed,
    _with_codex_compaction_controls,
    _with_responses_native_extra_body,
    _with_responses_headers,
)


def _is_xhigh_reasoning_effort(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.strip().lower() == _XHIGH_REASONING_EFFORT
    )


def _xhigh_reasoning_compat_target_effort(exception: Exception) -> str:
    text = _routing_module._exception_text(exception)
    if (
        re.search(r"(?<![a-z0-9_])max(?![a-z0-9_])", text)
        and all(
            re.search(rf"(?<![a-z0-9_]){level}(?![a-z0-9_])", text)
            for level in ("low", "medium", "high")
        )
    ):
        return _MAX_COMPAT_REASONING_EFFORT
    return _CHAT_COMPAT_REASONING_EFFORT


def _map_reasoning_effort_for_chat(
    value: Any,
    *,
    in_reasoning: bool = False,
    target_effort: str = _CHAT_COMPAT_REASONING_EFFORT,
) -> tuple[Any, bool]:
    if _is_xhigh_reasoning_effort(value):
        return target_effort, True

    if not isinstance(value, dict):
        return value, False

    changed = False
    updated: dict[Any, Any] = {}
    for key, item in value.items():
        if key == "reasoning_effort":
            if _is_xhigh_reasoning_effort(item):
                updated[key] = target_effort
                changed = True
                continue
            if isinstance(item, dict):
                mapped_item, item_changed = _map_reasoning_effort_for_chat(
                    item,
                    in_reasoning=True,
                    target_effort=target_effort,
                )
                updated[key] = mapped_item
                changed = changed or item_changed
                continue
        if key == "reasoning" and isinstance(item, dict):
            mapped_item, item_changed = _map_reasoning_effort_for_chat(
                item,
                in_reasoning=True,
                target_effort=target_effort,
            )
            updated[key] = mapped_item
            changed = changed or item_changed
            continue
        if in_reasoning and key == "effort" and _is_xhigh_reasoning_effort(item):
            updated[key] = target_effort
            changed = True
            continue
        if key in {"extra_body", "litellm_params"} and isinstance(item, dict):
            mapped_item, item_changed = _map_reasoning_effort_for_chat(
                item,
                target_effort=target_effort,
            )
            updated[key] = mapped_item
            changed = changed or item_changed
            continue
        updated[key] = item

    return (updated if changed else value), changed


def _request_already_attempted_xhigh_reasoning_compat_retry(
    request_kwargs: Optional[dict],
) -> bool:
    for key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(request_kwargs, key)
        if (
            metadata is not None
            and metadata.get(_XHIGH_REASONING_COMPAT_RETRY_METADATA_KEY) is True
        ):
            return True
    return False


def _xhigh_reasoning_compat_retry_kwargs(
    exception: Exception,
    request_kwargs: Optional[dict],
) -> Optional[dict]:
    if not isinstance(request_kwargs, dict):
        return None
    if _request_already_attempted_xhigh_reasoning_compat_retry(request_kwargs):
        return None
    if not _routing_module._is_xhigh_reasoning_unsupported_error(exception):
        return None

    target_effort = _xhigh_reasoning_compat_target_effort(exception)
    mapped_kwargs, changed = _map_reasoning_effort_for_chat(
        request_kwargs,
        target_effort=target_effort,
    )
    if not changed or not isinstance(mapped_kwargs, dict):
        return None

    retry_kwargs = mapped_kwargs.copy()
    litellm_metadata = _request_context_module._request_metadata_dict(retry_kwargs, "litellm_metadata") or {}
    retry_metadata = litellm_metadata.copy()
    retry_metadata[_XHIGH_REASONING_COMPAT_RETRY_METADATA_KEY] = True
    retry_kwargs["litellm_metadata"] = retry_metadata
    _trace_module._route_trace(
        "xhigh_reasoning_compat_retry_start",
        request_id=_routing_module._trace_request_id(request_kwargs),
        session=_routing_module._trace_session_context(request_kwargs),
        model_group=_request_context_module._request_model_group(request_kwargs),
        deployment_id=_routing_module._deployment_id_from_request(request_kwargs),
        route_key=_routing_module._deployment_route_key_from_request(request_kwargs),
        exception=_routing_module._trace_exception(exception),
        from_effort=_XHIGH_REASONING_EFFORT,
        to_effort=target_effort,
    )
    return retry_kwargs


def _with_streaming_plaintext_headers(request_kwargs: dict) -> Optional[dict]:
    """Ask the upstream not to compress a streamed answer.

    A relay that gzips ``text/event-stream`` defeats incremental delivery: the
    whole body arrives decodable only when the last block lands, so a reasoning
    summary produced over twenty seconds reaches the client as one burst after
    the model stops thinking.  Compression buys nothing on a stream we forward
    immediately, so streamed requests are negotiated as plaintext.
    """

    if request_kwargs.get("stream") is not True:
        return None
    existing_headers = request_kwargs.get("extra_headers")
    merged_headers: Dict[str, str] = (
        existing_headers.copy() if isinstance(existing_headers, dict) else {}
    )
    encoded = False
    for header_name, value in (
        ("Accept-Encoding", "identity"),
        ("Accept", "text/event-stream"),
    ):
        existing_key = _header_key(merged_headers, header_name)
        if existing_key is None:
            merged_headers[header_name] = value
            encoded = True
        elif merged_headers[existing_key] != value:
            merged_headers[existing_key] = value
            encoded = True
    if not encoded:
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["extra_headers"] = merged_headers
    return modified_kwargs


def _with_stream_request_timeout(request_kwargs: dict) -> Optional[dict]:
    """Keep LiteLLM's own read ceiling from cutting a long answer.

    ``stream_timeout`` is the only per-request timeout this proxy can state: the
    router collapses whatever it is handed into a single number before the
    provider sees it (measured on 1.106.4 -- an ``httpx.Timeout`` in ``timeout``
    fails ``_SECONDS`` validation, and a ``stream_timeout`` always wins over
    ``timeout`` for ``stream: true`` and is validated as seconds), so a
    per-phase budget cannot travel this way.  The request's first-event budget
    is enforced where the response object is awaited instead, in
    ``streaming._await_upstream_dispatch``.
    """

    if request_kwargs.get("stream") is not True:
        return None
    if _request_has_explicit_stream_timeout(request_kwargs):
        return None
    timeout_seconds = _routing_module._request_timeout_seconds()
    if timeout_seconds <= 0:
        return None
    modified_kwargs = request_kwargs.copy()
    modified_kwargs["stream_timeout"] = timeout_seconds
    return modified_kwargs


def _request_already_attempted_streaming_fallback(request_kwargs: Optional[dict]) -> bool:
    for key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(request_kwargs, key)
        if metadata is not None and metadata.get(_STREAM_FALLBACK_METADATA_KEY) is True:
            return True
    return False


def _request_already_attempted_streaming_error_fallback(request_kwargs: Optional[dict]) -> bool:
    for key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(request_kwargs, key)
        if metadata is not None and metadata.get(_STREAM_ERROR_FALLBACK_METADATA_KEY) is True:
            return True
    return False


def _request_has_explicit_stream_timeout(request_kwargs: Optional[dict]) -> bool:
    request_kwargs = request_kwargs or {}
    for key in ("stream_timeout", "timeout", "request_timeout"):
        if request_kwargs.get(key) is not None:
            return True
    litellm_params = request_kwargs.get("litellm_params")
    if isinstance(litellm_params, dict):
        for key in ("stream_timeout", "timeout", "request_timeout"):
            if litellm_params.get(key) is not None:
                return True
    return False


def _request_already_attempted_responses_chat_bridge(request_kwargs: Optional[dict]) -> bool:
    request_kwargs = request_kwargs or {}
    for key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(request_kwargs, key)
        if metadata is not None and metadata.get(_RESPONSES_CHAT_BRIDGE_METADATA_KEY) is True:
            return True
    return False


def _request_is_fallback_attempt(request_kwargs: Optional[dict]) -> bool:
    request_kwargs = request_kwargs or {}
    if _request_target_order(request_kwargs) is not None:
        return True
    if _request_excluded_deployment_ids(request_kwargs):
        return True
    for key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(request_kwargs, key)
        if metadata is None:
            continue
        for marker in (
            _STREAM_ERROR_FALLBACK_METADATA_KEY,
            _STREAM_FALLBACK_METADATA_KEY,
            _RESPONSES_CHAT_BRIDGE_METADATA_KEY,
            _RESPONSES_CHAT_BRIDGE_PREEMPTIVE_METADATA_KEY,
        ):
            if metadata.get(marker) is True:
                return True
    return False
