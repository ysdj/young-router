from __future__ import annotations

import json
from typing import Any

from . import generation_tools


def _function_call(part: dict[str, Any]) -> dict[str, Any]:
    if part.get("type") == "tool_use":
        return part
    fn = (
        part.get("function")
        or part.get("functionCall")
        or part.get("function_call")
        or {}
    )
    return {"id": part.get("id") or fn.get("id"), "name": fn.get("name")}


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


async def complete(payload: dict[str, Any], protocol: str, routes, request):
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
    result = await _read(owned, protocol, routes, request)
    if protocol == "chat":
        choice = container[0]
        message = choice["message"]
        kept = [
            c for c in message["tool_calls"] if _function_call(c)["name"] not in routes
        ]
        calls = kept + (result.get("tool_calls") or [])
        text = "\n".join(
            s for s in (message.get("content"), result.get("content")) if s
        )
        updated = {**message, "content": text or None, "tool_calls": calls or None}
        return {
            **payload,
            "choices": [
                {
                    **choice,
                    "message": updated,
                    "finish_reason": "tool_calls" if calls else "stop",
                },
                *container[1:],
            ],
        }
    if protocol == "messages":
        kept = [
            b
            for b in container
            if b.get("type") != "tool_use" or b.get("name") not in routes
        ]
        blocks = kept + result
        return {
            **payload,
            "content": blocks,
            "stop_reason": "tool_use"
            if any(b["type"] == "tool_use" for b in blocks)
            else "end_turn",
        }
    kept = [p for p in original["parts"] if _function_call(p).get("name") not in routes]
    content = {**original, "parts": kept + result}
    return {
        **payload,
        "candidates": [{**container[0], "content": content}, *container[1:]],
    }


async def _read(calls, protocol, routes, request):
    result = await generation_tools.followup(calls, routes, request, protocol)
    if isinstance(result, str):
        if protocol == "chat":
            return {"content": result}
        return (
            [{"type": "text", "text": result}]
            if protocol == "messages"
            else [{"text": result}]
        )
    if protocol == "chat":
        return result["choices"][0]["message"]
    if protocol == "messages":
        return result["content"]
    return result["candidates"][0]["content"]["parts"]


class WireStream:
    def __init__(self, protocol: str, routes, request):
        self.protocol, self.routes, self.request = protocol, routes, request
        self.calls: dict[int, dict[str, Any]] = {}
        self.hidden: set[int] = set()
        self.block_index = 0
        self.closed = set()
        self.finished = False
        self.client_tools = 0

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

    async def _finish(self):
        self.finished = True
        return await _read(
            list(self.calls.values()), self.protocol, self.routes, self.request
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
                self.calls[index] = _function_call(tool_call)
            if index not in self.hidden:
                self.client_tools = max(self.client_tools, index + 1 - len(self.hidden))
                exposed.append(
                    {**tool_call, "index": index - sum(i < index for i in self.hidden)}
                )
        if not self.hidden:
            return [event]
        delta = {**delta, "tool_calls": exposed or None}
        finish = choice.get("finish_reason")
        if finish == "tool_calls":
            result = await self._finish()
            calls = [
                {**call, "index": i}
                for i, call in enumerate(
                    result.get("tool_calls") or [], self.client_tools
                )
            ]
            self.client_tools += len(calls)
            message = {
                **delta,
                "content": (delta.get("content") or "") + (result.get("content") or ""),
                "tool_calls": exposed + calls or None,
            }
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
                    self.calls[index] = block
                else:
                    self.client_tools += 1
        index = event.get("index")
        if isinstance(index, int):
            if index in self.hidden:
                if kind == "content_block_stop":
                    self.closed.add(index)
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
            result = await self._finish()
            emitted = []
            for index, block in enumerate(result, self.block_index):
                start = dict(block)
                if block["type"] == "tool_use":
                    self.client_tools += 1
                    start["input"] = {}
                    delta = {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(block["input"]),
                    }
                elif block["type"] == "text":
                    start["text"] = ""
                    delta = {"type": "text_delta", "text": block["text"]}
                else:
                    delta = None
                emitted.append(
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": start,
                    }
                )
                if delta:
                    emitted.append(
                        {"type": "content_block_delta", "index": index, "delta": delta}
                    )
                emitted.append({"type": "content_block_stop", "index": index})
            reason = "tool_use" if self.client_tools else "end_turn"
            emitted.append(
                {**event, "delta": {**event["delta"], "stop_reason": reason}}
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
            await self._finish()
            if (candidate.get("finishReason") or candidate.get("finish_reason"))
            == "STOP"
            else None
        )
        if result is not None:
            kept.extend(result)
        return [
            {
                **event,
                "candidates": [
                    {**candidate, "content": {**content, "parts": kept}},
                    *candidates[1:],
                ],
            }
        ]
