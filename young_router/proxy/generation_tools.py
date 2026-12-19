from __future__ import annotations

import json
import os
import re
import threading
from collections import deque
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Optional
from collections.abc import Mapping
from uuid import uuid4

from . import (
    image_generation as images,
    video_generation as videos,
    responses_tools,
    request_context,
)
from .base import _CODEX_COMPACTION_CAPABILITY_PROBE_METADATA_KEY
from ..core.security import safe_error_message

IMAGE = "image_generation"
VIDEO = "video_generation"
# Only functions added by this request belong to the gateway.
owned = ContextVar("generation_tools", default={})
wire_context = ContextVar("generation_tool_wire", default="responses")

# Internal status polls belong to one video tool call, not to separate turns.
# Their call ids let the request log suppress the transport rows while the
# parent generation attempt remains the only user-visible Wan call.
_INNER_STATUS_CALL_IDS: "deque[str]" = deque(maxlen=1024)
_INNER_STATUS_CALL_IDS_SET: set[str] = set()
_INNER_STATUS_CALL_IDS_LOCK = threading.Lock()
_ASYNC_GENERATION_CALL_IDS: "deque[str]" = deque(maxlen=1024)
_ASYNC_GENERATION_CALL_IDS_SET: set[str] = set()
_ASYNC_GENERATION_CALL_IDS_LOCK = threading.Lock()


def _remember_call_id(prefix: str, queue: "deque[str]", known: set[str], lock: threading.Lock) -> str:
    call_id = uuid4().hex
    with lock:
        while len(queue) >= queue.maxlen:
            dropped = queue.popleft()
            known.discard(dropped)
        queue.append(call_id)
        known.add(call_id)
    return call_id


def _remember_status_call_id() -> str:
    return _remember_call_id(
        "",
        _INNER_STATUS_CALL_IDS,
        _INNER_STATUS_CALL_IDS_SET,
        _INNER_STATUS_CALL_IDS_LOCK,
    )


def _remember_async_generation_call_id() -> str:
    return _remember_call_id(
        "",
        _ASYNC_GENERATION_CALL_IDS,
        _ASYNC_GENERATION_CALL_IDS_SET,
        _ASYNC_GENERATION_CALL_IDS_LOCK,
    )


