"""The model catalog Antigravity's Enterprise Gateway reads.

Antigravity asks ``<gateway>/v1/models?format=antigravity`` for its picker
catalog and reads ``{"list": [...]}``; the plain OpenAI listing beside it is
the gateway-discovery shape and carries none of the windows the App needs.  The
proxy's own listing is the authoritative answer -- it already applies the
caller's key, access groups and hot reloads -- so this module wraps that
response rather than building a second visibility model.

The wrapper is a response middleware, not an ``app.add_api_route``: LiteLLM
registers ``/v1/models`` when it is imported, and a route added afterwards
never matches.  It is installed after ``local_listing_key`` so a keyless
loopback discovery has already received the master key when the body arrives.

The request side is one line in the pre-call hook: Antigravity sends a
reasoning variant as ``<public>:<high>``, which is not a route name.  The same
catalog module owns both spellings, so the suffix the picker sends and the
suffix the request path strips cannot drift apart.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs

from .. import antigravity_catalog
from ..claude_aliases import public_model_names


_LISTING_PATHS: Final = frozenset({"/v1/models", "/models"})
_REGISTERED_ATTR: Final = "_young_router_antigravity_catalog_registered"
_TOOL_MEDIA_HEADER: Final = "x-young-router-antigravity-tool-media"
_PLAN_GUIDANCE: Final = (
    "Your current update_steps checklist still has unfinished work. Continue the user's request "
    "with a real tool call. For requested files, write and verify them before marking them done; "
    "chat text is not a saved file. Do not repeat completed writes. If blocked, report the failure "
    "in update_steps or ask for missing input. Close the checklist before the final answer."
)


def _bridge_headers(data: dict[str, Any]) -> Any:
    from . import responses_request as responses

    return next(
        (row for row in responses._incoming_request_headers(data)
         if (responses._header_value(row, "x-young-router-client") or "").lower() == "antigravity"),
        None,
    )


def is_bridge_tool_followup(data: dict[str, Any]) -> bool:
    """Identify a native follow-up whose last input came from a tool."""
    bridge = _bridge_headers(data)
    messages = data.get("messages")
    if bridge is None or not isinstance(messages, list) or not messages:
        return False

    index = len(messages) - 1
    last = messages[index]
    if not isinstance(last, Mapping):
        return False
    if last.get("role") == "user":
        # The bridge lifts tool screenshots into a user-role message. Only
        # positions it marks are part of the preceding tool result.
        if not index or str(index) not in _tool_media_positions(bridge):
            return False
        last = messages[index - 1]
    return isinstance(last, Mapping) and last.get("role") == "tool" and bool(last.get("tool_call_id"))


def _tool_media_positions(bridge: Any) -> set[str]:
    from . import responses_request as responses

    return set((responses._header_value(bridge, _TOOL_MEDIA_HEADER) or "").split(","))


def continue_open_plan(data: dict[str, Any]) -> dict[str, Any] | None:
    """AGY replaces its whole checklist on each successful update_steps call."""
    if data.get("tool_choice") not in (None, "auto") or not is_bridge_tool_followup(data):
        return None
    if not any(
        isinstance(tool, Mapping)
        and isinstance(tool.get("function"), Mapping)
        and tool["function"].get("name") == "update_steps"
        for tool in data.get("tools") or []
    ):
        return None
    messages = data["messages"]
    users, _ = chat_image_replay(data, messages)
    if not users:
        return None
    results = {}
    for message in reversed(messages[max(users) + 1:]):
        if not isinstance(message, Mapping):
            continue
        if message.get("role") == "tool":
            results[message.get("tool_call_id")] = message.get("content")
            continue
        if message.get("role") != "assistant":
            continue
        for call in reversed(message.get("tool_calls") or []):
            if not isinstance(call, Mapping) or not call.get("id"):
                continue
            fn = call.get("function")
            if not isinstance(fn, Mapping) or fn.get("name") != "update_steps":
                continue
            result = results.get(call["id"])
            if not isinstance(result, str):
                return None
            try:
                if result.startswith("{"):
                    result = json.loads(result).get("output")
                args = json.loads(fn["arguments"])
            except (KeyError, TypeError, json.JSONDecodeError):
                return None
            steps = args.get("steps") if isinstance(args, dict) else None
            if result != "OK" or not isinstance(steps, list):
                return None
            if not any(isinstance(step, dict) and step.get("status") in ("in_progress", "pending")
                       for step in steps):
                return None
            # Keep the last tool result and all call/result pairs intact. The normal
            # required-call path validates every attempt, including hedges and retries.
            note = {"role": "system", "content": _PLAN_GUIDANCE}
            return {**data, "messages": [note, *messages], "tool_choice": "required"}
    return None


def needs_complete_sample(data: dict[str, Any]) -> bool:
    return (data.get("tool_choice") == "required" and _bridge_headers(data) is not None) or is_bridge_tool_followup(data)


def is_bridge_tool_request(data: dict[str, Any]) -> bool:
    if data.get("tools") and data.get("tool_choice") != "none":
        return _bridge_headers(data) is not None
    return needs_complete_sample(data)


class BridgeOpening:
    """Hold role and reasoning until ordinary text rules out a split tool marker."""

    def __init__(self) -> None:
        self.prefix = ""

    def starts_with_prose(self, choices: list[dict]) -> bool | None:
        from .responses_transcript import _TOOL_PREFIX

        markers = ("```tool_call", "~~~tool_call", "<tool_call>", "<gp_tool_call>", "<act>",
                   "[Tool Result name=", _TOOL_PREFIX)
        for choice in choices:
            delta = choice.get("delta") or choice.get("message") or {}
            if delta.get("tool_calls"):
                return False
            text = delta.get("content")
            if not isinstance(text, str):
                continue
            self.prefix = (self.prefix + text).lstrip()
            if self.prefix.startswith(markers):
                return False
            if not any(marker.startswith(self.prefix) for marker in markers):
                return True
        return None


# Match the envelope only. A long document can break JSON quoting inside
# arguments, and even a well-formed code sample is never a native call.
_TEXT_CALL = re.compile(
    r'^\s*(?:```|~~~)tool_call[ \t]*\r?\n\s*\{\s*"name"\s*:\s*"[\w.:-]+"\s*,\s*"arguments"\s*:'
)
_TEXT_RELAY = re.compile(
    r'^(?:\[Tool Result name="[\w.:-]+" call_id="[\w.:-]*"\]:'
    r'|<(?:gp_)?tool_call>[ \t]*\{\s*"(?:id|name|arguments)"\s*:)'
)
_TEXT_ACT = re.compile(r'^<act>[ \t]*(?:\r?\n[ \t]*)?\{\s*"(?:arguments|name)"\s*:')


def _has_relay_transcript(text: str) -> bool:
    from .responses_transcript import _fence_after

    fence = ""
    lines = text.split("\n")
    for index, line in enumerate(lines):
        probe = line.lstrip(" ")
        if len(line) - len(probe) > 3:
            continue
        if not fence and (
            _TEXT_RELAY.match(probe)
            or _TEXT_ACT.match(probe + "\n" + (lines[index + 1] if index + 1 < len(lines) else ""))
        ):
            return True
        fence = _fence_after(fence, probe)
    return False


def bridge_completion_error(choices: list[dict], tools: list, *, required: bool) -> str | None:
    """Check the same choice and assembled calls the native client will receive."""
    from .responses_transcript import has_simulated_tool_result

    text: list[str] = []
    names: dict[int, str] = {}
    arguments: dict[int, list[str]] = {}
    for choice in choices:
        delta = choice.get("delta") or choice.get("message") or {}
        if isinstance(content := delta.get("content"), str):
            text.append(content)
        for offset, call in enumerate(delta.get("tool_calls") or []):
            if not isinstance(call, dict):
                continue
            index = call.get("index", offset)
            function = call.get("function") or {}
            names[index] = names.get(index, "") + (function.get("name") or "")
            arguments.setdefault(index, []).append(function.get("arguments") or "")

    if not names:
        if required:
            return "Antigravity required a tool call, but the upstream model completed without one."
        if any(choice.get("finish_reason") == "tool_calls" for choice in choices):
            return "Antigravity received a tool_calls finish without a structured call."
        # A relay can print a receipt, a directory listing and a convincing
        # final answer in one sample. None of that text came from the client.
        answer = "".join(text)
        if _TEXT_CALL.match(answer):
            return "Antigravity received a Markdown tool_call instead of a structured call."
        if has_simulated_tool_result(answer) or _has_relay_transcript(answer):
            return "Antigravity received a simulated tool result without a structured call."
        if not answer.strip():
            return "Upstream completed without assistant text or structured tool calls"
        return None

    declared = {tool["function"].get("name"): tool["function"] for tool in tools
                if isinstance(tool, dict) and isinstance(tool.get("function"), dict)}
    for index, name in names.items():
        if not name or name not in declared:
            return "Antigravity received a call outside the tools offered for this step."
        try:
            args = json.loads("".join(arguments[index]) or "{}")
        except json.JSONDecodeError:
            return "Antigravity received malformed tool arguments."
        # The local Antigravity tool runner owns schema validation and can return
        # an invalid-arguments result for the model to repair. Missing fields are
        # a tool-result recovery case, not an upstream failure to retry elsewhere.
        if not isinstance(args, dict):
            return "Antigravity received non-object tool arguments."
    return None


def chat_image_replay(
    data: dict[str, Any], messages: list[Any]
) -> tuple[set[int], set[int]] | None:
    """Return user turn starts and the bridge's Chat tool-media positions.

    The bridge lifts native functionResponse images into a separate Chat user
    message, right after the tool results. It labels those positions before
    the router can change message indexes. The Enterprise Gateway identifies
    itself in its user agent but supplies no positions. Its user messages
    immediately after a tool are ambiguous, so keep their images with the
    preceding turn without retiring them as tool screenshots.
    """

    from . import responses_request as responses

    bridge = _bridge_headers(data)
    if bridge is None and not re.match(r"antigravity/\d", responses._incoming_request_user_agent(data) or "", re.I):
        return None

    users = {
        index for index, message in enumerate(messages)
        if isinstance(message, Mapping) and message.get("role") == "user"
    }
    after_tool = {
        index for index in users if index and isinstance(messages[index - 1], Mapping)
        and messages[index - 1].get("role") == "tool"
    }
    if bridge is None:
        return users - after_tool, set()

    # Compare strings against real user positions, so even an invalid or
    # oversized caller value cannot create a turn with an arbitrary index.
    declared = _tool_media_positions(bridge)
    tool_media = {index for index in after_tool if str(index) in declared}
    return users - tool_media, tool_media


def _query(scope: dict[str, Any]) -> dict[str, list[str]]:
    raw = scope.get("query_string") or b""
    if isinstance(raw, bytes):
        text = raw.decode("latin-1", "replace")
    else:
        text = str(raw)
    try:
        return parse_qs(text, keep_blank_values=True)
    except Exception:
        return {}


def is_catalog_request(scope: dict[str, Any]) -> bool:
    """Whether this request is Antigravity's own catalog read."""

    if scope.get("type") != "http":
        return False
    path = str(scope.get("path") or "").rstrip("/") or "/"
    if path not in _LISTING_PATHS:
        return False
    values = _query(scope).get("format") or []
    return any(value.casefold() == antigravity_catalog.CATALOG_FORMAT for value in values)


