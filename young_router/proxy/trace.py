from __future__ import annotations

import math

from . import image_inputs as _image_inputs_module
from . import responses_request as _responses_request_module
from . import request_context as _request_context_module
from . import responses_execution as _responses_execution_module
from . import responses_surfaces as _responses_surfaces_module
from . import routing as _routing_module
from . import streaming as _streaming_module
from . import tools as _tools_module


from .base import (
    Any,
    Dict,
    List,
    Optional,
    _INTERNAL_CONTEXT_PREFIXES,
    _RESPONSES_BRIDGE_NAMESPACE_KEY,
    _RESPONSES_CHAT_BRIDGE_FALLBACK_REASON_KEY,
    _RESPONSES_CHAT_BRIDGE_METADATA_KEY,
    _RESPONSES_CHAT_BRIDGE_PREEMPTIVE_METADATA_KEY,
    _RESPONSES_CONTEXT_TRUNCATION_FALLBACK_METADATA_KEY,
    _RESPONSES_TOOL_ADAPTER_FALLBACK_REASON_KEY,
    _RESPONSES_TOOL_ADAPTER_METADATA_KEY,
    _RESPONSES_FUNCTION_TOOL_SCHEMA_RETRY_METADATA_KEY,
    _RESPONSES_TOOL_ADAPTER_PREEMPTIVE_METADATA_KEY,
    _RESPONSES_NATIVE_CLIENT_TOOL_PASSTHROUGH_METADATA_KEY,
    _RESPONSES_IMAGE_INPUT_SUPPORT_KEY,
    _DSH_VISION_ROUTER_ATTEMPTED_METADATA_KEY,
    _ROUTE_TRACE_LIST_SCAN_ITEMS,
    _ROUTE_TRACE_LOGGER,
    _ROUTE_TRACE_PREVIEW_CHARS_ENV,
    _ROUTE_TRACE_PREVIEW_DEFAULT_CHARS,
    _ROUTE_TRACE_PREVIEW_MAX_CHARS,
    _STREAM_ERROR_FALLBACK_METADATA_KEY,
    _STREAM_FALLBACK_METADATA_KEY,
    _STREAM_IDLE_TIMEOUT_METADATA_KEY,
    _STREAM_START_TIMEOUT_METADATA_KEY,
    _SUPPORTS_RESPONSES_CLIENT_TOOLS_KEY,
    _SUPPORTS_RESPONSES_HOSTED_TOOLS_KEY,
    _SUPPORTS_RESPONSES_WEB_SEARCH_KEY,
    _SUPPORTS_WEB_SEARCH_KEY,
    _UPSTREAM_PROTOCOL_MODE_KEY,
    _UPSTREAM_URL_SURFACE_ANTHROPIC,
    _UPSTREAM_URL_SURFACE_KEY,
    _UPSTREAM_URL_SURFACE_OPENAI_CHAT,
    _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES,
    _WEB_SEARCH_PROVIDER_DECLINED_METADATA_KEY,
    _XHIGH_REASONING_COMPAT_RETRY_METADATA_KEY,
    datetime,
    json,
    os,
    re,
    timezone,
)


def _clean_trace_text(value: str, *, limit: int = 320) -> tuple[str, bool]:
    clean = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-***", str(value or ""))
    clean = re.sub(r"(?i)bearer\s+[A-Za-z0-9._-]{8,}", "Bearer ***", clean)
    clean = re.sub(
        r"data:image/[^;,]+;base64,[A-Za-z0-9+/=]+",
        "data:image/...;base64,<redacted>",
        clean,
    )
    clean = " ".join(clean.split())
    return clean[:limit], len(clean) > limit


def _sanitize_trace_text(value: str, *, limit: int = 320) -> str:
    return _clean_trace_text(value, limit=limit)[0]


def _trace_preview_limit() -> int:
    value = os.getenv(_ROUTE_TRACE_PREVIEW_CHARS_ENV, "")
    try:
        limit = int(value)
    except (TypeError, ValueError):
        limit = _ROUTE_TRACE_PREVIEW_DEFAULT_CHARS
    return max(80, min(limit, _ROUTE_TRACE_PREVIEW_MAX_CHARS))


def _trace_block_kind(role: str, text: str) -> str:
    stripped = str(text or "").strip()
    lowered = stripped.lower()
    if any(lowered.startswith(prefix) for prefix in _INTERNAL_CONTEXT_PREFIXES):
        return "internal_context"
    if role.lower() in {"user", "human"}:
        return "user_request"
    if role:
        return role.lower()
    return "text"


def _trace_text_blocks(
    value: Any,
    *,
    role: Optional[str] = None,
    blocks: Optional[list[dict[str, Any]]] = None,
    depth: int = 0,
) -> list[dict[str, Any]]:
    if blocks is None:
        blocks = []
    if value is None or depth > 7 or len(blocks) >= 40:
        return blocks

    if isinstance(value, str):
        text, truncated = _clean_trace_text(value, limit=_trace_preview_limit())
        if text:
            block: dict[str, Any] = {
                "role": role or "",
                "text": text,
                "kind": _trace_block_kind(role or "", text),
            }
            if truncated:
                block["truncated"] = True
            blocks.append(block)
        return blocks

    if isinstance(value, list):
        items = value[-_ROUTE_TRACE_LIST_SCAN_ITEMS:]
        for item in items:
            _trace_text_blocks(item, role=role, blocks=blocks, depth=depth + 1)
            if len(blocks) >= 40:
                break
        return blocks

    if not isinstance(value, dict):
        return blocks

    next_role = value.get("role") if isinstance(value.get("role"), str) else role
    value_type = value.get("type")
    if (
        isinstance(value_type, str)
        and value_type in {"input_image", "image_url"}
    ) or "image_url" in value:
        blocks.append(
            {
                "role": next_role or "",
                "text": "[image input]",
                "kind": _trace_block_kind(next_role or "", "[image input]"),
            }
        )
        return blocks
    if (
        isinstance(value_type, str)
        and value_type in {"input_file", "file"}
    ) or "file_id" in value:
        blocks.append(
            {
                "role": next_role or "",
                "text": "[file input]",
                "kind": _trace_block_kind(next_role or "", "[file input]"),
            }
        )
        return blocks

    for key in ("content", "text", "input", "message"):
        if key in value:
            _trace_text_blocks(
                value.get(key),
                role=next_role,
                blocks=blocks,
                depth=depth + 1,
            )
            if len(blocks) >= 40:
                break
    return blocks