def _request_call_id_candidates(request_kwargs: Any) -> list[str]:
    if not isinstance(request_kwargs, dict):
        return []
    candidates: list[str] = []
    for key in (
        "_young_router_request_log_id",
        "request_id",
        "litellm_call_id",
        "call_id",
    ):
        value = request_kwargs.get(key)
        if isinstance(value, str) and value.strip():
            candidates.append(value.strip())
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = request_kwargs.get(metadata_key)
        if not isinstance(metadata, dict):
            continue
        for key in ("request_id", "litellm_call_id", "call_id"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                candidates.append(value.strip())
    return candidates


def _is_inner_status_call(request_kwargs: Any) -> bool:
    candidates = _request_call_id_candidates(request_kwargs)
    if not candidates:
        return False
    with _INNER_STATUS_CALL_IDS_LOCK:
        return any(candidate in _INNER_STATUS_CALL_IDS_SET for candidate in candidates)


def _is_async_generation_call(request_kwargs: Any) -> bool:
    candidates = _request_call_id_candidates(request_kwargs)
    if not candidates:
        return False
    with _ASYNC_GENERATION_CALL_IDS_LOCK:
        return any(candidate in _ASYNC_GENERATION_CALL_IDS_SET for candidate in candidates)


def declared(tool, name):
    return isinstance(tool, dict) and (
        tool.get("type") == name
        or tool.get("name") == name
        or (tool.get("function") or {}).get("name") == name
        or any(
            declared(child, name)
            for child in (
                tool.get("tools")
                or tool.get("functionDeclarations")
                or tool.get("function_declarations")
                or []
            )
        )
    )


async def authorized(models, auth):
    from litellm.proxy.openai_files_endpoints.common_utils import caller_may_use_model
    from litellm.proxy.proxy_server import llm_router

    return [m for m in models if await caller_may_use_model(m, llm_router, auth)]


async def expose(data, call_type, auth):
    owned.set({})
    wire = str(getattr(call_type, "value", call_type) or "").lower().split(".")[-1]
    if wire in {"responses", "aresponses"}:
        protocol = "responses"
    elif wire in {"completion", "acompletion", "chat_completion", "achat_completion"}:
        protocol = "chat"
    elif wire in {
        "messages",
        "amessages",
        "anthropic",
        "anthropic_messages",
        "aanthropic_messages",
    }:
        protocol = "messages"
    elif wire in {
        "generate_content",
        "agenerate_content",
        "generate_content_stream",
        "agenerate_content_stream",
        "stream_generate_content",
        "astream_generate_content",
    }:
        protocol = "gemini"
    else:
        wire_context.set("responses")
        return None
    wire_context.set(protocol)
    # A hook invocation without LiteLLM caller grants cannot authorize media routes.
    if auth is None or isinstance(auth, Mapping):
        return None
    if data.get("tool_choice") not in (
        None,
        "auto",
        {"type": "auto"},
    ) or request_context._request_metadata_flag(
        data, _CODEX_COMPACTION_CAPABILITY_PROBE_METADATA_KEY
    ):
        return None
    if protocol == "chat" and (
        "messages" not in data
        or data.get("functions")
        or data.get("function_call")
        or data.get("n", 1) != 1
    ):
        return None
    if protocol == "gemini":
        config = data.get("toolConfig") or data.get("tool_config") or {}
        policy = (
            config.get("functionCallingConfig")
            or config.get("function_calling_config")
            or {}
        )
        if (
            policy.get("mode", "AUTO") != "AUTO"
            or policy.get("allowedFunctionNames")
            or policy.get("allowed_function_names")
        ):
            return None
    tools = list(data.get("tools") or [])
    existing = (
        tools
        + responses_tools._responses_input_additional_tools(data.get("input"))
        + responses_tools._responses_input_tool_search_output_tools(data.get("input"))
    )
    routes = {}
    for name, enabled, available in (
        (IMAGE, images._image_generation_tool_enabled, images._image_generation_models),
        (VIDEO, videos._video_generation_tool_enabled, videos._video_generation_models),
    ):
        if not enabled() or any(declared(t, name) for t in existing):
            continue
        configured = available()
        if not configured or not (models := await authorized(configured, auth)):
            continue
        routes[name] = models
        fields = {
            "prompt": {"type": "string"},
            "model": {"type": "string", "enum": models},
            "parameters": {
                "type": "object",
                "description": "Provider-specific generation parameters. Passed through after safety validation.",
                "additionalProperties": True,
            },
            "assets": {
                "type": "array",
                "description": "Opaque gateway asset references, never local paths or credentials.",
                "items": {"type": "string", "minLength": 1},
                "maxItems": 8,
            },
        }
        if name == IMAGE:
            fields["size"] = {"type": "string"}
        else:
            fields.update(
                seconds={
                    "type": "string",
                    "description": 'Video duration in seconds, e.g. "5".',
                },
                wait_seconds={
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 300,
                    "description": "Seconds to wait for completion before returning the task.",
                },
            )
        function = {
            "name": name,
            "description": "Generate an image."
            if name == IMAGE
            else "Generate a video and return its download endpoint.",
            "parameters": {
                "type": "object",
                "properties": fields,
                "required": ["prompt"],
                "additionalProperties": False,
            },
        }
        if protocol == "responses":
            tools.append({"type": "function", **function, "strict": False})
        elif protocol == "chat":
            tools.append({"type": "function", "function": function})
        elif protocol == "messages":
            tools.append(
                {
                    "name": name,
                    "description": function["description"],
                    "input_schema": function["parameters"],
                }
            )
        else:
            schema = {
                k: v
                for k, v in function["parameters"].items()
                if k != "additionalProperties"
            }
            tools.append(
                {"function_declarations": [{**function, "parameters": schema}]}
            )
    if routes:
        owned.set(routes)
        return {**data, "tools": tools}


def _as_dict(value: Any) -> Optional[dict[str, Any]]:
    if isinstance(value, dict):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            result = model_dump()
        except Exception:
            return None
        return result if isinstance(result, dict) else None
    if isinstance(value, Mapping):
        return dict(value)
    return None


def internal_request(
    body: Optional[dict[str, Any]] = None,
    *,
    path: str,
    call_id: Optional[str] = None,
):
    """Build an internal request for LiteLLM's existing media routes."""

    from starlette.requests import Request

    body_bytes = (
        json.dumps(body, ensure_ascii=False).encode("utf-8")
        if body is not None
        else b""
    )
    headers = [(b"content-type", b"application/json")]
    if call_id:
        headers.append((b"x-litellm-call-id", call_id.encode("ascii")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST" if body is not None else "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 0),
        "server": ("127.0.0.1", 80),
        "state": {},
    }
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body_bytes, "more_body": False}

    return Request(scope, receive)


