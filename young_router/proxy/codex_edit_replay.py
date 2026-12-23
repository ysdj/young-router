"""Recognize literal edits in Codex replay records without running the script."""

import ast
import json
import re
from typing import Any

_LEGACY_LOOP_RECOVERY_MESSAGE = (
    "The recent tool results repeat an earlier result or return an edit to a "
    "previous version. Use the evidence already collected. Compare the current "
    "state with the user's requested deliverable. If anything is missing, take "
    "a different concrete step to finish or verify it; the tools remain available. "
    "If the requirements are already met, deliver the result now instead of "
    "repeating checks or polishing the same wording."
)
LOOP_RECOVERY_MESSAGE = (
    "The recent tool results repeat an earlier result or return an edit to a "
    "previous version. Compare the current state with the user's requested "
    "deliverable and use the evidence already collected to finish it. For "
    "remaining file edits, inspect the affected current contents and, when "
    "apply_patch is available, combine related replacements into one patch "
    "with multiple hunks or file sections. After a patch context mismatch, "
    "re-read the affected files and rebuild the remaining edits against their "
    "current contents. The tools remain available to complete and verify the "
    "work. Once the requested deliverable is verified, return the result."
)
ALTERNATING_TOOL_LOOP_HINT = (
    "The same two tool calls have alternated three times with unchanged results. "
    "Try a different approach for this step and continue the user's original task. "
    "All tools remain available."
)
PROGRESS_LOOP_RECOVERY_MESSAGE = (
    "The previous two responses contained only progress commentary and no tool "
    "call. Treat that as a stalled turn. Use the available tools to complete or "
    "verify the user's request now; do not send another progress-only response. "
    "If the requested work is complete, return the result."
)
#: The assistant-facing close of a step the route ended without the call the
#: turn required.  It is delivered as commentary, not as the turn's answer, so
#: the client samples the same task again instead of recording a final reply.
REQUIRED_CALL_CONTINUATION_MESSAGE = (
    "The task is unfinished. The turn still requires a tool call before it can "
    "finish, so continue the original request from the progress so far."
)
WAIT_AGENT_CONTINUATION_MESSAGE = (
    "A child agent is still running. Call wait_agent before ending the turn so "
    "its result can be received. A timed-out wait may yield the turn; Codex "
    "will resume it when the child reports back."
)
#: The assistant-facing close of a step that ended on a context handoff
#: summary instead of the user's result.  Delivered as commentary so Codex
#: samples the same task again instead of recording the handoff as the answer.
HANDOFF_CONTINUATION_MESSAGE = (
    "The previous response was a context handoff summary written for another "
    "model, not the user's result. The task is still open: continue the "
    "original request from the work already done and return the finished "
    "result to the user. Do not answer with a handoff summary."
)
PROGRESS_LOOP_RECOVERY_MESSAGES = frozenset({PROGRESS_LOOP_RECOVERY_MESSAGE})
LOOP_RECOVERY_MESSAGES = frozenset(
    {
        LOOP_RECOVERY_MESSAGE,
        ALTERNATING_TOOL_LOOP_HINT,
        _LEGACY_LOOP_RECOVERY_MESSAGE,
        PROGRESS_LOOP_RECOVERY_MESSAGE,
        HANDOFF_CONTINUATION_MESSAGE,
    }
)

_Edit = tuple[tuple[str, str], str, str]
_MAX_COMMAND = 8192
_EMPTY_SUCCESS = re.compile(
    r"Process exited with code 0(?:\r?\n)?|"
    r"Chunk ID: [0-9a-fA-F]{6}\r?\n"
    r"Wall time: [0-9]+(?:\.[0-9]+)? seconds\r?\n"
    r"Process exited with code 0\r?\nOriginal token count: 0\r?\nOutput:\r?\n"
)
_HEADER = re.compile(
    r"""[ \t]*python3?(?:[ \t]+-)?[ \t]*<<[ \t]*(['"])([A-Za-z_][A-Za-z0-9_]{0,63})\1[ \t]*"""
)
_CODING_COOKIE = re.compile(r"[ \t\f]*#.*?coding[:=][ \t]*[-\w.]+", re.ASCII)
_POSIX_SHELL = re.compile(r"(?:(?:/usr)?/bin/)?(?:sh|bash|dash|zsh)")


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate exec argument")
    return fields


