from __future__ import annotations

import re

from . import responses_tools as _responses_tools_module
from . import web_search_native as _web_search_native_module
from . import routing as _routing_module
from . import streaming as _streaming_module


from .base import (
    Any,
    List,
    Optional,
    _RESPONSES_BRIDGE_CUSTOM_TOOL_KEY,
    _RESPONSES_BRIDGE_NAMESPACE_KEY,
    _TOOL_SEARCH_BRIDGE_FUNCTION_NAME,
    copy,
    json,
)


def _is_non_empty_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return value is not None


def _payload_has_tool_activity(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, list):
        return any(_payload_has_tool_activity(item) for item in value)
    if isinstance(value, dict):
        item_type = value.get("type")
        if isinstance(item_type, str) and (
            item_type.endswith("_call")
            or item_type in {"function_call", "tool_call", "custom_tool_call"}
        ):
            return True
        tool_calls = value.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            return True
        function_call = value.get("function_call")
        if _is_non_empty_value(function_call):
            return True
        if (
            isinstance(value.get("name"), str)
            and value.get("name").strip()
            and ("arguments" in value or "call_id" in value)
        ):
            return True
        return any(_payload_has_tool_activity(item) for item in value.values())
    if hasattr(value, "model_dump"):
        try:
            return _payload_has_tool_activity(value.model_dump())
        except Exception:
            return False
    return False


def _text_has_visible_content(value: Any) -> bool:
    # Some Responses relays use a zero-width space as a first-token marker.
    # Judge the whole value without changing any characters in actual text.
    return isinstance(value, str) and bool(value.replace("\u200b", "").strip())


