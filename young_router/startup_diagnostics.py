"""A bounded, non-secret proxy startup diagnostic for Core and the macOS launcher."""

from __future__ import annotations

from pathlib import Path
import re
import sys


_LIMIT = 512 * 1024
_STAMP = re.compile(r"^\[[\dT:.+Z-]+\] ")
_FRAME = re.compile(r'^  File "(?:.*[/\\])?([\w.-]{1,80}\.py)", line (\d{1,7})')
_EXCEPTION = re.compile(r"^(?:[\w.]+\.)?([A-Za-z]\w{0,60}(?:Error|Exception)|Exception):")
_MISSING = re.compile(r"ModuleNotFoundError: No module named '([a-zA-Z_]\w{0,60}(?:\.\w{1,60})*)'")
_PARENT_ABORT = re.compile(r"^ERROR:\s+Child process \[\d+\] failed to start, stopping the parent process\.$")


def _tail(log: Path, offset: int) -> str:
    try:
        with log.open("rb") as stream:
            end = stream.seek(0, 2)
            # log_rotation truncates the open file in place at the cap.
            start = offset if end >= offset else 0
            stream.seek(max(start, end - _LIMIT))
            return stream.read(_LIMIT).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _diagnose(text: str) -> tuple[str, bool]:
    # Messages, source excerpts, absolute paths and log JSON may include
    # credentials. Only project the exception class and innermost frame.
    frame = detail = ""
    aborted = False
    for raw in text.splitlines():
        line = _STAMP.sub("", raw, count=1)
        if line.endswith("Traceback (most recent call last):"):
            frame = ""
        elif match := _FRAME.match(line):
            frame = f"{match[1]}:{match[2]}"
        elif match := _EXCEPTION.match(line):
            detail = match[1]
            if missing := _MISSING.fullmatch(line):
                detail += f": {missing[1][:80]}"
            elif line == "TypeError: NoneType takes no arguments":
                detail = line
            if frame:
                detail += f" ({frame})"
            frame = ""
        elif _PARENT_ABORT.fullmatch(line):
            aborted = True
    return detail, aborted


def startup_failure(log: Path, offset: int, returncode: int | None) -> str:
    """Summarize only output since this spawn; never forward raw stderr."""
    detail, _ = _diagnose(_tail(log, offset))
    return detail or ("timeout" if returncode is None else f"exit {returncode}")


if __name__ == "__main__":
    # During polling only a supervisor abort is terminal, not a worker
    # warning, a recoverable traceback or a slow first health check.
    path, position, mode = sys.argv[1:]
    reason, stopped = _diagnose(_tail(Path(path), int(position)))
    if mode == "poll" and not stopped:
        sys.exit(1)
    if stopped:
        print("Young Router: proxy supervisor aborted startup", file=sys.stderr)
    if reason:
        print(f"Young Router: {reason}", file=sys.stderr)
    print(f"Young Router: service log: {path}", file=sys.stderr)
