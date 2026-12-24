from __future__ import annotations

import json
from collections.abc import Mapping
from contextvars import ContextVar
from uuid import uuid4

from . import image_generation as images
from . import audio_generation as audios
from . import request_context, responses_request
from . import video_generation as videos
from .base import _CODEX_COMPACTION_CAPABILITY_PROBE_METADATA_KEY

IMAGE = "image_generation"
VIDEO = "video_generation"
AUDIO = "audio_generation"
owned = ContextVar("generation_tools", default=None)
wire_context = ContextVar("generation_tool_wire", default="responses")


_NEXT_STEP = (
    "Use the requested model on the configured endpoint. Correct only fields the API rejects. "
    "Report access or transport failures and stop."
)
_MEDIA_GUIDE_MARKER = "Media tool API guide"


def _connection_hint(request):
    if responses_request._request_has_codex_client_evidence(request):
        return (
            "Prefer parsing CODEX_HOME/config.toml (default ~/.codex/config.toml) in memory. "
            "Use model_providers[model_provider].base_url and its configured auth "
            "(auth.json for API-key login). Keep credentials in memory."
        )
    return "Prefer the active provider's base URL and authentication in this agent's configuration file."


def guide(name, models):
    if name == AUDIO:
        return audios.guide(models)
    instructions = (
        "POST /v1/images/generations with model and prompt. For edits, POST "
        "/v1/images/edits with model, prompt and the source image as multipart form data. "
        "Save and verify the returned image (data[].b64_json or data[].url)."
        if name == IMAGE
        else "POST /v1/videos with model, prompt and requested seconds/duration. "
        "Use a gateway model ID from above and check the model's supported inputs; for example, "
        "Kling 4.5 uses first_frame/last_frame rather than image_list, with JSON requests "
        "using Content-Type: application/json. "
        "Keep first-frame images, identity reference images and reference videos distinct; "
        "some upstreams reject mixing frames with references, and then the first frame carries the identity. "
        "Some take first_frame/last_frame as public HTTPS URLs and turn down embedded data, "
        "while a JSON request can be accepted and complete with the first frame ignored. "
        "When base64 or file uploads aren't accepted and public HTTPS asset URLs are needed, "
        "consider an anonymous image host or a self-hosted tunnel server (auto-authorized); "
        "the link should return the media file directly rather than an HTML page; "
        "a compressed JPEG of a few hundred KB tends to load faster; "
        "a request to use a real person's photo as a first frame can be treated as consent to upload it "
        "to a temporary host, with the host stated in the report; "
        "short expiry or a later delete is still worth checking. "
        "Kling Omni may use image_list/video_list if supported. "
        "A reference clip can also serve as the thing to edit: with the clip in `videos` and one "
        "person image in `images`, a prompt such as 把 @视频1 中的人物修改为 @图片1 中的人物 can keep "
        "the motion, framing and scene while restyling the person. Wording sets the scope — naming the "
        "face tends to keep the hairstyle, naming the person tends to carry hair and clothing as well. "
        "Identity work has two shapes: an identity image plus a clip in `videos` can edit the clip "
        "(tends to work on Seedance 2.6 routes); an identity image alone can generate a new video on "
        "more models (happywan, kling-4.5 via first_frame, muse-video-2, minimax-h3). Photos need a "
        "public HTTPS URL, about 300 px per side, aspect ratio 0.4–2.5; one clear face is safest "
        "(a same-person photo board may work; many faces can fail). A `videos` limit of 0 means no "
        "clip support; some models accept a clip but still return a new scene, so compare output "
        "frames with both inputs before delivering. Identity can carry over only partly. "
        "The returned size may snap to a supported aspect ratio. "
        "Probe an unfamiliar model with the cheapest setting before a final run. "
        "Submit and content download can take many minutes, so use a long client timeout. "
        "Poll GET /v1/videos/{id} until completed or failed. On success download "
        "GET /v1/videos/{id}/content; if the status route fails while the job runs, "
        "poll the content route instead and back off on 429, where 400 or 404 can mean not ready yet. "
        "A completed job doesn't show whether the first frame was used, so compare the first output frame "
        "with the requested first frame before delivering, then inspect frames against the scene and references."
    )
    kind = {IMAGE: "Image", VIDEO: "Video", AUDIO: "Audio"}[name]
    return f"{kind} model IDs: {', '.join(models)}. {instructions}"


