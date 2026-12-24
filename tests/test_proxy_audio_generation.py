from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from young_router.proxy import audio_generation as audio_generation
from young_router.proxy import audio_generation_endpoint as endpoint


def _deployment() -> dict[str, object]:
    return {
        "model_name": "seed-audio-1.5",
        "litellm_params": {
            "model": "openai/MF-SeedAudio-1.5-Video",
            "api_base": "https://provider.test/v1",
            "api_key": "upstream-secret",
        },
        "model_info": {"id": "deploy-1"},
    }


class _Registry:
    def __init__(self, deployment: dict[str, object]) -> None:
        self.deployment_value = deployment

    def deployments(self, model_name: str | None = None) -> list[dict[str, object]]:
        if model_name in (None, self.deployment_value["model_name"]):
            return [self.deployment_value]
        return []

    def deployment(self, deployment_id: str) -> dict[str, object] | None:
        info = self.deployment_value["model_info"]
        if isinstance(info, dict) and info.get("id") == deployment_id:
            return self.deployment_value
        return None


class _Router:
    def __init__(self) -> None:
        self.deployment_value = _deployment()
        self.registry_value = _Registry(self.deployment_value)
        self.pick_args: tuple[str, dict[str, object]] | None = None

    def registry(self) -> _Registry:
        return self.registry_value

    async def async_get_available_deployment(
        self,
        *,
        model: str,
        request_kwargs: dict[str, object],
    ) -> dict[str, object]:
        self.pick_args = (model, request_kwargs)
        return self.deployment_value


def _json(response: endpoint.ResponseResult) -> dict[str, object]:
    return json.loads(response.body)


class AudioGenerationEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_maps_public_model_and_wraps_task_id(self) -> None:
        router = _Router()
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            assert str(request.url) == "https://provider.test/v1/audio/generations"
            assert request.headers["authorization"] == "Bearer upstream-secret"
            body = json.loads(request.content)
            assert body["model"] == "MF-SeedAudio-1.5-Video"
            assert body["prompt"] == "用 @audio1 为 @video1 配音"
            assert body["audios"] == ["https://files.test/voice.wav"]
            assert body["videos"] == ["https://files.test/clip.mp4"]
            return httpx.Response(
                202,
                json={"id": "task_abc", "status": "queued", "progress": 0},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with (
                patch.object(endpoint, "_authorize_model", AsyncMock(return_value=None)),
                patch.object(
                    endpoint.audios,
                    "_audio_generation_models",
                    return_value=["seed-audio-1.5"],
                ),
            ):
                result = await endpoint.create_audio(
                    {
                        "model": "seed-audio-1.5",
                        "prompt": "用 @audio1 为 @video1 配音",
                        "audios": ["https://files.test/voice.wav"],
                        "videos": ["https://files.test/clip.mp4"],
                    },
                    router=router,
                    auth=object(),
                    client=client,
                    public_base_url="http://gw.test/",
                )

        assert len(seen) == 1
        assert router.pick_args is not None and router.pick_args[0] == "seed-audio-1.5"
        assert result.status == 202
        payload = _json(result)
        assert endpoint.decode_task_id(payload["id"]) == {
            "d": "deploy-1",
            "m": "seed-audio-1.5",
            "i": "task_abc",
        }

    async def test_create_routes_voice_text_to_the_text_upstream_model(self) -> None:
        router = _Router()
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            body = json.loads(request.content)
            assert body["model"] == "MF-SeedAudio-1.5-Text"
            assert body["mode"] == "voice_text"
            return httpx.Response(
                202,
                json={"id": "task_text", "status": "queued", "progress": 0},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with (
                patch.object(endpoint, "_authorize_model", AsyncMock(return_value=None)),
                patch.object(
                    endpoint.audios,
                    "_audio_generation_models",
                    return_value=["seed-audio-1.5"],
                ),
            ):
                result = await endpoint.create_audio(
                    {
                        "model": "seed-audio-1.5",
                        "mode": "voice_text",
                        "prompt": "用清晰女声说一句你好",
                        "audios": ["https://files.test/voice.wav"],
                    },
                    router=router,
                    auth=object(),
                    client=client,
                    public_base_url="http://gw.test/",
                )

        assert len(seen) == 1
        assert result.status == 202

    async def test_status_rewrites_completed_result_url_to_gateway(self) -> None:
        router = _Router()
        public_id = endpoint.encode_task_id("deploy-1", "seed-audio-1.5", "task_abc")
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            assert str(request.url) == "https://provider.test/v1/audio/generations/task_abc"
            return httpx.Response(
                200,
                json={
                    "id": "task_abc",
                    "status": "completed",
                    "progress": 100,
                    "result_url": "https://provider.test/v1/tasks/task_abc/artifacts/output/content",
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(endpoint, "_authorize_model", AsyncMock(return_value=None)):
                result = await endpoint.get_audio_status(
                    public_id,
                    router=router,
                    auth=object(),
                    client=client,
                    public_base_url="http://gw.test/",
                )

        assert len(seen) == 1
        payload = _json(result)
        assert payload["id"] == public_id
        assert payload["result_url"] == (
            f"http://gw.test/v1/audio/generations/{public_id}/content"
        )

    async def test_content_downloads_completed_audio_and_preserves_type(self) -> None:
        router = _Router()
        public_id = endpoint.encode_task_id("deploy-1", "seed-audio-1.5", "task_abc")
        audio_bytes = b"ID3\x04\x00\x00\x00\x00\x00\x00test-mp3"
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            if request.url.path.endswith("/audio/generations/task_abc"):
                return httpx.Response(
                    200,
                    json={
                        "id": "task_abc",
                        "status": "completed",
                        "progress": 100,
                        "result_url": "https://provider.test/v1/tasks/task_abc/artifacts/output/content",
                    },
                )
            if request.url.path.endswith("/tasks/task_abc/artifacts/output/content"):
                assert request.headers["authorization"] == "Bearer upstream-secret"
                return httpx.Response(
                    200,
                    headers={"content-type": "audio/mpeg"},
                    content=audio_bytes,
                )
            raise AssertionError(str(request.url))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(endpoint, "_authorize_model", AsyncMock(return_value=None)):
                result = await endpoint.download_audio(
                    public_id,
                    router=router,
                    auth=object(),
                    client=client,
                )

        assert seen == [
            "https://provider.test/v1/audio/generations/task_abc",
            "https://provider.test/v1/tasks/task_abc/artifacts/output/content",
        ]
        assert result.status == 200
        assert result.content_type == "audio/mpeg"
        assert result.body == audio_bytes

    async def test_download_redirect_drops_gateway_upstream_auth(self) -> None:
        router = _Router()
        public_id = endpoint.encode_task_id("deploy-1", "seed-audio-1.5", "task_abc")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/audio/generations/task_abc"):
                return httpx.Response(
                    200,
                    json={
                        "id": "task_abc",
                        "status": "completed",
                        "result_url": "https://provider.test/v1/tasks/task_abc/content",
                    },
                )
            if request.url.host == "provider.test":
                return httpx.Response(
                    302,
                    headers={"location": "https://cdn.test/signed/output.mp3?token=abc"},
                )
            assert request.url.host == "cdn.test"
            assert "authorization" not in request.headers
            return httpx.Response(
                200,
                headers={"content-type": "audio/mpeg"},
                content=b"audio",
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
        ) as client:
            with patch.object(endpoint, "_authorize_model", AsyncMock(return_value=None)):
                result = await endpoint.download_audio(
                    public_id,
                    router=router,
                    auth=object(),
                    client=client,
                )

        assert result.status == 200
        assert result.body == b"audio"

    async def test_not_ready_task_returns_409_with_poll_interval(self) -> None:
        router = _Router()
        public_id = endpoint.encode_task_id("deploy-1", "seed-audio-1.5", "task_abc")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"id": "task_abc", "status": "in_progress", "progress": 40},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(endpoint, "_authorize_model", AsyncMock(return_value=None)):
                result = await endpoint.download_audio(
                    public_id,
                    router=router,
                    auth=object(),
                    client=client,
                )

        assert result.status == 409
        assert _json(result)["error"]["code"] == "audio_not_ready"
        assert result.headers == {"retry-after": "5"}

    async def test_create_passes_upstream_error_once_without_retry(self) -> None:
        router = _Router()
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                400,
                json={"error": {"message": "reference audio must be 2-30 seconds"}},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with (
                patch.object(endpoint, "_authorize_model", AsyncMock(return_value=None)),
                patch.object(
                    endpoint.audios,
                    "_audio_generation_models",
                    return_value=["seed-audio-1.5"],
                ),
            ):
                result = await endpoint.create_audio(
                    {"model": "seed-audio-1.5", "prompt": "test"},
                    router=router,
                    auth=object(),
                    client=client,
                    public_base_url="http://gw.test/",
                )

        assert calls == 1
        assert result.status == 400
        assert _json(result) == {
            "error": {"message": "reference audio must be 2-30 seconds"}
        }

    async def test_tampered_task_model_mismatch_is_not_forwarded(self) -> None:
        router = _Router()
        public_id = endpoint.encode_task_id("deploy-1", "other-audio", "task_abc")

        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("no upstream call expected")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(endpoint, "_authorize_model", AsyncMock(return_value=None)):
                result = await endpoint.get_audio_status(
                    public_id,
                    router=router,
                    auth=object(),
                    client=client,
                    public_base_url="http://gw.test/",
                )

        assert result.status == 404
        assert _json(result)["error"]["code"] == "audio_task_not_found"


def test_audio_guide_offers_modes_without_requiring_video() -> None:
    text = audio_generation.guide(["seed-audio-1.5"])

    assert "Audio model IDs: seed-audio-1.5." in text
    assert "seed-audio-1.5 (voice_video)" not in text
    assert "not every mode needs a video" in text
    assert "`voice_text`" in text
    assert "`voice_video`" in text
    assert "`voice_translation`" in text
    assert "Young Router" not in text
    assert "adds one 4-120s video" in text
    assert "1-5 reference audios" in text
    assert "public HTTPS" in text
    assert "prefer a local tunnel you run" in text
    assert "Cloudflare Tunnel" in text
    assert "localhost.run" in text
    assert "Pinggy" in text
    assert "Litterbox" in text
    assert "tmpfile.link" in text
    assert "typically need media references" in text
    assert "produce spoken audio" in text
    assert "prefer the API's generated audio" in text
    assert "clear speech" in text
    assert "without a video" in text
    assert "a prompt alone usually isn't enough" in text
    assert "same id again is safer" in text
    assert "usually best to submit once" in text
    assert "GET /v1/audio/generations/{id}" in text
    assert "result_url" in text
    assert "WAV/MP3" in text
