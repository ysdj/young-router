from __future__ import annotations

import json
from typing import Any

from . import generation_tools


def _function_call(part: dict[str, Any]) -> dict[str, Any]:
    if part.get("type") == "tool_use":
        arguments = part.get("input") or {}
        return {
            "id": part.get("id"),
            "name": part.get("name"),
            "arguments": json.dumps(arguments),
        }
    tool = part.get("function")
    if not isinstance(tool, dict):
        tool = part.get("functionCall") or part.get("function_call") or {}
    function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
    if not isinstance(function, dict):
        return {}
    arguments = function.get("arguments", function.get("args", "{}"))
    return {
        **tool,
        "id": part.get("id"),
        "name": function.get("name"),
        "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments),
    }


def _image_part(value: dict[str, Any], protocol: str) -> dict[str, Any] | str:
    result = value.get("result")
    extension = generation_tools.images._image_generation_result_extension(result)
    if not isinstance(result, str) or extension is None:
        return "Image generation completed."
    media_type = "image/jpeg" if extension == "jpg" else f"image/{extension}"
    if protocol == "chat":
        return f"![Generated image](data:{media_type};base64,{result})"
    if protocol == "messages":
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": result},
        }
    return {"inlineData": {"mimeType": media_type, "data": result}}


def _result_content(result: object, protocol: str) -> object:
    if isinstance(result, dict) and result.get("type") == "image_generation_call":
        return _image_part(result, protocol)
    return {"text": result} if protocol == "gemini" else result


def _call_parts(
    payload: dict[str, Any], protocol: str
) -> tuple[list[dict], list, dict] | None:
    if protocol == "chat":
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return None
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            return None
        calls = message.get("tool_calls") or []
        parts = [_function_call(call) for call in calls if isinstance(call, dict)]
        return parts, choices, message
    if protocol == "messages":
        content = payload.get("content")
        if not isinstance(content, list):
            return None
        calls = [
            _function_call(item)
            for item in content
            if isinstance(item, dict) and item.get("type") == "tool_use"
        ]
        return calls, content, {}
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    candidate = candidates[0]
    content = candidate.get("content") or {}
    parts = content.get("parts") or []
    calls = [
        _function_call(part)
        for part in parts
        if isinstance(part, dict)
        and (part.get("functionCall") or part.get("function_call"))
    ]
    return calls, candidates, content


async def complete(payload: dict[str, Any], protocol: str, routes, auth, request):
    if payload.get("error"):
        return payload
    extracted = _call_parts(payload, protocol)
    if extracted is None:
        return payload
    calls, container, original = extracted
    owned = [call for call in calls if call.get("name") in routes]
    if not owned:
        return payload
    if protocol == "chat" and container[0].get("finish_reason") != "tool_calls":
        return payload
    if protocol == "messages" and payload.get("stop_reason") != "tool_use":
        return payload
    if (
        protocol == "gemini"
        and (container[0].get("finishReason") or container[0].get("finish_reason"))
        != "STOP"
    ):
        return payload
    result = await generation_tools.invoke(owned, routes, auth, request)
    content = _result_content(result, protocol)
    if protocol == "chat":
        choice = container[0]
        message = choice["message"]
        kept = [
            call
            for call in message.get("tool_calls", [])
            if _function_call(call).get("name") not in routes
        ]
        if isinstance(content, dict):
            content = "Image generation completed."
        text = message.get("content") or ""
        updated_message = {**message, "content": f"{text}\n{content}".strip()}
        if kept:
            updated_message["tool_calls"] = kept
        else:
            updated_message.pop("tool_calls", None)
        updated_choice = {
            **choice,
            "message": updated_message,
            "finish_reason": "tool_calls" if kept else "stop",
        }
        return {**payload, "choices": [updated_choice, *container[1:]]}
    if protocol == "messages":
        kept = [
            block
            for block in container
            if not (block.get("type") == "tool_use" and block.get("name") in routes)
        ]
        if isinstance(content, dict):
            kept.append(content)
        else:
            kept.append({"type": "text", "text": str(content)})
        remaining = any(block.get("type") == "tool_use" for block in kept)
        return {
            **payload,
            "content": kept,
            "stop_reason": "tool_use" if remaining else "end_turn",
        }
    candidate = container[0]
    parts = original.get("parts") or []
    kept = [
        part
        for part in parts
        if not (isinstance(part, dict) and _function_call(part).get("name") in routes)
    ]
    kept.append(content if isinstance(content, dict) else {"text": str(content)})
    return {
        **payload,
        "candidates": [
            {**candidate, "content": {**original, "parts": kept}},
            *container[1:],
        ],
    }