def _trace_tool_types(tools: Any) -> list[str]:
    if not isinstance(tools, list):
        return []
    tool_types: list[str] = []
    for tool in tools[:20]:
        if not isinstance(tool, dict):
            continue
        tool_type = tool.get("type")
        if isinstance(tool_type, str) and tool_type not in tool_types:
            tool_types.append(tool_type)
    return tool_types


def _trace_tool_names(tools: Any) -> list[str]:
    if not isinstance(tools, list):
        return []
    tool_names: list[str] = []
    def append_name(name: Any) -> None:
        if (
            isinstance(name, str)
            and name
            and name not in tool_names
            and len(tool_names) < 40
        ):
            tool_names.append(name)

    def visit_tool(tool: Any, depth: int = 0) -> None:
        if not isinstance(tool, dict):
            return
        if depth > 2 or len(tool_names) >= 40:
            return
        name: Optional[str] = None
        if tool.get("type") == "function":
            function = tool.get("function")
            function_dict = function if isinstance(function, dict) else {}
            candidate = function_dict.get("name") or tool.get("name")
            name = candidate if isinstance(candidate, str) else None
        else:
            candidate = tool.get("name")
            name = candidate if isinstance(candidate, str) else None
        append_name(name)
        child_tools = tool.get("tools")
        if isinstance(child_tools, list):
            for child_tool in child_tools[:40]:
                visit_tool(child_tool, depth + 1)
                if len(tool_names) >= 40:
                    break

    for tool in tools[:80]:
        visit_tool(tool)
        if len(tool_names) >= 40:
            break
    return tool_names


def _trace_effective_tools(
    request_kwargs: Optional[dict],
) -> tuple[list[Any], list[Any], list[Any]]:
    request_kwargs = request_kwargs or {}
    top_level_value = request_kwargs.get("tools")
    top_level_tools = list(top_level_value) if isinstance(top_level_value, list) else []
    input_value = request_kwargs.get("input")
    # Every ``additional_tools`` item is part of the declared surface, not only
    # a leading run of them: Codex appends its deferred registry -- the tools a
    # ``tool_search`` unlocks -- behind the conversation it belongs to.  Reading
    # the leading run alone reported zero additional tools for a request that
    # declared a whole registry, which is exactly the diagnostic a reader needs
    # when the model's call for one of them is refused.
    additional_tools: list[Any] = []
    if isinstance(input_value, list):
        for item in input_value:
            if not isinstance(item, dict) or item.get("type") != "additional_tools":
                continue
            item_tools = item.get("tools")
            if isinstance(item_tools, list):
                additional_tools.extend(item_tools)
    return top_level_tools, additional_tools, [*top_level_tools, *additional_tools]


def _trace_request_preview(
    request_kwargs: Optional[dict],
    *,
    messages: Optional[List[Dict[str, Any]]] = None,
) -> dict[str, Any]:
    request_kwargs = request_kwargs or {}
    source = "unknown"
    source_value: Any = None
    if request_kwargs.get("input") is not None:
        source = "input"
        source_value = request_kwargs.get("input")
    elif messages is not None:
        source = "messages"
        source_value = messages
    elif request_kwargs.get("messages") is not None:
        source = "messages"
        source_value = request_kwargs.get("messages")

    blocks = _trace_text_blocks(source_value)
    limit = _trace_preview_limit()
    user_blocks = [
        block
        for block in blocks
        if block.get("role", "").lower() in {"user", "human"}
        and block.get("kind") == "user_request"
    ]
    internal_context_blocks = [
        block for block in blocks if block.get("kind") == "internal_context"
    ]
    latest_user_block = user_blocks[-1] if user_blocks else {}
    latest_user = str(latest_user_block.get("text") or "")
    latest_user_truncated = bool(latest_user_block.get("truncated"))
    tail_blocks = blocks[-3:]
    preview_source = " | ".join(
        f"{block['role']}: {block['text']}" if block.get("role") else block["text"]
        for block in tail_blocks
    )
    preview, preview_join_truncated = _clean_trace_text(preview_source, limit=limit)
    preview_truncated = preview_join_truncated or any(
        bool(block.get("truncated")) for block in tail_blocks
    )

    return {
        "source": source,
        "latest_user": latest_user,
        "latest_user_kind": latest_user_block.get("kind") if latest_user_block else None,
        "latest_user_truncated": latest_user_truncated,
        "preview": preview,
        "preview_truncated": preview_truncated,
        "preview_limit": limit,
        "scan_direction": "tail" if isinstance(source_value, list) else None,
        "scan_item_limit": _ROUTE_TRACE_LIST_SCAN_ITEMS
        if isinstance(source_value, list)
        else None,
        "text_block_count": len(blocks),
        "internal_context_block_count": len(internal_context_blocks),
        "message_count": len(source_value) if isinstance(source_value, list) else None,
        "tool_types": _trace_tool_types(_trace_effective_tools(request_kwargs)[2]),
        "tool_choice": _sanitize_trace_text(str(request_kwargs.get("tool_choice")), limit=120)
        if request_kwargs.get("tool_choice") is not None
        else None,
    }