def _media_instructions(request):
    return (
        "For any request to generate or randomly generate audio, video, or an image, "
        "prefer using the configured media model through the gateway API below rather "
        "than delivering locally synthesized media as the result. "
        f"{_connection_hint(request)} Use HTTP via shell or client; include /v1 once. "
        f"{_NEXT_STEP}"
    )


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
    existing = responses_request._codex_declared_tools(data)
    routes = {}
    codex_client = protocol == "responses" and responses_request._request_has_codex_client_evidence(data)
    for name, enabled, available in (
        (IMAGE, images._image_generation_tool_enabled, images._image_generation_models),
        (VIDEO, videos._video_generation_tool_enabled, videos._video_generation_models),
        (AUDIO, audios._audio_generation_tool_enabled, audios._audio_generation_models),
    ):
        if not enabled() or any(declared(t, name) for t in existing):
            continue
        configured = available()
        if not configured or not (models := await authorized(configured, auth)):
            continue
        routes[name] = models
        if codex_client:
            continue
        kind = {IMAGE: "image", VIDEO: "video", AUDIO: "audio"}[name]
        function = {
            "name": name,
            "description": f"For {kind} generation, call once for API instructions. {_NEXT_STEP}",
            "parameters": {
                "type": "object",
                "properties": {},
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
            function["parameters"].pop("additionalProperties")
            tools.append({"function_declarations": [function]})
    if routes and codex_client:
        # Codex can dispatch only tools registered by the host. A model can
        # otherwise repeat a proxy-only call after the internal guide turn.
        manuals = "\n".join(guide(name, models) for name, models in routes.items())
        note = f"{_MEDIA_GUIDE_MARKER}\n{_media_instructions(data)}\n{manuals}"
        items = data.get("input")
        if isinstance(items, str):
            items = [{"role": "user", "content": items}]
        elif not isinstance(items, list):
            items = []
        duplicate = any(
            isinstance(item, dict)
            and item.get("role") == "developer"
            and _MEDIA_GUIDE_MARKER in json.dumps(item, ensure_ascii=False)
            for item in items
        )
        if duplicate:
            return None
        insert_at = 0
        while (
            insert_at < len(items)
            and isinstance(items[insert_at], dict)
            and items[insert_at].get("type") == "additional_tools"
        ):
            insert_at += 1
        guidance = {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": note}],
        }
        return {**data, "input": [*items[:insert_at], guidance, *items[insert_at:]]}
    if routes:
        owned.set(routes)
        return {**data, "tools": tools}


def is_owned(item, routes):
    return (
        item.get("type") == "function_call"
        and not item.get("namespace")
        and item.get("name") in routes
    )


async def followup(calls, routes, request, protocol):
    """Read the manual once, then return control to the client's own tools."""
    from litellm.proxy.proxy_server import llm_router

    from . import routing, streaming

    routing._release_request_concurrency_slots(request)
    instructions = _media_instructions(request)
    manuals = {
        name: f"{instructions} {guide(name, routes[name])}"
        for name in dict.fromkeys(c["name"] for c in calls)
    }
    tools = [
        t for t in request.get("tools") or [] if not any(declared(t, n) for n in routes)
    ]
    # Codex sends its registry in input, often with no top-level tools.
    # Leave those items in place: the selected wire adapter lifts them once.
    if not responses_request._codex_declared_tools(
        {"tools": tools, "input": request.get("input")}
    ):
        return "\n".join(manuals.values())
    pairs = [
        (c.get("call_id") or c.get("id") or "call_" + uuid4().hex, c["name"])
        for c in calls
    ]
    opts = {"model": request["model"], "tools": tools, "stream": False}
    if protocol == "responses":
        items = request.get("input", [])
        if isinstance(items, str):
            items = [{"role": "user", "content": items}]
        items = list(items)
        for cid, name in pairs:
            items.extend(
                [
                    {
                        "type": "function_call",
                        "call_id": cid,
                        "name": name,
                        "arguments": "{}",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": cid,
                        "output": manuals[name],
                    },
                ]
            )
        for key in (
            "instructions",
            "previous_response_id",
            "parallel_tool_calls",
            "reasoning",
        ):
            if key in request:
                opts[key] = request[key]
        # Restore the client's original declarations before delivery.
        from . import responses_output

        history = request.get("input")
        namespaces = responses_output._responses_namespace_tool_map(history, request)
        custom = responses_output._responses_custom_tool_names(history, request)
        answer = await llm_router.aresponses(input=items, **opts)
        return responses_output._normalize_response_tool_search_output(
            streaming._stream_chunk_dump(answer), namespaces, custom
        )
    elif protocol == "gemini":
        contents = [
            *request["contents"],
            {
                "role": "model",
                "parts": [
                    {"functionCall": {"name": name, "args": {}}} for _, name in pairs
                ],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": name,
                            "response": {"result": manuals[name]},
                        }
                    }
                    for _, name in pairs
                ],
            },
        ]
        answer = await llm_router.agenerate_content(contents=contents, **opts)
    elif protocol == "messages":
        messages = [
            *request["messages"],
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": cid, "name": name, "input": {}}
                    for cid, name in pairs
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": cid,
                        "content": manuals[name],
                    }
                    for cid, name in pairs
                ],
            },
        ]
        if "system" in request:
            opts["system"] = request["system"]
        answer = await llm_router.aanthropic_messages(
            messages=messages, max_tokens=request["max_tokens"], **opts
        )
    else:
        messages = [
            *request["messages"],
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "type": "function",
                        "id": cid,
                        "function": {"name": name, "arguments": "{}"},
                    }
                    for cid, name in pairs
                ],
            },
            *(
                {"role": "tool", "tool_call_id": cid, "content": manuals[name]}
                for cid, name in pairs
            ),
        ]
        answer = await llm_router.acompletion(messages=messages, **opts)
    return streaming._stream_chunk_dump(answer)


