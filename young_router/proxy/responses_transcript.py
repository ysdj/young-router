"""Recognize simulated tool transcripts and leaked planning in assistant text."""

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


# DeepSeek routes will occasionally write a step of their own planning into a
# visible assistant message instead of keeping it in the reasoning item.  Live
# 2026-12-23: a Codex Desktop turn on ``deepseek-v4.1-flash`` delivered
# ``User had Google tabs already. We can use their existing Google search tab
# ... Let's use. Search specific phrase with snippets. Need sources.`` as
# commentary before its ``exec`` call.  Live 2026-12-24, same model: the note
# opened ``The tool output shows the upload API. I need to upload my two local
# files ...`` and carried a numbered ``Plan:`` list.  The text has no wrapper
# tag; what identifies it is the self-directed opening.  Only a message whose
# very start is one of these note-taking openings is considered -- a status
# update such as ``I'll inspect ...`` or ``The live bridge confirms ...`` is
# untouched.
_LEAKED_PLANNING_LEAD_INS = frozenset({
    "now", "ok", "okay", "so", "well", "wait", "hmm", "great", "good",
    "alright",
})
_LEAKED_PLANNING_OPENERS = (
    ("let", "me"), ("let", "us"),
    ("i", "need"), ("we", "need"),
    ("the", "user"), ("user", "had"), ("user", "has"), ("user", "asked"),
    ("user", "asks"), ("user", "wants"), ("user", "said"), ("user", "is"),
    ("user", "was"), ("user", "needs"), ("user", "likely"),
    ("need",),
)
# A note can also open by reading a result back to itself before deciding what
# to do.  That shape is ordinary progress prose until the same message turns to
# the model's own next actions, so it needs both halves to count as a leak.
_LEAKED_PLANNING_OBSERVATION_OPENERS = (
    ("the", "tool", "output"), ("tool", "output"),
    ("the", "output", "shows"), ("the", "docs", "say"),
)
_LEAKED_PLANNING_SELF_TALK = (
    ("i", "need"), ("i", "must"), ("i", "should"), ("i", "can"),
    ("we", "need"), ("we", "should"), ("we", "can"),
    ("let", "me"), ("let", "us"),
)
# One passing intention ("I'll rerun it") is ordinary progress prose; a note
# that keeps instructing itself is the leak.
_LEAKED_PLANNING_SELF_TALK_MINIMUM = 2


def _planning_words(text: str) -> list[str]:
    """Lower-case words, with ``let's`` and possessives folded to their stems."""

    lowered = text.replace("\u2019", "'").lower()
    lowered = re.sub(r"\blet's\b", "let us", lowered)
    lowered = re.sub(r"([a-z])'s\b", r"\1", lowered)
    return re.findall(r"[a-z]+", lowered)


def _leaked_planning_text(text: Any, *, partial: bool = False) -> bool:
    """Whether assistant prose opens like the model's own planning notes.

    ``partial`` answers the streaming question: the text so far may still grow
    into such an opening.  A message that does not start with one of these
    shapes is never treated as leaked planning.
    """

    if not isinstance(text, str) or not text.strip():
        return partial and isinstance(text, str)
    stripped = text.lstrip()
    if not (stripped[0].isascii() and stripped[0].isalpha()):
        # A Markdown heading (``## User request``), quote, list, code fence or
        # a message written in another language is not this note-taking shape;
        # an English quote inside Chinese prose must not be read as its opening.
        return False
    words = _planning_words(stripped)
    if not words:
        return partial
    index = 0
    while index < len(words) and words[index] in _LEAKED_PLANNING_LEAD_INS:
        index += 1
    words = words[index:]
    if not words:
        return partial
    for opener in _LEAKED_PLANNING_OPENERS:
        if tuple(words[: len(opener)]) == opener:
            return True
        if partial and len(words) <= len(opener):
            last = len(words) - 1
            if all(
                opener[position].startswith(word) if position == last
                else opener[position] == word
                for position, word in enumerate(words)
            ):
                return True
    for opener in _LEAKED_PLANNING_OBSERVATION_OPENERS:
        if tuple(words[: len(opener)]) == opener:
            if partial:
                return True
            return sum(
                any(tuple(words[index : index + len(cue)]) == cue for index in range(len(words)))
                for cue in _LEAKED_PLANNING_SELF_TALK
            ) >= _LEAKED_PLANNING_SELF_TALK_MINIMUM
        if partial and len(words) <= len(opener):
            last = len(words) - 1
            if all(
                opener[position].startswith(word) if position == last
                else opener[position] == word
                for position, word in enumerate(words)
            ):
                return True
    return False