def _trace_text_length(value: Any, inline_image_lengths: list[int], *, depth: int = 0) -> int:
    if value is None or depth > 8:
        return 0
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_trace_text_length(item, inline_image_lengths, depth=depth + 1) for item in value)
    if isinstance(value, dict):
        media_key = None
        image_url = _image_inputs_module._image_reference_string(value.get("image_url"))
        marker = ";base64,"
        if image_url and image_url.startswith("data:image/"):
            position = image_url.find(marker)
            if position >= 0:
                media_key = "image_url"
                inline_image_lengths.append(len(image_url) - position - len(marker))
        elif value.get("type") == "image":
            source = value.get("source")
            if isinstance(source, dict) and source.get("type") == "base64":
                image_data = source.get("data")
                if isinstance(image_data, str) and image_data:
                    media_key = "source"
                    inline_image_lengths.append(len(image_data))
        return sum(
            _trace_text_length(item, inline_image_lengths, depth=depth + 1)
            for key, item in value.items()
            if key != media_key
        )
    return 0


def _trace_content_part_types(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    types: list[str] = []
    for part in value[:40]:
        part_type: Optional[str] = None
        if isinstance(part, dict):
            candidate = part.get("type")
            if isinstance(candidate, str) and candidate.strip():
                part_type = candidate.strip()
        elif isinstance(part, str):
            part_type = "text"
        else:
            part_type = type(part).__name__
        if part_type and part_type not in types:
            types.append(part_type)
    return types


def _trace_responses_input_shape(request_kwargs: Optional[dict]) -> dict[str, Any]:
    request_kwargs = request_kwargs or {}
    source = request_kwargs.get("input")
    if source is None:
        source = request_kwargs.get("messages")
    if not isinstance(source, list):
        return {"kind": type(source).__name__ if source is not None else None}

    top_type_counts: dict[str, int] = {}
    role_counts: dict[str, int] = {}
    content_type_counts: dict[str, int] = {}
    part_type_counts: dict[str, int] = {}
    tool_output_count = 0
    tool_call_count = 0
    status_counts: dict[str, int] = {}
    text_lengths: list[int] = []
    inline_image_lengths: list[int] = []
    sample_items: list[dict[str, Any]] = []

    def add_count(counts: dict[str, int], key: Any) -> None:
        label = str(key).strip() if key is not None else "<missing>"
        if not label:
            label = "<empty>"
        counts[label] = counts.get(label, 0) + 1

    for index, item in enumerate(source):
        if isinstance(item, dict):
            item_type = item.get("type")
            role = item.get("role")
            content = item.get("content")
            status = item.get("status")
            content_kind = type(content).__name__ if content is not None else None
            content_text_len = _trace_text_length(content, inline_image_lengths)
            tool_output_text_len = (
                _trace_text_length(item.get("output"), inline_image_lengths)
                if isinstance(item_type, str)
                and item_type in {
                    "function_call_output",
                    "custom_tool_call_output",
                    "computer_call_output",
                }
                else 0
            )
            tool_call = _trace_tool_call_item(item)
            tool_call_input_text_len = (
                _trace_text_length(item.get("input"), inline_image_lengths)
                + _trace_text_length(item.get("arguments"), inline_image_lengths)
                if tool_call is not None
                else 0
            )
            text_len = (
                content_text_len
                + tool_output_text_len
                + tool_call_input_text_len
            )
            add_count(top_type_counts, item_type)
            if role is not None:
                add_count(role_counts, role)
            if content_kind is not None:
                add_count(content_type_counts, content_kind)
            part_types = _trace_content_part_types(content)
            for part_type in part_types:
                add_count(part_type_counts, part_type)
            if isinstance(status, str):
                add_count(status_counts, status)
            if (
                isinstance(item_type, str)
                and item_type in {
                    "function_call_output",
                    "custom_tool_call_output",
                    "computer_call_output",
                    "tool_output",
                    "tool_result",
                }
            ) or role == "tool":
                tool_output_count += 1
            if tool_call is not None:
                tool_call_count += 1
            nested_tool_calls = item.get("tool_calls")
            if isinstance(nested_tool_calls, list):
                for nested_call in nested_tool_calls:
                    if _trace_tool_call_item(nested_call) is not None:
                        tool_call_count += 1
            if text_len:
                text_lengths.append(text_len)
            if index < 8 or index >= max(8, len(source) - 8):
                sample: dict[str, Any] = {
                    "index": index,
                    "type": item_type,
                    "role": role,
                    "content_kind": content_kind,
                    "text_len": text_len,
                }
                if part_types:
                    sample["part_types"] = part_types
                if isinstance(status, str):
                    sample["status"] = status
                if tool_output_text_len:
                    sample["tool_output_text_len"] = tool_output_text_len
                if tool_call_input_text_len:
                    sample["tool_call_input_text_len"] = tool_call_input_text_len
                sample_items.append(sample)
        else:
            add_count(top_type_counts, type(item).__name__)
            text_len = _trace_text_length(item, inline_image_lengths)
            if text_len:
                text_lengths.append(text_len)
            if index < 8 or index >= max(8, len(source) - 8):
                sample_items.append(
                    {
                        "index": index,
                        "type": type(item).__name__,
                        "text_len": text_len,
                    }
                )

    text_lengths_sorted = sorted(text_lengths)
    total_text_len = sum(text_lengths)
    longest_text_len = max(text_lengths) if text_lengths else 0
    p95_text_len = (
        text_lengths_sorted[
            min(
                len(text_lengths_sorted) - 1,
                max(0, math.ceil(len(text_lengths_sorted) * 0.95) - 1),
            )
        ]
        if text_lengths_sorted
        else 0
    )
    return {
        "kind": "list",
        "item_count": len(source),
        "top_type_counts": top_type_counts,
        "role_counts": role_counts,
        "content_type_counts": content_type_counts,
        "content_part_type_counts": part_type_counts,
        "status_counts": status_counts,
        "tool_call_count": tool_call_count,
        "tool_output_count": tool_output_count,
        "total_text_len": total_text_len,
        "longest_text_len": longest_text_len,
        "p95_text_len": p95_text_len,
        "inline_image_count": len(inline_image_lengths),
        "inline_image_base64_chars": sum(inline_image_lengths),
        "sample_items": sample_items,
        "sample_truncated_middle": len(source) > len(sample_items),
    }


def _trace_limited_value(value: Any, *, limit: int = 240, depth: int = 0) -> Any:
    value = _streaming_module._jsonable(value)
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, str):
        return _sanitize_trace_text(value, limit=limit)
    if depth >= 4:
        return _sanitize_trace_text(str(value), limit=limit)
    if isinstance(value, list):
        limited_items = [
            _trace_limited_value(item, limit=limit, depth=depth + 1)
            for item in value[:20]
        ]
        if len(value) > 20:
            # The dict branch below says where it stopped; an unmarked slice
            # would read as the whole list.
            limited_items.append({"_truncated": True})
        return limited_items
    if isinstance(value, dict):
        limited: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 30:
                limited["_truncated"] = True
                break
            limited[str(key)] = _trace_limited_value(
                item,
                limit=limit,
                depth=depth + 1,
            )
        return limited
    return _sanitize_trace_text(str(value), limit=limit)


