from __future__ import annotations

import os
from typing import Any, Optional

from . import request_context as _request_context_module
from . import reasoning as _reasoning_module
from ..core.runtime_settings_schema import (
    VIDEO_GENERATION_GUIDANCE_ENABLED_DEFAULT,
    VIDEO_GENERATION_GUIDANCE_ENABLED_KEY,
)

from .base import _CODEX_COMPACTION_CAPABILITY_PROBE_METADATA_KEY


def _video_generation_models() -> list[str]:
    """Return configured public routes whose upstream can generate video."""

    registry = _reasoning_module._reasoning_registry()
    return [
        name
        for name in registry.public_names()
        if registry.states_video_generation(
            registry.route_model_ids(name) or [name]
        )
    ]


def _video_generation_guidance_enabled() -> bool:
    value = os.environ.get(VIDEO_GENERATION_GUIDANCE_ENABLED_KEY, "").strip().lower()
    if not value:
        return VIDEO_GENERATION_GUIDANCE_ENABLED_DEFAULT == "1"
    return value not in {"0", "false", "off", "no", "disabled"}


def _video_generation_guidance_text() -> str | None:
    """Describe the Videos API when this router has a video-generation route."""

    if not _video_generation_guidance_enabled() or not _video_generation_models():
        return None
    return (
        "Video generation is available through the OpenAI-compatible "
        "Videos API when the caller's API key can access a video model. To create "
        "a video, call POST on the same gateway at /v1/videos (or append "
        "/videos to a configured base URL that already ends in /v1). Send the "
        "same Bearer API key and a JSON body such as "
        '{"model":"<video model id from this key\'s GET /v1/models response>",'
        '"prompt":"<video description>"}. '
        "Some models require additional parameters such as duration, aspect_ratio, "
        "reference_image_urls, or reference_videos; when the model refuses the "
        "request naming a missing or unsupported parameter, adjust that parameter "
        "and retry instead of silently switching models. "
        "The create call returns a queued video task with an id and status. Poll "
        "GET on the same gateway at /v1/videos/{id} with the same Bearer API key "
        "until status is completed (queued and in_progress mean it is still "
        "running; failed means it failed and the error should be reported). Then "
        "download the finished video with GET on the same gateway at "
        "/v1/videos/{id}/content with the same Bearer API key and save the returned "
        "video bytes as a local video file. If only a URL is available, save it as "
        "a local video file first. If the selected model supports remixing an "
        "existing video, call POST on the same gateway at /v1/videos/{id}/remix "
        "with a prompt and the same Bearer API key; if the selected model rejects "
        "that operation, report the error instead of silently generating a new "
        "video from scratch. Use a video-generation model id visible to that key. "
        "Read the returned video from the content endpoint or a URL returned in "
        "the task response. Only say a video was generated after the task "
        "completes and the API returns video content or a URL. If this client "
        "cannot make HTTP/API calls, give the caller these request details instead "
        "of claiming to have generated the video."
    )


def _video_generation_guidance_present(value: Any) -> bool:
    if isinstance(value, str):
        return "Video generation is available" in value
    if isinstance(value, list):
        return any(_video_generation_guidance_present(item) for item in value)
    if isinstance(value, dict):
        return any(
            _video_generation_guidance_present(item)
            for key, item in value.items()
            if key in {"content", "text"}
        )
    return False


def _video_generation_with_guidance(
    request_data: Optional[dict],
    call_type: Any = None,
) -> Optional[dict]:
    """Add the YR Videos API instructions to a chat or assistant request."""

    if not isinstance(request_data, dict):
        return None
    if _request_context_module._request_metadata_flag(
        request_data, _CODEX_COMPACTION_CAPABILITY_PROBE_METADATA_KEY
    ):
        return None
    request_call_type = str(
        request_data.get("call_type") or call_type or ""
    ).strip().lower().rsplit(".", 1)[-1]
    if request_call_type.lstrip("_") in {
        "video_generation",
        "avideo_generation",
        "video_status",
        "avideo_status",
        "video_content",
        "avideo_content",
        "video_list",
        "avideo_list",
        "video_remix",
        "avideo_remix",
    }:
        return None
    guidance = _video_generation_guidance_text()
    if guidance is None:
        return None

    proxy_request_values = [request_data.get("proxy_server_request")]
    for key in ("litellm_params", "litellm_metadata", "metadata"):
        container = request_data.get(key)
        if isinstance(container, dict):
            proxy_request_values.append(container.get("proxy_server_request"))
    for proxy_request in proxy_request_values:
        path = (
            proxy_request.get("path") or proxy_request.get("url")
            if isinstance(proxy_request, dict)
            else getattr(proxy_request, "path", None) or getattr(proxy_request, "url", None)
        )
        if isinstance(path, str):
            lowered = path.lower()
            if "/v1/videos" in lowered or "/videos/" in lowered or lowered.rstrip("/").endswith("/videos"):
                return None

    if request_call_type in {"responses", "aresponses"}:
        instructions = request_data.get("instructions")
        if _video_generation_guidance_present(instructions):
            return None
        if instructions is not None and not isinstance(instructions, str):
            return None
        updated = request_data.copy()
        if isinstance(instructions, str):
            updated["instructions"] = (
                f"{instructions.rstrip()}\n\n{guidance}"
                if instructions.strip()
                else guidance
            )
        else:
            updated["instructions"] = guidance
        return updated

    if request_call_type in {"messages", "amessages", "anthropic", "anthropic_messages"}:
        system = request_data.get("system")
        if _video_generation_guidance_present(system):
            return None
        if system is not None and not isinstance(system, (str, list)):
            return None
        updated = request_data.copy()
        if isinstance(system, list):
            updated["system"] = [*system, {"type": "text", "text": guidance}]
        else:
            updated["system"] = (
                f"{system.rstrip()}\n\n{guidance}"
                if isinstance(system, str) and system.strip()
                else guidance
            )
        return updated

    messages = request_data.get("messages")
    if not isinstance(messages, list):
        return None
    if any(
        isinstance(message, dict)
        and message.get("role") in {"system", "developer"}
        and _video_generation_guidance_present(message.get("content"))
        for message in messages
    ):
        return None
    updated = request_data.copy()
    updated["messages"] = [
        {"role": "system", "content": guidance},
        *messages,
    ]
    return updated
