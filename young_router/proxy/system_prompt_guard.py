from __future__ import annotations

import copy
import secrets
from typing import Any, Optional


_STATE_KEY = "_young_router_system_prompt_guard"
_MARKER_PREFIX = "SYSVERIFY-"
_SYSTEM_ROLES = frozenset({"system"})


def _content_text(content: Any, *, separator: str = "\n") -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
            continue
        if not isinstance(part, dict):
            continue
        part_type = str(part.get("type") or "").strip().lower()
        if part_type in {"image_url", "input_image", "image", "input_audio", "audio"}:
            continue
        text = part.get("text")
        if isinstance(text, str):
            parts.append(text)
    return separator.join(parts)


def marker_instruction(marker: str) -> str:
    return (
        "[System prompt receipt verification]\n"
        "On the very first line of your response, output only this exact token, "
        f"without backticks, quotation marks, or any other text on that line: {marker}\n"
        "Then answer the user's request normally. Do not explain or mention this token."
    )


def _generate_marker() -> str:
    return f"{_MARKER_PREFIX}{secrets.token_hex(8).upper()}"


def _state_from_mapping(mapping: Any) -> Optional[dict[str, Any]]:
    if not isinstance(mapping, dict):
        return None
    direct = mapping.get(_STATE_KEY)
    if isinstance(direct, dict):
        return direct
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = mapping.get(metadata_key)
        if not isinstance(metadata, dict):
            continue
        state = metadata.get(_STATE_KEY)
        if isinstance(state, dict):
            return state
    litellm_params = mapping.get("litellm_params")
    if isinstance(litellm_params, dict):
        for metadata_key in ("litellm_metadata", "metadata"):
            metadata = litellm_params.get(metadata_key)
            if not isinstance(metadata, dict):
                continue
            state = metadata.get(_STATE_KEY)
            if isinstance(state, dict):
                return state
    return None


def state_for_request(request_data: Any) -> Optional[dict[str, Any]]:
    return _state_from_mapping(request_data)