def _trace_function_name(value: Any) -> Optional[str]:
    for attr in ("__qualname__", "__name__"):
        name = getattr(value, attr, None)
        if isinstance(name, str) and name.strip():
            return _sanitize_trace_text(name.strip(), limit=160)
    return None


def _trace_proxy_request_values(request_kwargs: Optional[dict]) -> list[str]:
    request_kwargs = request_kwargs or {}
    values: list[str] = []
    containers: list[Any] = [request_kwargs]
    for key in ("litellm_params", "litellm_metadata", "metadata"):
        container = request_kwargs.get(key)
        if isinstance(container, dict):
            containers.append(container)

    for container in containers:
        if not isinstance(container, dict):
            continue
        proxy_request = container.get("proxy_server_request")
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
            if isinstance(value, str) and value.strip() and value not in values:
                values.append(value.strip())
    return values


#: The Images API's three paths.  The standalone image wire is one surface;
#: which of these a client called says nothing about how the answer travels,
#: so they are named together, unlike the chat/Responses/Messages wires.
_IMAGES_API_ENDPOINTS = (
    "/v1/images/generations",
    "/v1/images/edits",
    "/v1/images/variations",
)


def _trace_requested_endpoint(request_kwargs: Optional[dict]) -> Optional[str]:
    for value in _trace_proxy_request_values(request_kwargs):
        lowered = value.lower()
        for images_endpoint in _IMAGES_API_ENDPOINTS:
            if images_endpoint in lowered:
                return images_endpoint
        if "/v1/messages" in lowered:
            return "/v1/messages"
        if "/v1/responses" in lowered:
            return "/v1/responses"
        if "/v1/chat/completions" in lowered:
            return "/v1/chat/completions"
        if "/v1/completions" in lowered:
            return "/v1/completions"
    return None


def _trace_client_surface(request_kwargs: Optional[dict]) -> str:
    """The wire the client called in on, named by evidence and never guessed.

    Two things make this harder than reading a field:

    * A deployment hook hands over an already adapted body.  LiteLLM rebuilds
      the call's kwargs from the deployment parameters, so a Responses turn on a
      Chat-shaped route arrives with ``messages`` and no ``input``.
    * Both a Chat body and an Anthropic Messages body carry ``messages``.  The
      key therefore names no wire at all: read as one, every Claude Code turn on
      a Messages route reported inbound Chat -- the single column a reader uses
      to tell an adapted turn from a native one, wrong in the one case it is
      looked at for.

    So the wire is named only by evidence that identifies it: the URL the client
    called, the call type LiteLLM is running, a body carrying the Images wire's
    own ``image``, or an ``input`` body.  A bare ``messages`` key is not
    evidence, and what cannot be named is left empty rather than guessed.
    """

    request_kwargs = request_kwargs or {}
    named = _trace_client_surface_named_by_request(request_kwargs)
    if named:
        return named
    # No endpoint or call type to go on.  The body as it arrived is the better
    # witness than the adapted one, and ``input`` is the one shape that names
    # its own wire.
    for candidate in (
        _trace_original_request_body(request_kwargs),
        request_kwargs,
    ):
        shaped = _trace_client_surface_from_body_shape(candidate)
        if shaped:
            return shaped
    return "unknown"


def _trace_original_request_body(request_kwargs: Optional[dict]) -> Optional[dict]:
    """The body this request arrived with, if the callback still carries it."""

    if not isinstance(request_kwargs, dict):
        return None
    containers: list[Any] = [request_kwargs]
    for key in ("litellm_params", "litellm_metadata", "metadata"):
        container = request_kwargs.get(key)
        if isinstance(container, dict):
            containers.append(container)
    for container in containers:
        proxy_request = container.get("proxy_server_request")
        if isinstance(proxy_request, dict):
            body = proxy_request.get("body")
        else:
            body = getattr(proxy_request, "body", None)
        if isinstance(body, dict) and body:
            return body
    return None