def _message_output_text(item: dict) -> str | None:
    if item.get("type") != "message" or item.get("role") != "assistant":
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


def _unphased_text(item: dict) -> str | None:
    if item.get("phase") is not None:
        return None
    return _message_output_text(item)


def _progress_text(item: dict) -> str | None:
    """Text of a message the reader sees as progress beside a call."""

    if item.get("phase") not in (None, "commentary"):
        return None
    return _message_output_text(item)


def _message_has_visible_content(item: dict) -> bool:
    """Whether a message item already carries readable text when it opens.

    hanbao's ``deepseek-v4.1-flash`` opens its message items with a
    placeholder ``content: [{"type": "output_text", "text": ""}]`` rather than
    an empty list.  That placeholder is not content: the item must still be
    held so the first real text can decide whether it is progress or leaked
    planning.
    """

    content = item.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return bool(content)
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "output_text":
            return True
        text = part.get("text")
        if isinstance(text, str) and text.strip():
            return True
        if part.get("annotations") or part.get("logprobs"):
            return True
    return False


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
            continue
        if (progress := _progress_text(item)) and _leaked_planning_text(progress):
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
    planning_probe: str | None = ""

    def part(self, event: dict) -> _TextPart:
        return self.parts.setdefault(event.get("content_index", 0), _TextPart())

    def hold_control_prefix(self, delta: str) -> bool:
        held = False
        if self.control_probe is not None:
            self.control_probe = self.control_probe + delta
            held = _control_transcript(
                self.control_probe, partial=True, check_fused_receipt=self.check_fused_receipt,
            )
        if self.planning_probe is not None:
            self.planning_probe = self.planning_probe + delta
            held = held or _leaked_planning_text(self.planning_probe, partial=True)
        return held

    def holds_control_text(self, text: str) -> bool:
        return (
            self.control_probe is not None
            and _control_transcript(text, check_fused_receipt=self.check_fused_receipt)
        ) or (
            self.planning_probe is not None and _leaked_planning_text(text)
        )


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
        self.removed_ids: set[str] = set()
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
        message.planning_probe = None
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

    def _drop_leaked_planning_before_interleaved_call(self, event: dict, item: dict) -> None:
        """Drop a held planning message when the next item opens before it closes.

        The hanbao ``deepseek-v4.1-flash`` response stream (live 2026-12-23)
        opens ``function_call`` at the next output index before the message
        item's own ``output_item.done``, after all its text deltas.  ``feed``
        would otherwise flush the held message when the call opens.  The call
        confirms the held text was a pre-call progress note: when it already
        reads as leaked planning, drop the item now and suppress its later
        closing frames by id.
        """

        if event.get("type") != "response.output_item.added" or _client_call_id(item) is None:
            return
        call_index = event.get("output_index")
        if not isinstance(call_index, int):
            return
        for item_id, message in list(self.messages.items()):
            if not message.pending or not message.planning_probe:
                continue
            if not _leaked_planning_text(message.planning_probe):
                continue
            index = message.pending[0][1].get("output_index")
            if not isinstance(index, int) or index >= call_index:
                continue
            self._remove(index, item_id)
            self.removed_ids.add(item_id)
            self.messages.pop(item_id, None)
            self.control_messages += 1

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
        if isinstance(item_id, str) and item_id in self.removed_ids:
            return
        yield from self._settle_control(event, item)
        if kind == "response.output_item.added":
            self._drop_leaked_planning_before_interleaved_call(event, item)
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
            # A commentary label says this text is progress beside a call, so
            # it is still screened for leaked planning; other labels are the
            # answer itself and pass through untouched.
            if item.get("phase") not in (None, "commentary"):
                message.planning_probe = None
            if kind == "response.output_item.added" and not _message_has_visible_content(item):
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
                if tail and (message.open or message.control_probe or message.planning_probe):
                    yield from self._text_tail(message, event, item_id, tail)
            elif kind == "response.content_part.done" and isinstance(part, dict) and part.get("type") == "output_text":
                clean, tail = self._text_part(part, message.part(event))
                if clean is not part:
                    edited = {**event, "part": clean}
                text = clean.get("text") or ""
                if isinstance(text, str) and text.strip() and not message.holds_control_text(text):
                    yield from self._open(message)
                if tail and (message.open or message.control_probe or message.planning_probe):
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
                    if not message.open and isinstance(index, int) and _progress_text(item) is not None:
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
