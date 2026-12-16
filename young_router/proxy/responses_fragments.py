"""Keep an echoed reasoning summary from breaking a Codex answer into bubbles."""

from __future__ import annotations

from bisect import bisect_left, insort
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from . import trace
from .base import _JSONStreamEvent

_ITEM_ADDED = "response.output_item.added"
_ITEM_DONE = "response.output_item.done"
_TEXT_DELTA = "response.output_text.delta"
_TEXT_DONE = "response.output_text.done"
_PART_ADDED = "response.content_part.added"
_PART_DONE = "response.content_part.done"
_MESSAGE_CLOSE = (_TEXT_DONE, _PART_DONE, _ITEM_DONE)
_REASONING_FIELDS = {"id", "type", "status", "summary", "content"}
# Only a short candidate fragment needs to wait for its proof. The first
# message and ordinary output deltas go straight through.
_LOOKAHEAD_FRAMES = 32


def _identity(event: dict) -> tuple[int, str] | None:
    item = event.get("item")
    item_id = item.get("id") if isinstance(item, dict) else event.get("item_id")
    index = event.get("output_index")
    if isinstance(index, int) and isinstance(item_id, str) and item_id:
        return index, item_id
    return None


def _only_fields(value: dict, fields: set[str]) -> bool:
    return all(key in fields or field is None or field == [] for key, field in value.items())


def _part_text(part: Any, kind: str) -> str | None:
    if (
        isinstance(part, dict) and part.get("type") == kind
        and _only_fields(part, {"type", "text"}) and isinstance(part.get("text"), str)
    ):
        return part["text"]
    return None


def _one_part_text(parts: Any, kind: str) -> str | None:
    return _part_text(parts[0], kind) if isinstance(parts, list) and len(parts) == 1 else None


def _fold_whitespace(text: str) -> str:
    return " ".join(text.split())


def _summary_is_echo(text: str, summary: str, *, partial: bool = False) -> bool:
    # The relay can put the same summary into one item more than once. A
    # delta may stop inside a copy, but a finished echo contains whole copies.
    unit = summary + " "
    copies, tail = divmod(len(text), len(unit))
    return (partial or tail == len(summary)) and text == unit * copies + unit[:tail]


def _reasoning_text(item: Any) -> tuple[str, str | None] | None:
    if (
        not isinstance(item, dict) or item.get("type") != "reasoning"
        or item.get("status") not in (None, "completed") or not _only_fields(item, _REASONING_FIELDS)
    ):
        return None  # An opaque signature is real replay state.
    text = _one_part_text(item.get("summary"), "summary_text")
    content = item.get("content")
    raw = _one_part_text(content, "reasoning_text")
    if text and text.strip() and (not content or raw is not None):
        return text, raw
    return None