def _trace_client_surface_named_by_request(request_kwargs: Optional[dict]) -> str:
    """The wire the client's own request states, or ``""`` when it states none."""

    request_kwargs = request_kwargs or {}
    endpoint = _trace_requested_endpoint(request_kwargs)
    call_type = request_kwargs.get("call_type")
    if (endpoint is not None and endpoint in _IMAGES_API_ENDPOINTS) or (
        isinstance(call_type, str)
        and call_type.strip().lower()
        in _routing_module._IMAGE_GENERATION_CALL_TYPES
    ):
        return "image_generation"
    if endpoint == "/v1/responses" or _responses_request_module._request_is_responses_api(request_kwargs):
        return "responses"
    if endpoint == "/v1/messages":
        return "messages"
    if endpoint in {"/v1/chat/completions", "/v1/completions"}:
        return "chat"
    call_type_value = str(call_type or "").strip().lower()
    if call_type_value in {"messages", "amessages", "anthropic", "anthropic_messages"}:
        return "messages"
    if call_type_value in {"responses", "aresponses", "response"}:
        return "responses"
    if call_type_value in {"completion", "acompletion", "chat_completion", "achat_completion"}:
        return "chat"
    return ""


def _trace_client_surface_from_body_shape(body: Optional[dict]) -> str:
    """Name the wire only a body shape can name.

    ``image`` belongs to the Images wire alone.  It is asked first because
    LiteLLM hands that wire's prompt over as ``input`` in the logging kwargs,
    so the same body carries the one key that names Responses *and* the one
    that names Images; read the other way, every Images turn was reported as a
    Responses client bridged onto a chat route (``R→C``) while its own
    pre-call row, which has no prompt yet, read ``C``.

    ``messages`` is shared by Chat and Anthropic Messages, so a body carrying it
    is not evidence of either and is left unnamed.
    """

    if not isinstance(body, dict):
        return ""
    if body.get("image") is not None:
        return "image_generation"
    if body.get("input") is not None:
        return "responses"
    return ""


def _trace_surface_name(surface: Any) -> str:
    """The wire a configured surface names, in the log's own vocabulary."""

    if surface == _UPSTREAM_URL_SURFACE_ANTHROPIC:
        return "messages"
    if surface == _UPSTREAM_URL_SURFACE_OPENAI_CHAT:
        return "chat"
    if surface == _UPSTREAM_URL_SURFACE_OPENAI_RESPONSES:
        return "responses"
    return ""


def _trace_effective_upstream_surface(request_kwargs: Optional[dict]) -> str:
    request_kwargs = request_kwargs or {}
    if _trace_client_surface(request_kwargs) == "image_generation":
        return "image_generation"
    name = _trace_surface_name(
        _routing_module._request_current_upstream_surface(request_kwargs)
    )
    if name:
        return name
    if request_kwargs.get("use_chat_completions_api") is True:
        return "chat"
    metadata = _request_context_module._request_metadata_dict(request_kwargs, "litellm_metadata") or {}
    if metadata.get(_RESPONSES_CHAT_BRIDGE_METADATA_KEY) is True:
        return "chat"
    if _responses_surfaces_module._request_uses_responses_endpoint(request_kwargs):
        return "responses"
    name = _trace_surface_name(
        _request_context_module._request_model_info(request_kwargs).get(
            _UPSTREAM_URL_SURFACE_KEY
        )
    )
    if name:
        return name
    return _trace_client_surface(request_kwargs)


def _trace_outbound_surface(request_kwargs: Optional[dict]) -> str:
    """The wire a request actually left on, for the request log's own row.

    A terminal callback receives its kwargs by value, so the surface routing
    wrote onto the deployment call may not be in them; the request id's own
    memory of the adapted surface (``_request_adapted_surface``) is what still
    names it then.  Only after both attempts have answered with nothing does
    the route's declaration decide, which is what the interface summary does
    for a request that has not left yet.
    """

    request_kwargs = request_kwargs or {}
    if _trace_client_surface(request_kwargs) == "image_generation":
        return "image_generation"
    name = _trace_surface_name(
        _routing_module._request_current_upstream_surface(request_kwargs)
    ) or _trace_surface_name(
        _routing_module._request_adapted_surface(request_kwargs)
    )
    if name:
        return name
    return _trace_effective_upstream_surface(request_kwargs)


def _trace_interface_summary(
    request_kwargs: Optional[dict],
    *,
    call_type: Any = None,
    method_name: Any = None,
) -> dict[str, Any]:
    request_kwargs = request_kwargs or {}
    model_info = _request_context_module._request_model_info(request_kwargs)
    api_base = _responses_request_module._request_api_base(request_kwargs)
    call_type_value = call_type if call_type is not None else request_kwargs.get("call_type")
    method_value = method_name
    if method_value is None:
        method_value = _trace_function_name(request_kwargs.get("original_generic_function"))
    return {
        "client_surface": _trace_client_surface(request_kwargs),
        "effective_upstream_surface": _trace_effective_upstream_surface(request_kwargs),
        "requested_endpoint": _trace_requested_endpoint(request_kwargs),
        "call_type": _sanitize_trace_text(str(call_type_value), limit=80)
        if call_type_value is not None
        else None,
        "method_name": _sanitize_trace_text(str(method_value), limit=160)
        if method_value is not None
        else None,
        "stream": request_kwargs.get("stream") is True,
        "is_responses_api": _responses_request_module._request_is_responses_api(request_kwargs),
        "use_chat_completions_api": request_kwargs.get("use_chat_completions_api") is True,
        "api_base_host": _responses_request_module._api_base_host(api_base),
        "upstream_url_surface": model_info.get(_UPSTREAM_URL_SURFACE_KEY),
        "upstream_protocol_mode": model_info.get(_UPSTREAM_PROTOCOL_MODE_KEY, "fallback"),
        "supports_responses_image_input": model_info.get(_RESPONSES_IMAGE_INPUT_SUPPORT_KEY),
        "supports_responses_hosted_tools": model_info.get(
            _SUPPORTS_RESPONSES_HOSTED_TOOLS_KEY
        ),
        "supports_responses_client_tools": model_info.get(
            _SUPPORTS_RESPONSES_CLIENT_TOOLS_KEY
        ),
        "supports_responses_web_search": model_info.get(_SUPPORTS_RESPONSES_WEB_SEARCH_KEY),
        "supports_web_search": model_info.get(_SUPPORTS_WEB_SEARCH_KEY),
    }


