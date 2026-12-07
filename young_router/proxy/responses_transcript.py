"""Keep a relay's simulated tool transcript out of Codex assistant text."""

from __future__ import annotations

import re
from bisect import bisect_left, insort
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from .base import _JSONStreamEvent

_TOOL_PREFIX = "[Tool result for "
_TOOL_LABEL = re.compile(r"\[Tool result for [A-Za-z0-9_.:-]{1,128}\]:")
_TOOL_LABEL_PREFIX = re.compile(r"[A-Za-z0-9_.:-]{0,128}\]?")
_ASSISTANT_LABEL = "[Assistant]:"
_FENCE = re.compile(r"(`{3,}|~{3,})([^\r\n]*)")


class _TranscriptText:
    """Scan at line starts; carry an open result across assistant items."""

    def __init__(self) -> None:
        self.results = 0
        self.in_result = False
        self.after_label = False
        self.at_start = True
        self.pending = ""
        self.fence = ""

    def _body(self, line: str) -> str:
        if line:
            self.at_start = line.endswith("\n")
        return "" if self.in_result else line

    def _line(self, piece: str, *, final: bool = False) -> str:
        if self.after_label:
            piece = piece.lstrip(" \t\r")
            if not piece:
                return ""
            self.after_label = False
            if piece == "\n":
                return ""
            self.at_start = False
        if not self.at_start:
            return self._body(piece)
        line, self.pending = self.pending + piece, ""
        probe = line.lstrip(" ")
        if len(line) - len(probe) > 3:
            return self._body(line)  # Markdown indented code.
        if not self.in_result and (probe.startswith(("```", "~~~")) or probe in ("`", "``", "~", "~~")):
            # Fence headers cross deltas too. Only hold a possible header, not
            # a whole code block or an ordinary prose line.
            if not final and not line.endswith("\n") and len(line) <= 256:
                self.pending = line
                return ""
            if match := _FENCE.match(probe):
                fence, info = match.groups()
                if self.fence:
                    if fence[0] == self.fence[0] and len(fence) >= len(self.fence) and not info.strip():
                        self.fence = ""
                elif fence[0] != "`" or "`" not in info:
                    self.fence = fence
            return self._body(line)
        if self.fence:
            return self._body(line)
        if _TOOL_LABEL.match(probe):
            self.results += 1
            self.in_result = True
            return self._body(line)
        if self.results and probe.startswith(_ASSISTANT_LABEL):
            self.in_result = False
            self.after_label = True
            return self._line(probe[len(_ASSISTANT_LABEL):], final=final)
        if not final and not line.endswith("\n") and (
            _TOOL_PREFIX.startswith(probe)
            or (probe.startswith(_TOOL_PREFIX) and _TOOL_LABEL_PREFIX.fullmatch(probe[len(_TOOL_PREFIX):]))
            or (self.results and _ASSISTANT_LABEL.startswith(probe))
        ):
            self.pending = line
            return ""
        return self._body(line)

    def consume(self, text: str) -> str:
        lines = text.split("\n")
        prefix = "".join(self._line(line + "\n") for line in lines[:-1])
        return prefix + self._line(lines[-1])

    def finish_part(self) -> str:
        # A relay can split `[Assistant]:` across two output items with a
        # reasoning item in between. Never expose the prefix as plaintext.
        suffix = self._line("", final=True) if self.pending and not self.in_result else ""
        self.at_start = True
        return suffix

    def tool_boundary(self) -> None:
        # A genuine call opens its own protocol item. It can neither be
        # swallowed by a pseudo result nor give that result a call ID.
        self.in_result = False
        self.after_label = False
        self.at_start = True
        self.pending = ""
        self.fence = ""


@dataclass
class _TextPart:
    received: list[str] = field(default_factory=list)
    visible: list[str] = field(default_factory=list)
    text: str | None = None

    def consume(self, text: str, scanner: _TranscriptText) -> str:
        self.received.append(text)
        visible = scanner.consume(text)
        self.visible.append(visible)
        return visible

    def finish(self, text: str, scanner: _TranscriptText) -> tuple[str, str]:
        if self.text is not None:
            return self.text, ""
        seen_delta = bool(self.received)
        received = "".join(self.received)
        suffix = self.consume(text[len(received):], scanner) if text.startswith(received) else ""
        tail = scanner.finish_part()
        visible = "".join(self.visible) + tail
        self.text = visible if text.startswith(received) or visible != received else text
        return self.text, (suffix + tail if seen_delta else "")


@dataclass
class _Message:
    pending: list[tuple[Any, dict]] = field(default_factory=list)
    parts: dict[int, _TextPart] = field(default_factory=dict)
    open: bool = False

    def part(self, event: dict) -> _TextPart:
        return self.parts.setdefault(event.get("content_index", 0), _TextPart())