def _reasoning_frame_matches(frame: dict, expected: tuple[str, str | None], deltas: list[str]) -> bool:
    kind = frame.get("type")
    summary, raw = expected
    words = _fold_whitespace(summary)
    if kind == _ITEM_DONE:
        candidate = _reasoning_text(frame.get("item"))
        if candidate is None:
            return False
        candidate_summary, candidate_raw = candidate
        streamed_summary = _fold_whitespace(deltas[0])
        # Delivery copies a summary-only item into content for replay. That
        # mirror can move with its summary; distinct raw thinking must match.
        return (
            _summary_is_echo(_fold_whitespace(candidate_summary), words)
            and (candidate_raw == raw or (raw == summary and candidate_raw == candidate_summary))
            and (not streamed_summary or _summary_is_echo(streamed_summary, words))
            and deltas[1] in ("", candidate_raw)
        )
    if not isinstance(kind, str):
        return False
    is_summary = kind.startswith("response.reasoning_summary_")
    channel = 0 if is_summary else 1
    text = words if is_summary else raw
    # The copied summary may arrive as raw content_part frames too. Distinct
    # raw thoughts remain byte-exact, even when only their indentation differs.
    summary_channel = is_summary or raw == summary
    if frame.get("summary_index" if is_summary else "content_index", 0) != 0:
        return False
    if kind in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
        delta = frame.get("delta")
        if not isinstance(delta, str) or text is None:
            return False
        deltas[channel] += delta
        if summary_channel:
            return _summary_is_echo(_fold_whitespace(deltas[channel]), words, partial=True)
        return text.startswith(deltas[channel])
    if kind in {"response.reasoning_summary_text.done", "response.reasoning_text.done"}:
        mirror = frame.get("text")
        # The relay closed a streamed summary with text="", then supplied
        # its actual text in output_item.done. The empty mirror cannot veto
        # the completed item, but any nonempty streamed text still must agree.
        if not isinstance(mirror, str):
            return False
        if summary_channel:
            return (is_summary and mirror == "") or _summary_is_echo(_fold_whitespace(mirror), words)
        return mirror == raw
    if kind in {_PART_ADDED, _PART_DONE, "response.reasoning_summary_part.added", "response.reasoning_summary_part.done"}:
        part = _part_text(frame.get("part"), "summary_text" if is_summary else "reasoning_text")
        if part is None:
            return False
        if kind.endswith(".added"):
            return not (_fold_whitespace(part) if is_summary else part)
        return _summary_is_echo(_fold_whitespace(part), words) if summary_channel else part == raw
    return False


def _plain_message(item: Any) -> bool:
    return (
        isinstance(item, dict) and item.get("type") == "message" and item.get("role") == "assistant"
        and _only_fields(item, {"id", "type", "role", "status", "content"})
    )


def _closed_text(frames: list[dict]) -> str | None:
    if tuple(f["type"] for f in frames) != _MESSAGE_CLOSE:
        return None
    done = frames[-1].get("item")
    if not _plain_message(done) or done.get("status") != "completed":
        return None
    text = _one_part_text(done.get("content"), "output_text")
    if text and frames[0].get("text") == text and _part_text(frames[1].get("part"), "output_text") == text:
        return text
    return None


def _period_only(item: Any) -> bool:
    # A signature is replay state, even if its public summary is just a dot.
    text = _reasoning_text(item)
    return bool(text and text[0].strip() == "." and (text[1] is None or text[1].strip() == "."))