def _trace_reasoning_summary(request_kwargs: Optional[dict]) -> dict[str, Any]:
    request_kwargs = request_kwargs or {}
    reasoning = request_kwargs.get("reasoning")
    reasoning_dict = reasoning if isinstance(reasoning, dict) else {}
    text_config = request_kwargs.get("text")
    text_dict = text_config if isinstance(text_config, dict) else {}
    effort = request_kwargs.get("reasoning_effort") or reasoning_dict.get("effort")
    summary: dict[str, Any] = {
        "present": reasoning is not None or request_kwargs.get("reasoning_effort") is not None,
        "effort": _sanitize_trace_text(str(effort), limit=80) if effort is not None else None,
        "reasoning": _trace_limited_value(reasoning, limit=240)
        if reasoning is not None
        else None,
        "reasoning_effort": _sanitize_trace_text(
            str(request_kwargs.get("reasoning_effort")),
            limit=80,
        )
        if request_kwargs.get("reasoning_effort") is not None
        else None,
        "text_verbosity": text_dict.get("verbosity"),
    }
    return summary


def _trace_generation_summary(request_kwargs: Optional[dict]) -> dict[str, Any]:
    request_kwargs = request_kwargs or {}
    keys = (
        "temperature",
        "top_p",
        "max_output_tokens",
        "max_tokens",
        "max_completion_tokens",
        "parallel_tool_calls",
        "response_format",
        "service_tier",
        "truncation",
        "seed",
    )
    return {
        key: _trace_limited_value(request_kwargs.get(key), limit=200)
        for key in keys
        if request_kwargs.get(key) is not None
    }


def _trace_exposed_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        return []
    exposed: list[dict[str, Any]] = []
    def visit_tool(tool: Any, inherited_namespace: Optional[str] = None, depth: int = 0) -> None:
        if not isinstance(tool, dict):
            return
        if depth > 2 or len(exposed) >= 40:
            return
        tool_type = tool.get("type")
        function = tool.get("function")
        function_dict = function if isinstance(function, dict) else {}
        name = function_dict.get("name") or tool.get("name")
        namespace = tool.get(_RESPONSES_BRIDGE_NAMESPACE_KEY) or tool.get("namespace")
        if not isinstance(namespace, str) or not namespace.strip():
            namespace = inherited_namespace
        item = {
            "type": tool_type if isinstance(tool_type, str) else None,
            "name": name if isinstance(name, str) else None,
        }
        if isinstance(namespace, str) and namespace.strip():
            item["namespace"] = namespace.strip()
        exposed.append(item)
        child_namespace = namespace
        if tool_type == "namespace" and isinstance(name, str) and name.strip():
            child_namespace = name.strip()
        child_tools = tool.get("tools")
        if isinstance(child_tools, list):
            for child_tool in child_tools[:40]:
                visit_tool(child_tool, child_namespace, depth + 1)
                if len(exposed) >= 40:
                    break

    for tool in tools[:40]:
        visit_tool(tool)
        if len(exposed) >= 40:
            break
    return exposed


def _trace_tools_summary(request_kwargs: Optional[dict]) -> dict[str, Any]:
    request_kwargs = request_kwargs or {}
    top_level_tools, additional_tools, effective_tools = _trace_effective_tools(
        request_kwargs
    )
    origins = []
    if top_level_tools:
        origins.append("top_level")
    if additional_tools:
        origins.append("additional_tools")
    effective_request = request_kwargs.copy()
    effective_request["tools"] = effective_tools
    return {
        "count": len(effective_tools),
        "top_level_count": len(top_level_tools),
        "additional_tools_count": len(additional_tools),
        "origins": origins,
        "types": _trace_tool_types(effective_tools),
        "names": _trace_tool_names(effective_tools),
        "exposed": _trace_exposed_tools(effective_tools),
        "tool_choice": _trace_limited_value(request_kwargs.get("tool_choice"), limit=160)
        if request_kwargs.get("tool_choice") is not None
        else None,
        "parallel_tool_calls": request_kwargs.get("parallel_tool_calls"),
        "has_web_search_tool": _tools_module._request_has_web_search_tool(
            effective_request
        ),
        "has_image_generation_tool": _tools_module._request_has_image_generation_tool(
            effective_request
        ),
        "has_image_input": _image_inputs_module._request_has_image_input(request_kwargs),
        "has_web_search_options": "web_search_options" in request_kwargs,
    }