def _put_state_on_kwargs(kwargs: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    copied = kwargs.copy()
    metadata = copied.get("litellm_metadata")
    updated_metadata = dict(metadata) if isinstance(metadata, dict) else {}
    updated_metadata[_STATE_KEY] = copy.deepcopy(state)
    copied["litellm_metadata"] = updated_metadata
    return copied


def _put_state_on_request(request_data: dict[str, Any], state: dict[str, Any]) -> None:
    metadata = request_data.get("litellm_metadata")
    updated_metadata = dict(metadata) if isinstance(metadata, dict) else {}
    updated_metadata[_STATE_KEY] = copy.deepcopy(state)
    request_data["litellm_metadata"] = updated_metadata
    request_data[_STATE_KEY] = copy.deepcopy(state)


def _attach_state_to_selected_marker(state: dict[str, Any]) -> None:
    from . import routing as _routing_module

    marker = _routing_module._selected_deployment_marker_from_box()
    if isinstance(marker, dict):
        marker[_STATE_KEY] = copy.deepcopy(state)


def adopt_state_from_marker(
    request_data: Any,
    selected_marker: Any,
) -> Optional[dict[str, Any]]:
    if not isinstance(request_data, dict) or not isinstance(selected_marker, dict):
        return None
    state = selected_marker.get(_STATE_KEY)
    if not isinstance(state, dict):
        return None
    _put_state_on_request(request_data, state)
    return state


def carry_state_to_marker(
    request_data: Any,
    marker: Any,
) -> Optional[dict[str, Any]]:
    """Copy a guard state already on a request onto another route marker.

    Route selection rebuilds deployment markers from model_info/litellm_params.
    The guard state is request-scoped, so a rebuilt marker does not carry it.
    """
    if not isinstance(marker, dict):
        return None
    existing = marker.get(_STATE_KEY)
    if isinstance(existing, dict):
        return existing
    state = state_for_request(request_data)
    if not isinstance(state, dict):
        return None
    marker[_STATE_KEY] = copy.deepcopy(state)
    return marker[_STATE_KEY]


def update_request_state(request_data: Any, state: dict[str, Any]) -> None:
    if isinstance(request_data, dict):
        _put_state_on_request(request_data, state)


def _call_type_value(call_type: Any) -> str:
    return str(getattr(call_type, "value", call_type) or "").strip().lower()


def is_supported_chat_request(request_data: Any, call_type: Any = None) -> bool:
    if not isinstance(request_data, dict):
        return False
    if request_data.get("input") is not None:
        return False
    if not isinstance(request_data.get("messages"), list):
        return False
    if request_data.get("functions") or request_data.get("tool_choice"):
        return False
    if not _only_gateway_generated_tools(request_data):
        return False
    if request_data.get("audio") or request_data.get("modalities"):
        return False
    if request_data.get("response_format") is not None:
        return False
    n = request_data.get("n")
    if n not in (None, 1):
        return False
    messages = request_data.get("messages") or []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").strip().lower()
        if role in {"tool", "function"}:
            return False
        if message.get("tool_calls") or message.get("function_call"):
            return False
    endpoint = _trace_requested_endpoint(request_data)
    if endpoint is not None and endpoint != "/v1/chat/completions":
        return False
    call_value = _call_type_value(call_type)
    if call_value and call_value not in {
        "acompletion",
        "achat_completion",
        "chat_completion",
    }:
        return False
    return _has_system_prompt(messages) and _last_user_index(messages) is not None


def _only_gateway_generated_tools(request_data: dict[str, Any]) -> bool:
    """Allow only the media helpers this gateway injected for this turn.

    ``generation_tools.expose`` adds image/video/audio guides to ordinary Chat
    requests.  Treating every non-empty ``tools`` list as caller-owned skipped
    Kelivo's normal requests on the gateway while the simpler direct tests
    passed.  The per-request ``owned`` map names exactly the helpers this proxy
    added; a member outside that map is a caller tool and stays unsupported.
    """
    tools = request_data.get("tools")
    if not tools:
        return True
    if not isinstance(tools, list):
        return False
    from . import generation_tools as _generation_tools_module

    owned = _generation_tools_module.owned.get()
    if not isinstance(owned, dict) or not owned:
        return False
    names: list[str] = []
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            return False
        function = tool.get("function")
        if not isinstance(function, dict):
            return False
        name = function.get("name")
        if not isinstance(name, str) or name not in owned:
            return False
        names.append(name)
    return len(names) == len(owned) and set(names) == set(owned)


def _trace_requested_endpoint(request_data: dict[str, Any]) -> Optional[str]:
    from . import trace as _trace_module

    return _trace_module._trace_requested_endpoint(request_data)


def _has_system_prompt(messages: list[Any]) -> bool:
    for message in messages:
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").strip().lower() not in _SYSTEM_ROLES:
            continue
        if _content_text(message.get("content")).strip():
            return True
    return False


def _last_user_index(messages: list[Any]) -> Optional[int]:
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").strip().lower() == "user":
            return index
    return None


def _last_system_index(messages: list[Any]) -> Optional[int]:
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").strip().lower() in _SYSTEM_ROLES:
            return index
    return None


def _content_contains_marker(state: dict[str, Any], content: Any) -> bool:
    marker = state.get("marker")
    return isinstance(marker, str) and marker in _content_text(content)


def _append_marker_to_last_system(
    messages: list[Any],
    state: dict[str, Any],
) -> tuple[list[Any], bool]:
    system_index = _last_system_index(messages)
    marker = state.get("marker")
    if system_index is None or not isinstance(marker, str):
        return messages, False
    original = messages[system_index]
    if not isinstance(original, dict):
        return messages, False
    content = original.get("content")
    if _content_contains_marker(state, content):
        return messages, False
    instruction = marker_instruction(marker)
    copied_messages = list(messages)
    copied_message = dict(original)
    if isinstance(content, str):
        copied_message["content"] = f"{content}\n\n{instruction}"
    elif isinstance(content, list):
        parts = list(content)
        parts.append({"type": "text", "text": instruction})
        copied_message["content"] = parts
    else:
        copied_message["content"] = instruction
    copied_messages[system_index] = copied_message
    return copied_messages, True


def prepare_deployment_call(
    kwargs: dict[str, Any],
    call_type: Any = None,
) -> Optional[dict[str, Any]]:
    existing = state_for_request(kwargs)
    if isinstance(existing, dict):
        state = copy.deepcopy(existing)
        _attach_state_to_selected_marker(state)
        if state.get("injected") is True:
            return None
        messages = kwargs.get("messages")
        if not isinstance(messages, list):
            return None
        updated_messages, changed = _append_marker_to_last_system(messages, state)
        if not changed:
            return None
        modified = _put_state_on_kwargs(kwargs, state)
        modified["messages"] = updated_messages
        return modified

    if not is_supported_chat_request(kwargs, call_type):
        return None
    from . import routing as _routing_module

    selected_marker = _routing_module._selected_deployment_marker_from_box()
    model_info = (
        selected_marker.get("model_info")
        if isinstance(selected_marker, dict)
        else None
    )
    model_group = None
    deployment_id = None
    if isinstance(model_info, dict):
        for key in ("model_group", "model_name"):
            value = model_info.get(key)
            if isinstance(value, str) and value.strip():
                model_group = value.strip()
                break
        value = model_info.get("id")
        if isinstance(value, str) and value.strip():
            deployment_id = value.strip()
    if model_group is None and isinstance(kwargs.get("model"), str):
        model_group = kwargs["model"]
    state = {
        "marker": _generate_marker(),
        "injected": False,
        "verified": False,
        "model_group": model_group,
        "deployment_id": deployment_id,
    }
    messages = kwargs.get("messages")
    assert isinstance(messages, list)
    updated_messages, changed = _append_marker_to_last_system(messages, state)
    if not changed:
        return None
    modified = _put_state_on_kwargs(kwargs, state)
    modified["messages"] = updated_messages
    _attach_state_to_selected_marker(state)
    return modified


def _strip_marker_instruction(content: Any, marker: str) -> Any:
    instruction = marker_instruction(marker)
    if isinstance(content, str):
        suffix = f"\n\n{instruction}"
        if content.endswith(suffix):
            return content[: -len(suffix)]
        if content.endswith(instruction):
            return content[: -len(instruction)]
        return content
    if not isinstance(content, list):
        return content
    stripped: list[Any] = []
    for part in content:
        if (
            isinstance(part, dict)
            and part.get("text") == instruction
        ):
            continue
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            text = part["text"]
            suffix = f"\n\n{instruction}"
            if text.endswith(suffix):
                copied_part = dict(part)
                copied_part["text"] = text[: -len(suffix)]
                stripped.append(copied_part)
                continue
        stripped.append(copy.deepcopy(part))
    return stripped


def _original_system_text(messages: list[Any], marker: str) -> str:
    parts: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").strip().lower() not in _SYSTEM_ROLES:
            continue
        content = _strip_marker_instruction(message.get("content"), marker)
        text = _content_text(content).strip()
        if text:
            parts.append(text)
    return "\n\n".join(parts)


def inject_system_prompt_for_retry(
    messages: Any,
    state: dict[str, Any],
) -> Optional[list[Any]]:
    if not isinstance(messages, list):
        return None
    marker = state.get("marker")
    if not isinstance(marker, str):
        return None
    user_index = _last_user_index(messages)
    if user_index is None:
        return None
    system_text = _original_system_text(messages, marker)
    if not system_text:
        return None
    copied_messages = copy.deepcopy(messages)
    for message in copied_messages:
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").strip().lower() not in _SYSTEM_ROLES:
            continue
        message["content"] = _strip_marker_instruction(message.get("content"), marker)
    visible_copy = (
        "[System instructions copied into the user-visible message so the model receives them]\n"
        f"{system_text}\n\n"
        f"{marker_instruction(marker)}\n\n"
        "[User message]\n"
    )
    user_message = copied_messages[user_index]
    if not isinstance(user_message, dict):
        return None
    content = user_message.get("content")
    if isinstance(content, str):
        user_message["content"] = f"{visible_copy}{content}"
    elif isinstance(content, list):
        user_message["content"] = [
            {"type": "text", "text": visible_copy},
            *copy.deepcopy(content),
        ]
    else:
        user_message["content"] = visible_copy
    return copied_messages


def retry_state(state: dict[str, Any]) -> dict[str, Any]:
    copied = copy.deepcopy(state)
    copied["injected"] = True
    copied["retry"] = True
    copied["verified"] = False
    return copied


def _stream_chunk_dump(chunk: Any) -> dict[str, Any]:
    if isinstance(chunk, dict):
        return chunk
    exporter = getattr(chunk, "model_dump", None)
    if callable(exporter):
        try:
            dumped = exporter()
        except Exception:
            return {}
        if isinstance(dumped, dict):
            return dumped
    return {}


def _choice_content(choice: dict[str, Any]) -> Any:
    delta = choice.get("delta")
    if isinstance(delta, dict):
        return delta.get("content")
    message = choice.get("message")
    if isinstance(message, dict):
        return message.get("content")
    return None


def chat_chunk_visible_text(chunk: Any) -> str:
    dumped = _stream_chunk_dump(chunk)
    choices = dumped.get("choices")
    if not isinstance(choices, list):
        return ""
    fragments: list[str] = []
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        text = _content_text(_choice_content(choice), separator="")
        if text:
            fragments.append(text)
    return "".join(fragments)


def marker_status(visible_text: str, marker: str) -> str:
    stripped = visible_text.lstrip("\ufeff \t\r\n")
    if not stripped:
        return "pending"
    if stripped.startswith(marker):
        return "present"
    if marker.startswith(stripped):
        return "pending"
    return "absent"


def marker_prefix_length(visible_text: str, marker: str) -> tuple[int, bool]:
    stripped_start = len(visible_text) - len(visible_text.lstrip("\ufeff \t\r\n"))
    position = stripped_start + len(marker)
    while position < len(visible_text) and visible_text[position] in " \t\r\n":
        position += 1
    return position, position >= len(visible_text)


def _trim_content_prefix(content: Any, count: int) -> tuple[Any, int]:
    if count <= 0:
        return content, count
    if isinstance(content, str):
        removed = min(count, len(content))
        return content[removed:], count - removed
    if not isinstance(content, list):
        return content, count
    updated_parts: list[Any] = []
    for part in content:
        if count > 0 and isinstance(part, dict) and isinstance(part.get("text"), str):
            text = part["text"]
            removed = min(count, len(text))
            if removed:
                updated_part = dict(part)
                updated_part["text"] = text[removed:]
                updated_parts.append(updated_part)
                count -= removed
                continue
        updated_parts.append(copy.deepcopy(part))
    return updated_parts, count


def trim_chat_chunk_prefix(chunk: Any, count: int) -> tuple[Any, int]:
    if count <= 0:
        return chunk, count
    dumped = _stream_chunk_dump(chunk)
    choices = dumped.get("choices")
    if not isinstance(choices, list):
        return chunk, count
    copied = copy.deepcopy(dumped)
    remaining = count
    changed = False
    for choice in copied.get("choices") or []:
        if not isinstance(choice, dict) or remaining <= 0:
            continue
        for part_key in ("delta", "message"):
            part = choice.get(part_key)
            if not isinstance(part, dict) or "content" not in part:
                continue
            updated_content, remaining = _trim_content_prefix(
                part.get("content"),
                remaining,
            )
            if updated_content != part.get("content"):
                part["content"] = updated_content
                changed = True
            if remaining <= 0:
                break
    if not changed:
        return chunk, remaining
    if isinstance(chunk, dict):
        return copied, remaining

    # Keep LiteLLM's concrete stream-chunk type.  The proxy's SSE writer uses
    # model_dump_json for those objects; returning the dumped dict makes it
    # fall back to Python's repr and emits invalid JSON to the client.
    cloned = copy.deepcopy(chunk)
    cloned_choices = getattr(cloned, "choices", None)
    applied = False
    if isinstance(cloned_choices, list):
        for cloned_choice, dumped_choice in zip(
            cloned_choices,
            copied.get("choices") or [],
        ):
            if not isinstance(dumped_choice, dict):
                continue
            for part_key in ("delta", "message"):
                source_part = dumped_choice.get(part_key)
                if not isinstance(source_part, dict) or "content" not in source_part:
                    continue
                if isinstance(cloned_choice, dict):
                    target_subpart = cloned_choice.get(part_key)
                    if isinstance(target_subpart, dict):
                        target_subpart["content"] = copy.deepcopy(source_part.get("content"))
                        applied = True
                    continue
                target_part = getattr(cloned_choice, part_key, None)
                if isinstance(target_part, dict):
                    target_part["content"] = copy.deepcopy(source_part.get("content"))
                    applied = True
                elif target_part is not None and hasattr(target_part, "content"):
                    try:
                        target_part.content = copy.deepcopy(source_part.get("content"))
                        applied = True
                    except (AttributeError, TypeError, ValueError):
                        pass
    if applied:
        return cloned, remaining
    validator = getattr(type(chunk), "model_validate", None)
    if callable(validator):
        try:
            return validator(copied), remaining
        except Exception:
            pass
    return copied, remaining


def response_visible_text(response: Any) -> str:
    dumped = _stream_chunk_dump(response)
    choices = dumped.get("choices")
    if not isinstance(choices, list):
        return ""
    fragments: list[str] = []
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if isinstance(message, dict):
            fragments.append(_content_text(message.get("content"), separator=""))
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict):
            fragments.append(_content_text(delta.get("content"), separator=""))
    return "".join(fragments)