def _heredoc_edit(command: str, workdir: str) -> _Edit | None:
    if len(command) > _MAX_COMMAND or "\r" in command or "\0" in command:
        return None
    lines = command.rstrip("\n").split("\n")
    header = _HEADER.fullmatch(lines[0])
    if not header or lines[-1] != header[2]:
        return None
    body = lines[1:-1]
    # The shell stops at the *first* delimiter, even inside a Python string.
    # A coding cookie could make Python decode stdin differently from this AST.
    if header[2] in body or any(_CODING_COOKIE.match(line) for line in body[:2]):
        return None
    try:
        statements = ast.parse("\n".join(body) + "\n").body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None

    match statements:
        case [
            ast.ImportFrom("pathlib", [ast.alias("Path", None)], 0),
            ast.Assign([ast.Name(p)], ast.Call(ast.Name("Path"), [ast.Constant(str() as path)], [])),
            ast.Assign([ast.Name(t)], ast.Call(ast.Attribute(ast.Name(reader), "read_text"), [], [])),
            ast.Assign(
                [ast.Name(dst)],
                ast.Call(ast.Attribute(ast.Name(src), "replace"),
                         [ast.Constant(str() as old), ast.Constant(str() as new)], []),
            ),
            ast.Expr(ast.Call(ast.Attribute(ast.Name(writer), "write_text"), [ast.Name(text)], [])),
        ] if (
            p == reader == writer and t == src == dst == text and p != t
            and path and "\0" not in path
        ):
            return (workdir, path), old, new
    return None


def literal_edit(call: dict, output: Any, *, codex_client: bool) -> _Edit | None:
    """Return ((literal workdir, literal path), old, new), or no evidence."""
    if not isinstance(call, dict) or call.get("type") != "function_call":
        return None
    name, namespace = call.get("name"), call.get("namespace")
    if (
        call.get("status") not in (None, "completed")
        or namespace not in (None, "functions")
        or name not in ("exec_command", "functions__exec_command")
        or (namespace is None and name == "exec_command" and codex_client is not True)
        or not isinstance(output, str)
        or len(output) > 256
        or not _EMPTY_SUCCESS.fullmatch(output)
    ):
        return None
    args = call.get("arguments")
    if isinstance(args, str):
        if len(args) > 65_536:
            return None
        try:
            args = json.loads(args, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            return None
    if not isinstance(args, dict):
        return None
    shell = args.get("shell")
    if shell is not None and (not isinstance(shell, str) or not _POSIX_SHELL.fullmatch(shell)):
        return None
    command, workdir = args.get("cmd"), args.get("workdir")
    if (
        not isinstance(command, str) or not isinstance(workdir, str)
        or len(workdir) > 4096 or not workdir.strip() or "\0" in workdir
    ):
        return None
    return _heredoc_edit(command, workdir)


class EditRun:
    """Current same-target no-op streak and revisits within a connected chain."""

    def __init__(self) -> None:
        self._target: tuple[str, str] | None = None
        self._last: str | None = None
        self._seen: set[str] = set()
        self._noops = self._revisits = 0

    def observe(self, edit_or_none: _Edit | None) -> int:
        if edit_or_none is None:
            self._target = self._last = None
            self._seen.clear()
            self._noops = self._revisits = 0
            return 0

        target, old, new = edit_or_none
        if target != self._target:
            self._noops = 0
        if target != self._target or old != self._last:
            self._seen = {old}
            self._revisits = 0
        self._noops = self._noops + 1 if old == new else 0
        revisited = old != new and new in self._seen
        if revisited:
            self._revisits += 1
        self._seen.add(new)
        self._target, self._last = target, new
        # A fresh value is progress even when the file and edit chain are the
        # same. Remember earlier revisits, but don't prompt on this action.
        return max(self._noops, self._revisits if revisited else 0)


class AlternatingToolRun:
    """Recognize the first A/B/A/B/A/B in an uninterrupted run of tool pairs."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._previous: tuple[str | None, str, str, str] | None = None
        self._before_previous: tuple[str | None, str, str, str] | None = None
        self._length = 0
        self._reminded = False

    def mark_reminded(self) -> None:
        self._reminded = True

    def observe(self, pair: tuple[str | None, str, str, str]) -> None:
        if self._previous is None or pair[:3] == self._previous[:3]:
            # A single call whose results change (a poll, for example) is not A/B.
            self._length = 1
            self._reminded = False
        elif pair == self._before_previous:
            self._length += 1
        else:
            self._length = 2
            self._reminded = False
        self._before_previous, self._previous = self._previous, pair

    @property
    def just_detected(self) -> bool:
        # The client normally replays tool pairs but not the router's note.
        # A longer run has already crossed this point; don't nudge on every request.
        return self._length == 6 and not self._reminded
