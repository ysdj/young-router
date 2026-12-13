"""Recognize simulated tool transcripts in assistant text and filter Codex streams."""

from __future__ import annotations

import re
from bisect import bisect_left, insort
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from . import responses_output as _responses_output_module
from . import tool_history as _tool_history_module
from .base import _JSONStreamEvent

_TOOL_PREFIX = "[Tool result for "
_TOOL_LABEL = re.compile(r"\[Tool result for [A-Za-z0-9_.:-]{1,128}\]:")
_TOOL_LABEL_PREFIX = re.compile(r"[A-Za-z0-9_.:-]{0,128}\]?")
_ASSISTANT_LABEL = "[Assistant]:"
_FENCE = re.compile(r"(`{3,}|~{3,})([^\r\n]*)")
# The relay's resume envelope was printed between a reasoning item and real
# calls. Require its opening, labels and tool-only close as a single prelude.
_CONTROL_INTRO = "wait — i just realized i emitted "
_CONTROL_LABELS = (
    "<user_request>", "continue from the latest state in the attached `message.txt`",
    "[system instruction", "highest priority]", "the only execution channel",
)
_CONTROL_END = re.compile(r"(?:^|\n)[ \t]*let's emit [^\r\n]+ and nothing else\.[ \t\r\n]*\Z", re.I)
_CONTROL_PREFIX_LIMIT = 2048
_CONTROL_TEXT_LIMIT = 8192
# The tool follow-up can begin with several hundred characters of simulated
# progress before the relay joins its call instruction and its fake receipt.
_FUSED_RECEIPT_PREFIX_LIMIT = 1024
_FUSED_RECEIPT = re.compile(
    r"^ {0,3}Remember:[ \t]+output ONLY[ \t]+block\(s\)![ \t]+"
    r"(?:\[Tool result for )?(?:functions\.)?exec_command\]:[ \t]+"
    r"✅ 命令成功（exit 0）。输出：[ \t]*\r?$",
    re.M,
)
_TERMINALS = ("response.completed", "response.incomplete", "response.failed", "error")


def _fence_after(fence: str, line: str) -> str:
    if match := _FENCE.match(line):
        marker, info = match.groups()
        if fence:
            if marker[0] == fence[0] and len(marker) >= len(fence) and not info.strip():
                return ""
        elif marker[0] != "`" or "`" not in info:
            return marker
    return fence


def _has_fused_receipt(text: str) -> bool:
    prefix = text[:_FUSED_RECEIPT_PREFIX_LIMIT]
    if len(text) > len(prefix):
        prefix = prefix.rpartition("\n")[0]
    if not _FUSED_RECEIPT.search(prefix):
        return False
    fence = ""
    for line in prefix.split("\n"):
        probe = line.lstrip(" ")
        if len(line) - len(probe) > 3:
            continue
        if not fence and _FUSED_RECEIPT.fullmatch(line):
            return True
        fence = _fence_after(fence, probe)
    return False


def _control_transcript(text: str, *, partial: bool = False, check_fused_receipt: bool = True) -> bool:
    """Recognize simulated calls and receipts outside Markdown examples."""

    if len(text) > _CONTROL_TEXT_LIMIT:
        return False
    if check_fused_receipt and (
        (partial and len(text) < _FUSED_RECEIPT_PREFIX_LIMIT) or _has_fused_receipt(text)
    ):
        return True
    if opener := _responses_output_module._reasoning_wrapper_opener(text):
        tag, _, end = opener
        text = text[end:].rstrip().removesuffix(f"</{tag}>")
    elif partial and _responses_output_module._reasoning_wrapper_opener_incomplete(text):
        return True
    text = text.lstrip()
    prefix = text[:_CONTROL_PREFIX_LIMIT].lower()
    if not prefix.startswith(_CONTROL_INTRO):
        return partial and _CONTROL_INTRO.startswith(prefix)
    if partial and len(prefix) < _CONTROL_PREFIX_LIMIT:
        return True
    return all(label in prefix for label in _CONTROL_LABELS) and (partial or bool(_CONTROL_END.search(text)))


def _unphased_text(item: dict) -> str | None:
    if item.get("type") != "message" or item.get("role") != "assistant" or item.get("phase") is not None:
        return None
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list) and len(content) == 1:
        part = content[0]
        if (
            isinstance(part, dict) and part.get("type") == "output_text"
            and isinstance(part.get("text"), str) and not (part.get("annotations") or part.get("logprobs"))
        ):
            return part["text"]
    return None


