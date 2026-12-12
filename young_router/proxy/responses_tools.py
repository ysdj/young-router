from __future__ import annotations

import json

from . import agent_message as _agent_message_module
from . import request_context as _request_context_module
from . import routing as _routing_module
from . import tools as _tools_module
from . import trace as _trace_module


from .base import (
    Any,
    HostedToolPlan,
    Optional,
    _HOSTED_COMPUTER_TOOL_TYPES,
    _UPSTREAM_URL_SURFACE_ANTHROPIC,
    _HOSTED_WEB_SEARCH_TOOL_TYPES,
    _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES,
    _RESPONSES_BRIDGE_CUSTOM_TOOL_KEY,
    _RESPONSES_BRIDGE_NAMESPACE_KEY,
    _RESPONSES_FUNCTION_TOOL_SCHEMA_RETRY_METADATA_KEY,
    _TOOL_SEARCH_BRIDGE_FUNCTION_NAME,
    copy,
    re,
)

#: The one tool declaration marker that has no constant in ``base``: a bridged
#: ``tool_search`` records how the client executes the search it returns.
_RESPONSES_BRIDGE_TOOL_SEARCH_EXECUTION_KEY = (
    "x-young-router-responses-tool-search-execution"
)
#: This proxy's own tool-declaration markers.  They exist so the response path
#: can find a declaration again; a provider that validates tool objects treats
#: them as unknown parameters, so they must never travel on a Responses wire.
_RESPONSES_BRIDGE_TOOL_MARKER_KEYS = (
    _RESPONSES_BRIDGE_NAMESPACE_KEY,
    _RESPONSES_BRIDGE_CUSTOM_TOOL_KEY,
    _RESPONSES_BRIDGE_TOOL_SEARCH_EXECUTION_KEY,
)


def _responses_tools_for_wire(tools: list[dict]) -> list[dict]:
    """Return tool declarations without this proxy's bridge markers.

    A Codex compaction replaces namespaced declarations with flat ones and
    replays its signed history byte-exact.  The history still names every tool
    the response path could need; the declaration list itself is validated by
    the upstream as an object schema, where ``x-young-router-*`` is an unknown
    parameter.  A compaction answer carries a summary or one encrypted item,
    never a client tool call, so nothing is lost by keeping the markers off
    that wire.
    """

    wire_tools: list[dict] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        cleaned = copy.deepcopy(tool)
        for key in _RESPONSES_BRIDGE_TOOL_MARKER_KEYS:
            cleaned.pop(key, None)
        wire_tools.append(cleaned)
    return wire_tools


def _responses_chat_bridge_tool_schema(value: Any) -> Any:
    """Sanitize one JSON-schema fragment for the bridged tool surface.

    Drops the two constructs strict third-party tool validators reject:
    empty ``enum`` members, and a ``type`` sibling beside ``$ref``. The
    Moonshot-flavored schema validator used by relays in front of Kimi
    models returns ``when using $ref, type should be defined in the
    referenced schema instead of the parent schema`` for the latter, and
    Codex Desktop's compacted namespace-tool schemas (``$defs.__schemaN``)
    emit exactly that shape. Removing the redundant sibling is lossless for
    validators that follow the referenced schema.
    """

    if isinstance(value, list):
        return [_responses_chat_bridge_tool_schema(item) for item in value]
    if not isinstance(value, dict):
        return copy.deepcopy(value)

    sanitized: dict[str, Any] = {}
    for key, item in value.items():
        if key == "enum" and isinstance(item, list) and not item:
            continue
        sanitized[key] = _responses_chat_bridge_tool_schema(item)
    if "$ref" in sanitized and "type" in sanitized:
        del sanitized["type"]
    return sanitized


def _responses_chat_bridge_function_parameters(value: Any) -> dict:
    """Return a JSON-schema object accepted by the tool adapter.

    The Responses function-tool shape requires an object parameter schema.
    Keep the caller's properties and required members unchanged, while making
    the omitted empty ``required`` member explicit for tools with no required
    arguments.  This is a protocol-shape repair, not a provider-specific
    schema rewrite.
    """

    normalized = _responses_chat_bridge_tool_schema(value)
    if not isinstance(normalized, dict):
        normalized = {}
    else:
        normalized = copy.deepcopy(normalized)
    normalized.setdefault("type", "object")
    if not isinstance(normalized.get("properties"), dict):
        normalized["properties"] = {}
    if "required" not in normalized:
        normalized["required"] = []
    return normalized


def _responses_function_tool_schema_compat_retry_kwargs(
    request_kwargs: Any,
) -> Optional[dict]:
    """Drop only explicit ``strict=false`` on one function-tool retry.

    ``strict`` defaults to false for the Chat function-tool shape.  A few
    gateways reject the explicit member while accepting the equivalent
    omitted form, so this keeps the schema and semantics intact while giving
    the same protocol one narrowly bounded compatibility attempt.  Explicit
    ``strict=true`` is preserved.
    """

    if not isinstance(request_kwargs, dict):
        return None
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs,
        "litellm_metadata",
    ) or {}
    if metadata.get(_RESPONSES_FUNCTION_TOOL_SCHEMA_RETRY_METADATA_KEY) is True:
        return None
    tools = request_kwargs.get("tools")
    if not isinstance(tools, list):
        return None

    updated_tools = copy.deepcopy(tools)
    changed = False
    for tool in updated_tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and tool.get("strict") is False:
            tool.pop("strict", None)
            changed = True
        function = tool.get("function")
        if isinstance(function, dict) and function.get("strict") is False:
            function.pop("strict", None)
            changed = True
    if not changed:
        return None
    retry_kwargs = request_kwargs.copy()
    retry_kwargs["tools"] = updated_tools
    retry_metadata = metadata.copy()
    retry_metadata[_RESPONSES_FUNCTION_TOOL_SCHEMA_RETRY_METADATA_KEY] = True
    retry_kwargs["litellm_metadata"] = retry_metadata
    return retry_kwargs


def _responses_chat_bridge_tool_schema_has_empty_enum(value: Any) -> bool:
    if isinstance(value, list):
        return any(_responses_chat_bridge_tool_schema_has_empty_enum(item) for item in value)
    if not isinstance(value, dict):
        return False
    return any(
        (key == "enum" and isinstance(item, list) and not item)
        or _responses_chat_bridge_tool_schema_has_empty_enum(item)
        for key, item in value.items()
    )


def _responses_bridge_function_tool(tool: Any) -> Optional[dict]:
    if not isinstance(tool, dict) or tool.get("type") != "function":
        return None

    function = tool.get("function")
    function_dict = function if isinstance(function, dict) else {}
    name = _routing_module._valid_chat_tool_name(function_dict.get("name") or tool.get("name"))
    if name is None:
        return None

    parameters = function_dict.get("parameters")
    if parameters is None:
        parameters = tool.get("parameters")
    if not isinstance(parameters, dict):
        parameters = {}

    converted: dict[str, Any] = {
        "type": "function",
        "name": name,
        "parameters": _responses_chat_bridge_function_parameters(parameters),
    }
    description = _responses_bridge_tool_description(tool)
    if isinstance(description, str):
        converted["description"] = description

    strict = function_dict.get("strict")
    if strict is None:
        strict = tool.get("strict")
    if isinstance(strict, bool):
        converted["strict"] = strict

    # LiteLLM preserves a few Responses function-tool extensions during its
    # own Responses->Chat conversion. Keep only the safe, documented ones.
    for key in ("cache_control", "defer_loading", "allowed_callers", "input_examples"):
        if key in tool:
            converted[key] = tool[key]
    return converted


