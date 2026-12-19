from __future__ import annotations

import asyncio
import base64
from unittest.mock import AsyncMock

import litellm
import pytest

from young_router.proxy import task_media


def test_video_task_translation_uses_upstream_fields_and_native_video_response(
    monkeypatch,
):
    requests = []

    async def request(self, path="", files=None):
        requests.append((path, files))
        return {"task_id": "task_123", "status": "queued"}

    monkeypatch.setattr(task_media.Tasks, "request", request)
    response = asyncio.run(
        task_media.dispatch(
            "avideo_generation",
            prompt="A paper boat",
            model="minimax_h3_v2",
            api_base="https://www.runlive.top/mnmx/v1",
            api_key="test-key",
            seconds="4",
            size="1280x720",
            resolution="768p",
            input_reference=b"frame",
        )
    )
    assert response.id == "task_123"
    assert response.status == "queued"
    assert response.hidden_params["custom_llm_provider"] == "openai"
    parts = requests[0][1]
    assert parts["task_name"] == (None, "minimax_h3_v2")
    assert parts["duration"] == (None, "4")
    assert parts["resolution"] == (None, "1")
    assert parts["aspect_ratio"] == (None, "16:9 (Widescreen)")
    assert parts["first_frame"][0] == "first_frame.jpg"


def test_image_task_waits_for_a_completed_task_and_returns_image_response(monkeypatch):
    async def request(self, path="", files=None):
        assert files is not None
        return {"task_id": "image_42", "status": "completed"}

    monkeypatch.setattr(task_media.Tasks, "request", request)
    monkeypatch.setattr(
        task_media.Tasks, "result", AsyncMock(return_value=b"image bytes")
    )
    response = asyncio.run(
        task_media.dispatch(
            "aimage_generation",
            prompt="A red apple",
            model="gpt_image",
            api_base="https://www.runlive.top/mnmx/v1",
            api_key="test-key",
            size="1024x1024",
            response_format="b64_json",
        )
    )
    assert response.data[0].b64_json == base64.b64encode(b"image bytes").decode()


def test_reference_requirements_are_validated_before_submission():
    with pytest.raises(litellm.BadRequestError, match="ref_0"):
        task_media._files("minimax_h3_multi_ref", {})


def test_status_read_retries_only_rate_limited_get(monkeypatch):
    statuses = iter(
        [
            litellm.APIError(
                status_code=429, message="slow down", model="", llm_provider="openai"
            ),
            {"status": "completed"},
        ]
    )
    paths = []
    delays = []

    async def request(self, path="", files=None):
        paths.append((path, files))
        answer = next(statuses)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(task_media.Tasks, "request", request)
    monkeypatch.setattr(task_media.asyncio, "sleep", sleep)
    api = object.__new__(task_media.Tasks)
    assert asyncio.run(api.read("/task_123")) == {"status": "completed"}
    assert paths == [("/task_123", None), ("/task_123", None)]
    assert delays == [3]