def _client_call_id(item: dict) -> str | None:
    name, call_id = item.get("name"), item.get("call_id")
    if (
        _tool_history_module._item_type(item) in _tool_history_module._CALL_TYPES
        and isinstance(name, str) and name and isinstance(call_id, str) and call_id
    ):
        return call_id
    return None


def without_replayed_control_transcripts(items: Any) -> list | None:
    """Keep a saved relay prelude from becoming input for the next sample."""

    if not isinstance(items, list):
        return None
    results = {
        item["call_id"]: index for index, item in enumerate(items)
        if _tool_history_module._item_type(item) in _tool_history_module._OUTPUT_TYPES
        and isinstance(item.get("call_id"), str)
    }
    removed: set[int] = set()
    for index in range(len(items) - 1):
        item, following = items[index], items[index + 1]
        if not isinstance(item, dict) or not isinstance(following, dict):
            continue
        call_id = _client_call_id(following)
        if call_id is None or results.get(call_id, -1) <= index + 1:
            continue
        if (text := _unphased_text(item)) and _control_transcript(text):
            removed.add(index)
    return [item for index, item in enumerate(items) if index not in removed] if removed else None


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
            self.fence = _fence_after(self.fence, probe)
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


def has_simulated_tool_result(text: str) -> bool:
    """Apply the same Markdown boundaries to a complete Chat message."""
    if _TOOL_PREFIX not in text:
        return False
    scanner = _TranscriptText()
    scanner.consume(text)
    return scanner.results > 0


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
    check_fused_receipt: bool
    pending: list[tuple[Any, dict]] = field(default_factory=list)
    parts: dict[int, _TextPart] = field(default_factory=dict)
    open: bool = False
    control_probe: str | None = ""

    def part(self, event: dict) -> _TextPart:
        return self.parts.setdefault(event.get("content_index", 0), _TextPart())

    def hold_control_prefix(self, delta: str) -> bool:
        if self.control_probe is None:
            return False
        self.control_probe = self.control_probe + delta
        return _control_transcript(self.control_probe, partial=True, check_fused_receipt=self.check_fused_receipt)

    def holds_control_text(self, text: str) -> bool:
        return self.control_probe is not None and _control_transcript(text, check_fused_receipt=self.check_fused_receipt)