class StreamTranscript:
    """Sanitize only assistant text, before the proxy parses any tool syntax.

    The UI incident was a literal `[Tool result for ...]:` block and
    `[Assistant]:` delimiter inside a single output_text (and subsequently
    split across items). Removing just the delimiter leaves the fabricated
    receipt; converting the receipt to a tool event would be worse. Stream
    genuine text and keep all three closing frames and the terminal in sync.
    """

    def __init__(self) -> None:
        self.scanner = _TranscriptText()
        self.messages: dict[str, _Message] = {}
        self.edits: dict[str, dict | None] = {}
        self.removed_indices: list[int] = []

    def _release(self, frame: Any, event: dict, rewritten: dict | None = None) -> tuple[Any, dict]:
        payload = event if rewritten is None else rewritten
        index = payload.get("output_index")
        if isinstance(index, int) and (shift := bisect_left(self.removed_indices, index)):
            payload = {**payload, "output_index": index - shift}
        return (frame, event) if payload is event else (_JSONStreamEvent(payload), payload)

    def _open(self, message: _Message) -> Iterator[tuple[Any, dict]]:
        message.open = True
        for frame, event in message.pending:
            yield self._release(frame, event)
        message.pending.clear()

    def _text_part(self, part: Any, state: _TextPart) -> tuple[Any, str]:
        if not isinstance(part, dict) or part.get("type") != "output_text" or not isinstance(part.get("text"), str):
            return part, ""
        text, tail = state.finish(part["text"], self.scanner)
        if text == part["text"]:
            return part, tail
        # Offsets/log probabilities refer to the original, longer text.
        clean = {**part, "text": text, "annotations": []}
        clean.pop("logprobs", None)
        return clean, tail

    def _text_tail(self, event: dict, item_id: str, delta: str) -> tuple[Any, dict]:
        # The lexer held the end of a line because it could still grow into a
        # delimiter. A close settled it as prose; send it before that close.
        payload = {
            "type": "response.output_text.delta", "item_id": item_id,
            "output_index": event.get("output_index"), "content_index": event.get("content_index", 0),
            "delta": delta,
        }
        return self._release(_JSONStreamEvent(payload), payload)

    def _terminal(self, response: dict) -> dict:
        if not self.edits or not isinstance(output := response.get("output"), list):
            return response
        clean = []
        for item in output:
            item_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(item_id, str) or item_id not in self.edits:
                clean.append(item)
            elif (edited := self.edits[item_id]) is not None:
                clean.append({**item, "content": edited["content"]})
        repaired = {**response, "output": clean}
        if isinstance(response.get("output_text"), str):
            repaired["output_text"] = "".join(
                part["text"] for item in clean if isinstance(item, dict) and item.get("type") == "message"
                for part in item.get("content") or ()
                if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str)
            )
        return repaired

    def feed(self, frame: Any, event: dict) -> Iterator[tuple[Any, dict]]:
        kind = event.get("type")
        item = event.get("item")
        item = item if isinstance(item, dict) else {}
        item_id = item.get("id") or event.get("item_id")
        message = self.messages.get(item_id) if isinstance(item_id, str) else None
        edited = None
        if kind == "response.output_item.added" and item.get("type") in ("function_call", "custom_tool_call"):
            self.scanner.tool_boundary()
        if (
            kind in ("response.output_item.added", "response.output_item.done") and isinstance(item_id, str)
            and item.get("type") == "message" and item.get("role") == "assistant"
        ):
            message = self.messages.setdefault(item_id, _Message())
            if kind == "response.output_item.added" and not item.get("content"):
                message.pending.append((frame, event))
                return
        if message is not None:
            part = event.get("part")
            if kind == "response.output_text.delta" and isinstance(delta := event.get("delta"), str):
                visible = message.part(event).consume(delta, self.scanner)
                if not visible:
                    return
                if visible != delta:
                    edited = {**event, "delta": visible}
                    edited.pop("logprobs", None)
                if visible.strip():
                    yield from self._open(message)
            elif kind == "response.output_text.done" and isinstance(text := event.get("text"), str):
                visible, tail = message.part(event).finish(text, self.scanner)
                if visible != text:
                    edited = {**event, "text": visible}
                    edited.pop("logprobs", None)
                if visible.strip():
                    yield from self._open(message)
                if tail and message.open:
                    yield self._text_tail(event, item_id, tail)
            elif kind == "response.content_part.done" and isinstance(part, dict) and part.get("type") == "output_text":
                clean, tail = self._text_part(part, message.part(event))
                if clean is not part:
                    edited = {**event, "part": clean}
                if str(clean.get("text") or "").strip():
                    yield from self._open(message)
                if tail and message.open:
                    yield self._text_tail(event, item_id, tail)
            elif kind == "response.output_item.done":
                content = item.get("content")
                if isinstance(content, list):
                    parts = []
                    for i, part in enumerate(content):
                        clean, tail = self._text_part(part, message.parts.setdefault(i, _TextPart()))
                        parts.append(clean)
                        if tail and (message.open or tail.strip()):
                            yield from self._open(message)
                            yield self._text_tail({**event, "content_index": i}, item_id, tail)
                    if parts != content:
                        index = event.get("output_index")
                        if not message.open and isinstance(index, int) and all(
                            isinstance(p, dict) and p.get("type") == "output_text" and not (p.get("text") or "").strip()
                            for p in parts
                        ):
                            self.edits[item_id] = None
                            insort(self.removed_indices, index)
                            self.messages.pop(item_id)
                            return
                        clean = {**item, "content": parts}
                        self.edits[item_id] = clean
                        edited = {**event, "item": clean}
                self.messages.pop(item_id)
                yield from self._open(message)
            elif kind in ("response.content_part.added", "response.output_text.annotation.added") and (
                kind.endswith("annotation.added") or isinstance(part, dict) and part.get("type") == "output_text"
            ):
                pass
            else:
                yield from self._open(message)
            if not message.open:
                message.pending.append((frame, event) if edited is None else (_JSONStreamEvent(edited), edited))
                return
        if kind in ("response.completed", "response.incomplete", "response.failed") and isinstance(response := event.get("response"), dict):
            clean = self._terminal(response)
            if clean is not response:
                edited = {**event, "response": clean}
        yield self._release(frame, event, edited)