def _trace_metadata_flags(request_kwargs: Optional[dict]) -> dict[str, Any]:
    request_kwargs = request_kwargs or {}
    flag_keys = (
        _RESPONSES_TOOL_ADAPTER_METADATA_KEY,
        _RESPONSES_TOOL_ADAPTER_PREEMPTIVE_METADATA_KEY,
        _RESPONSES_CHAT_BRIDGE_METADATA_KEY,
        _RESPONSES_CHAT_BRIDGE_PREEMPTIVE_METADATA_KEY,
        _RESPONSES_CONTEXT_TRUNCATION_FALLBACK_METADATA_KEY,
        _STREAM_FALLBACK_METADATA_KEY,
        _STREAM_ERROR_FALLBACK_METADATA_KEY,
        _STREAM_IDLE_TIMEOUT_METADATA_KEY,
        _STREAM_START_TIMEOUT_METADATA_KEY,
        _XHIGH_REASONING_COMPAT_RETRY_METADATA_KEY,
        "codex_descendant_cleanup",
        "codex_compaction_optimized",
        "codex_compaction_max_output_tokens",
        "external_web_search_synthesis",
        "external_web_search_continuation",
        "responses_tool_adapter_preemptive_reason",
        _RESPONSES_TOOL_ADAPTER_FALLBACK_REASON_KEY,
        _RESPONSES_NATIVE_CLIENT_TOOL_PASSTHROUGH_METADATA_KEY,
        _RESPONSES_CHAT_BRIDGE_FALLBACK_REASON_KEY,
        "responses_chat_bridge_preemptive_reason",
        _WEB_SEARCH_PROVIDER_DECLINED_METADATA_KEY,
        _RESPONSES_FUNCTION_TOOL_SCHEMA_RETRY_METADATA_KEY,
        _DSH_VISION_ROUTER_ATTEMPTED_METADATA_KEY,
    )
    flags: dict[str, Any] = {}
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = _request_context_module._request_metadata_dict(request_kwargs, metadata_key) or {}
        for key in flag_keys:
            if key in metadata:
                flags[key] = _trace_limited_value(metadata.get(key), limit=160)
    return flags


def _trace_request_summary(
    request_kwargs: Optional[dict],
    *,
    messages: Optional[List[Dict[str, Any]]] = None,
    call_type: Any = None,
    method_name: Any = None,
) -> dict[str, Any]:
    request_kwargs = request_kwargs or {}
    summary = {
        "model": request_kwargs.get("model"),
        "model_group": _responses_execution_module._request_model_group(request_kwargs),
        "deployment_id": _routing_module._deployment_id_from_request(request_kwargs),
        "route_key": _routing_module._deployment_route_key_from_request(request_kwargs),
        "target_order": _responses_request_module._request_target_order(request_kwargs),
        "excluded_deployment_ids": sorted(_responses_request_module._request_excluded_deployment_ids(request_kwargs)),
        "preview": _trace_request_preview(request_kwargs, messages=messages),
        "input_shape": _trace_responses_input_shape(request_kwargs),
        "interface": _trace_interface_summary(
            request_kwargs,
            call_type=call_type,
            method_name=method_name,
        ),
        "reasoning": _trace_reasoning_summary(request_kwargs),
        "generation": _trace_generation_summary(request_kwargs),
        "timeouts": {
            "stream_start_seconds": _routing_module._stream_start_timeout_seconds_for_request(
                request_kwargs
            ),
            "recovery_max_seconds": _routing_module._recovery_max_seconds_for_request(
                request_kwargs
            ),
        },
        "tools": _trace_tools_summary(request_kwargs),
        "metadata_flags": _trace_metadata_flags(request_kwargs),
    }
    image_budget = _image_inputs_module._image_input_budget(request_kwargs)
    if image_budget is not None:
        summary["image_budget"] = image_budget
    return summary


_TRACE_TOOL_CALL_TYPES = {
    "function",
    "function_call",
    "custom_tool_call",
    "tool_call",
    "tool_search_call",
    "web_search_call",
    "image_generation_call",
    "computer_call",
}