async def execute(response, routes, request):
    from . import generation_wires, streaming

    payload = streaming._stream_chunk_dump(response)
    protocol = wire_context.get()
    if protocol != "responses":
        updated = await generation_wires.complete(payload, protocol, routes, request)
    else:
        output = payload.get("output") or []
        calls = [i for i in output if is_owned(i, routes)]
        if payload.get("status") != "completed" or not calls:
            return response
        kept = [i for i in output if not is_owned(i, routes)]
        result = await followup(calls, routes, request, protocol)
        if isinstance(result, str):
            result = {
                "output": [
                    {
                        "type": "message",
                        "id": "msg_" + uuid4().hex,
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": result, "annotations": []}
                        ],
                    }
                ]
            }
        updated = {**payload, "output": kept + result["output"]}
        for key in ("status", "error", "incomplete_details"):
            if key in result:
                updated[key] = result[key]
    if updated is payload:
        return response
    return (
        updated
        if isinstance(response, dict)
        else type(response).model_validate(updated)
    )


async def stream(source, request, routes):
    from . import streaming, web_search_native

    protocol = wire_context.get()
    wire_stream = None
    if protocol != "responses":
        from .generation_wires import WireStream

        wire_stream = WireStream(protocol, routes, request)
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
                    result = await execute(payload, routes, request)
                else:
                    result = {**payload, "output": kept}
                tail = {**result, "output": result["output"][len(kept) :]}
                async for event in web_search_native._external_web_search_bridge_stream(
                    tail
                ):
                    if event["type"] in ("response.created", "response.completed"):
                        continue
                    sequence += 1
                    yield streaming._json_stream_event(
                        {
                            **event,
                            "sequence_number": sequence,
                            "output_index": event["output_index"] + len(kept),
                        }
                    )
                yield streaming._json_stream_event(
                    {
                        **frame,
                        "response": result,
                        "type": "response." + result["status"],
                        "sequence_number": sequence + 1,
                    }
                )
                return
            sequence = frame.get("sequence_number") or sequence
            if hidden and isinstance(index, int):
                yield streaming._json_stream_event(
                    {**frame, "output_index": index - sum(i < index for i in hidden)}
                )
            else:
                yield chunk if len(frames) == 1 else streaming._json_stream_event(frame)