def _header(headers: list[tuple[bytes, bytes]], name: bytes) -> bytes | None:
    wanted = name.lower()
    for key, value in headers:
        if key.lower() == wanted:
            return value
    return None


def _catalog_names(rows: list[object]) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    try:
        from ..model_list_filter import agent_model_list_filter_enabled

        hide_generators = agent_model_list_filter_enabled()
    except Exception:
        hide_generators = True
    for row in rows:
        if not isinstance(row, dict):
            continue
        if hide_generators:
            try:
                from ..core.model_catalog import listing_mode_serves_generation

                if listing_mode_serves_generation(row.get("mode")):
                    continue
            except Exception:
                pass
        value = row.get("id", row.get("model_name"))
        if not isinstance(value, str):
            continue
        name = value.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _configured_start(names: list[str]) -> str:
    """The base id of ``models.defaultModelId`` when it names a live route."""

    if not names:
        return ""
    try:
        document = json.loads(
            (Path.home() / ".gemini" / "config" / "config.json").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ""
    models = document.get("models") if isinstance(document, dict) else None
    value = models.get("defaultModelId") if isinstance(models, Mapping) else None
    if not isinstance(value, str):
        return ""
    split = antigravity_catalog.split_model_id(value.strip(), names)
    if split is not None:
        return split[0]
    return value.strip() if value.strip() in names else ""


def catalog_payload(rows: list[object]) -> dict[str, object]:
    """The Antigravity envelope for one authenticated OpenAI listing."""

    names = _catalog_names(rows)
    try:
        from . import reasoning as _reasoning_module

        registry = _reasoning_module._reasoning_registry()
    except Exception:
        registry = None
    entries = antigravity_catalog.gateway_entries(
        names,
        registry=registry,
        facts=antigravity_catalog.listing_facts(rows),
        start=_configured_start(names),
    )
    return {"list": entries}


class _AntigravityCatalogMiddleware:
    """Rewrite one authenticated ``/v1/models`` answer into Antigravity's shape."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if not is_catalog_request(scope):
            await self.app(scope, receive, send)
            return

        start: dict[str, Any] | None = None
        body = bytearray()

        async def capture(message: dict[str, Any]) -> None:
            nonlocal start
            kind = message.get("type")
            if kind == "http.response.start":
                start = message
                return
            if kind == "http.response.body":
                chunk = message.get("body") or b""
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                body.extend(chunk)
                if message.get("more_body", False):
                    return
                await _send_answer(send, start, bytes(body))
                return
            # Trailers and any future message go through untouched; the body
            # path above has already carried the start for them.
            await send(message)

        await self.app(scope, receive, capture)


async def _send_answer(
    send: Any,
    start: dict[str, Any] | None,
    body: bytes,
) -> None:
    if start is None:
        # A downstream that never started a response is not ours to invent.
        await send({"type": "http.response.start", "status": 500, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        return
    status = start.get("status")
    headers = list(start.get("headers") or [])
    content_type = (_header(headers, b"content-type") or b"").decode("latin-1").lower()
    encoding = (_header(headers, b"content-encoding") or b"").decode("latin-1").lower()
    transformed: bytes | None = None
    if status == 200 and "json" in content_type and encoding in {"", "identity"}:
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
            try:
                transformed = json.dumps(
                    catalog_payload(parsed["data"]),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            except Exception:
                transformed = None
    if transformed is None:
        await send(start)
        await send({"type": "http.response.body", "body": body, "more_body": False})
        return
    rewritten: list[tuple[bytes, bytes]] = []
    for key, value in headers:
        lowered = key.lower()
        if lowered in {b"content-length", b"content-encoding"}:
            continue
        rewritten.append((key, value))
    rewritten.append((b"content-length", str(len(transformed)).encode("latin-1")))
    await send({**start, "headers": rewritten})
    await send({"type": "http.response.body", "body": transformed, "more_body": False})


def _router_public_names() -> list[str]:
    try:
        from litellm.proxy import proxy_server

        names = public_model_names(getattr(proxy_server, "llm_router", None))
        if names:
            return names
    except Exception:
        pass
    try:
        from . import reasoning as _reasoning_module

        return _reasoning_module._reasoning_registry().public_names()
    except Exception:
        return []


def rewrite_request_model(data: dict[str, Any]) -> dict[str, Any] | None:
    """Turn an Antigravity ``<public>:<level>`` id into a route plus effort.

    Runs beside the Claude alias rewrite, before deployment selection: the
    router only knows the public name.  The picker's level is the fallback
    ``reasoning_effort``; an effort the client already sent (the App's own
    effort control, or ``agy --effort``) is authoritative and is preserved.  A
    model that is not one of the router's own names is left exactly as it is.
    """

    if not isinstance(data, dict):
        return None
    model = data.get("model")
    if not isinstance(model, str):
        return None
    names = _router_public_names()
    split = antigravity_catalog.split_model_id(model, names)
    if split is None:
        return None
    base, level = split
    updated = dict(data)
    updated["model"] = base
    explicit = updated.get("reasoning_effort")
    reasoning = updated.get("reasoning")
    if not explicit and not (
        isinstance(reasoning, Mapping) and reasoning.get("effort")
    ):
        updated["reasoning_effort"] = level
    return updated


def register(app: Any) -> None:
    """Install the catalog response view once."""

    if getattr(app, _REGISTERED_ATTR, False):
        return
    app.add_middleware(_AntigravityCatalogMiddleware)
    setattr(app, _REGISTERED_ATTR, True)


__all__ = [
    "catalog_payload",
    "is_catalog_request",
    "register",
    "rewrite_request_model",
]
