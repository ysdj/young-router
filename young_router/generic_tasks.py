"""Recognition primitives for non-OpenAI asynchronous media task APIs."""

import json
import re
from html import unescape

from .api_base import service_root

DOCUMENTED_TASK_MODES = {
    "minimax_h3_v2": "video_generation",
    "minimax_h3_multi_ref": "video_generation",
    "minimax_h3_video_ref": "video_generation",
    "z_image_turbo": "image_generation",
    "gpt_image": "image_generation",
    "threeview": "image_generation",
}


def tasks_url(base: str) -> str | None:
    """Resolve the generic submit/query root from an explicit task API base."""
    root = service_root(base)
    if root and root.endswith("/susu"):
        root = root.removesuffix("/susu") + "/mnmx"
    if root and root.endswith("/mnmx"):
        return root + "/api/v1/tasks"
    if root and root.endswith("/api/v1/tasks"):
        return root
    return None


def documentation_url(url: str) -> str | None:
    """The public API reference belonging to a documented task service root."""
    if url.endswith("/mnmx/api/v1/tasks"):
        return url.removesuffix("/mnmx/api/v1/tasks") + "/susu/"
    return None


def documented_task_models(body: bytes, url: str) -> dict[str, str]:
    """Extract task IDs by their video/image table headings in public docs."""
    if not documentation_url(url):
        return {}
    text = unescape(body.decode("utf-8", "replace"))
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(?:p|tr|h[1-6]|li)\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    if not all(
        token in text
        for token in (
            "X-Card-Key",
            "POST /api/v1/tasks",
            "GET /api/v1/tasks/{task_id}",
            "/file-url",
            "task_name",
        )
    ):
        return {}
    result: dict[str, str] = {}
    mode = ""
    table = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(("视频任务", "视频模型", "Video tasks")):
            mode = "video_generation"
            table = False
        elif line.startswith(("图片任务", "图片模型", "Image tasks")):
            mode = "image_generation"
            table = False
        if line.startswith("| task_name |"):
            table = True
        elif not line.startswith("|"):
            table = False
        elif (
            table
            and mode
            and (match := re.match(r"^\| *\x60([a-zA-Z0-9_.-]+)\x60 *\|", line))
        ):
            result[match[1]] = mode
    return result


def is_missing_task(status: int, body: bytes) -> bool:
    """Whether a response has the task API's machine-readable 404 envelope."""
    if status != 404:
        return False
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError):
        return False
    return (
        isinstance(value, dict)
        and value.get("success") is False
        and value.get("error") in ("任务不存在", "Task not found")
    )
