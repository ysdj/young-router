"""Keep tool-prefacing assistant text from folding live Codex Desktop activity."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from .base import _JSONStreamEvent
from .responses_output import _text_has_visible_content
from .tool_history import _CALL_TYPES

_ITEM_ADDED = "response.output_item.added"
_ITEM_DONE = "response.output_item.done"
_COMPLETED = "response.completed"
_EMPTY_MESSAGE_TERMINALS = {
    "response.completed",
    "response.incomplete",
    "response.failed",
}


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


def _empty_assistant_message(item: Any) -> bool:
    if _message_id(item) is None:
        return False
    # A relay's whitespace placeholder can also carry its own
    # ``"synthetic": true`` marker.  It is still an empty assistant message
    # whose frames only make Codex draw a blank activity row.
    if any(
        key not in {"id", "type", "role", "status", "phase", "content"}
        and not (key == "synthetic" and value is True)
        and value not in (None, "", [], {})
        for key, value in item.items()
    ):
        return False
    content = item.get("content")
    if content is None:
        return True
    if isinstance(content, str):
        return not _text_has_visible_content(content)
    if not isinstance(content, list):
        return False
    for part in content:
        if not isinstance(part, dict):
            return False
        kind = part.get("type")
        if kind == "refusal":
            field = "refusal"
        elif kind == "output_text":
            field = "text"
        else:
            return False
        if set(part) - {"type", field, "annotations", "logprobs"}:
            return False
        text = part.get(field)
        if text is not None and (not isinstance(text, str) or _text_has_visible_content(text)):
            return False
        if part.get("annotations") or part.get("logprobs"):
            return False
    return True


def _frame_item_id(frame: Any) -> str | None:
    if not isinstance(frame, dict):
        return None
    if frame.get("type") in (_ITEM_ADDED, _ITEM_DONE):
        return _message_id(frame.get("item"))
    item_id = frame.get("item_id")
    return item_id if isinstance(item_id, str) else None


def _frame_any_item_id(frame: Any) -> str | None:
    """The id of the item this frame belongs to, whatever its type."""

    if not isinstance(frame, dict):
        return None
    if frame.get("type") in (_ITEM_ADDED, _ITEM_DONE):
        item = frame.get("item")
        item_id = item.get("id") if isinstance(item, dict) else None
        return item_id if isinstance(item_id, str) and item_id else None
    item_id = frame.get("item_id")
    return item_id if isinstance(item_id, str) and item_id else None


def _frame_has_visible_text(frame: dict) -> bool:
    kind = frame.get("type")
    if kind in {"response.output_text.delta", "response.refusal.delta"}:
        return _text_has_visible_content(frame.get("delta"))
    if kind == "response.output_text.done":
        return _text_has_visible_content(frame.get("text"))
    if kind == "response.refusal.done":
        return _text_has_visible_content(frame.get("refusal"))
    if kind in {"response.content_part.added", "response.content_part.done"}:
        part = frame.get("part")
        if isinstance(part, dict):
            if part.get("type") == "output_text":
                return _text_has_visible_content(part.get("text"))
            if part.get("type") == "refusal":
                return _text_has_visible_content(part.get("refusal"))
    return False


def _output_text_mirror(output: list[Any]) -> str:
    parts: list[str] = []
    for item in output:
        if _message_id(item) is None:
            continue
        content = item.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(
                part["text"] for part in content
                if isinstance(part, dict) and part.get("type") == "output_text"
                and isinstance(part.get("text"), str)
            )
    return "".join(parts)


class _EmptyMessageStream:
    """Hold empty assistant items until text arrives or the item closes."""

    def __init__(self) -> None:
        self.pending: list[Any] = []
        self.candidates: dict[str, int | None] = {}
        self.removed_indices: set[int] = set()
        self.removed_ids: set[str] = set()
        self.output_indices: dict[int, int] = {}
        #: Every item id seen at an output index, whatever its type.  An
        #: upstream bridge reuses the index of the empty message it opened for
        #: the next item, and that next item is not always a message.
        self.index_owners: dict[int, set[str]] = {}
        #: A whitespace-only text frame can arrive without an output item
        #: opener. Hold it until the item proves it has visible text; otherwise
        #: Codex creates a synthetic assistant message containing one space,
        #: which renders as a large blank activity row.
        self.text_pending: dict[str, list[Any]] = {}
        self.text_visible_ids: set[str] = set()

    def _deliver_pending_text(self, item_id: str) -> list[Any]:
        frames = self.text_pending.pop(item_id, [])
        delivered: list[Any] = []
        for frame in frames:
            output = self._deliver(frame)
            if output is not None:
                delivered.append(output)
        return delivered

    def _discard_pending_text(self) -> None:
        self.text_pending.clear()

    def _text_frame_value(self, frame: dict) -> str | None:
        kind = frame.get("type")
        if kind == "response.output_text.delta":
            value = frame.get("delta")
        elif kind == "response.output_text.done":
            value = frame.get("text")
        else:
            return None
        return value if isinstance(value, str) else None


    def _kept_owner(self, output_index: int) -> bool:
        return any(
            owner not in self.removed_ids
            for owner in self.index_owners.get(output_index, ())
        )

    def _remove(self, item_id: str, output_index: Any) -> None:
        self.removed_ids.add(item_id)
        if isinstance(output_index, int) and not isinstance(output_index, bool):
            self.removed_indices.add(output_index)

    def _terminal_frame(self, frame: dict) -> dict:
        response = frame.get("response")
        output = response.get("output") if isinstance(response, dict) else None
        if not isinstance(response, dict) or not isinstance(output, list):
            return frame
        kept = [
            item for item in output
            if _message_id(item) not in self.removed_ids and not _empty_assistant_message(item)
        ]
        # Only rebuild a mirror of the output list. A relay can carry real
        # answer text separately when it never included that text in the list.
        text = mirror = response.get("output_text")
        if isinstance(mirror, str):
            if not _text_has_visible_content(mirror):
                text = ""
            elif kept != output and mirror == _output_text_mirror(output):
                text = _output_text_mirror(kept)
        if kept == output and text == mirror:
            return frame
        updated = {**response, "output": kept}
        if text != mirror:
            updated["output_text"] = text
        return _JSONStreamEvent({**frame, "response": updated})

    def _deliver(self, frame: Any) -> Any | None:
        if not isinstance(frame, dict):
            return frame
        item_id = _frame_item_id(frame)
        if item_id in self.removed_ids:
            return None
        output_index = frame.get("output_index")
        if isinstance(output_index, int) and not isinstance(output_index, bool):
            # The removed item's own frames are already gone by id.  An index
            # only identifies frames that name no *message*, and only while no
            # other item has taken it: an upstream chat-to-Responses bridge may
            # open an empty padding message at an index and then put the real
            # item at the same index (tken, live 2026-12-14).  The real item is
            # not always a message -- a ``function_call`` for a bridged custom
            # tool carries no message id, so its ``output_item.added`` and
            # ``output_item.done`` were dropped with the padding, and the
            # client received argument deltas and ``response.completed`` with
            # no item at all: a finished turn with nothing in it.
            if (
                item_id is None
                and output_index in self.removed_indices
                and not self._kept_owner(output_index)
            ):
                return None
            compacted_index = self.output_indices.get(output_index)
            if compacted_index is None:
                compacted_index = len(self.output_indices)
                self.output_indices[output_index] = compacted_index
            if compacted_index != output_index:
                return _JSONStreamEvent(
                    {**frame, "output_index": compacted_index}
                )
        if frame.get("type") in _EMPTY_MESSAGE_TERMINALS:
            return self._terminal_frame(frame)
        return frame

    def _drain(self) -> list[Any]:
        pending, self.pending = self.pending, []
        self.candidates.clear()
        delivered = []
        for frame in pending:
            output = self._deliver(frame)
            if output is not None:
                delivered.append(output)
        return delivered

    def feed(self, frame: Any) -> list[Any]:
        if not isinstance(frame, dict):
            if self.pending:
                self.pending.append(frame)
                return []
            return [frame]

        kind = frame.get("type")
        if kind == "response.metadata" and frame.get("sequence_number") is None:
            return [frame]
        owner = _frame_any_item_id(frame)
        owner_index = frame.get("output_index")
        if (
            owner is not None
            and isinstance(owner_index, int)
            and not isinstance(owner_index, bool)
        ):
            self.index_owners.setdefault(owner_index, set()).add(owner)

        text_value = self._text_frame_value(frame)
        text_item_id = frame.get("item_id")
        if text_value is not None:
            if not isinstance(text_item_id, str) or not text_item_id:
                # A whitespace-only text event without an item owner cannot
                # become a real answer. Letting it through makes Codex invent
                # ``msg_synthetic_space_*`` activity rows.
                if not _text_has_visible_content(text_value):
                    return []
            elif not (
                self.pending and text_item_id in self.candidates
            ) and text_item_id not in self.removed_ids:
                if text_item_id in self.text_visible_ids:
                    pass
                elif _text_has_visible_content(text_value):
                    self.text_visible_ids.add(text_item_id)
                    return [
                        output
                        for output in (
                            *self._deliver_pending_text(text_item_id),
                            self._deliver(frame),
                        )
                        if output is not None
                    ]
                else:
                    self.text_pending.setdefault(text_item_id, []).append(frame)
                    return []
        if not self.pending:
            if kind == _ITEM_DONE and (item_id := _message_id(frame.get("item"))) is not None:
                if _empty_assistant_message(frame.get("item")):
                    self.text_pending.pop(item_id, None)
                    self.text_visible_ids.discard(item_id)
                    self._remove(item_id, frame.get("output_index"))
                    return []
            if kind == _ITEM_ADDED and (item_id := _message_id(frame.get("item"))) is not None:
                if _empty_assistant_message(frame["item"]):
                    index = frame.get("output_index")
                    self.pending = [frame]
                    self.candidates[item_id] = index if isinstance(index, int) else None
                    return []
            output = self._deliver(frame)
            return [output] if output is not None else []

        self.pending.append(frame)
        if kind == _ITEM_ADDED and (item_id := _message_id(frame.get("item"))) is not None:
            if _empty_assistant_message(frame["item"]):
                index = frame.get("output_index")
                self.candidates[item_id] = index if isinstance(index, int) else None

        # A call may open before the preceding message's first text delta.
        # Only a close or the terminal snapshot can prove that item empty.
        if kind in _EMPTY_MESSAGE_TERMINALS:
            self._discard_pending_text()
            response = frame.get("response")
            output = response.get("output") if isinstance(response, dict) else None
            visible = {
                _message_id(item) for item in output if not _empty_assistant_message(item)
            } if isinstance(output, list) else set()
            for item_id, output_index in self.candidates.items():
                if item_id not in visible:
                    self._remove(item_id, output_index)
            return self._drain()

        item_id = _frame_item_id(frame)
        if item_id in self.candidates:
            output_index = self.candidates[item_id]
            if kind == _ITEM_DONE:
                if _empty_assistant_message(frame.get("item")):
                    self._remove(item_id, output_index)
                    self.text_pending.pop(item_id, None)
                    self.text_visible_ids.discard(item_id)
                self.candidates.pop(item_id, None)
            elif _frame_has_visible_text(frame):
                self.candidates.pop(item_id, None)
        if not self.candidates:
            return self._drain()
        return []

    def finish(self) -> list[Any]:
        self._discard_pending_text()
        for item_id, output_index in self.candidates.items():
            self._remove(item_id, output_index)
        return self._drain() if self.pending else []


async def drop_empty_activity_messages(stream: AsyncIterator[Any]) -> AsyncIterator[Any]:
    messages = _EmptyMessageStream()
    try:
        async with aclosing(stream):
            async for frame in stream:
                for delivered in messages.feed(frame):
                    yield delivered
    except Exception:
        for frame in messages.finish():
            yield frame
        raise
    else:
        for frame in messages.finish():
            yield frame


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