class WireStream:
    def __init__(self, protocol: str, routes, auth, request):
        self.protocol, self.routes, self.auth, self.request = (
            protocol,
            routes,
            auth,
            request,
        )
        self.calls: dict[int, dict[str, Any]] = {}
        self.hidden: set[int] = set()
        self.block_index = 0
        self.closed = set()
        self.finished = False
        self.client_tools = False

    def matches(self, event: dict[str, Any]) -> bool:
        return (
            self.protocol == "chat"
            and "choices" in event
            or self.protocol == "gemini"
            and "candidates" in event
            or self.protocol == "messages"
            and str(event.get("type", "")).startswith(("content_block_", "message_"))
        )

    async def feed(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        if self.finished or event.get("error"):
            self.finished = True
            return [event]
        if self.protocol == "chat":
            return await self._chat(event)
        if self.protocol == "messages":
            return await self._messages(event)
        return await self._gemini(event)

    async def _finish(self, protocol: str) -> object:
        from .routing import _release_request_concurrency_slots

        self.finished = True
        _release_request_concurrency_slots(self.request)
        return _result_content(
            await generation_tools.invoke(
                list(self.calls.values()), self.routes, self.auth, self.request
            ),
            protocol,
        )

    async def _chat(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        choices = event.get("choices") or []
        if not choices:
            return [event]
        choice = choices[0]
        delta = choice.get("delta") or {}
        exposed = []
        for tool_call in delta.get("tool_calls") or []:
            index = tool_call.get("index", 0)
            function = tool_call.get("function") or {}
            if function.get("name") in self.routes:
                self.hidden.add(index)
                self.calls.setdefault(
                    index,
                    {
                        "id": tool_call.get("id"),
                        "name": function["name"],
                        "arguments": "",
                    },
                )
            if index in self.hidden:
                self.calls[index]["arguments"] += function.get("arguments") or ""
            else:
                self.client_tools = True
                exposed.append(
                    {**tool_call, "index": index - sum(i < index for i in self.hidden)}
                )
        if not self.hidden:
            return [event]
        delta = {**delta, "tool_calls": exposed or None}
        finish = choice.get("finish_reason")
        if finish == "tool_calls":
            result = await self._finish("chat")
            message = {**delta, "content": (delta.get("content") or "") + result}
            return [
                {
                    **event,
                    "usage": None,
                    "choices": [{**choice, "delta": message, "finish_reason": None}],
                },
                {
                    **event,
                    "choices": [
                        {
                            **choice,
                            "delta": {},
                            "finish_reason": "tool_calls"
                            if self.client_tools
                            else "stop",
                        }
                    ],
                },
            ]
        if not finish and not any(delta.values()):
            return []
        return [{**event, "choices": [{**choice, "delta": delta}]}]

    async def _messages(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        kind = event.get("type")
        if kind == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                index = event["index"]
                if block.get("name") in self.routes:
                    self.hidden.add(index)
                    self.calls[index] = {
                        "id": block.get("id"),
                        "name": block["name"],
                        "arguments": json.dumps(block["input"])
                        if block.get("input")
                        else "",
                    }
                else:
                    self.client_tools = True
        index = event.get("index")
        if isinstance(index, int):
            if index in self.hidden:
                if kind == "content_block_stop":
                    self.closed.add(index)
                if kind == "content_block_delta":
                    self.calls[index]["arguments"] += (event.get("delta") or {}).get(
                        "partial_json", ""
                    )
                return []
            visible = index - sum(i < index for i in self.hidden)
            self.block_index = max(self.block_index, visible + 1)
            return [event if visible == index else {**event, "index": visible}]
        if (
            kind == "message_delta"
            and self.hidden
            and self.closed == self.hidden
            and (event.get("delta") or {}).get("stop_reason") == "tool_use"
        ):
            result = await self._finish("messages")
            index = self.block_index
            if isinstance(result, dict):
                emitted = [
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": result,
                    }
                ]
            else:
                emitted = [
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {"type": "text", "text": ""},
                    },
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "text_delta", "text": result},
                    },
                ]
            emitted.extend(
                [
                    {"type": "content_block_stop", "index": index},
                    {
                        **event,
                        "delta": {
                            **event["delta"],
                            "stop_reason": "tool_use"
                            if self.client_tools
                            else "end_turn",
                        },
                    },
                ]
            )
            return emitted
        return [event]

    async def _gemini(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        candidates = event.get("candidates") or []
        if not candidates:
            return [event]
        candidate = candidates[0]
        content = candidate.get("content") or {}
        parts = content.get("parts") or []
        kept = []
        for part in parts:
            call = _function_call(part) if isinstance(part, dict) else {}
            if call.get("name") in self.routes:
                self.calls[len(self.calls)] = call
            else:
                kept.append(part)
        if not self.calls:
            return [event]
        result = (
            await self._finish("gemini")
            if (candidate.get("finishReason") or candidate.get("finish_reason"))
            == "STOP"
            else None
        )
        if result is not None:
            kept.append(result if isinstance(result, dict) else {"text": str(result)})
        return [
            {
                **event,
                "candidates": [
                    {**candidate, "content": {**content, "parts": kept}},
                    *candidates[1:],
                ],
            }
        ]