def _payload_has_visible_text(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return _text_has_visible_content(value)
    if isinstance(value, list):
        return any(_payload_has_visible_text(item) for item in value)
    if isinstance(value, dict):
        for key in ("output_text", "text", "content", "delta"):
            text = value.get(key)
            if _text_has_visible_content(text):
                return True
            if isinstance(text, list) and _payload_has_visible_text(text):
                return True
        for key in ("output", "choices", "message", "messages", "item", "response", "data"):
            item = value.get(key)
            if isinstance(item, (dict, list)) and _payload_has_visible_text(item):
                return True
        return False
    if hasattr(value, "model_dump"):
        try:
            return _payload_has_visible_text(value.model_dump())
        except Exception:
            return False
    return False


def _response_has_usable_output(response: Any) -> bool:
    return _payload_has_visible_text(response) or _payload_has_tool_activity(response)


def _response_is_effectively_empty(response: Any) -> bool:
    return not _response_has_usable_output(response)


def _response_types(response: Any) -> List[str]:
    found: List[str] = []

    def walk(value: Any) -> None:
        if value is None:
            return
        if isinstance(value, list):
            for item in value:
                walk(item)
            return
        if isinstance(value, dict):
            item_type = value.get("type")
            if isinstance(item_type, str):
                found.append(item_type)
            for item in value.values():
                walk(item)
            return
        if hasattr(value, "model_dump"):
            try:
                walk(value.model_dump())
            except Exception:
                return

    walk(response)
    return found


_STREAM_TEXT_EVENT_TYPES = {
    "response.output_text.delta",
    "response.output_text.done",
    "response.refusal.delta",
    "response.refusal.done",
    "response.reasoning_text.delta",
    "response.reasoning_text.done",
    "response.reasoning_summary_text.delta",
    "response.reasoning_summary_text.done",
}


def _is_stream_text_event_type(event_type: Any) -> bool:
    return isinstance(event_type, str) and event_type in _STREAM_TEXT_EVENT_TYPES


def _stream_frame_as_dict(value: Any) -> dict:
    """One stream frame as a plain dict, whatever object carries it."""
    if isinstance(value, dict):
        return value
    for attribute in ("model_dump", "dict"):
        exporter = getattr(value, attribute, None)
        if not callable(exporter):
            continue
        try:
            dumped = exporter()
        except Exception:
            continue
        if isinstance(dumped, dict):
            return dumped
    return {}


def _stream_frame_text(value: Any) -> str:
    """The text one text-bearing stream frame contributes, or "".

    A delta frame carries the fragment in ``delta``; the matching done frame
    carries the whole answer in ``text``.  Only text events answer here, so a
    function call's ``arguments`` is never mistaken for answer text.
    """
    frame = _stream_frame_as_dict(value)
    if not _is_stream_text_event_type(frame.get("type")):
        return ""
    text = frame.get("text")
    if isinstance(text, str):
        return text
    delta = frame.get("delta")
    return delta if isinstance(delta, str) else ""


def _response_text(response: Any) -> str:
    """The visible answer text one response or event list states.

    An event list is not a list of answers: one answer arrives cut into
    ``response.output_text.delta`` frames, so the frames are concatenated where
    they are found.  Joining them like separate answers instead rebuilt the
    text one token per line, which is what a recovered stream used to hand a
    client as its answer.
    """

    chunks: List[str] = []

    def walk(value: Any) -> None:
        if value is None or isinstance(value, str):
            return
        if hasattr(value, "model_dump"):
            try:
                value = value.model_dump()
            except Exception:
                return
        if isinstance(value, (list, tuple)):
            fragments = [
                frame_text
                for frame_text in (_stream_frame_text(item) for item in value)
                if frame_text
            ]
            if fragments:
                chunks.append("".join(fragments))
                return
            for item in value:
                walk(item)
            return
        if isinstance(value, dict):
            if _is_stream_text_event_type(value.get("type")):
                frame_text = _stream_frame_text(value)
                if frame_text:
                    chunks.append(frame_text)
                return
            for key in ("output_text", "text", "content", "delta"):
                text = value.get(key)
                if isinstance(text, str):
                    chunks.append(text)
            for item in value.values():
                walk(item)

    output_text = getattr(response, "output_text", None)
    if isinstance(output_text, str):
        chunks.append(output_text)
    walk(response)
    return "\n".join(chunk for chunk in chunks if chunk)


def _response_is_async_iterable(response: Any) -> bool:
    return callable(getattr(response, "__aiter__", None))


def _responses_tool_search_call_from_function_call(item: Any) -> Any:
    if _web_search_native_module._response_item_get(item, "type") != "function_call":
        return item
    if _web_search_native_module._response_item_get(item, "name") != _TOOL_SEARCH_BRIDGE_FUNCTION_NAME:
        return item

    call_id = _web_search_native_module._response_item_get(item, "call_id") or _web_search_native_module._response_item_get(item, "id") or ""
    item_id = _web_search_native_module._response_item_get(item, "id") or call_id
    status = _web_search_native_module._response_item_get(item, "status") or "completed"
    if status not in {"in_progress", "completed", "incomplete"}:
        status = "completed"

    payload: dict[str, Any] = {
        "id": str(item_id),
        "type": "tool_search_call",
        "call_id": str(call_id) if call_id is not None else None,
        "arguments": _web_search_native_module._parse_tool_search_arguments(_web_search_native_module._response_item_get(item, "arguments")),
        "execution": "client",
        "status": status,
    }
    created_by = _web_search_native_module._response_item_get(item, "created_by")
    if created_by is not None:
        payload["created_by"] = created_by
    return payload


def _response_item_set(item: Any, key: str, value: Any) -> None:
    if isinstance(item, dict):
        item[key] = value
        return
    try:
        setattr(item, key, value)
    except Exception:
        try:
            item.__dict__[key] = value
        except Exception:
            pass


def _responses_custom_tool_item_id(value: Any) -> Any:
    if not isinstance(value, str) or not value:
        return value
    expected_prefix = "ctc_"
    if value.startswith(expected_prefix):
        return value
    replaced_prefix = "fc_"
    suffix = value[len(replaced_prefix) :] if value.startswith(replaced_prefix) else value
    return f"{expected_prefix}{suffix}"


def _responses_namespace_tool_map_from_tools(value: Any) -> dict[str, str]:
    namespace_by_name: dict[str, str] = {}

    def add_tool_name(name: Any, namespace: Any) -> None:
        if not isinstance(name, str) or not isinstance(namespace, str):
            return
        tool_name = name.strip()
        namespace_name = namespace.strip()
        if not tool_name or not namespace_name:
            return
        namespace_by_name.setdefault(tool_name, namespace_name)

    def visit(tool: Any, inherited_namespace: Optional[str] = None) -> None:
        if not isinstance(tool, dict):
            return
        tool_type = tool.get("type")
        explicit_namespace = tool.get(_RESPONSES_BRIDGE_NAMESPACE_KEY)
        namespace = (
            explicit_namespace
            if isinstance(explicit_namespace, str) and explicit_namespace.strip()
            else inherited_namespace
        )
        if tool_type == "namespace":
            raw_namespace = tool.get("name")
            namespace = raw_namespace.strip() if isinstance(raw_namespace, str) else namespace
            child_tools = tool.get("tools")
            if isinstance(child_tools, list):
                for child_tool in child_tools:
                    visit(child_tool, namespace)
            return
        if tool_type == "function":
            function = tool.get("function")
            function_dict = function if isinstance(function, dict) else {}
            add_tool_name(function_dict.get("name") or tool.get("name"), namespace)
            return
        # Responses custom tools are also flattened to Chat function tools.
        # Keep their namespace so the restored custom_tool_call remains
        # executable by the client that declared the namespace.
        if tool_type == "custom":
            add_tool_name(tool.get("name"), namespace)

    if isinstance(value, list):
        for item in value:
            visit(item)
    return namespace_by_name


def _responses_custom_tool_names_from_tools(value: Any) -> set[str]:
    names: set[str] = set()

    def add_tool_name(name: Any) -> None:
        normalized = _routing_module._valid_chat_tool_name(name)
        if normalized is not None:
            names.add(normalized)

    def visit(tool: Any) -> None:
        if not isinstance(tool, dict):
            return
        tool_type = tool.get("type")
        if tool.get(_RESPONSES_BRIDGE_CUSTOM_TOOL_KEY) is True:
            add_tool_name(tool.get("name"))
        if tool_type == "custom":
            add_tool_name(tool.get("name"))
            return
        if tool_type == "namespace":
            child_tools = tool.get("tools")
            if isinstance(child_tools, list):
                for child_tool in child_tools:
                    visit(child_tool)

    if isinstance(value, list):
        for item in value:
            visit(item)
    return names


def _responses_custom_tool_names(
    request_input: Any = None,
    responses_api_request: Any = None,
) -> set[str]:
    names: set[str] = set()
    request_tools = _web_search_native_module._response_item_get(responses_api_request, "tools")
    names.update(_responses_custom_tool_names_from_tools(request_tools))
    names.update(
        _responses_custom_tool_names_from_tools(
            _responses_tools_module._responses_input_tool_search_output_tools(request_input)
        )
    )
    names.update(
        _responses_custom_tool_names_from_tools(
            _responses_tools_module._responses_input_additional_tools(request_input)
        )
    )
    return names


def _responses_namespace_tool_map(
    request_input: Any = None,
    responses_api_request: Any = None,
) -> dict[str, str]:
    namespace_by_name: dict[str, str] = {}
    request_tools = _web_search_native_module._response_item_get(responses_api_request, "tools")
    namespace_by_name.update(_responses_namespace_tool_map_from_tools(request_tools))
    namespace_by_name.update(
        _responses_namespace_tool_map_from_tools(
            _responses_tools_module._responses_input_tool_search_output_tools(request_input)
        )
    )
    namespace_by_name.update(
        _responses_namespace_tool_map_from_tools(
            _responses_tools_module._responses_input_additional_tools(request_input)
        )
    )
    return namespace_by_name


def _restore_response_function_call_namespace(
    item: Any,
    namespace_by_name: Optional[dict[str, str]],
) -> Any:
    if not namespace_by_name:
        return item
    if _web_search_native_module._response_item_get(item, "type") not in {
        "function_call",
        "custom_tool_call",
    }:
        return item
    if _web_search_native_module._response_item_get(item, "namespace") is not None:
        return item
    name = _web_search_native_module._response_item_get(item, "name")
    namespace = namespace_by_name.get(name) if isinstance(name, str) else None
    if namespace:
        _response_item_set(item, "namespace", namespace)
    return item


def _restore_response_custom_tool_call(
    item: Any,
    custom_tool_names: Optional[set[str]],
    *,
    normalize_exec_input: bool = True,
) -> Any:
    if not custom_tool_names:
        return item
    if _web_search_native_module._response_item_get(item, "type") != "function_call":
        return item
    name = _web_search_native_module._response_item_get(item, "name")
    if not isinstance(name, str) or name not in custom_tool_names:
        return item

    converted = _streaming_module._jsonable(item)
    if not isinstance(converted, dict):
        return item
    converted = copy.deepcopy(converted)
    converted["type"] = "custom_tool_call"
    if "id" in converted:
        converted["id"] = _responses_custom_tool_item_id(converted.get("id"))
    arguments = converted.pop("arguments", None)
    if "input" not in converted:
        converted["input"] = _custom_tool_input_from_chat_arguments(arguments)
    if normalize_exec_input and name == "exec":
        converted["input"] = _normalize_exec_custom_tool_input(converted.get("input"))
    if converted.get("status") is None:
        converted["status"] = "completed"
    return converted


def _normalize_exec_custom_tool_input(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    patch = value.strip()
    if not (
        patch.startswith("*** Begin Patch")
        and patch.endswith("*** End Patch")
    ):
        return value
    return f"text(await tools.apply_patch({json.dumps(patch, ensure_ascii=False)}));"


def _custom_tool_input_from_chat_arguments(arguments: Any) -> str:
    if arguments is None:
        return ""
    if isinstance(arguments, str):
        text = arguments
        try:
            parsed = json.loads(text)
        except Exception:
            return text
    else:
        parsed = arguments
    if isinstance(parsed, dict) and isinstance(parsed.get("input"), str):
        return parsed["input"]
    if isinstance(arguments, str):
        return arguments
    return json.dumps(arguments, ensure_ascii=False)


def _custom_tool_input_prefix_from_chat_arguments(arguments: Any) -> str:
    if not isinstance(arguments, str):
        return _custom_tool_input_from_chat_arguments(arguments)
    parsed_input = _custom_tool_input_from_chat_arguments(arguments)
    if parsed_input != arguments:
        return parsed_input
    input_start = _json_string_property_value_start(arguments, "input")
    if input_start is None:
        return ""
    return _json_string_prefix(arguments[input_start:])


def _json_string_property_value_start(text: str, property_name: str) -> Optional[int]:
    decoder = json.JSONDecoder()
    index = 0
    while True:
        key_index = text.find('"', index)
        if key_index < 0:
            return None
        try:
            key, end_index = decoder.raw_decode(text[key_index:])
        except Exception:
            return None
        if isinstance(key, str) and key == property_name:
            colon_index = text.find(":", key_index + end_index)
            if colon_index < 0:
                return None
            value_index = colon_index + 1
            while value_index < len(text) and text[value_index].isspace():
                value_index += 1
            if value_index < len(text) and text[value_index] == '"':
                return value_index
            return None
        index = key_index + max(end_index, 1)


def _json_string_prefix(text: str) -> str:
    if not text.startswith('"'):
        return ""
    output: list[str] = []
    index = 1
    while index < len(text):
        char = text[index]
        if char == '"':
            break
        if char != "\\":
            output.append(char)
            index += 1
            continue
        if index + 1 >= len(text):
            break
        escape = text[index + 1]
        if escape in {'"', "\\", "/"}:
            output.append(escape)
            index += 2
            continue
        escape_map = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
        if escape in escape_map:
            output.append(escape_map[escape])
            index += 2
            continue
        if escape == "u":
            digits = text[index + 2 : index + 6]
            if len(digits) < 4 or any(digit not in "0123456789abcdefABCDEF" for digit in digits):
                break
            output.append(chr(int(digits, 16)))
            index += 6
            continue
        break
    return "".join(output)


class _CustomToolInputDeltaTracker:
    def __init__(self) -> None:
        self.arguments_by_item_id: dict[str, str] = {}
        self.input_by_item_id: dict[str, str] = {}

    def append_arguments_delta(self, item_id: str, delta: str) -> str:
        arguments = self.arguments_by_item_id.get(item_id, "") + delta
        self.arguments_by_item_id[item_id] = arguments
        return self._new_input_delta(item_id, arguments)

    def complete_arguments(self, item_id: str, arguments: str) -> str:
        self.arguments_by_item_id[item_id] = arguments
        return self._new_input_delta(item_id, arguments)

    def _new_input_delta(self, item_id: str, arguments: str) -> str:
        input_text = _custom_tool_input_prefix_from_chat_arguments(arguments)
        previous = self.input_by_item_id.get(item_id, "")
        if not input_text.startswith(previous):
            previous = ""
        delta = input_text[len(previous) :]
        self.input_by_item_id[item_id] = input_text
        return delta


def _stream_function_arguments_event_item_id(event: Any) -> Optional[str]:
    for key in ("item_id", "call_id", "id"):
        value = _web_search_native_module._response_item_get(event, key)
        if isinstance(value, str) and value:
            return value
    return None


def _normalize_custom_tool_input_event(
    event: Any,
    custom_tool_item_ids: set[str],
    input_delta_tracker: _CustomToolInputDeltaTracker,
) -> Optional[Any]:
    event_type = _web_search_native_module._response_item_get(event, "type")
    if not isinstance(event_type, str) or event_type not in {
        "response.function_call_arguments.delta",
        "response.function_call_arguments.done",
    }:
        return event
    raw_item_id = _stream_function_arguments_event_item_id(event)
    item_id = _responses_custom_tool_item_id(raw_item_id)
    if item_id not in custom_tool_item_ids:
        return event

    converted = copy.deepcopy(event)
    if raw_item_id != item_id:
        for key in ("item_id", "id"):
            if _web_search_native_module._response_item_get(converted, key) == raw_item_id:
                _response_item_set(converted, key, item_id)
    if event_type.endswith(".delta"):
        delta = _web_search_native_module._response_item_get(event, "delta")
        if not isinstance(delta, str) or not item_id:
            return None
        input_delta = input_delta_tracker.append_arguments_delta(item_id, delta)
        if not input_delta:
            return None
        _response_item_set(converted, "type", "response.custom_tool_call_input.delta")
        _response_item_set(converted, "delta", input_delta)
        return converted

    arguments = _web_search_native_module._response_item_get(event, "arguments")
    if not isinstance(arguments, str) or not item_id:
        return None
    input_text = _custom_tool_input_from_chat_arguments(arguments)
    input_delta_tracker.complete_arguments(item_id, arguments)
    _response_item_set(converted, "type", "response.custom_tool_call_input.done")
    _response_item_set(converted, "input", input_text)
    if isinstance(converted, dict):
        converted.pop("arguments", None)
    else:
        try:
            delattr(converted, "arguments")
        except Exception:
            pass
    return converted


def _normalize_response_tool_search_output(
    response: Any,
    namespace_by_name: Optional[dict[str, str]] = None,
    custom_tool_names: Optional[set[str]] = None,
    *,
    normalize_exec_input: bool = True,
) -> Any:
    output = _web_search_native_module._response_item_get(response, "output")
    if not isinstance(output, list):
        return response
    for index, item in enumerate(output):
        converted = _responses_tool_search_call_from_function_call(item)
        converted = _restore_response_custom_tool_call(
            converted,
            custom_tool_names,
            normalize_exec_input=normalize_exec_input,
        )
        output[index] = _restore_response_function_call_namespace(
            converted,
            namespace_by_name,
        )
    return response


def _responses_output_has_non_message_item(output: Any) -> bool:
    if not isinstance(output, list):
        return False
    return any(_web_search_native_module._response_item_get(item, "type") != "message" for item in output)


def _strip_empty_message_items_when_structured_output_present(response: Any) -> Any:
    output = _web_search_native_module._response_item_get(response, "output")
    if not isinstance(output, list) or not _responses_output_has_non_message_item(output):
        return response

    filtered_output: list[Any] = []
    changed = False
    for item in output:
        if (
            _web_search_native_module._response_item_get(item, "type") == "message"
            and not _payload_has_visible_text(item)
        ):
            changed = True
            continue
        filtered_output.append(item)

    if changed:
        _response_item_set(response, "output", filtered_output)
    return response


def _streaming_completion_message(response: Any) -> Any:
    try:
        choices = getattr(response, "choices", None)
        if isinstance(choices, list) and choices:
            return getattr(choices[0], "message", None)
    except Exception:
        return None
    return None


#: What a message must carry to be worth an output item.  The chunk guard below
#: and the terminal-done guard here answer one question -- does this message
#: hold anything a client renders -- so they read one list.  They used to keep
#: two: ``thinking_blocks`` and ``annotations`` opened an item and then were
#: not counted when the finished message was judged empty, which left a blank
#: activity row nobody could see the cause of.
_MESSAGE_OUTPUT_PAYLOAD_KEYS = (
    "content",
    "reasoning_content",
    "thinking_blocks",
    "tool_calls",
    "function_call",
    "annotations",
)


def _payload_carries_output(payload: Any) -> bool:
    """Whether one delta/message holds anything worth an output item."""

    for key in _MESSAGE_OUTPUT_PAYLOAD_KEYS:
        value = _web_search_native_module._response_item_get(payload, key)
        if isinstance(value, str):
            if value:
                return True
        elif value not in (None, "", [], {}):
            return True
    return False


def _streaming_completion_should_skip_empty_message_events(response: Any) -> bool:
    message = _streaming_completion_message(response)
    if message is None or _payload_has_visible_text(message):
        return False

    return _payload_carries_output(_streaming_module._jsonable(message))


def _chat_completion_chunk_has_output_payload(chunk: Any) -> bool:
    """Return whether a Chat chunk can start a visible/structured output item.

    Chat providers commonly send an initial chunk containing only the
    assistant role.  The stock Chat-to-Responses iterator used to turn that
    marker into an empty message item, which downstream clients render as a
    blank activity row before the actual tool call or answer arrives.
    """
    choices = _web_search_native_module._response_item_get(chunk, "choices")
    if not isinstance(choices, (list, tuple)) or not choices:
        return False
    delta = _web_search_native_module._response_item_get(choices[0], "delta")
    if delta is None:
        return False
    return _payload_carries_output(delta)


def _normalize_tool_search_output_item_event(
    event: Any,
    namespace_by_name: Optional[dict[str, str]] = None,
    custom_tool_names: Optional[set[str]] = None,
    *,
    normalize_exec_input: bool = True,
) -> Any:
    item = _web_search_native_module._response_item_get(event, "item")
    converted = _responses_tool_search_call_from_function_call(item)
    converted = _restore_response_custom_tool_call(
        converted,
        custom_tool_names,
        normalize_exec_input=normalize_exec_input,
    )
    converted = _restore_response_function_call_namespace(
        converted,
        namespace_by_name,
    )
    if converted is item:
        return event
    event_item = converted
    if isinstance(converted, dict) and item is not None and not isinstance(item, dict):
        try:
            event_item = item.__class__(**converted)
        except Exception:
            event_item = converted
    if isinstance(event, dict):
        event["item"] = event_item
        return event
    try:
        setattr(event, "item", event_item)
    except Exception:
        try:
            event.__dict__["item"] = event_item
        except Exception:
            pass
    return event


def _normalize_response_stream_tool_bridge_chunk(
    chunk: Any,
    namespace_by_name: Optional[dict[str, str]] = None,
    custom_tool_names: Optional[set[str]] = None,
    custom_tool_item_ids: Optional[set[str]] = None,
    input_delta_tracker: Optional[_CustomToolInputDeltaTracker] = None,
) -> Any:
    chunk_type = _streaming_module._stream_chunk_type(chunk)
    if chunk_type in {"response.output_item.added", "response.output_item.done"}:
        normalized = _normalize_tool_search_output_item_event(
            chunk,
            namespace_by_name,
            custom_tool_names,
            normalize_exec_input=False,
        )
        item = _web_search_native_module._response_item_get(normalized, "item")
        if (
            custom_tool_item_ids is not None
            and _web_search_native_module._response_item_get(item, "type") == "custom_tool_call"
        ):
            item_id = _streaming_module._stream_output_item_key(item)
            if isinstance(item_id, str) and item_id:
                custom_tool_item_ids.add(item_id)
        return normalized

    if chunk_type in {
        "response.function_call_arguments.delta",
        "response.function_call_arguments.done",
    }:
        if custom_tool_item_ids is None or input_delta_tracker is None:
            return chunk
        return _normalize_custom_tool_input_event(
            chunk,
            custom_tool_item_ids,
            input_delta_tracker,
        )

    response = _web_search_native_module._response_item_get(chunk, "response")
    if response is None:
        return chunk
    _normalize_response_tool_search_output(
        response,
        namespace_by_name,
        custom_tool_names,
        normalize_exec_input=False,
    )
    return chunk


class _PendingToolSearchNormalizationState:
    """Bookkeeping that has to outlive one queue-normalization pass."""

    def __init__(self) -> None:
        self.custom_tool_item_ids: set[str] = set()
        self.input_delta_tracker = _CustomToolInputDeltaTracker()
        self.done_item_ids: set[str] = set()
        self.last_event: Any = None


def _normalize_pending_tool_search_events(
    iterator: Any,
    namespace_by_name: Optional[dict[str, str]] = None,
    custom_tool_names: Optional[set[str]] = None,
) -> None:
    pending = getattr(iterator, "_pending_tool_events", None)
    if not isinstance(pending, list):
        return
    if namespace_by_name is None:
        namespace_by_name = _responses_namespace_tool_map(
            getattr(iterator, "request_input", None),
            getattr(iterator, "responses_api_request", None),
        )
    if custom_tool_names is None:
        custom_tool_names = _responses_custom_tool_names(
            getattr(iterator, "request_input", None),
            getattr(iterator, "responses_api_request", None),
        )
    state = getattr(iterator, "_pending_tool_search_normalization_state", None)
    if not isinstance(state, _PendingToolSearchNormalizationState):
        state = _PendingToolSearchNormalizationState()
        try:
            iterator._pending_tool_search_normalization_state = state
        except Exception:
            # Without a place to keep the cursor the whole queue is re-walked
            # below; a fresh tracker still covers the current call.
            pass
    start = 0
    if state.last_event is not None:
        for index in range(len(pending) - 1, -1, -1):
            if pending[index] is state.last_event:
                start = index + 1
                break
    normalized_pending: List[Any] = []
    for event in pending[start:]:
        normalized = _normalize_response_stream_tool_bridge_chunk(
            event,
            namespace_by_name,
            custom_tool_names,
            state.custom_tool_item_ids,
            state.input_delta_tracker,
        )
        if normalized is not None:
            normalized_pending.append(normalized)
    pending[start:] = normalized_pending
    _append_missing_pending_tool_search_done_events(
        pending,
        pending[start:],
        state.done_item_ids,
    )
    state.last_event = pending[-1] if pending else None


def _release_completed_web_search_events(iterator: Any) -> None:
    """Emit a provider search as soon as its result arrives.

    LiteLLM keeps a native ``web_search`` call in
    ``provider_specific_fields['web_search_calls']`` while the call streams and
    only turns it into ``response.web_search_call.*`` events when the stream
    ends (``_queue_final_tool_call_done_events``).  The answer's own text deltas
    are queued in ``_pending_response_events``, which the iterator drains before
    ``_pending_tool_events`` -- so every text delta overtakes a search that is
    still waiting, and the client renders the whole answer above the searches it
    came from.  Measured in one live Codex task, whose four searches all
    rendered below the paragraph they produced.

    A ``web_search_tool_result`` block is folded into the accumulated call on the
    chunk that carries it, so a call that has reached ``completed`` is a search
    that has finished -- releasing it there puts it ahead of the text that could
    only have been written afterwards.
    """

    queue = getattr(iterator, "_queue_web_search_events", None)
    calls = getattr(iterator, "_web_search_calls", None)
    pending_tools = getattr(iterator, "_pending_tool_events", None)
    pending_response = getattr(iterator, "_pending_response_events", None)
    if (
        not callable(queue)
        or not isinstance(calls, dict)
        or not isinstance(pending_tools, list)
        or not isinstance(pending_response, list)
    ):
        return

    queued_ids = getattr(iterator, "_queued_web_search_call_ids", None)
    if not isinstance(queued_ids, set):
        queued_ids = set()
        try:
            iterator._queued_web_search_call_ids = queued_ids
        except Exception:
            return

    released = 0
    for call_id, item in list(calls.items()):
        if call_id in queued_ids:
            continue
        if _web_search_native_module._response_item_get(item, "status") != "completed":
            continue
        queue(call_id, item)
        queued_ids.add(call_id)
        released += 1
    if not released:
        return

    # The lifecycle frames were appended last, but the frames already waiting
    # include a reasoning block that the provider wrote *before* this search --
    # the reasoning item is ``output_index`` 0 and the search is 1, so a client
    # that reads them out of order renders the thinking below the answer (this
    # is exactly what placed a ``claude-opus-5-5`` thinking block under the
    # paragraph it had reasoned about).  The search is therefore inserted after
    # every queued reasoning frame and before the answer's own text.
    lifecycle = [
        event
        for event in pending_tools
        if _response_event_type(event).startswith("response.web_search_call.")
        or _response_item_is_web_search_output_event(event)
    ]
    if not lifecycle:
        return
    pending_tools[:] = [event for event in pending_tools if event not in lifecycle]
    insert_at = _first_answer_frame_index(pending_response)
    pending_response[insert_at:insert_at] = lifecycle


def _first_answer_frame_index(pending: list[Any]) -> int:
    """Where the answer starts, so a search can be placed ahead of it.

    Everything a provider says before the answer -- its reasoning item and that
    item's text frames -- stays in front: those describe how the search was
    decided, and the client renders them in the ``output_index`` order the
    provider itself assigned.
    """

    for index, event in enumerate(pending):
        if _response_item_is_reasoning_output_event(event):
            continue
        if _response_event_type(event).startswith(
            ("response.reasoning_summary", "response.reasoning_text")
        ):
            continue
        return index
    return len(pending)


def _response_item_is_reasoning_output_event(event: Any) -> bool:
    """Whether a queued event adds or finishes a ``reasoning`` item."""

    if _response_event_type(event) not in {
        "response.output_item.added",
        "response.output_item.done",
    }:
        return False
    item = (
        event.get("item")
        if isinstance(event, dict)
        else getattr(event, "item", None)
    )
    return _web_search_native_module._response_item_get(item, "type") == (
        "reasoning"
    )


def _response_event_type(event: Any) -> str:
    """An event's ``type``, for both the pydantic events and plain dicts."""

    value = (
        event.get("type")
        if isinstance(event, dict)
        else getattr(event, "type", None)
    )
    return str(value or "")


def _response_item_is_web_search_output_event(event: Any) -> bool:
    """Whether a queued event adds or finishes a ``web_search_call`` item."""

    if _response_event_type(event) not in {
        "response.output_item.added",
        "response.output_item.done",
    }:
        return False
    item = (
        event.get("item")
        if isinstance(event, dict)
        else getattr(event, "item", None)
    )
    return _web_search_native_module._response_item_get(item, "type") == (
        "web_search_call"
    )



def _append_missing_pending_tool_search_done_events(
    pending: list[Any],
    events: Optional[list[Any]] = None,
    done_item_ids: Optional[set[str]] = None,
) -> None:
    added: dict[str, tuple[int, dict[str, Any]]] = {}
    done_ids = done_item_ids if done_item_ids is not None else set()
    if events is None:
        events = pending
    for event in events:
        event_type = _web_search_native_module._response_item_get(event, "type")
        item = _web_search_native_module._response_item_get(event, "item")
        item_type = _web_search_native_module._response_item_get(item, "type")
        item_id = _streaming_module._stream_output_item_key(item)
        if not item_id or item_type != "tool_search_call":
            continue
        if event_type == "response.output_item.done":
            done_ids.update(_streaming_module._stream_output_item_identity_keys(item))
            continue
        if event_type != "response.output_item.added":
            continue
        output_index = _web_search_native_module._response_item_get(event, "output_index", len(added) + 1)
        if not isinstance(output_index, int):
            output_index = len(added) + 1
        json_item = _streaming_module._jsonable(item)
        if isinstance(json_item, dict):
            added[item_id] = (output_index, json_item)

    for item_id, (output_index, item) in added.items():
        if any(identity_key in done_ids for identity_key in _streaming_module._stream_output_item_identity_keys(item)):
            continue
        done_item = copy.deepcopy(item)
        done_item["status"] = "completed"
        pending.append(
            {
                "type": "response.output_item.done",
                "output_index": output_index,
                "item": done_item,
            }
        )
        done_ids.update(_streaming_module._stream_output_item_identity_keys(done_item))


# ---------------------------------------------------------------------------
# Leaked reasoning wrappers in message text
# ---------------------------------------------------------------------------

# Relays that serve a reasoning backend sometimes leave the model's thought
# summary inside the assistant's *visible* text, wrapped in a `<thinking>`
# opener that is frequently never closed:
#
#     <thinking>**Searching official sources**\n**Planning label review**
#
# The client stores that text as the assistant message, so the wrapper shows up
# in the transcript and the next request replays it, which teaches the model to
# keep writing the tags.  Only the wrapper tokens are removed here: the item,
# its id, its type, its position and every other character stay exactly as the
# upstream sent them, so the client's record of the turn keeps its shape and the
# context the next request replays keeps the same words minus the inert
# markers.  An opener with no closer keeps its text — a relay that never closes
# the wrapper is still reporting what the model thought, and that summary is
# part of the turn.
_REASONING_WRAPPER_TAGS = ("thinking", "think", "budget:thinking")
_REASONING_UNAVAILABLE_MARKER = "[reasoning unavailable]"
_ANALYSIS_OPEN = "<analysis>"
_ANALYSIS_CLOSE = "</analysis>"
_SUMMARY_OPEN = "<summary>"
_SUMMARY_CLOSE = "</summary>"
_REASONING_WRAPPER_STATE_KEY = "_young_router_reasoning_wrapper_state"
_REASONING_WRAPPER_TEXT_EVENT_TYPES = frozenset(
    {
        "response.output_text.delta",
        "response.output_text.done",
        "response.reasoning_summary_text.delta",
        "response.reasoning_summary_text.done",
        "response.reasoning_text.delta",
        "response.reasoning_text.done",
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_part.done",
        "response.content_part.added",
        "response.content_part.done",
        "response.output_item.added",
        "response.output_item.done",
        "response.completed",
    }
)
_REASONING_WRAPPER_PART_TYPES = frozenset(
    {"output_text", "reasoning_text", "summary_text"}
)


def _reasoning_wrapper_opener(text: str) -> Optional[tuple[str, int, int]]:
    """Return ``(tag, start, end)`` when ``text`` opens with a wrapper tag.

    Only the very beginning of the text counts; a tag mentioned later in the
    message is the model's own words and stays.
    """

    if not isinstance(text, str) or not text:
        return None
    start = 0
    while start < len(text) and text[start].isspace():
        start += 1
    for tag in _REASONING_WRAPPER_TAGS:
        opener = f"<{tag}>"
        if text.startswith(opener, start):
            return tag, start, start + len(opener)
        # Some reasoning routes drop the closing ``>`` while retaining the
        # opening tag token, producing ``<thinkingThe next step...``. Accept
        # that exact marker when the following character begins prose, while
        # keeping custom tags such as ``<thinking-out-loud>`` untouched.
        bare_opener = f"<{tag}"
        if text.startswith(bare_opener, start):
            end = start + len(bare_opener)
            if end == len(text):
                return tag, start, end
            following = text[end]
            if (
                following.isspace()
                or following in "[("
                or following.isupper()
                or "\u3400" <= following <= "\u9fff"
            ):
                return tag, start, end
    return None


def _reasoning_wrapper_opener_incomplete(text: str) -> bool:
    """Return whether ``text`` may still grow into a wrapper opener."""

    if not isinstance(text, str) or not text:
        return False
    start = 0
    while start < len(text) and text[start].isspace():
        start += 1
    remainder = text[start:]
    if not remainder:
        # Whitespace only: an opener may still be on its way.
        return True
    return any(
        remainder != f"<{tag}>" and f"<{tag}>".startswith(remainder)
        for tag in _REASONING_WRAPPER_TAGS
    )


#: A marker that occupies a line of its own.  Measured 2026-11-20 in a Codex
#: transcript: the relay writes ``<thinking>`` as its own paragraph between two
#: tool-call blocks, which is neither the start of the message nor prose, so the
#: leading-opener rule above never saw it and the tag itself was rendered to the
#: reader.  A token that shares its line with other words is the model talking
#: about a tag (``see the <thinking> tag``) and stays.
_REASONING_WRAPPER_STANDALONE_RE = re.compile(
    r"(?m)^[ \t]*</?(?:budget:thinking|thinking|think)>[ \t]*(?=\r?\n|$)"
)
# A wrapper that ended one line and a malformed opener that began the next
# line are both left behind by relays that strip only one side of the token.
# Removing a closing marker at a line boundary also handles the common
# ``Build now.</thinking>`` shape, where the marker shares the line with text.
_REASONING_WRAPPER_LINE_END_CLOSE_RE = re.compile(
    r"(?m)[ \t]*</(?:budget:thinking|thinking|think)>[ \t]*(?=\r?\n|$)"
)
_REASONING_WRAPPER_LINE_START_OPEN_RE = re.compile(
    r"(?m)^[ \t]*<(?:budget:thinking|thinking|think)"
    r"(?:>|[ \t]*(?=\r?\n|$)|(?=[A-Z\[\(\u3400-\u9fff]))"
)
_REASONING_UNAVAILABLE_PREFIX_RE = re.compile(
    r"^(?:[ \t\r\n]*\[reasoning unavailable\])+[ \t\r\n]*"
)
_REASONING_UNAVAILABLE_LINE_START_RE = re.compile(
    r"(?m)^[ \t]*\[reasoning unavailable\][ \t]*"
)
_SUMMARY_OPEN_AT_START_RE = re.compile(r"^[ \t\r\n]*<summary>[ \t]*(?:\r?\n)?")
_SUMMARY_TAG_LINE_RE = re.compile(r"(?m)^[ \t]*</?summary>[ \t]*(?=\r?\n|$)")
_SUMMARY_CLOSE_AT_END_RE = re.compile(r"[ \t]*</summary>[ \t\r\n]*$")


def _strip_leading_analysis_block(text: str) -> str:
    """Drop an internal ``<analysis>`` block from the start of a response.

    DeepSeek-style summarization emits ``<analysis>...</analysis><summary>
    ...</summary>``. The analysis block is scratch work for the model; only
    the summary belongs in the conversation. An unclosed analysis block is
    dropped to the end so a truncated stream cannot leak it as prose.
    """

    stripped = text.lstrip(" \t\r\n")
    if not stripped.startswith(_ANALYSIS_OPEN):
        return text
    close = stripped.find(_ANALYSIS_CLOSE, len(_ANALYSIS_OPEN))
    if close < 0:
        return ""
    return stripped[close + len(_ANALYSIS_CLOSE) :].lstrip(" \t\r\n")


def _strip_summary_wrapper(text: str) -> str:
    match = _SUMMARY_OPEN_AT_START_RE.match(text)
    if match is None:
        return text
    cleaned = text[match.end() :]
    cleaned = _SUMMARY_TAG_LINE_RE.sub("", cleaned)
    return _SUMMARY_CLOSE_AT_END_RE.sub("", cleaned)


def _reasoning_wrapper_pending_len(text: str) -> int:
    """Length of a trailing fragment that may still grow into a marker."""

    if not isinstance(text, str) or not text:
        return 0
    best = 0
    for tag in _REASONING_WRAPPER_TAGS:
        for token, needs_boundary in (
            (f"<{tag}>", True),
            (f"</{tag}>", False),
        ):
            for length in range(1, len(token)):
                if text.endswith(token[:length]) and length > best:
                    # Only a fragment that starts at a plausible boundary
                    # counts for an opener: a plain "<" mid-sentence is text.
                    # A closing marker is unambiguous even when attached to
                    # the thought text it terminates.
                    prefix = text[: -length]
                    if (
                        not needs_boundary
                        or not prefix
                        or prefix.endswith(("\n", "\r", ">", "]", " ", "\t"))
                    ):
                        best = length
    marker = _REASONING_UNAVAILABLE_MARKER
    for length in range(1, len(marker)):
        if text.endswith(marker[:length]) and length > best:
            # The marker may begin at the start, after a newline, after the
            # previous marker, or directly after a malformed ``<thinking``
            # opener. Hold every trailing prefix; a non-marker continuation
            # releases it unchanged on the next delta.
            best = length
    for token, needs_boundary in (
        (_ANALYSIS_OPEN, True),
        (_ANALYSIS_CLOSE, False),
        (_SUMMARY_OPEN, True),
        (_SUMMARY_CLOSE, False),
    ):
        for length in range(1, len(token)):
            if not text.endswith(token[:length]) or length <= best:
                continue
            prefix = text[: -length]
            if (
                not needs_boundary
                or not prefix
                or prefix.endswith(("\n", "\r", ">", "]", " ", "\t"))
            ):
                best = length
    return best


def _strip_reasoning_wrapper(text: str) -> str:
    """Remove a leaked reasoning wrapper from an assistant message's text."""

    cleaned = _REASONING_UNAVAILABLE_PREFIX_RE.sub("", text)
    cleaned = _REASONING_UNAVAILABLE_LINE_START_RE.sub("", cleaned)
    cleaned = _strip_leading_analysis_block(cleaned)
    opener = _reasoning_wrapper_opener(cleaned)
    if opener is not None:
        tag, start, end = opener
        closer = f"</{tag}>"
        index = cleaned.find(closer, end)
        malformed = not cleaned.startswith(f"<{tag}>", start)
        if index >= 0:
            body = cleaned[end:index]
            if malformed and body.endswith("]>"):
                # A relay can move the angle bracket that closes a malformed
                # opener to the end of the thought it wraps.
                body = body[:-1]
            cleaned = cleaned[:start] + body + cleaned[index + len(closer) :]
        else:
            # The wrapper was never closed: everything after the opener is the
            # thought summary.  A trailing fragment of the closer is a truncated
            # marker rather than content, so it goes with the opener.
            trailing = _web_search_native_module._raw_tool_call_pending_prefix_len(
                cleaned,
                closer,
            )
            body = cleaned[end : len(cleaned) - trailing] if trailing else cleaned[end:]
            if malformed and body.endswith("]>"):
                body = body[:-1]
            cleaned = cleaned[:start] + body
    cleaned = _REASONING_WRAPPER_STANDALONE_RE.sub("", cleaned)
    cleaned = _REASONING_WRAPPER_LINE_END_CLOSE_RE.sub("", cleaned)
    cleaned = _REASONING_WRAPPER_LINE_START_OPEN_RE.sub("", cleaned)
    cleaned = _REASONING_UNAVAILABLE_PREFIX_RE.sub("", cleaned)
    cleaned = _REASONING_UNAVAILABLE_LINE_START_RE.sub("", cleaned)
    cleaned = _strip_leading_analysis_block(cleaned)
    return _strip_summary_wrapper(cleaned)


class _LeakedReasoningWrapperFilter:
    """Deliver one message item's text with its leaked wrapper removed.

    The filter works on the text received so far, so a marker split across two
    chunks is handled as one and the text handed to the client always equals
    ``_strip_reasoning_wrapper`` of the text received so far.
    """

    def __init__(self) -> None:
        self.seen = ""
        self.emitted = ""

    def consume(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return ""
        self.seen += text
        if _reasoning_wrapper_opener_incomplete(self.seen):
            return ""
        pending = _reasoning_wrapper_pending_len(self.seen)
        # A marker split across two deltas: hold the fragment back before
        # cleaning. Removing it from the raw text keeps line-start cleanup from
        # swallowing a partial token and then trimming unrelated characters.
        candidate = self.seen[:-pending] if pending else self.seen
        visible = _strip_reasoning_wrapper(candidate)
        if not visible.startswith(self.emitted):
            # Safety net: hand over the whole visible text rather than a diff
            # that would drop text the client is still holding.
            self.emitted = visible
            return visible
        delta = visible[len(self.emitted) :]
        self.emitted = visible
        return delta

    def reset(self) -> None:
        self.seen = ""
        self.emitted = ""


class _ReasoningWrapperStreamState:
    """One leaked-wrapper filter per message item of a request."""

    def __init__(self) -> None:
        self.filters: dict[str, _LeakedReasoningWrapperFilter] = {}

    def filter_for(self, item_id: Any) -> _LeakedReasoningWrapperFilter:
        key = item_id if isinstance(item_id, str) and item_id else ""
        found = self.filters.get(key)
        if found is None:
            found = _LeakedReasoningWrapperFilter()
            self.filters[key] = found
        return found

    def consume_delta(self, item_id: Any, text: str) -> str:
        return self.filter_for(item_id).consume(text)


def _reasoning_wrapper_stream_state(
    request_data: Any,
) -> Optional[_ReasoningWrapperStreamState]:
    if not isinstance(request_data, dict):
        return None
    state = request_data.get(_REASONING_WRAPPER_STATE_KEY)
    if not isinstance(state, _ReasoningWrapperStreamState):
        state = _ReasoningWrapperStreamState()
        request_data[_REASONING_WRAPPER_STATE_KEY] = state
    return state


def _sanitize_reasoning_wrapper_message_item(item: Any) -> bool:
    """Strip a leaked wrapper from a message item's ``output_text`` parts."""

    if not isinstance(item, dict) or item.get("type") != "message":
        return False
    content = item.get("content")
    if not isinstance(content, list):
        return False
    changed = False
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "output_text":
            continue
        text = part.get("text")
        if not isinstance(text, str):
            continue
        cleaned = _strip_reasoning_wrapper(text)
        if cleaned != text:
            part["text"] = cleaned
            changed = True
    return changed


def _sanitize_reasoning_wrapper_reasoning_item(item: Any) -> bool:
    """Strip leaked wrapper markers from a reasoning item's visible text."""

    if not isinstance(item, dict) or item.get("type") != "reasoning":
        return False
    changed = False
    for field in ("summary", "content"):
        parts = item.get(field)
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict) or part.get("type") not in _REASONING_WRAPPER_PART_TYPES:
                continue
            text = part.get("text")
            if not isinstance(text, str):
                continue
            cleaned = _strip_reasoning_wrapper(text)
            if cleaned != text:
                part["text"] = cleaned
                changed = True
    return changed


def _sanitize_reasoning_wrapper_response_objects(response: Any) -> bool:
    """Strip leaked wrappers from every message item of a finished response."""

    if not isinstance(response, dict):
        return False
    changed = False
    output = response.get("output")
    if isinstance(output, list):
        for item in output:
            if _sanitize_reasoning_wrapper_message_item(item):
                changed = True
            if _sanitize_reasoning_wrapper_reasoning_item(item):
                changed = True
    output_text = response.get("output_text")
    if isinstance(output_text, str) and output_text:
        cleaned = _strip_reasoning_wrapper(output_text)
        if cleaned != output_text:
            response["output_text"] = cleaned
            changed = True
    return changed


def _sanitize_reasoning_wrapper_event(payload: Any, request_data: Any = None) -> bool:
    """Strip a leaked reasoning wrapper from a delivered Responses event.

    Returns whether the payload changed; the caller decides how to re-encode it.
    Item ids, item types, item order and every text character that is not a
    wrapper marker are preserved.
    """

    if not isinstance(payload, dict):
        return False
    event_type = payload.get("type")
    # A delivered event's type is not necessarily text: a malformed upstream
    # event must pass through untouched instead of raising out of the single
    # delivery choke point that calls this.
    if not isinstance(event_type, str) or event_type not in _REASONING_WRAPPER_TEXT_EVENT_TYPES:
        return False

    if event_type in {
        "response.output_text.delta",
        "response.reasoning_summary_text.delta",
        "response.reasoning_text.delta",
    }:
        delta = payload.get("delta")
        if not isinstance(delta, str) or not delta:
            return False
        state = _reasoning_wrapper_stream_state(request_data)
        stream_key = payload.get("item_id")
        if event_type != "response.output_text.delta":
            # A raw reasoning delta is often mirrored into a summary delta
            # with the same item id. Each event stream consumes its own copy.
            stream_key = f"{event_type}:{stream_key}"
        cleaned = (
            state.consume_delta(stream_key, delta)
            if state is not None
            else _strip_reasoning_wrapper(delta)
        )
        if cleaned == delta:
            return False
        payload["delta"] = cleaned
        return True

    if event_type in {
        "response.output_text.done",
        "response.reasoning_summary_text.done",
        "response.reasoning_text.done",
    }:
        text = payload.get("text")
        if not isinstance(text, str) or not text:
            return False
        cleaned = _strip_reasoning_wrapper(text)
        if cleaned == text:
            return False
        payload["text"] = cleaned
        return True

    if event_type in {
        "response.content_part.added",
        "response.content_part.done",
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_part.done",
    }:
        part = payload.get("part")
        if not isinstance(part, dict) or part.get("type") not in _REASONING_WRAPPER_PART_TYPES:
            return False
        text = part.get("text")
        if not isinstance(text, str) or not text:
            return False
        cleaned = _strip_reasoning_wrapper(text)
        if cleaned == text:
            return False
        part["text"] = cleaned
        return True

    if event_type in {"response.output_item.added", "response.output_item.done"}:
        item = payload.get("item")
        changed = _sanitize_reasoning_wrapper_message_item(item)
        return _sanitize_reasoning_wrapper_reasoning_item(item) or changed

    response = payload.get("response")
    return _sanitize_reasoning_wrapper_response_objects(response)


def _sanitize_reasoning_wrapper_response(response: Any, request_data: Any = None) -> Any:
    """Strip leaked wrappers from a whole Responses payload before delivery."""

    payload = _streaming_module._jsonable(response)
    if not isinstance(payload, dict):
        return response
    if not _sanitize_reasoning_wrapper_response_objects(payload):
        return response
    return payload