class _Rejoiner:
    """Recognize `reasoning, text, same reasoning words, more text` on the wire.

    A relay closed one assistant item and repeated the same thinking summary
    before nearly every short text delta in a single Codex response. Keep the
    first assistant item open at that boundary. Close it before anything that
    isn't the observed echo and a plain continuation. That preserves genuine
    thinking, client phases, annotated text, and the order and IDs of tools.
    """

    def __init__(self, *, join_messages: bool = True) -> None:
        self.join_messages = join_messages
        self.provisional: list[dict] = []
        self.provisional_deltas = ["", ""]
        self.reason: tuple[tuple[int, str], tuple[str, str | None]] | None = None
        self.anchor: tuple[int, str] | None = None
        self.tail: list[dict] = []
        self.parts: list[str] = []
        self.echo: list[dict] = []
        self.echo_deltas = ["", ""]
        self.fragment: list[dict] = []
        self.removed_indices: list[int] = []
        self.aliases: dict[str, str | None] = {}
        self.joined_messages: dict[str, dict] = {}

    def _deliver(self, frame: dict) -> dict:
        index = frame.get("output_index")
        if isinstance(index, int) and (shift := bisect_left(self.removed_indices, index)):
            frame = _JSONStreamEvent({**frame, "output_index": index - shift})
        response = frame.get("response")
        output = response.get("output") if isinstance(response, dict) else None
        if not self.aliases or not isinstance(output, list):
            return frame
        rebuilt = []
        emitted = set()
        for item in output:
            item_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(item_id, str):
                rebuilt.append(item)
                continue
            anchor_id = self.aliases.get(item_id, item_id)
            if anchor_id in self.joined_messages:
                if anchor_id not in emitted:
                    rebuilt.append(self.joined_messages[anchor_id])
                    emitted.add(anchor_id)
            elif anchor_id is not None:
                rebuilt.append(item)
        if rebuilt == output:
            return frame
        return _JSONStreamEvent({**frame, "response": {**response, "output": rebuilt}})

    def _commit(self, frame: dict) -> dict:
        if self.join_messages and frame.get("type") == _ITEM_DONE:
            identity = _identity(frame)
            reason = _reasoning_text(frame.get("item"))
            self.reason = (identity, reason) if identity and reason else None
        return self._deliver(frame)

    def _close_frame(self, frame: dict, text: str) -> dict:
        index, item_id = self.anchor
        if frame["type"] == _ITEM_DONE:
            item = frame["item"]
            joined = {**item, "id": item_id, "content": [{**item["content"][0], "text": text}]}
            self.joined_messages[item_id] = joined
            return _JSONStreamEvent({**frame, "output_index": index, "item": joined})
        fields = {"output_index": index, "item_id": item_id}
        if frame["type"] == _TEXT_DONE:
            fields["text"] = text
        else:
            fields["part"] = {**frame["part"], "text": text}
        return _JSONStreamEvent({**frame, **fields})

    def flush(self) -> list[dict]:
        tail = self.tail
        if len(self.parts) > 1:
            text = "".join(self.parts)
            tail = [self._close_frame(frame, text) for frame in tail]
        frames = [self._commit(frame) for frame in (*tail, *self.echo, *self.fragment, *self.provisional)]
        self.provisional = []
        self.anchor = None
        self.tail = []
        self.parts = []
        self.echo = []
        self.echo_deltas = ["", ""]
        self.fragment = []
        return frames

    def _try_join(self) -> list[dict]:
        fragment = self.fragment
        tail = fragment[-len(_MESSAGE_CLOSE):]
        text = _closed_text(tail)
        deltas = fragment[2:-len(_MESSAGE_CLOSE)]
        if (
            not text or fragment[1]["type"] != _PART_ADDED
            or _part_text(fragment[1].get("part"), "output_text") != ""
            or not all(f["type"] == _TEXT_DELTA and isinstance(f.get("delta"), str) for f in deltas)
            or (deltas and "".join(f["delta"] for f in deltas) != text)
        ):
            return self.flush()
        if not deltas:
            # A standalone period was held as a possible raw-tool prefix and
            # never streamed. Its text, part and item closes all still agree.
            # Send that proven suffix once under the anchor; Codex otherwise
            # saves the period alone as the turn's last assistant message.
            opening = fragment[1]
            deltas = [{**{k: v for k, v in opening.items() if k != "part"}, "type": _TEXT_DELTA, "delta": text}]
        index, item_id = self.anchor
        echo_index, echo_id = _identity(self.echo[0])
        fragment_index, fragment_id = _identity(fragment[0])
        insort(self.removed_indices, echo_index)
        insort(self.removed_indices, fragment_index)
        self.aliases.update({echo_id: None, fragment_id: item_id})
        self.parts.append(text)
        self.tail = tail
        self.echo = []
        self.echo_deltas = ["", ""]
        self.fragment = []
        return [
            self._deliver(_JSONStreamEvent({**frame, "item_id": item_id, "output_index": index}))
            for frame in deltas
        ]

    def feed(self, frame: Any) -> list[Any]:
        if frame is None:
            return []
        if not isinstance(frame, dict):
            return [*self.flush(), frame]
        kind = frame.get("type")
        if kind == "response.metadata" and frame.get("sequence_number") is None:
            return [frame]  # Local heartbeats do not end the pending item.
        identity = _identity(frame)
        item = frame.get("item")
        # Pi creates a thinking block on added and saves the entire done item
        # for replay. Hold only a possible unsigned placeholder, releasing it
        # on the very first other character (including .5, ... and .git).
        if self.provisional:
            if identity == _identity(self.provisional[0]) and len(self.provisional) < _LOOKAHEAD_FRAMES:
                self.provisional.append(frame)
                if kind == _ITEM_DONE:
                    if _period_only(item):
                        index, item_id = identity
                        insort(self.removed_indices, index)
                        self.aliases[item_id] = None
                        self.provisional = []
                        return []
                elif _reasoning_frame_matches(frame, (".", "."), self.provisional_deltas):
                    return []
                return self.flush()
            return [*self.flush(), *self.feed(frame)]
        if self.fragment:
            if (
                identity == _identity(self.fragment[0]) and len(self.fragment) < _LOOKAHEAD_FRAMES
                and kind in (_PART_ADDED, _TEXT_DELTA, *_MESSAGE_CLOSE)
                and frame.get("content_index", 0) == 0 and not frame.get("logprobs")
            ):
                self.fragment.append(frame)
                return self._try_join() if kind == _ITEM_DONE else []
        elif self.echo:
            if self.echo[-1]["type"] == _ITEM_DONE:
                if (
                    kind == _ITEM_ADDED and identity and identity[0] == self.echo[-1]["output_index"] + 1
                    and identity[1] not in (self.anchor[1], self.echo[0]["item"]["id"])
                    and identity[1] not in self.aliases
                    and _plain_message(item) and item.get("content") in (None, [])
                ):
                    self.fragment.append(frame)
                    return []
            elif identity == _identity(self.echo[0]) and len(self.echo) < _LOOKAHEAD_FRAMES:
                self.echo.append(frame)
                if _reasoning_frame_matches(frame, self.reason[1], self.echo_deltas):
                    return []
                return self.flush()
        elif self.tail:
            if len(self.tail) < len(_MESSAGE_CLOSE):
                if (
                    identity == self.anchor and kind == _MESSAGE_CLOSE[len(self.tail)]
                    and frame.get("content_index", 0) == 0
                ):
                    self.tail.append(frame)
                    if kind != _ITEM_DONE:
                        return []
                    if (text := _closed_text(self.tail)) is not None:
                        self.parts.append(text)
                        return []
                    return self.flush()
            elif (
                kind == _ITEM_ADDED and identity and identity[0] == self.tail[-1]["output_index"] + 1
                and identity[1] not in (self.anchor[1], self.reason[0][1]) and identity[1] not in self.aliases
                and isinstance(item, dict) and item.get("type") == "reasoning"
                and item.get("summary") in (None, []) and item.get("content") in (None, [])
                and _only_fields(item, _REASONING_FIELDS)
            ):
                self.echo.append(frame)
                return []
        if self.tail:
            return [*self.flush(), *self.feed(frame)]
        if (
            kind == _ITEM_ADDED and identity and isinstance(item, dict) and item.get("type") == "reasoning"
            and not item.get("summary") and not item.get("content") and _only_fields(item, _REASONING_FIELDS)
        ):
            self.provisional = [frame]
            self.provisional_deltas = ["", ""]
            return []
        if (
            self.reason and kind == _TEXT_DONE and identity and identity[0] == self.reason[0][0] + 1
            and frame.get("content_index") == 0 and not frame.get("logprobs")
        ):
            self.anchor = identity
            self.tail.append(frame)
            return []
        return [self._commit(frame)]


async def rejoin(stream: AsyncIterator[Any], request: dict, *, join_messages: bool = True) -> AsyncIterator[Any]:
    repair = _Rejoiner(join_messages=join_messages)
    try:
        async with aclosing(stream):
            async for chunk in stream:
                for frame in repair.feed(chunk):
                    yield frame
    except Exception:
        for frame in repair.flush():
            yield frame
        raise
    else:
        for frame in repair.flush():
            yield frame
    finally:
        if repair.joined_messages:
            trace._request_route_trace(
                "codex_responses_text_fragments_rejoined", request,
                joined_fragments=sum(value is not None for value in repair.aliases.values()),
            )