def _responses_bridge_custom_tool(tool: Any) -> Optional[dict]:
    if not isinstance(tool, dict) or tool.get("type") != "custom":
        return None

    name = _routing_module._valid_chat_tool_name(tool.get("name"))
    if name is None:
        return None

    parameters = tool.get("parameters")
    if not isinstance(parameters, dict):
        parameters = {
            "type": "object",
            "properties": {
                "input": {
                    "type": "string",
                    "description": "Raw custom tool input.",
                }
            },
            "required": ["input"],
            "additionalProperties": False,
        }

    converted: dict[str, Any] = {
        "type": "function",
        "name": name,
        "parameters": _responses_chat_bridge_function_parameters(parameters),
        _RESPONSES_BRIDGE_CUSTOM_TOOL_KEY: True,
    }
    description = _responses_bridge_tool_description(tool)
    if isinstance(description, str):
        converted["description"] = description
    return converted


def _responses_bridge_tool_description(tool: dict, namespace: Optional[str] = None) -> Optional[str]:
    description = tool.get("description")
    if not isinstance(description, str):
        function = tool.get("function")
        function_dict = function if isinstance(function, dict) else {}
        description = function_dict.get("description")
    if not isinstance(description, str):
        description = ""
    description = " ".join(description.split())

    notes: list[str] = []
    function = tool.get("function")
    function_dict = function if isinstance(function, dict) else {}
    tool_name = _routing_module._valid_chat_tool_name(
        function_dict.get("name") or tool.get("name")
    )
    if tool_name in {"exec_command", "shell"}:
        notes.append(
            "Use this local shell tool to inspect repository files, list paths, "
            "search text, and run project commands."
        )
        if tool_name == "exec_command":
            notes.append("When preparing an edit, collect independent file reads in one command where practical.")
    elif tool_name == "exec" and tool.get("type") == "custom":
        notes.append(
            "The raw input to this tool must be executable JavaScript for the "
            "code-mode runtime. In one script, run independent searches and reads "
            "with await Promise.allSettled([...]) and emit each result with text(...). "
            "Wait for the reads before editing. Combine related edits across files or "
            "hunks with text(await tools.apply_patch(patchText)). Never pass a bare "
            "*** Begin Patch block as the tool input."
        )
    elif tool_name == "write_stdin":
        notes.append("Use this only to continue a running exec_command session.")
    elif tool_name == "apply_patch" and tool.get("type") == "custom":
        # Codex takes the patch as freeform input; the model on this wire
        # calls a JSON function whose `input` field carries that same patch.
        description = description.replace("This is a FREEFORM tool, so do not wrap the patch in JSON.", "").strip()
        notes.append(
            "Use this for file edits after inspecting the current files. Pass the entire "
            "*** Begin Patch through *** End Patch block as one string in the input field. "
            "Combine related edits known from the current context in one patch with multiple "
            "files and multiple hunks. If a patch fails because the context no longer matches, re-read the "
            "affected files and rebuild one patch for the remaining edits. Verify the edited files after applying it."
        )
    elif tool_name in {"list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"}:
        notes.append("Use this for MCP resources, not normal workspace files.")

    if namespace:
        notes.append(
            f"This tool was originally exposed under the {namespace} namespace."
        )

    if not notes:
        return description or None
    note = " ".join(notes)
    if description:
        if note in description:
            return description
        return f"{description} {note}"
    return note


