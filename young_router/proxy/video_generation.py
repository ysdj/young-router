from __future__ import annotations

import asyncio
import os
from urllib.parse import quote

from . import reasoning as _reasoning_module
from ..core.runtime_settings_schema import (
    VIDEO_GENERATION_TOOL_ENABLED_KEY,
    VIDEO_GENERATION_TOOL_ENABLED_DEFAULT,
)


def _video_generation_models() -> list[str]:
    """Return configured public routes whose upstream can generate video."""

    registry = _reasoning_module._reasoning_registry()
    return [
        name
        for name in registry.public_names()
        if registry.states_video_generation(registry.route_model_ids(name) or [name])
    ]


def _video_generation_tool_enabled() -> bool:
    value = os.environ.get(VIDEO_GENERATION_TOOL_ENABLED_KEY, "").strip().lower()
    if not value:
        return VIDEO_GENERATION_TOOL_ENABLED_DEFAULT == "1"
    return value not in {"0", "false", "off", "no", "disabled"}


async def create_and_wait(
    request_body,
    wait_seconds,
    user_api_key_dict,
    request=None,
    call=None,
):
    from fastapi import Response
    from litellm.proxy.video_endpoints.endpoints import (
        video_content,
        video_generation,
        video_status,
    )
    from . import state as _state_module
    from .generation_tools import (
        MediaFailure,
        _as_dict,
        _materialize_video_result,
        _remember_async_generation_call_id,
        _remember_status_call_id,
        internal_request,
    )

    model = request_body["model"]
    create_call_id = _remember_async_generation_call_id()
    settled = False

    def settle(status: str, error=None) -> None:
        nonlocal settled
        if settled:
            return
        settled = True
        _state_module._settle_async_request(
            create_call_id,
            status=status,
            error=error,
        )

    try:
        create_response = await video_generation(
            internal_request(
                request_body,
                path="/v1/videos",
                call_id=create_call_id,
            ),
            Response(),
            input_reference=None,
            user_api_key_dict=user_api_key_dict,
        )

        created = _as_dict(create_response)
        if created is None:
            raise MediaFailure("video_response_unreadable")
        task_id = created.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise MediaFailure("video_response_missing_task_id")
        task_path = f"/v1/videos/{quote(task_id, safe='')}"

        deadline = asyncio.get_running_loop().time() + wait_seconds
        task = created
        poll_delay = 5.0
        while task.get("status") in {"queued", "in_progress", "processing"}:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_delay, remaining))
            poll_delay = min(poll_delay * 2.0, 20.0)
            try:
                status_response = await video_status(
                    task_id,
                    internal_request(
                        path=task_path,
                        call_id=_remember_status_call_id(),
                    ),
                    Response(),
                    user_api_key_dict=user_api_key_dict,
                )
                updated = _as_dict(status_response)
            except Exception as exc:
                raise MediaFailure("video_status_unavailable") from exc
            if updated is None:
                raise MediaFailure("video_status_response_unreadable")
            task = updated

        status = str(task.get("status") or "unknown")
        content_path = f"{task_path}/content"
        if status == "completed":
            try:
                content_response = await video_content(
                    task_id,
                    internal_request(
                        path=content_path,
                        call_id=_remember_status_call_id(),
                    ),
                    Response(),
                    user_api_key_dict=user_api_key_dict,
                )
                body = getattr(content_response, "body", None)
                content = (
                    bytes(body) if isinstance(body, (bytes, bytearray)) else b""
                )
            except Exception as exc:
                raise MediaFailure("video_content_download_failed") from exc
            if not content:
                raise MediaFailure("video_content_download_failed")
            saved_path = _materialize_video_result(content, request, call)
            if saved_path is None:
                raise MediaFailure("video_content_save_failed")
            settle("success")
            return (
                "Video generation completed successfully. The video file is "
                f"ready.\n\n![Video](<{saved_path}>)"
            )

        if status == "failed":
            task_error = task.get("error")
            detail = None
            if isinstance(task_error, dict):
                detail = task_error.get("message") or task_error.get("code")
            elif isinstance(task_error, str):
                detail = task_error
            failure = {"reason": "video_generation_failed"}
            if isinstance(detail, str) and detail.strip():
                failure["detail"] = detail.strip()[:200]
            settle("failure", failure)
            raise MediaFailure(
                "video_generation_failed"
                + (f": {detail.strip()[:200]}" if isinstance(detail, str) and detail.strip() else "")
            )

        settle("queued")
        return (
            f"Video generation is still {status}. The video task has not "
            "finished yet; no video file is ready."
        )
    except MediaFailure as exc:
        settle("failure", {"reason": str(exc)[:200]})
        raise
    except Exception as exc:
        settle("failure", {"reason": "video_generation_failed"})
        raise exc