def is_owned(item, routes):
    return (
        isinstance(item, dict)
        and item.get("type") == "function_call"
        and item.get("name") in routes
    )


async def generate(item, routes, auth, request=None):
    from fastapi import Response
    from litellm.proxy.image_endpoints.endpoints import image_generation
    from litellm.proxy.openai_files_endpoints.common_utils import (
        authorize_model_for_key,
    )
    from litellm.proxy.proxy_server import llm_router

    name = item["name"]
    args = json.loads(item["arguments"])
    if (
        not isinstance(args, dict)
        or not isinstance(args.get("prompt"), str)
        or not args["prompt"].strip()
    ):
        raise ValueError
    allowed = {"prompt", "model", "parameters", "assets"}
    # Keep the small set of legacy common fields source-compatible while
    # allowing provider parameters to evolve without gateway releases.
    if name == IMAGE:
        allowed.add("size")
    else:
        allowed.add("seconds")
    wait = args.pop("wait_seconds", 120) if name == VIDEO else 0
    parameters = args.pop("parameters", {})
    assets = args.pop("assets", [])
    if not isinstance(parameters, dict) or not isinstance(assets, list):
        raise ValueError
    if len(json.dumps(parameters, ensure_ascii=False)) > 32_000 or len(assets) > 8:
        raise ValueError
    if not all(isinstance(asset, str) and asset.strip() for asset in assets):
        raise ValueError
    if (
        type(wait) is not int
        or not 0 <= wait <= 300
        or not args.keys() <= allowed
        or not all(isinstance(v, str) and v.strip() for v in args.values())
    ):
        raise ValueError
    model = args.setdefault("model", routes[name][0])
    if model not in routes[name]:
        raise ValueError
    # The adapter/upstream owns the meaning of provider parameters. The
    # gateway only carries opaque asset references and rejects credential-like
    # control fields before they can reach an upstream request.
    forbidden = {
        "api_key", "authorization", "headers", "url", "api_base", "path", "route",
        "prompt", "model", "assets", "wait_seconds",
    }

    def contains_forbidden_key(value):
        if isinstance(value, dict):
            return any(
                str(key).lower() in forbidden or contains_forbidden_key(child)
                for key, child in value.items()
            )
        if isinstance(value, list):
            return any(contains_forbidden_key(child) for child in value)
        return False

    if contains_forbidden_key(parameters):
        raise ValueError
    args.update(parameters)
    if assets:
        args["assets"] = assets
    await authorize_model_for_key(model, llm_router, auth)
    if name == VIDEO:
        return await videos.create_and_wait(args, wait, auth, request, item)
    result = await image_generation(
        internal_request(args, path="/v1/images/generations"),
        Response(),
        user_api_key_dict=auth,
    )
    data = (_as_dict(result) or {}).get("data")
    if data:
        image = data[0]
        if images._image_generation_result_is_valid(image.get("b64_json")):
            return {
                "type": "image_generation_call",
                "id": "ig_" + uuid4().hex,
                "status": "completed",
                "result": image["b64_json"],
            }
        url = image.get("url")
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            return f"![Image](<{url}>)"
    raise MediaFailure("no_image_returned")


async def execute(response, auth, routes, request):
    payload = _as_dict(response)
    protocol = wire_context.get()
    if not payload:
        return response
    if protocol != "responses":
        from . import generation_wires

        updated = await generation_wires.complete(
            payload, protocol, routes, auth, request
        )
        if updated is payload or isinstance(response, dict):
            return response if updated is payload else updated
        validated = type(response).model_validate(updated)
        return response.model_copy(
            update={
                name: getattr(validated, name)
                for name in type(response).model_fields
                if getattr(response, name, None) != getattr(validated, name, None)
            }
        )
    if not payload or payload.get("status") != "completed":
        return response
    output = payload.get("output") or []
    calls = [i for i in output if is_owned(i, routes)]
    if not calls:
        return response
    retained = [i for i in output if not is_owned(i, routes)]
    result = await invoke(calls, routes, auth, request)
    if isinstance(result, dict):
        retained.append(result)
        from .responses_request import _request_has_codex_client_evidence

        if _request_has_codex_client_evidence(request):
            path = images._image_generation_materialize_result(result, request)
            if path:
                result = f"![Image](<{path}>)"
    if isinstance(result, str):
        retained.append(_assistant_message_item(result))
    if isinstance(response, dict):
        return {**payload, "output": retained}
    return response.model_copy(update={"output": retained})