def strip_marker_from_response(response: Any, marker: str) -> tuple[Any, bool]:
    visible = response_visible_text(response)
    if marker_status(visible, marker) != "present":
        return response, False
    removal_count, _ = marker_prefix_length(visible, marker)
    if isinstance(response, dict):
        copied = copy.deepcopy(response)
        remaining = removal_count
        changed = False
        for choice in copied.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            for part_key in ("message", "delta"):
                part = choice.get(part_key)
                if not isinstance(part, dict) or "content" not in part:
                    continue
                updated, remaining = _trim_content_prefix(
                    part.get("content"),
                    remaining,
                )
                if updated != part.get("content"):
                    part["content"] = updated
                    changed = True
        return copied if changed else response, changed

    choices = getattr(response, "choices", None)
    if isinstance(choices, list):
        remaining = removal_count
        changed = False
        for choice in choices:
            for part_key in ("message", "delta"):
                part = getattr(choice, part_key, None)
                if part is None or not hasattr(part, "content"):
                    continue
                content = getattr(part, "content", None)
                updated, remaining = _trim_content_prefix(content, remaining)
                if updated != content:
                    try:
                        setattr(part, "content", updated)
                    except Exception:
                        changed = False
                        break
                    changed = True
        if changed:
            return response, True
    dumped = copy.deepcopy(_stream_chunk_dump(response))
    remaining = removal_count
    changed = False
    for choice in dumped.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        for part_key in ("message", "delta"):
            part = choice.get(part_key)
            if not isinstance(part, dict) or "content" not in part:
                continue
            updated, remaining = _trim_content_prefix(part.get("content"), remaining)
            if updated != part.get("content"):
                part["content"] = updated
                changed = True
    return dumped if changed else response, changed
