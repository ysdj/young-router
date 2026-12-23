"""Recognize a context handoff summary offered as the turn's answer.

A model can end a long tool-driven turn with the numbered handoff it would
write for another LLM (``1. Primary Request and Intent`` ... ``9. Optional Next
Step``) instead of the user's result.  Codex records that phase-less message
as the final answer and stops the task with the work unfinished (measured
2026-12-22..23 on ``deepseek-v4.1-flash``: four single-turn tasks ended this
way).  The heading set is fixed, so the proxy can tell this handoff apart from
an ordinary answer and keep the turn open.
"""

from __future__ import annotations

import re
from typing import Any


_HANDOFF_SECTIONS = frozenset(
    {
        "primary request and intent",
        "key technical concepts",
        "files and code sections",
        "errors and fixes",
        "problem solving",
        "all user messages",
        "pending tasks",
        "current work",
        "optional next step",
    }
)
_HANDOFF_CLOSING_SECTIONS = frozenset(
    {"current work", "pending tasks", "optional next step"}
)
_HANDOFF_OPENING_SECTION = "primary request and intent"
_HEADING_NUMBER_RE = re.compile(r"^\d{1,2}[ \t]*[.)、:：][ \t]*")
_HEADING_MARK_RE = re.compile(r"^#{1,6}[ \t]*")
_GOAL_CONTEXT_SOURCE_RE = re.compile(
    r"\bsource\s*=\s*(?:\"(?:goal|user_goal)\"|'(?:goal|user_goal)')",
    re.IGNORECASE,
)


def _normalize_heading(line: str) -> str:
    text = line.strip()
    if not text or len(text) > 120:
        return ""
    text = _HEADING_MARK_RE.sub("", text).strip()
    text = text.strip("*").strip()
    text = _HEADING_NUMBER_RE.sub("", text).strip()
    text = text.strip("*").strip()
    text = text.rstrip(":：").strip().strip("*").strip()
    return re.sub(r"\s+", " ", text).casefold()


def handoff_summary_sections(text: Any) -> frozenset[str]:
    """The known handoff section titles that appear as heading lines."""

    if not isinstance(text, str) or not text:
        return frozenset()
    found: set[str] = set()
    for line in text.splitlines():
        heading = _normalize_heading(line)
        if heading in _HANDOFF_SECTIONS:
            found.add(heading)
    return frozenset(found)


def is_context_handoff_summary(text: Any) -> bool:
    """Whether ``text`` is the fixed multi-section context handoff template."""

    if not isinstance(text, str) or len(text.strip()) < 300:
        return False
    sections = handoff_summary_sections(text)
    if _HANDOFF_OPENING_SECTION not in sections:
        return False
    if len(sections) < 5:
        return False
    return bool(sections & _HANDOFF_CLOSING_SECTIONS)


def _message_text(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    content = item.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        text = part.get("text") or part.get("input_text") or part.get("output_text")
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


_TAIL_BREAK_TYPES = frozenset(
    {
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "local_shell_call",
        "tool_search_call",
        "tool_search_output",
        "web_search_call",
    }
)


def handoff_summary_tail_count(request_kwargs: Any) -> int:
    """How many handoff summaries sit in the current assistant tail.

    The tail stops at the last user turn or tool activity.  Developer
    checkpoints inserted by the router are ignored; they belong to the same
    sample.  The count bounds how many times the router continues a model that
    keeps answering with a handoff summary instead of resuming the task.
    """

    if not isinstance(request_kwargs, dict):
        return 0
    items = request_kwargs.get("input")
    if not isinstance(items, list):
        return 0
    count = 0
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        role = str(item.get("role") or "").lower()
        if item_type in _TAIL_BREAK_TYPES or role == "user":
            break
        if role != "assistant":
            continue
        if is_context_handoff_summary(_message_text(item)):
            count += 1
    return count


def latest_user_is_goal_context(request_kwargs: Any) -> bool:
    """Whether the current turn was started by Codex's goal continuation.

    A goal continuation has its own checkpoint handoff contract; a summary
    there is the expected boundary of one goal window, not an answer that
    interrupted a user turn.
    """

    if not isinstance(request_kwargs, dict):
        return False
    items = request_kwargs.get("input")
    if not isinstance(items, list):
        return False
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        if str(item.get("role") or "").lower() != "user":
            continue
        text = _message_text(item).lstrip()
        if not text.lower().startswith("<codex_internal_context"):
            return False
        tag_end = text.find(">")
        if tag_end < 0:
            return False
        return bool(_GOAL_CONTEXT_SOURCE_RE.search(text[: tag_end + 1]))
    return False


__all__ = [
    "handoff_summary_tail_count",
    "handoff_summary_sections",
    "is_context_handoff_summary",
    "latest_user_is_goal_context",
]