def _responses_bridge_tool_search_tool(tool: Any) -> Optional[dict]:
    if not isinstance(tool, dict) or tool.get("type") != "tool_search":
        return None

    parameters = tool.get("parameters")
    if not isinstance(parameters, dict):
        parameters = {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language query for deferred tool discovery.",
                },
                "limit": {
                    "type": "number",
                    "description": "Maximum number of matching tools to return.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        }

    description = tool.get("description")
    if not isinstance(description, str) or not description.strip():
        description = (
            "Search the client-side deferred tool registry and return matching "
            "tool definitions, such as Codex sub-agent tools."
        )

    converted: dict[str, Any] = {
        "type": "function",
        "name": _TOOL_SEARCH_BRIDGE_FUNCTION_NAME,
        "description": description,
        "parameters": _responses_chat_bridge_function_parameters(parameters),
    }
    if isinstance(tool.get("execution"), str):
        converted[_RESPONSES_BRIDGE_TOOL_SEARCH_EXECUTION_KEY] = tool["execution"]
    return converted


def _responses_bridge_namespace_tools(tool: Any) -> list[dict]:
    if not isinstance(tool, dict) or tool.get("type") != "namespace":
        return []
    child_tools = tool.get("tools")
    if not isinstance(child_tools, list):
        return []
    namespace = tool.get("name")
    namespace_name = namespace.strip() if isinstance(namespace, str) else ""

    converted_tools: list[dict] = []
    seen_names: set[str] = set()
    for child_tool in child_tools:
        converted = _responses_bridge_function_tool(child_tool)
        if converted is None:
            converted = _responses_bridge_custom_tool(child_tool)
        if converted is None:
            continue
        name = converted.get("name")
        if not isinstance(name, str) or name in seen_names:
            continue
        if namespace_name:
            converted[_RESPONSES_BRIDGE_NAMESPACE_KEY] = namespace_name
            description = _responses_bridge_tool_description(child_tool, namespace_name)
            if description:
                converted["description"] = description
        seen_names.add(name)
        converted_tools.append(converted)
    return converted_tools


def _responses_bridge_web_search_options(tool: Any) -> Optional[dict]:
    if not isinstance(tool, dict) or tool.get("type") not in {
        "web_search",
        "web_search_preview",
    }:
        return None

    options: dict[str, Any] = {}
    search_context_size = tool.get("search_context_size")
    if isinstance(search_context_size, str) and search_context_size in {
        "low",
        "medium",
        "high",
    }:
        options["search_context_size"] = search_context_size

    user_location = tool.get("user_location")
    if isinstance(user_location, dict):
        options["user_location"] = user_location.copy()

    return options


# The same context-size vocabulary LiteLLM maps onto Anthropic's ``max_uses``:
# low/medium/high is three, five and ten provider-side searches.
_ANTHROPIC_SEARCH_CONTEXT_SIZE = "medium"


def _responses_bridge_anthropic_search_options(
    request_kwargs: Optional[dict],
) -> Optional[dict]:
    """The ``web_search_options`` an Anthropic-wire bridge must carry.

    An Anthropic route has no hosted ``web_search`` tool to forward, but it does
    serve Claude's own server-side search: LiteLLM turns ``web_search_options``
    into ``{"type": "web_search_20250305", "name": "web_search"}`` on the
    Messages body, and the provider then runs the search itself and answers with
    ``server_tool_use`` / ``web_search_tool_result`` blocks.

    Without this the bridge forwarded the Codex ``web`` namespace as ordinary
    functions and never declared the search, so a route that serves search was
    asked without it.  Observed live 2026-11-01: ``claude-opus-5-5`` answered
    "搜索甪直特产" with no tool call at all and invented four citation links,
    while the identical prompt with this declaration returned real
    ``web_search_result`` pages.

    Only the Anthropic surface gets it.  A Chat bridge keeps its existing
    behaviour, where a hosted declaration is dropped rather than replaced.
    """

    if not isinstance(request_kwargs, dict):
        return None
    surface = _routing_module._request_current_upstream_surface(request_kwargs)
    if surface != _UPSTREAM_URL_SURFACE_ANTHROPIC:
        return None
    return {"search_context_size": _ANTHROPIC_SEARCH_CONTEXT_SIZE}


def _responses_bridge_provider_native_web_search_tool(tool: Any) -> Optional[dict]:
    """Keep a provider server-tool declaration intact during tool bridging.

    OpenRouter's ``openrouter:web_search`` is executed by the upstream
    gateway, not by the local pi worker. It must never be replaced with the
    local function pair merely because another client tool needs a Chat
    compatibility bridge.
    """

    if not isinstance(tool, dict):
        return None
    if tool.get("type") not in _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES:
        return None
    return copy.deepcopy(tool)
def _responses_input_tool_search_output_tool_names(tools: list[dict]) -> list[str]:
    names: list[str] = []

    def add_name(name: Any) -> None:
        if not isinstance(name, str):
            return
        normalized = name.strip()
        if normalized and normalized not in names:
            names.append(normalized)

    def visit_tool(tool: Any) -> None:
        if not isinstance(tool, dict):
            return
        add_name(tool.get("name"))
        child_tools = tool.get("tools")
        if isinstance(child_tools, list):
            for child_tool in child_tools:
                visit_tool(child_tool)

    for tool in tools:
        visit_tool(tool)
    return names


def _responses_input_tool_search_output_tools(value: Any) -> list[dict]:
    tools: list[dict] = []

    def append_tool(tool: Any) -> None:
        if isinstance(tool, dict) and len(tools) < 80:
            tools.append(tool)

    def visit(item: Any, depth: int = 0) -> None:
        if depth > 8 or len(tools) >= 80:
            return
        if isinstance(item, dict):
            if item.get("type") == "tool_search_output":
                output_tools = item.get("tools")
                if isinstance(output_tools, list):
                    for tool in output_tools:
                        append_tool(tool)
                return
            for nested in item.values():
                if isinstance(nested, (dict, list)):
                    visit(nested, depth + 1)
        elif isinstance(item, list):
            for nested in item:
                visit(nested, depth + 1)

    visit(value)
    return tools


def _responses_input_additional_tools(value: Any) -> list[dict]:
    if not isinstance(value, list):
        return []

    tools: list[dict] = []
    for item in value:
        if not isinstance(item, dict) or item.get("type") != "additional_tools":
            continue
        item_tools = item.get("tools")
        if not isinstance(item_tools, list):
            continue
        for tool in item_tools:
            if isinstance(tool, dict):
                tools.append(tool)
    return tools


def _responses_function_tool_item_id(value: Any, *, output: bool = False) -> Any:
    if not isinstance(value, str) or not value:
        return value
    expected_prefix = "fco_" if output else "fc_"
    if value.startswith(expected_prefix):
        return value
    replaced_prefix = "ctco_" if output else "ctc_"
    suffix = value[len(replaced_prefix) :] if value.startswith(replaced_prefix) else value
    return f"{expected_prefix}{suffix}"


def _responses_chat_bridge_flat_tool_declarations(tools: Any) -> tuple[set[str], set[str]]:
    """Return the namespace names and bare chat tool names this bridge declares.

    A namespace tool declared on the wire is flattened to its bare child names,
    and each bridged child keeps the namespace under
    ``x-young-router-responses-namespace``. Both shapes are read here, because
    the replay items must be flattened by exactly the keys the declaration was
    flattened by.
    """

    namespaces: set[str] = set()
    tool_names: set[str] = set()

    def visit(tool: Any, inherited_namespace: Optional[str] = None) -> None:
        if not isinstance(tool, dict):
            return
        explicit = tool.get(_RESPONSES_BRIDGE_NAMESPACE_KEY)
        namespace = (
            explicit.strip()
            if isinstance(explicit, str) and explicit.strip()
            else inherited_namespace
        )
        if tool.get("type") == "namespace":
            name = tool.get("name")
            namespace = name.strip() if isinstance(name, str) and name.strip() else namespace
            if namespace:
                namespaces.add(namespace)
            child_tools = tool.get("tools")
            if isinstance(child_tools, list):
                for child_tool in child_tools:
                    visit(child_tool, namespace)
            return
        if namespace:
            namespaces.add(namespace)
        name = tool.get("name")
        if isinstance(name, str) and name.strip():
            tool_names.add(name.strip())

    if isinstance(tools, list):
        for tool in tools:
            visit(tool)
    return namespaces, tool_names


def _responses_chat_bridge_flat_tool_name(
    name: Any,
    namespace: Any,
    declared_namespaces: set[str],
    declared_tool_names: set[str],
) -> Optional[str]:
    """Return the bare chat tool name a replayed call must carry.

    The bridged declarations are flat functions, so a replayed call is only
    answerable when its name is the bare child name. Two spellings reach here:
    an item still carrying ``namespace``, whose name may already be qualified,
    and an item whose recorded name was already qualified by an earlier bridged
    turn. Qualifying either again produces ``functions__functions__exec_command``
    in the replayed Chat history, which the client can never execute.

    A name is only rewritten towards a tool this bridge really declares: an
    exact declaration always wins, and otherwise the namespace the item names is
    tried before the remaining ``__`` splits. A namespace whose every child was
    deduplicated away names no key of its own, so the declared child alone is
    what the flat surface can answer -- which is why the split fallback exists.
    An unrelated tool that matches neither is left exactly as it was recorded.
    """

    if not isinstance(name, str) or not name.strip():
        return None
    tool_name = name.strip()
    if tool_name in declared_tool_names:
        return tool_name
    qualified_namespace = namespace.strip() if isinstance(namespace, str) else ""
    candidates = [qualified_namespace] if qualified_namespace else []
    candidates.extend(sorted(declared_namespaces))
    for candidate in candidates:
        prefix = f"{candidate}__"
        bare_name = tool_name[len(prefix) :]
        if tool_name.startswith(prefix) and bare_name in declared_tool_names:
            return bare_name
    remainder = tool_name
    while "__" in remainder:
        remainder = remainder.split("__", 1)[1]
        if remainder in declared_tool_names:
            return remainder
    return tool_name


#: The Codex tool whose own result is the delegated turn rather than an
#: observation about one.  A thread is started by asking for it, and the task it
#: was started with comes back in the call's output.
_DELEGATION_TOOL_NAMES = frozenset({"create_thread"})

#: The wrapper Codex puts around a started thread's payload.  Only a result the
#: client marked as a delegation is read this way; an ordinary tool output that
#: merely mentions the element is passed through untouched.
_DELEGATION_ENVELOPE_TAG = "codex_delegation"

_RE_DELEGATION_ENVELOPE = re.compile(
    rf"<{_DELEGATION_ENVELOPE_TAG}\b[^>]*>(.*?)</{_DELEGATION_ENVELOPE_TAG}\s*>",
    re.DOTALL,
)
_RE_DELEGATION_INPUT = re.compile(r"<input\b[^>]*>(.*?)</input\s*>", re.DOTALL)


def _delegation_task_from_output(output: Any) -> Optional[str]:
    """The task a delegation tool result stands for, or ``None``.

    The envelope declares that this result is a started thread, and the task it
    carries is what that thread was asked to do.  A result without both the
    envelope and a non-empty ``<input>`` is not a delegation task, so it is
    left exactly as it was replayed.
    """

    if not isinstance(output, str):
        return None
    envelope = _RE_DELEGATION_ENVELOPE.search(output)
    if envelope is None:
        return None
    task = _RE_DELEGATION_INPUT.search(envelope.group(1))
    if task is None:
        return None
    text = task.group(1).strip()
    return text or None


def _blank_assistant_message(item: Any) -> bool:
    """Whether an assistant message states nothing a chat surface can read."""

    if not isinstance(item, dict) or item.get("type") != "message":
        return False
    if item.get("role") != "assistant":
        return False
    content = item.get("content")
    if isinstance(content, str):
        return not content.strip()
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                return False
        return True
    return True


def _tool_record_identifiers(item: Any) -> set[str]:
    """Return the identifiers a replayed tool call or output can pair by."""

    if not isinstance(item, dict):
        return set()
    return {
        value
        for key in ("call_id", "id")
        if isinstance((value := item.get(key)), str) and value
    }


def _with_responses_tool_output_images(
    items: Any,
) -> tuple[Any, int]:
    """Move tool-result images into user-message image parts.

    A Responses relay can accept an image inside a function/custom tool result
    and still omit it from the model's visual context. The same image in a user
    message is the input shape these relays actually serve. Keep the tool result
    and its identifiers, replace only its image parts with references, then
    carry the image bytes in an adjacent message.
    """

    if not isinstance(items, list):
        return items, 0
    rewritten: list[Any] = []
    pending_image_messages: list[dict[str, Any]] = []
    lifted_images = 0
    output_types = {"function_call_output", "custom_tool_call_output"}
    for item in items:
        if (
            not isinstance(item, dict)
            or item.get("type") not in output_types
        ):
            rewritten.extend(pending_image_messages)
            pending_image_messages.clear()
            rewritten.append(item)
            continue
        if not isinstance(item.get("output"), list):
            rewritten.append(item)
            continue

        updated_item = copy.deepcopy(item)
        result_parts: list[Any] = []
        image_content: list[dict[str, Any]] = []
        call_id = updated_item.get("call_id")
        image_number = 0
        for part in updated_item["output"]:
            if isinstance(part, dict) and part.get("type") == "input_image":
                image_number += 1
                reference = {
                    "type": "input_text",
                    "text": f"Tool result {call_id}, image {image_number}.",
                }
                result_parts.append(reference)
                image_content.extend([reference.copy(), part])
            else:
                result_parts.append(part)
        if not image_number:
            rewritten.append(item)
            continue

        updated_item["output"] = result_parts
        rewritten.append(updated_item)
        # Keep consecutive results together even when their calls live in a
        # previous_response_id or the immutable replay prefix.
        pending_image_messages.append(
            {
                "type": "message",
                "role": "user",
                "content": image_content,
            }
        )
        lifted_images += image_number
    rewritten.extend(pending_image_messages)
    if not lifted_images:
        return items, 0
    return rewritten, lifted_images


def _with_contiguous_responses_chat_tool_records(
    items: list[Any],
) -> tuple[list[Any], int]:
    """Keep every result in a parallel tool-call group beside its calls.

    LiteLLM converts consecutive Responses function calls into one assistant
    message with several ``tool_calls``.  Some clients replay an image resize
    notice or another message between the results of that same parallel batch.
    On the resulting Chat history the second tool message follows a developer
    message instead of the assistant call, and the upstream rejects the whole
    request as an incomplete tool record (observed from WorkBuddy: HTTP 400
    ``工具记录不完整，请新建任务``).  Move only the barrier messages after the
    complete batch; their content and order remain intact.
    """

    rewritten: list[Any] = []
    moved_barriers = 0
    index = 0
    call_types = {"function_call", "custom_tool_call"}
    output_types = {"function_call_output", "custom_tool_call_output"}
    while index < len(items):
        item = items[index]
        if not isinstance(item, dict) or item.get("type") not in call_types:
            rewritten.append(item)
            index += 1
            continue

        group_start = index
        calls: list[Any] = []
        pending_calls: list[set[str]] = []
        while index < len(items):
            item = items[index]
            if not isinstance(item, dict) or item.get("type") not in call_types:
                break
            identifiers = _tool_record_identifiers(item)
            calls.append(item)
            pending_calls.append(identifiers)
            index += 1

        if len(calls) < 2 or any(not identifiers for identifiers in pending_calls):
            rewritten.extend(calls)
            continue

        outputs: list[Any] = []
        barriers: list[Any] = []
        while index < len(items) and pending_calls:
            item = items[index]
            item_type = item.get("type") if isinstance(item, dict) else None
            if item_type in output_types:
                identifiers = _tool_record_identifiers(item)
                matching_call = next(
                    (
                        call_index
                        for call_index, call_identifiers in enumerate(pending_calls)
                        if identifiers & call_identifiers
                    ),
                    None,
                )
                if matching_call is None:
                    break
                pending_calls.pop(matching_call)
                outputs.append(item)
                index += 1
                continue
            if item_type in call_types:
                break
            barriers.append(item)
            index += 1

        if pending_calls:
            # This is not a complete group whose calls and outputs are in this
            # replay. Leave it untouched rather than changing a partial record.
            rewritten.extend(items[group_start:index])
            continue

        rewritten.extend(calls)
        rewritten.extend(outputs)
        rewritten.extend(barriers)
        moved_barriers += len(barriers)

    return rewritten, moved_barriers


def _responses_chat_bridge_input(
    value: Any,
    tools: Any = None,
    *,
    bridge_agent_messages: bool = True,
) -> tuple[Any, dict[str, Any]]:
    if not isinstance(value, list):
        return value, {"changed": False, "dropped_tool_search_items": 0}

    declared_namespaces, declared_tool_names = (
        _responses_chat_bridge_flat_tool_declarations(tools)
    )
    filtered: list[Any] = []
    dropped_tool_search = 0
    dropped_additional_tools = 0
    converted_custom_tool_calls = 0
    converted_custom_tool_outputs = 0
    flattened_namespace_calls = 0
    dropped_blank_assistant_messages = 0
    lifted_delegation_tasks = 0
    bridged_agent_messages = 0
    dropped_agent_messages = 0
    dropped_agent_message_parts = 0
    # The tool call each delegation result belongs to, so the lifted turn can be
    # placed after the call and its result rather than between them: a chat
    # surface rejects a tool result that is not adjacent to its call.
    delegation_calls: dict[str, str] = {}
    closing_delegations: list[Any] = []
    for item in value:
        # Codex's multi-agent hand-off uses an OpenAI Beta item type.  A chat
        # surface has no such item, so the same visible text becomes a normal
        # user turn before the Responses-to-Chat conversion below sees it.
        if (
            bridge_agent_messages
            and isinstance(item, dict)
            and item.get("type") == _agent_message_module.AGENT_MESSAGE_TYPE
        ):
            converted, item_stats = (
                _agent_message_module.agent_message_as_user_message(item)
            )
            bridged_agent_messages += item_stats.get("converted", 0)
            dropped_agent_messages += item_stats.get("dropped_empty", 0)
            dropped_agent_message_parts += item_stats.get(
                "dropped_encrypted_parts",
                0,
            )
            if converted is not None:
                filtered.append(converted)
            continue
        if isinstance(item, dict) and item.get("type") in {
            "tool_search_call",
            "tool_search_output",
        }:
            dropped_tool_search += 1
            continue
        if isinstance(item, dict) and item.get("type") == "additional_tools":
            dropped_additional_tools += 1
            continue
        # A Codex turn that only calls tools is replayed as an assistant message
        # whose text is a single space, because the Responses surface needs a
        # carrier for its phase.  On a chat surface that becomes an assistant
        # turn that says nothing, and a reasoning model answers it: DeepSeek
        # emits a lone ""." as its own assistant message, which the client then
        # renders as a stray dot and stores in the history it replays forever.
        # The turn states no content by construction, so the bridge drops it
        # instead of passing the placeholder on.
        if _blank_assistant_message(item):
            dropped_blank_assistant_messages += 1
            continue
        # A delegation result is read before anything else touches it: the
        # envelope and its task are what the replay is being judged on, and the
        # conversions below rewrite the item they were found in.
        if isinstance(item, dict) and item.get("type") == "function_call_output":
            task = _delegation_task_from_output(item.get("output"))
            call_id = item.get("call_id")
            owner = delegation_calls.get(str(call_id))
            if task is not None and owner in _DELEGATION_TOOL_NAMES:
                closing_delegations.append(
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": task}],
                    }
                )
                lifted_delegation_tasks += 1
        updated_item = copy.deepcopy(item)
        if (
            isinstance(updated_item, dict)
            and updated_item.get("type") in {"function_call", "custom_tool_call"}
        ):
            if updated_item.get("name") in _DELEGATION_TOOL_NAMES:
                call_id = updated_item.get("call_id") or updated_item.get("id")
                if call_id is not None:
                    delegation_calls[str(call_id)] = str(updated_item.get("name"))
            namespace = updated_item.get("namespace")
            namespace_name = namespace.strip() if isinstance(namespace, str) else ""
            item_was_flattened = False
            flat_name = _responses_chat_bridge_flat_tool_name(
                updated_item.get("name"),
                namespace_name,
                declared_namespaces,
                declared_tool_names,
            )
            if flat_name is not None and flat_name != updated_item.get("name"):
                updated_item["name"] = flat_name
                item_was_flattened = True
            if namespace_name and namespace_name in declared_namespaces:
                # A namespace this bridge really flattened is dropped, because
                # the declaration it belonged to is gone. An item belonging to
                # some other tool keeps every field it was replayed with.
                updated_item.pop("namespace", None)
                item_was_flattened = True
            if item_was_flattened:
                flattened_namespace_calls += 1
        # Custom declarations become ordinary functions with an ``input``
        # parameter at this bridge boundary. Normalize replay items here too;
        # otherwise LiteLLM serializes the raw custom payload under ``content``
        # and the history contradicts the function schema sent upstream.
        if (
            isinstance(updated_item, dict)
            and updated_item.get("type") == "custom_tool_call"
            and isinstance(updated_item.get("input"), str)
        ):
            raw_input = updated_item.pop("input")
            updated_item["type"] = "function_call"
            if "id" in updated_item:
                updated_item["id"] = _responses_function_tool_item_id(
                    updated_item.get("id")
                )
            bridge_arguments = updated_item.get("arguments")
            bridge_arguments = (
                copy.deepcopy(bridge_arguments)
                if isinstance(bridge_arguments, dict)
                else {}
            )
            bridge_arguments["input"] = raw_input
            updated_item["arguments"] = json.dumps(
                bridge_arguments,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            converted_custom_tool_calls += 1
        elif (
            isinstance(updated_item, dict)
            and updated_item.get("type") == "custom_tool_call_output"
        ):
            updated_item["type"] = "function_call_output"
            if "id" in updated_item:
                updated_item["id"] = _responses_function_tool_item_id(
                    updated_item.get("id"),
                    output=True,
                )
            converted_custom_tool_outputs += 1
        filtered.append(updated_item)

    filtered.extend(closing_delegations)
    filtered, lifted_tool_output_images = _with_responses_tool_output_images(
        filtered
    )
    filtered, moved_tool_record_barriers = (
        _with_contiguous_responses_chat_tool_records(filtered)
    )
    if (
        dropped_tool_search == 0
        and dropped_additional_tools == 0
        and dropped_blank_assistant_messages == 0
        and converted_custom_tool_calls == 0
        and converted_custom_tool_outputs == 0
        and flattened_namespace_calls == 0
        and lifted_delegation_tasks == 0
        and lifted_tool_output_images == 0
        and bridged_agent_messages == 0
        and dropped_agent_messages == 0
        and moved_tool_record_barriers == 0
    ):
        return value, {"changed": False, "dropped_tool_search_items": 0}
    stats = {
        "changed": True,
        "dropped_tool_search_items": dropped_tool_search,
    }
    if lifted_delegation_tasks:
        stats["lifted_delegation_tasks"] = lifted_delegation_tasks
    if lifted_tool_output_images:
        stats["lifted_tool_output_images"] = lifted_tool_output_images
    if bridged_agent_messages:
        stats["bridged_agent_messages"] = bridged_agent_messages
    if dropped_agent_messages:
        stats["dropped_agent_messages"] = dropped_agent_messages
    if dropped_agent_message_parts:
        stats["dropped_agent_message_encrypted_parts"] = (
            dropped_agent_message_parts
        )
    if dropped_additional_tools:
        stats["dropped_additional_tools_items"] = dropped_additional_tools
    if dropped_blank_assistant_messages:
        stats["dropped_blank_assistant_messages"] = dropped_blank_assistant_messages
    if converted_custom_tool_calls:
        stats["converted_custom_tool_calls"] = converted_custom_tool_calls
    if converted_custom_tool_outputs:
        stats["converted_custom_tool_outputs"] = converted_custom_tool_outputs
    if flattened_namespace_calls:
        stats["flattened_namespace_calls"] = flattened_namespace_calls
    if moved_tool_record_barriers:
        stats["moved_tool_record_barriers"] = moved_tool_record_barriers
    return filtered, stats


def _append_unique_string(target: list[str], value: Any) -> None:
    if not isinstance(value, str):
        return
    normalized = value.strip()
    if normalized and normalized not in target:
        target.append(normalized)


def _responses_hosted_tool_plan(
    request_kwargs: Optional[dict],
    outer_request_kwargs: Optional[dict] = None,
) -> HostedToolPlan:
    hosted_web_search = False
    hosted_web_search_preview = False
    hosted_computer = False
    client_namespaces: list[str] = []
    client_functions: list[str] = []
    passthrough_tools: list[dict] = []

    def visit_tool(tool: Any) -> None:
        nonlocal hosted_web_search
        nonlocal hosted_web_search_preview
        nonlocal hosted_computer
        if not isinstance(tool, dict):
            return
        tool_type = tool.get("type")
        if tool_type in _HOSTED_WEB_SEARCH_TOOL_TYPES:
            hosted_web_search = True
            if tool_type == "web_search_preview":
                hosted_web_search_preview = True
            return
        if tool_type in _HOSTED_COMPUTER_TOOL_TYPES:
            hosted_computer = True
            return
        if tool_type == "namespace":
            _append_unique_string(client_namespaces, tool.get("name"))
            child_tools = tool.get("tools")
            if isinstance(child_tools, list):
                for child_tool in child_tools:
                    if not isinstance(child_tool, dict):
                        continue
                    function = child_tool.get("function")
                    function_dict = function if isinstance(function, dict) else {}
                    _append_unique_string(
                        client_functions,
                        function_dict.get("name") or child_tool.get("name"),
                    )
            passthrough_tools.append(tool)
            return

        if tool_type == "function":
            function = tool.get("function")
            function_dict = function if isinstance(function, dict) else {}
            _append_unique_string(
                client_functions,
                function_dict.get("name") or tool.get("name"),
            )
            passthrough_tools.append(tool)
            return

        if tool_type == "tool_search":
            _append_unique_string(client_functions, _TOOL_SEARCH_BRIDGE_FUNCTION_NAME)
            passthrough_tools.append(tool)
            return

        if tool_type == "custom":
            _append_unique_string(client_functions, tool.get("name"))
            passthrough_tools.append(tool)
            return

        passthrough_tools.append(tool)

    for request in (request_kwargs, outer_request_kwargs):
        if not isinstance(request, dict):
            continue
        if "web_search_options" in request:
            hosted_web_search = True
        tools = request.get("tools")
        if isinstance(tools, list):
            for tool in tools:
                visit_tool(tool)
        for discovered_tool in _responses_input_tool_search_output_tools(request.get("input")):
            visit_tool(discovered_tool)
        for additional_tool in _responses_input_additional_tools(request.get("input")):
            visit_tool(additional_tool)

    return HostedToolPlan(
        hosted_web_search=hosted_web_search,
        hosted_web_search_preview=hosted_web_search_preview,
        hosted_computer=hosted_computer,
        client_namespaces=client_namespaces,
        client_functions=client_functions,
        passthrough_tools=passthrough_tools,
    )


def _request_hosted_computer_blocks_chat_bridge(
    request_kwargs: Optional[dict],
    outer_request_kwargs: Optional[dict] = None,
) -> bool:
    """Never bridge a request that asks the upstream for a hosted computer tool.

    Bridging flattens the request into chat tools and drops the hosted
    ``computer`` declaration, which would answer the turn as if the client had
    never asked for computer use.  A client that brings its own computer or
    browser tools may still be bridged, because those tools are what the client
    executes and they survive the bridge.
    """

    plan = _responses_hosted_tool_plan(request_kwargs, outer_request_kwargs)
    if not plan.hosted_computer:
        return False
    return not (
        _tools_module._request_has_browser_computer_client_tool(request_kwargs)
        or _tools_module._request_has_browser_computer_client_tool(outer_request_kwargs)
    )


def _native_hosted_computer_unsupported_error(
    exception: Exception,
    request_kwargs: Optional[dict],
    outer_request_kwargs: Optional[dict] = None,
) -> bool:
    """Recognise an upstream refusal of the hosted ``computer`` tool."""

    plan = _responses_hosted_tool_plan(
        request_kwargs,
        outer_request_kwargs,
    )
    if not plan.hosted_computer:
        return False
    status_code = _routing_module._exception_status_code(exception)
    if status_code is not None and status_code not in {400, 404, 422}:
        return False
    if _routing_module._is_terminal_prompt_or_policy_error(exception):
        return False
    text = _routing_module._exception_text(exception)
    if not text:
        return False
    tool_markers = (
        "computer",
        "computer_use",
        "computer-use",
        "hosted browser",
        "hosted tool",
        "tool type",
        "invalid_prompt",
        "invalid_union",
        "invalid_type",
    )
    if not any(marker in text for marker in tool_markers):
        return False
    return any(
        marker in text
        for marker in (
            "unsupported",
            "not supported",
            "does not support",
            "not support",
            "unsupported tool",
            "invalid tool",
            "unknown tool",
            "unrecognized tool",
            "invalid responses api request",
            "invalid_prompt",
            "invalid_union",
            "invalid_type",
            "expected string, received array",
            "expected array, received undefined",
            "tool type",
            "invalid_request_error",
            "not found",
            "unrecognized",
            "unknown",
        )
    )


def _append_unique_chat_tool(
    target: list[dict],
    tool: dict,
    seen_names: set[str],
) -> bool:
    name = tool.get("name")
    if not isinstance(name, str) or name in seen_names:
        return False
    seen_names.add(name)
    target.append(tool)
    return True


def _responses_bridge_drop_unpaired_defer_loading(tools: list[dict]) -> int:
    """Remove ``defer_loading`` from tools whose ``tool_search`` did not survive.

    ``defer_loading`` is not a property of one tool: it tells the upstream to
    hold that definition back until the model calls the hosted ``tool_search``
    tool.  A validator that implements that pair refuses the flag on its own --
    measured live 2026-11-19 against ``gpt-6.2-astra``:

    * ``defer_loading: true`` without a ``tools`` entry of type ``tool_search``
      answered HTTP 400 ``Invalid Value: 'tools.defer_loading'. Deferred tools
      require tools.tool_search.``
    * a *function* named ``tool_search`` did not satisfy it; only the hosted
      ``{"type": "tool_search"}`` declaration did.

    This sanitizer always rewrites that hosted declaration into an ordinary
    function (or drops it once its result is already in the history), so the
    pair cannot travel -- and the adapter emits plain functions the upstream
    sees outright, which means deferred loading bought nothing: the flag only
    claimed the definitions were hidden.  Keeping it sent a body no strict
    route accepts, so every turn of that Codex session ended 400 and the
    client reconnected five times over a body it would send again unchanged.
    """

    dropped = 0
    for tool in tools:
        if tool.pop("defer_loading", None) is not None:
            dropped += 1
    return dropped


def _responses_chat_bridge_sanitize_tools(
    tools: Any,
    *,
    input_value: Any = None,
    keep_hosted_web_search: bool = False,
) -> tuple[Optional[list[dict]], Optional[dict], dict[str, Any]]:
    if not isinstance(tools, list):
        return None, None, {"changed": False}

    discovered_input_tools = _responses_input_tool_search_output_tools(input_value)
    tool_search_output_tool_names = _responses_input_tool_search_output_tool_names(
        discovered_input_tools
    )
    suppress_tool_search_bridge = bool(tool_search_output_tool_names)
    sanitized: list[dict] = []
    seen_tool_names: set[str] = set()
    web_search_options: Optional[dict] = None
    dropped_types: list[str] = []
    invalid_function_tools = 0
    bridged_tool_search_tools = 0
    suppressed_tool_search_tools = 0
    bridged_namespace_tools = 0
    bridged_custom_tools = 0
    bridged_tool_search_output_tools = 0
    dropped_web_search_tools = 0
    for tool in tools:
        tool_type = tool.get("type") if isinstance(tool, dict) else None
        converted = _responses_bridge_function_tool(tool)
        if converted is not None:
            _append_unique_chat_tool(sanitized, converted, seen_tool_names)
            continue
        converted = _responses_bridge_custom_tool(tool)
        if converted is not None:
            if _append_unique_chat_tool(sanitized, converted, seen_tool_names):
                bridged_custom_tools += 1
            continue
        converted = _responses_bridge_tool_search_tool(tool)
        if converted is not None:
            if suppress_tool_search_bridge:
                suppressed_tool_search_tools += 1
                if tool_type not in dropped_types:
                    dropped_types.append(str(tool_type))
                continue
            if _append_unique_chat_tool(sanitized, converted, seen_tool_names):
                bridged_tool_search_tools += 1
            continue
        namespace_tools = _responses_bridge_namespace_tools(tool)
        if namespace_tools:
            for namespace_tool in namespace_tools:
                if _append_unique_chat_tool(
                    sanitized,
                    namespace_tool,
                    seen_tool_names,
                ):
                    bridged_namespace_tools += 1
            continue
        provider_native_web_search = _responses_bridge_provider_native_web_search_tool(
            tool
        )
        if provider_native_web_search is not None:
            # Provider-native server tools do not have a Chat function name.
            # Route them by their declared type and keep the complete
            # declaration intact; a Hosted declaration or a client function
            # bridge must never silently replace one.
            if provider_native_web_search not in sanitized:
                sanitized.append(provider_native_web_search)
            continue
        if _responses_bridge_web_search_options(tool) is not None:
            if keep_hosted_web_search:
                # The request stays on the Responses surface, so the Hosted
                # declaration is the caller's own tool: forward it untouched
                # and let the upstream accept or refuse it in its own words.
                sanitized.append(copy.deepcopy(tool))
                continue
            # Chat Completions has no hosted web_search tool. The declaration
            # cannot be forwarded, so it is dropped rather than replaced: the
            # proxy no longer executes searches on the model's behalf.
            dropped_web_search_tools += 1
            if tool_type not in dropped_types:
                dropped_types.append(str(tool_type))
            continue
        if tool_type == "function":
            invalid_function_tools += 1
        elif isinstance(tool_type, str) and tool_type not in dropped_types:
            dropped_types.append(tool_type)

    for discovered_tool in discovered_input_tools:
        converted = _responses_bridge_function_tool(discovered_tool)
        discovered_tools = [converted] if converted is not None else []
        if converted is None:
            discovered_tools = _responses_bridge_namespace_tools(discovered_tool)
        for discovered_chat_tool in discovered_tools:
            if _append_unique_chat_tool(
                sanitized,
                discovered_chat_tool,
                seen_tool_names,
            ):
                bridged_tool_search_output_tools += 1

    # A hosted ``tool_search`` that survived this pass (a provider-native
    # declaration, not the bridged function) keeps the pair valid; anything
    # else leaves ``defer_loading`` naming a tool that is not in the body.
    hosted_tool_search_present = any(
        isinstance(tool, dict) and tool.get("type") == "tool_search"
        for tool in sanitized
    )
    dropped_defer_loading_tools = (
        0
        if hosted_tool_search_present
        else _responses_bridge_drop_unpaired_defer_loading(sanitized)
    )

    changed = (
        sanitized != tools
        or any(_responses_chat_bridge_tool_schema_has_empty_enum(tool) for tool in tools)
        or dropped_web_search_tools > 0
        or suppressed_tool_search_tools > 0
        or bridged_tool_search_output_tools > 0
        or dropped_defer_loading_tools > 0
    )
    stats = {
        "changed": changed,
        "original_count": len(tools),
        "kept_count": len(sanitized),
        "dropped_types": dropped_types,
        "invalid_function_tools": invalid_function_tools,
        "bridged_tool_search_tools": bridged_tool_search_tools,
        "suppressed_tool_search_tools": suppressed_tool_search_tools,
        "bridged_namespace_tools": bridged_namespace_tools,
        "bridged_custom_tools": bridged_custom_tools,
        "bridged_tool_search_output_tools": bridged_tool_search_output_tools,
        "dropped_web_search_tools": dropped_web_search_tools,
        "dropped_defer_loading_tools": dropped_defer_loading_tools,
        "tool_search_output_tool_names": tool_search_output_tool_names[:40],
        "kept_tool_names": _trace_module._trace_tool_names(sanitized),
    }
    return sanitized, web_search_options, stats


def _responses_flatten_namespace_declarations(
    tools: Any,
    *,
    bridge_namespace: bool = True,
) -> tuple[list[dict], dict[str, Any]]:
    """Unwrap Codex client-tool namespaces without changing the child types.

    A native Responses route already understands top-level ``function``,
    ``custom`` and ``tool_search`` declarations; it only refuses some of them
    when a Codex ``namespace`` wraps them.  Unwrapping keeps each child's wire
    type intact.  With ``bridge_namespace`` the namespace is recorded under the
    bridge marker so the response path can restore
    ``function_call.namespace``/``custom_tool_call`` for the client.  A Codex
    compaction must pass ``bridge_namespace=False``: its wire is validated as
    an object schema, so this router's marker is refused as an unknown
    parameter before the model runs (measured live 2026-12-08:
    ``Unknown parameter: 'input[0].tools[7].x-young-router-responses-namespace'``),
    and a compaction answer carries no client tool call to restore.  The
    caller keeps the replayed input untouched either way.
    """

    if not isinstance(tools, list):
        return [], {"changed": False}

    flattened: list[dict] = []
    namespaces: list[str] = []
    seen_names: set[str] = set()
    flattened_tool_count = 0

    def visit(tool: Any, inherited_namespace: Optional[str] = None) -> None:
        nonlocal flattened_tool_count
        if not isinstance(tool, dict):
            return
        if tool.get("type") == "namespace":
            raw_namespace = tool.get("name")
            namespace = (
                raw_namespace.strip()
                if isinstance(raw_namespace, str) and raw_namespace.strip()
                else inherited_namespace
            )
            if namespace and namespace not in namespaces:
                namespaces.append(namespace)
            child_tools = tool.get("tools")
            if isinstance(child_tools, list):
                for child_tool in child_tools:
                    visit(child_tool, namespace)
            return

        updated = copy.deepcopy(tool)
        explicit_namespace = updated.get(_RESPONSES_BRIDGE_NAMESPACE_KEY)
        namespace = (
            explicit_namespace.strip()
            if isinstance(explicit_namespace, str) and explicit_namespace.strip()
            else inherited_namespace
        )
        name = updated.get("name")
        if isinstance(name, str) and name in seen_names:
            # Two namespaces can expose the same bare tool name.  The wire has
            # no namespace left to disambiguate them, so keep the first
            # declaration exactly as the chat adapter does.
            return
        if bridge_namespace:
            if namespace:
                updated[_RESPONSES_BRIDGE_NAMESPACE_KEY] = namespace
        else:
            # A repeated pass, or a declaration that already carries another
            # bridge marker, must not put a router key on the validated wire.
            for marker_key in _RESPONSES_BRIDGE_TOOL_MARKER_KEYS:
                updated.pop(marker_key, None)
        if isinstance(name, str):
            seen_names.add(name)
        if inherited_namespace:
            flattened_tool_count += 1
        flattened.append(updated)

    for tool in tools:
        visit(tool)

    stats = {
        "changed": flattened != tools,
        "flattened_namespaces": namespaces,
        "flattened_tool_count": flattened_tool_count,
        "kept_tool_names": [
            tool.get("name")
            for tool in flattened
            if isinstance(tool.get("name"), str)
        ],
    }
    return flattened, stats


def _responses_flat_client_tool_declarations(
    tools: Any,
    *,
    input_value: Any = None,
) -> tuple[Optional[list[dict]], dict[str, Any]]:
    """Flatten Codex client-tool declarations for a native Responses route.

    Codex declares its client tools as namespaces (``functions`` and so on)
    with custom tools such as ``apply_patch`` inside.  Some Responses
    implementations accept ordinary functions and upload custom tools but
    reject a custom tool nested in a namespace with
    ``currently custom tools are not allowed inside a namespace`` before the
    model runs.  The same capabilities are valid as top-level declarations,
    and the bridge markers restore the namespace on the response path.

    This is a tools-only transformation: the caller keeps the replayed history
    byte-exact, which a Codex compaction requires for its signed items.  It is
    also what the pre-dispatch tool adapter sends, so a route that already
    needed that adapter sees no new wire shape.  The bridge markers used to be
    kept for the response path, but the upstream validates this declaration
    list as an object schema and refuses ``x-young-router-*`` as an unknown
    parameter (measured live 2026-12-08 on a Codex compaction).  A compaction
    answer carries no client tool call, so the wire copy carries no marker.
    """

    sanitized, _web_search_options, stats = _responses_chat_bridge_sanitize_tools(
        tools,
        input_value=input_value,
        keep_hosted_web_search=True,
    )
    if sanitized is None:
        return None, stats
    return _responses_tools_for_wire(sanitized), stats


def _append_responses_chat_bridge_instruction(
    retry_kwargs: dict,
    stats: dict[str, Any],
) -> None:
    names = stats.get("tool_search_output_tool_names")
    if not isinstance(names, list) or not names:
        return
    visible_names = [name for name in names if isinstance(name, str) and name][:8]
    if not visible_names:
        return

    note = (
        "Responses compatibility note: the previous tool_search result is already "
        "available as callable tools in this request"
    )
    note = f"{note}: {', '.join(visible_names)}. "
    note += (
        "If one of these tools satisfies the user request, call it directly instead "
        "of calling tool_search again for the same tool."
    )
    existing = retry_kwargs.get("instructions")
    if isinstance(existing, str) and existing.strip():
        if note not in existing:
            retry_kwargs["instructions"] = f"{existing.rstrip()}\n\n{note}"
    else:
        retry_kwargs["instructions"] = note


def _responses_chat_bridge_sanitize_tool_choice(
    tool_choice: Any,
    kept_tool_names: set[str],
) -> Any:
    if not kept_tool_names:
        return None
    if tool_choice is None:
        return None
    if isinstance(tool_choice, str):
        return tool_choice if tool_choice in {"auto", "none", "required"} else "auto"
    if not isinstance(tool_choice, dict):
        return "auto"

    tool_choice_type = tool_choice.get("type")
    if tool_choice_type in {"auto", "none", "required"}:
        return tool_choice_type

    if tool_choice_type == "function":
        function = tool_choice.get("function")
        function_dict = function if isinstance(function, dict) else {}
        name = _routing_module._valid_chat_tool_name(function_dict.get("name") or tool_choice.get("name"))
        if name in kept_tool_names:
            return {"type": "function", "function": {"name": name}}
        return "auto"

    if tool_choice_type == "custom":
        name = _routing_module._valid_chat_tool_name(tool_choice.get("name"))
        if name in kept_tool_names:
            return {"type": "function", "function": {"name": name}}
        return "auto"

    if tool_choice_type in _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES:
        # Provider-native server-tool choices have no function name. Preserve
        # the caller's declaration so a client-tool bridge cannot redirect it
        # to the local pi worker.
        return copy.deepcopy(tool_choice)

    return "auto"


def _responses_tool_adapter_sanitize_tool_choice(
    tool_choice: Any,
    kept_tool_names: set[str],
) -> Any:
    if not kept_tool_names:
        return None
    if tool_choice is None:
        return None
    if isinstance(tool_choice, str):
        return tool_choice if tool_choice in {"auto", "none", "required"} else "auto"
    if not isinstance(tool_choice, dict):
        return "auto"

    tool_choice_type = tool_choice.get("type")
    if tool_choice_type in {"auto", "none", "required"}:
        return tool_choice

    if tool_choice_type == "function":
        function = tool_choice.get("function")
        function_dict = function if isinstance(function, dict) else {}
        name = _routing_module._valid_chat_tool_name(function_dict.get("name") or tool_choice.get("name"))
        if name in kept_tool_names:
            return {"type": "function", "name": name}
        return "auto"

    if tool_choice_type == "custom":
        name = _routing_module._valid_chat_tool_name(tool_choice.get("name"))
        if name in kept_tool_names:
            return {"type": "function", "name": name}
        return "auto"

    if tool_choice_type in {"web_search", "web_search_preview"}:
        # A hosted choice has no faithful representation after a fallback to
        # local search-bridge functions. Preserve normal model discretion.
        return "auto"

    if tool_choice_type in _PROVIDER_NATIVE_WEB_SEARCH_TOOL_TYPES:
        # Provider-native server-tool choices have no function name. Preserve
        # the caller's declaration instead of turning it into a local call.
        return copy.deepcopy(tool_choice)

    return "auto"
