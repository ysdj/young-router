"""Keep tool-prefacing assistant text from folding live Codex Desktop activity."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from .base import _JSONStreamEvent
from .tool_history import _CALL_TYPES

_ITEM_ADDED = "response.output_item.added"
_ITEM_DONE = "response.output_item.done"
_COMPLETED = "response.completed"


def _message_id(item: Any) -> str | None:
    if (
        isinstance(item, dict) and item.get("type") == "message"
        and item.get("role") == "assistant"
        and isinstance(item.get("id"), str)
    ):
        return item["id"]
    return None


def _provisional_message_id(item: Any) -> str | None:
    # An upstream can label text that precedes a client call as the answer
    # (live 2026-12-11: hanbao's native deepseek Responses stream), so a
    # labelled message stays provisional until its place in the output is known.
    if _message_id(item) is not None and item.get("phase") in (None, "final_answer"):
        return item["id"]
    return None


def _is_client_call(item: Any) -> bool:
    if not isinstance(item, dict) or not item.get("call_id"):
        return False
    kind = item.get("type")
    return kind in _CALL_TYPES or (kind == "tool_search_call" and item.get("execution") == "client")


def _closing_phase(close: dict, last_call_index: int, following: Any = None) -> str | None:
    if (
        isinstance(following, dict) and following.get("type") == _COMPLETED
        and isinstance(response := following.get("response"), dict)
    ):
        output = response.get("output")
        if isinstance(output, list):
            for index, item in enumerate(output):
                if isinstance(item, dict) and item.get("id") == close["item"]["id"]:
                    # A client call after the message proves it prefaced work,
                    # whatever phase the upstream stamped on both of them.
                    if any(_is_client_call(later) for later in output[index + 1:]):
                        return "commentary"
                    # The terminal can already classify an item (e.g. after
                    # max_messages), or be the first frame to list the call.
                    if item.get("phase") is not None:
                        return item["phase"]
                    break
    if isinstance(index := close.get("output_index"), int) and index < last_call_index:
        return "commentary"
    return None


async def keep_activity_open(stream: AsyncIterator[Any]) -> AsyncIterator[Any]:
    # Desktop assumes a phase-less message is the final answer as soon as it
    # sees text, and folds a message labelled ``final_answer`` the same way.
    # Stream it as commentary until Codex receives output_item.done, which
    # replaces the provisional phase on the same message ID. Only the closing
    # frame needs lookahead: a following client call proves progress, a plain
    # answer closes with its original phase. Never delay text deltas.
    provisional_items: set[str] = set()
    inferred_phases: dict[str, str] = {}
    last_call_index = -1
    close: dict | None = None

    def finish(frame: dict, phase: str | None) -> dict:
        if phase is None:
            return frame
        item = frame["item"]
        if phase != item.get("phase"):
            inferred_phases[item["id"]] = phase
        return _JSONStreamEvent({**frame, "item": {**item, "phase": phase}})

    try:
        async with aclosing(stream):
            async for frame in stream:
                kind = frame.get("type") if isinstance(frame, dict) else None
                item = frame.get("item") if kind in (_ITEM_ADDED, _ITEM_DONE) else None
                # A call can open before the text item closes. Use output
                # order, and leave the original event order on the wire.
                if _is_client_call(item) and isinstance(index := frame.get("output_index"), int):
                    last_call_index = max(last_call_index, index)
                if close is not None:
                    finished, close = close, None
                    yield finish(finished, _closing_phase(finished, last_call_index, frame))

                if kind == _ITEM_ADDED and (item_id := _provisional_message_id(item)) is not None:
                    provisional_items.add(item_id)
                    frame = _JSONStreamEvent({**frame, "item": {**item, "phase": "commentary"}})
                elif kind == _ITEM_DONE and isinstance(item, dict) and item.get("id") in provisional_items:
                    provisional_items.remove(item["id"])
                    phase = _closing_phase(frame, last_call_index)
                    if phase is None:
                        close = frame
                        continue
                    frame = finish(frame, phase)

                if kind == _COMPLETED and inferred_phases and isinstance(response := frame.get("response"), dict):
                    output = response.get("output")
                    if isinstance(output, list):
                        patched = []
                        for item in output:
                            phase = inferred_phases.get(_message_id(item))
                            patched.append({**item, "phase": phase} if phase is not None else item)
                        if patched != output:
                            frame = _JSONStreamEvent({**frame, "response": {**response, "output": patched}})
                yield frame
    except Exception:
        if close is not None:
            yield close
        raise
    if close is not None:
        yield close