class MediaFailure(Exception):
    pass


def _assistant_message_item(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "id": "msg_" + uuid4().hex,
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _response_text(payload: dict[str, Any]) -> str:
    return "".join(
        part["text"]
        for item in payload.get("output") or []
        if isinstance(item, dict) and item.get("type") == "message"
        for part in item.get("content") or []
        if isinstance(part, dict)
        and part.get("type") == "output_text"
        and isinstance(part.get("text"), str)
    )


def _failure_text(failure: dict[str, Any]) -> str:
    reason = str(failure.get("error") or "generation_failed")
    status = failure.get("http_status")
    detail = failure.get("detail")
    parts = ["Media generation failed"]
    if status is not None:
        parts.append(f" (HTTP {status})")
    if isinstance(detail, str) and detail.strip():
        parts.append(f": {detail.strip()}")
    else:
        parts.append(f" ({reason})")
    parts.append(". No media was generated.")
    return "".join(parts)


def _public_debug_summary(call: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """Expose enough request shape for model-directed correction without secrets."""
    parameters = arguments.get("parameters")
    return {
        "operation": call.get("name"),
        "endpoint": "/v1/images/generations" if call.get("name") == IMAGE else "/v1/videos",
        "model": arguments.get("model"),
        "parameter_keys": sorted(str(key) for key in parameters) if isinstance(parameters, dict) else [],
        "asset_count": len(arguments.get("assets", [])) if isinstance(arguments.get("assets"), list) else 0,
    }


def _error_detail(exc: BaseException) -> str | None:
    message = getattr(exc, "message", None)
    if not isinstance(message, str) or not message.strip():
        message = str(exc)
    message = message.strip()
    for prefix in (
        "OpenAIException - ",
        "litellm.BadRequestError: ",
        "litellm.NotFoundError: ",
        "litellm.RateLimitError: ",
        "litellm.AuthenticationError: ",
        "litellm.PermissionDeniedError: ",
    ):
        if message.startswith(prefix):
            message = message[len(prefix) :].strip()
    cleaned = safe_error_message(message).strip()
    return cleaned or None


_TOOL_DECLARATION_INPUT_TYPES = frozenset(
    {"additional_tools", "tool_search_output", "tool_search_call"}
)


def _explanation_history(request: dict[str, Any]) -> list[Any]:
    history = request.get("input") or []
    if isinstance(history, str):
        return [{"role": "user", "content": history}]
    if not isinstance(history, list):
        return []
    return [
        item
        for item in history
        if not (
            isinstance(item, dict)
            and item.get("type") in _TOOL_DECLARATION_INPUT_TYPES
        )
    ]


_CONTINUATION_NOTE = (
    "The media tool call for this turn has already finished. Use the tool "
    "result above to answer the user in natural language. Do not call or "
    "emit any tool call, and do not promise to try again."
)


def _public_video_tool_output(value: str) -> str:
    """Remove gateway-local file references before sending a result upstream."""

    text = re.sub(r"\n*!\[Video\]\(<[^>]+>\)\s*", "\n", value)
    text = re.sub(r"(?i)\s*Saved video file:[^\n]*", "", text)
    return text.strip() or "Video generation completed successfully."


async def _continue_after_tool(call, request, tool_output, fallback):
    """Let the model read one media tool result and write the final reply.

    The follow-up is explicitly tool-free: the model interprets the completed
    result or explains the failure, but cannot trigger another paid generation
    attempt or re-enter a client tool loop from inside the gateway.
    """

    from litellm.proxy.proxy_server import llm_router

    name = call["name"]
    cid = call.get("call_id") or call.get("id") or "call_" + uuid4().hex
    arguments = call.get("arguments") or "{}"
    model = request.get("model")
    protocol = wire_context.get()
    try:
        if protocol == "responses":
            items = [
                *_explanation_history(request),
                {
                    "type": "function_call",
                    "call_id": cid,
                    "name": name,
                    "arguments": arguments,
                },
                {
                    "type": "function_call_output",
                    "call_id": cid,
                    "output": tool_output,
                },
                {
                    "role": "developer",
                    "content": [{"type": "input_text", "text": _CONTINUATION_NOTE}],
                },
            ]
            opts = {
                k: request[k]
                for k in ("instructions", "previous_response_id")
                if request.get(k)
            }
            answer = await llm_router.aresponses(
                model=model,
                input=items,
                stream=False,
                tools=[],
                **opts,
            )
            text = _response_text(_as_dict(answer) or {})
        else:
            messages = list(request.get("messages") or [])
            if protocol == "gemini":
                messages = [
                    {
                        "role": "assistant" if c.get("role") == "model" else "user",
                        "content": " ".join(
                            p["text"] for p in c.get("parts", []) if "text" in p
                        ),
                    }
                    for c in request.get("contents", [])
                ]
            messages.insert(0, {"role": "system", "content": _CONTINUATION_NOTE})
            if request.get("system"):
                messages.insert(0, {"role": "system", "content": request["system"]})
            messages.extend(
                [
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": cid,
                                "type": "function",
                                "function": {"name": name, "arguments": arguments},
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": cid,
                        "content": tool_output,
                    },
                ]
            )
            answer = await llm_router.acompletion(
                model=model, messages=messages, stream=False
            )
            payload = _as_dict(answer) or {}
            choices = payload.get("choices") or []
            message = (
                choices[0].get("message")
                if choices and isinstance(choices[0], dict)
                else None
            )
            text = message.get("content") if isinstance(message, dict) else None
    except Exception:
        return fallback
    if not isinstance(text, str) or not text.strip():
        return fallback
    return text


async def invoke(calls, routes, auth, request):
    if len(calls) != 1 or calls[0].get("status") not in (None, "completed"):
        return "Expected one complete generation call. Nothing submitted."
    call = calls[0]
    try:
        result = await generate(call, routes, auth, request)
    except Exception as exc:
        status = str(getattr(exc, "status_code", None) or getattr(exc, "code", ""))
        reason = "generation_failed"
        if isinstance(exc, MediaFailure):
            reason = str(exc)
        elif status == "404" and "not available for this group" in str(exc).lower():
            reason = "model_not_available_for_this_group"
        elif status in ("401", "403") or isinstance(exc, PermissionError):
            reason = "permission_denied"
        elif status == "429":
            reason = "rate_limited"
        elif isinstance(exc, (ValueError, TypeError, KeyError)):
            reason = "invalid_generation_request_or_response"
        failure = {"ok": False, "error": reason}
        if status.isdigit() and len(status) == 3:
            failure["http_status"] = int(status)
        if reason != "permission_denied":
            detail = _error_detail(exc)
            if detail:
                failure["detail"] = detail
        try:
            args = json.loads(call.get("arguments") or "{}")
        except (TypeError, ValueError):
            args = {}
        if isinstance(args, dict):
            failure["model"] = args.get("model") or routes[call["name"]][0]
            failure["request_summary"] = _public_debug_summary(call, args)
        return await _continue_after_tool(
            call,
            request,
            json.dumps(failure, ensure_ascii=False),
            _failure_text(failure),
        )
    if isinstance(result, str):
        if call["name"] == IMAGE and result.startswith("![Image]"):
            return result
        tool_output = result
        if call["name"] == VIDEO:
            tool_output = _public_video_tool_output(result)
        reply = await _continue_after_tool(call, request, tool_output, tool_output)
        if call["name"] == VIDEO:
            reply = _ensure_video_reference(reply, result)
        return reply
    return result


def _materialize_video_result(
    content: bytes,
    request: Optional[dict],
    call: Optional[dict],
) -> Optional[str]:
    if not content:
        return None
    configured_home = os.environ.get("CODEX_HOME", "").strip()
    codex_home = (
        Path(configured_home).expanduser() if configured_home else Path.home() / ".codex"
    )
    output_dir = (
        codex_home
        / "generated_videos"
        / images._image_generation_session_component(request)
    )
    output_path = output_dir / f"{images._image_generation_call_identifier(call or {})}.mp4"
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        if not output_path.exists() or output_path.read_bytes() != content:
            output_path.write_bytes(content)
    except (OSError, ValueError):
        return None
    return str(output_path)


def _ensure_video_reference(reply: str, tool_output: str) -> str:
    match = re.search(r"!\[Video\]\(<[^>]+>\)", tool_output)
    if match is None or match.group(0) in reply:
        return reply
    return f"{reply.rstrip()}\n\n{match.group(0)}"


async def stream(source, request, auth, routes):
    from . import streaming, routing, web_search_native

    protocol = wire_context.get()
    wire_stream = None
    if protocol != "responses":
        from .generation_wires import WireStream

        wire_stream = WireStream(protocol, routes, auth, request)
    hidden = set()
    ids = set()
    sequence = 0
    async for chunk in source:
        frames = streaming._stream_chunk_dumps(chunk)
        if not frames:
            yield chunk
        for frame in frames:
            if wire_stream is not None:
                if wire_stream.matches(frame):
                    for adapted in await wire_stream.feed(frame):
                        if adapted is frame and len(frames) == 1:
                            yield chunk
                        elif isinstance(chunk, (bytes, str)):
                            prefix = (
                                "event: " + adapted["type"] + "\n"
                                if protocol == "messages"
                                else ""
                            )
                            encoded = (
                                prefix
                                + "data: "
                                + json.dumps(adapted, ensure_ascii=False)
                                + "\n\n"
                            )
                            yield (
                                encoded.encode()
                                if isinstance(chunk, bytes)
                                else encoded
                            )
                        elif hasattr(chunk, "model_dump") and protocol == "chat":
                            yield type(chunk)(**adapted)
                        elif hasattr(chunk, "model_validate") and protocol == "gemini":
                            yield type(chunk).model_validate(adapted)
                        else:
                            yield streaming._json_stream_event(adapted)
                else:
                    yield (
                        chunk
                        if len(frames) == 1
                        else streaming._json_stream_event(frame)
                    )
                continue
            index = frame.get("output_index")
            item = frame.get("item")
            kind = frame.get("type")
            if kind in (
                "response.output_item.added",
                "response.output_item.done",
            ) and is_owned(item, routes):
                if isinstance(index, int):
                    hidden.add(index)
                if item.get("id"):
                    ids.add(item["id"])
                continue
            if index in hidden or frame.get("item_id") in ids:
                continue
            payload = frame.get("response") or {}
            output = payload.get("output") or []
            if kind in (
                "response.completed",
                "response.failed",
                "response.incomplete",
            ) and any(is_owned(i, routes) for i in output):
                kept = [i for i in output if not is_owned(i, routes)]
                if (
                    kind == "response.completed"
                    and payload.get("status") == "completed"
                ):
                    routing._release_request_concurrency_slots(request)
                    try:
                        result = await execute(payload, auth, routes, request)
                    except Exception:
                        # A media call must never tear down an already-open
                        # response stream without a terminal event.
                        result = {
                            **payload,
                            "output": [
                                *kept,
                                _assistant_message_item(
                                    "Media generation failed. No media was generated."
                                ),
                            ],
                        }
                else:
                    result = {**payload, "output": kept}
                for n, part in enumerate(result["output"][len(kept) :], len(kept)):
                    if part["type"] == "message":
                        events = web_search_native._message_item_stream_events(part, n)
                    else:
                        events = [
                            {
                                "type": "response.output_item.added",
                                "output_index": n,
                                "item": {
                                    **part,
                                    "status": "in_progress",
                                    "result": None,
                                },
                            },
                            {
                                "type": "response.output_item.done",
                                "output_index": n,
                                "item": part,
                            },
                        ]
                    for event in events:
                        sequence += 1
                        yield streaming._json_stream_event(
                            {**event, "sequence_number": sequence}
                        )
                yield streaming._json_stream_event(
                    {**frame, "response": result, "sequence_number": sequence + 1}
                )
                return
            sequence = frame.get("sequence_number") or sequence
            if hidden and isinstance(index, int):
                yield streaming._json_stream_event(
                    {**frame, "output_index": index - sum(i < index for i in hidden)}
                )
            else:
                yield chunk if len(frames) == 1 else streaming._json_stream_event(frame)