def _trace_tool_call_name(item: dict[str, Any], item_type: str) -> Optional[str]:
    function = item.get("function")
    function_dict = function if isinstance(function, dict) else {}
    for candidate in (
        item.get("name"),
        function_dict.get("name"),
        item.get("tool_name"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return _sanitize_trace_text(candidate.strip(), limit=160)
    if item_type == "web_search_call":
        return "web_search"
    if item_type == "image_generation_call":
        return "image_generation"
    if item_type == "computer_call":
        return "computer"
    return None


def _trace_tool_call_arguments(item: dict[str, Any]) -> Any:
    function = item.get("function")
    function_dict = function if isinstance(function, dict) else {}
    for key in ("arguments", "input", "parameters"):
        if item.get(key) is not None:
            value = item.get(key)
            break
    else:
        value = function_dict.get("arguments")
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            try:
                return json.loads(stripped)
            except Exception:
                return stripped
        return ""
    return value


def _trace_tool_call_argument_keys(arguments: Any) -> list[str]:
    if not isinstance(arguments, dict):
        return []
    return [
        _sanitize_trace_text(str(key), limit=80)
        for key in arguments.keys()
        if isinstance(key, str) and key.strip()
    ][:20]


def _trace_tool_call_numeric_ranges(arguments: Any) -> dict[str, int | float]:
    if not isinstance(arguments, dict):
        return {}
    ranges: dict[str, int | float] = {}
    for key, value in arguments.items():
        if not isinstance(key, str) or not re.search(
            r"(?:line|offset|limit|start|end|count|length)",
            key,
            flags=re.IGNORECASE,
        ):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        try:
            if not math.isfinite(float(value)):
                continue
        except (TypeError, ValueError, OverflowError):
            continue
        ranges[_sanitize_trace_text(key, limit=80)] = value
    return ranges

def _trace_web_search_action(item: dict[str, Any]) -> dict[str, Any]:
    action = item.get("action")
    if not isinstance(action, dict):
        return {}
    summary: dict[str, Any] = {}
    action_type = action.get("type")
    if isinstance(action_type, str) and action_type.strip():
        summary["type"] = action_type.strip()
    for key in ("query", "url"):
        value = action.get(key)
        if isinstance(value, str) and value.strip():
            summary[key] = _sanitize_trace_text(value.strip(), limit=240)
    return summary


def _trace_tool_call_item(item: Any) -> Optional[dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    item_type = item.get("type")
    function = item.get("function")
    if item_type == "function" and isinstance(function, dict):
        is_chat_tool_call = any(item.get(key) is not None for key in ("id", "call_id"))
        if not is_chat_tool_call:
            return None
    if not isinstance(item_type, str) or item_type not in _TRACE_TOOL_CALL_TYPES:
        if not (
            isinstance(function, dict)
            and function.get("name")
            and any(item.get(key) is not None for key in ("id", "call_id"))
        ):
            return None
        item_type = "function"
    item_type = str(item_type)
    call: dict[str, Any] = {
        "type": item_type,
        "name": _trace_tool_call_name(item, item_type),
    }
    for key in ("id", "call_id", "tool_call_id"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            call[key] = _sanitize_trace_text(value.strip(), limit=160)
    status = item.get("status")
    if isinstance(status, str) and status.strip():
        call["status"] = status.strip()
    namespace = item.get("namespace")
    if isinstance(namespace, str) and namespace.strip():
        call["namespace"] = namespace.strip()
    arguments = _trace_tool_call_arguments(item)
    argument_keys = _trace_tool_call_argument_keys(arguments)
    if argument_keys:
        call["argument_keys"] = argument_keys
    numeric_ranges = _trace_tool_call_numeric_ranges(arguments)
    if numeric_ranges:
        call["numeric_ranges"] = numeric_ranges
    if arguments not in (None, "", {}, []):
        call["arguments_preview"] = _trace_limited_value(arguments, limit=260)
    web_action = _trace_web_search_action(item)
    if web_action:
        call["action"] = web_action
    return call


def _trace_tool_call_summary(
    response: Any,
    *,
    max_calls: int = 20,
) -> dict[str, Any]:
    payload = _streaming_module._jsonable(response)
    calls: list[dict[str, Any]] = []
    seen: set[str] = set()
    truncated = False

    def add(item: Any) -> None:
        nonlocal truncated
        call = _trace_tool_call_item(item)
        if call is None:
            return
        key = json.dumps(call, ensure_ascii=False, sort_keys=True, default=str)
        if key in seen:
            return
        seen.add(key)
        if len(calls) >= max_calls:
            truncated = True
            return
        calls.append(call)

    def visit_message(message: Any, depth: int) -> None:
        if not isinstance(message, dict) or depth > 8:
            return
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for item in tool_calls:
                add(item)
        function_call = message.get("function_call")
        if isinstance(function_call, dict):
            add({"type": "function_call", **function_call})

    def visit(item: Any, depth: int = 0) -> None:
        if item is None or depth > 8:
            return
        if isinstance(item, list):
            for child in item:
                visit(child, depth + 1)
            return
        if not isinstance(item, dict):
            return

        add(item)
        if isinstance(item.get("item"), dict):
            add(item.get("item"))
            visit(item.get("item"), depth + 1)
        output = item.get("output")
        if isinstance(output, list):
            visit(output, depth + 1)
        response_payload = item.get("response")
        if isinstance(response_payload, dict):
            visit(response_payload, depth + 1)
        choices = item.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                visit_message(choice.get("message"), depth + 1)
                visit_message(choice.get("delta"), depth + 1)
        visit_message(item.get("message"), depth + 1)
        if isinstance(item.get("tool_calls"), list):
            for child in item["tool_calls"]:
                add(child)
        if isinstance(item.get("function_call"), dict):
            add({"type": "function_call", **item["function_call"]})

    visit(payload)

    types: list[str] = []
    names: list[str] = []
    for call in calls:
        call_type = call.get("type")
        if isinstance(call_type, str) and call_type not in types:
            types.append(call_type)
        name = call.get("name")
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return {
        "count": len(calls),
        "types": types,
        "names": names,
        "calls": calls,
        "truncated": truncated,
    }


def _trace_response_summary(
    response: Any,
    request_kwargs: Optional[dict] = None,
) -> dict[str, Any]:
    return {
        "tool_calls": _trace_tool_call_summary(response),
    }


_UNSET = object()


def _route_trace(event: str, **fields: Any) -> None:
    try:
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
            "+00:00",
            "Z",
        )
        payload = {"timestamp": timestamp, "event": event, **fields}
        _ROUTE_TRACE_LOGGER.warning(
            "litellm_route_trace %s",
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
        )
    except Exception:
        pass


def _request_route_trace(
    event: str,
    source_request: Any,
    *,
    trace_request: Any = None,
    model_group: Any = _UNSET,
    include_route_identity: bool = False,
    **fields: Any,
) -> None:
    """Emit one route trace that names the request it belongs to.

    ``source_request`` is the request the trace is about.  ``trace_request`` is the
    more specific attempt request when the caller has one (a bridge or retry
    request); it answers first, and ``source_request`` answers the request id,
    the session, and the model group when it leaves them empty.  ``model_group``
    overrides the group when the caller already holds it.  The deployment
    identity is not read from ``source_request`` and is stated only when the
    caller asks for it, so a trace keeps exactly the fields it always carried.
    """

    primary = trace_request or source_request
    if model_group is _UNSET:
        model_group = _responses_execution_module._request_model_group(primary)
        if model_group is None and primary is not source_request:
            model_group = _responses_execution_module._request_model_group(source_request)
    payload: dict[str, Any] = {
        "request_id": _routing_module._trace_request_id(primary)
        or _routing_module._trace_request_id(source_request),
        "session": _routing_module._trace_session_context(primary)
        or _routing_module._trace_session_context(source_request),
        "model_group": model_group,
    }
    if include_route_identity:
        payload["deployment_id"] = _routing_module._deployment_id_from_request(primary)
        payload["route_key"] = _routing_module._deployment_route_key_from_request(primary)
    payload.update(fields)
    _route_trace(event, **payload)