class StreamTranscript:
    """Sanitize only assistant text, before the proxy parses any tool syntax.

    The relay can print literal result blocks or simulate a whole round of
    calls, receipts and a final answer before sending the real calls. Hold a
    candidate prelude until the next item confirms a native client call.
    """

    def __init__(self, *, check_fused_receipt: bool) -> None:
        self.check_fused_receipt = check_fused_receipt
        self.scanner = _TranscriptText()
        self.messages: dict[str, _Message] = {}
        self.edits: dict[str, dict | None] = {}
        self.removed_indices: list[int] = []
        self.control_candidate: tuple[int, str, _Message] | None = None
        self.control_messages = 0

    @classmethod
    def for_replay(cls, replay: Any) -> StreamTranscript | None:
        if not isinstance(replay, list):
            return None
        check_fused_receipt = True
        for item in reversed(replay):
            if not isinstance(item, dict):
                continue
            if _tool_history_module._item_type(item) in _tool_history_module._OUTPUT_TYPES:
                return cls(check_fused_receipt=check_fused_receipt)
            if item.get("role") == "user":
                check_fused_receipt = False  # Older results don't require holding this turn's prefix.
        return None

    def _release(self, frame: Any, event: dict, rewritten: dict | None = None) -> tuple[Any, dict]:
        payload = event if rewritten is None else rewritten
        index = payload.get("output_index")
        if isinstance(index, int) and (shift := bisect_left(self.removed_indices, index)):
            payload = {**payload, "output_index": index - shift}
        return (frame, event) if payload is event else (_JSONStreamEvent(payload), payload)

    def _open(self, message: _Message) -> Iterator[tuple[Any, dict]]:
        message.open = True
        message.control_probe = None
        for frame, event in message.pending:
            yield self._release(frame, event)
        message.pending.clear()

    def _message_frame(self, message: _Message, frame: Any, event: dict, rewritten: dict | None = None) -> Iterator[tuple[Any, dict]]:
        if message.open:
            yield self._release(frame, event, rewritten)
        else:
            message.pending.append((frame, event) if rewritten is None else (_JSONStreamEvent(rewritten), rewritten))

    def _remove(self, index: int, item_id: str) -> None:
        self.edits[item_id] = None
        insort(self.removed_indices, index)

    def _settle_control(self, event: dict, item: dict) -> Iterator[tuple[Any, dict]]:
        if self.control_candidate is None:
            return
        index, item_id, message = self.control_candidate
        self.control_candidate = None
        if (
            event.get("type") in ("response.output_item.added", "response.output_item.done")
            and event.get("output_index") == index + 1 and _client_call_id(item)
        ):
            self._remove(index, item_id)
            self.control_messages += 1
        else:
            yield from self._open(message)

    def _flush_partial_control(self) -> Iterator[tuple[Any, dict]]:
        for message in self.messages.values():
            # Release an opening before an interleaved call. The empty-item
            # filter needs to see both in wire order to assign output indexes.
            if message.pending:
                yield from self._open(message)

    def finish(self) -> Iterator[tuple[Any, dict]]:
        yield from self._settle_control({}, {})
        yield from self._flush_partial_control()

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

    def _text_tail(self, message: _Message, event: dict, item_id: str, delta: str) -> Iterator[tuple[Any, dict]]:
        # The lexer held the end of a line because it could still grow into a
        # delimiter. A close settled it as prose; send it before that close.
        payload = {
            "type": "response.output_text.delta", "item_id": item_id,
            "output_index": event.get("output_index"), "content_index": event.get("content_index", 0),
            "delta": delta,
        }
        yield from self._message_frame(message, _JSONStreamEvent(payload), payload)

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
        if kind == "response.metadata" and event.get("sequence_number") is None:
            yield self._release(frame, event)
            return
        yield from self._settle_control(event, item)
        if kind in _TERMINALS or kind == "response.output_item.added":
            yield from self._flush_partial_control()
        message = self.messages.get(item_id) if isinstance(item_id, str) else None
        edited = None
        if kind == "response.output_item.added" and _tool_history_module._item_type(item) in _tool_history_module._CALL_TYPES:
            self.scanner.tool_boundary()
        if (
            kind in ("response.output_item.added", "response.output_item.done") and isinstance(item_id, str)
            and item.get("type") == "message" and item.get("role") == "assistant"
        ):
            message = self.messages.setdefault(item_id, _Message(self.check_fused_receipt))
            if item.get("phase") is not None:
                message.control_probe = None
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
                if not message.hold_control_prefix(visible) and visible.strip():
                    yield from self._open(message)
            elif kind == "response.output_text.done" and isinstance(text := event.get("text"), str):
                visible, tail = message.part(event).finish(text, self.scanner)
                if visible != text:
                    edited = {**event, "text": visible}
                    edited.pop("logprobs", None)
                if visible.strip() and not message.holds_control_text(visible):
                    yield from self._open(message)
                if tail and (message.open or message.control_probe):
                    yield from self._text_tail(message, event, item_id, tail)
            elif kind == "response.content_part.done" and isinstance(part, dict) and part.get("type") == "output_text":
                clean, tail = self._text_part(part, message.part(event))
                if clean is not part:
                    edited = {**event, "part": clean}
                text = clean.get("text") or ""
                if isinstance(text, str) and text.strip() and not message.holds_control_text(text):
                    yield from self._open(message)
                if tail and (message.open or message.control_probe):
                    yield from self._text_tail(message, event, item_id, tail)
            elif kind == "response.output_item.done":
                content = item.get("content")
                if isinstance(content, list):
                    parts = []
                    for i, part in enumerate(content):
                        clean, tail = self._text_part(part, message.parts.setdefault(i, _TextPart()))
                        parts.append(clean)
                        if tail:
                            yield from self._text_tail(message, {**event, "content_index": i}, item_id, tail)
                    index = event.get("output_index")
                    if parts != content:
                        if not message.open and isinstance(index, int) and all(
                            isinstance(p, dict) and p.get("type") == "output_text" and not (p.get("text") or "").strip()
                            for p in parts
                        ):
                            self._remove(index, item_id)
                            self.messages.pop(item_id)
                            return
                        clean = {**item, "content": parts}
                        self.edits[item_id] = clean
                        edited = {**event, "item": clean}
                    if not message.open and isinstance(index, int) and _unphased_text(item) is not None:
                        text = parts[0]["text"]
                        if message.holds_control_text(text):
                            self.control_candidate = (index, item_id, message)
                            yield from self._message_frame(message, frame, event, edited)
                            self.messages.pop(item_id)
                            return
                self.messages.pop(item_id)
                yield from self._open(message)
            elif kind in ("response.content_part.added", "response.output_text.annotation.added") and (
                kind.endswith("annotation.added") or isinstance(part, dict) and part.get("type") == "output_text"
            ):
                pass
            else:
                yield from self._open(message)
            yield from self._message_frame(message, frame, event, edited)
            return
        if kind in _TERMINALS and isinstance(response := event.get("response"), dict):
            clean = self._terminal(response)
            if clean is not response:
                edited = {**event, "response": clean}
        yield self._release(frame, event, edited)
