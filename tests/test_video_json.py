import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import litellm
import pytest

from young_router.proxy import video_json


@pytest.mark.parametrize(
    "refusal,status,accept_json,expected_calls",
    [
        ("this video model requires JSON references", 400, True, 2),
        ("VIDEO_JSON_INVALID: invalid JSON body", 400, True, 2),
        ("请提交 JSON 素材链接 (request id: abc)", 400, True, 2),
        ("this video model requires JSON references", 400, False, 2),
        ("reference_image_urls requires public HTTPS URLs", 400, False, 1),
        ("unsupported video reference field", 400, False, 1),
        ("this video model requires JSON references", 502, False, 1),
    ],
)
def test_json_reference_retry_keeps_fields_and_only_follows_format_refusal(
    refusal, status, accept_json, expected_calls,
):
    video_json.install()
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["content-length"]))
            content_type = self.headers["content-type"]
            calls.append((self.path, content_type, body))
            success = content_type == "application/json" and accept_json
            self.send_response(200 if success else status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(
                {"id": "task_test", "object": "video", "status": "queued", "created_at": 1}
                if success else {"error": {"message": refusal}}
            ).encode())

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    async def submit():
        return await litellm.avideo_generation(
            model="openai/test-video", prompt="Keep first frame and identity",
            api_base=f"http://127.0.0.1:{server.server_port}/v1",
            api_key="test-key", seconds="5", timeout=5,
            num_retries=0,
        )

    try:
        if accept_json and status == 400:
            assert asyncio.run(submit()).status == "queued"
        else:
            with pytest.raises(Exception, match=refusal):
                asyncio.run(submit())
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()
    assert len(calls) == expected_calls
    assert calls[0][1].startswith("multipart/form-data;")
    assert {call[0] for call in calls} == {"/v1/videos"}
    if expected_calls == 2:
        assert calls[1][1] == "application/json"
        assert json.loads(calls[1][2]) == {
            "model": "test-video", "prompt": "Keep first frame and identity",
            "seconds": "5",
        }


@pytest.mark.parametrize("references", [
    {"first_frame": "https://example.com/scene.png",
     "reference_images": ["https://example.com/person.png", "https://example.com/outfit.png"]},
    {"image_list": [{"image_url": "https://example.com/scene.png", "type": "first_frame"},
                    {"image_url": "https://example.com/person.png"}],
     "video_list": [{"video_url": "https://example.com/motion.mp4"}]},
    {"images": ["https://example.com/person.png"],
     "videos": ["https://example.com/source.mp4"],
     "audios": ["https://example.com/voice.mp3"]},
])
def test_reference_json_is_not_silently_flattened_into_form_fields(references):
    video_json.install()
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["content-length"]))
            calls.append((self.headers["content-type"], body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "id": "task_test", "object": "video", "status": "queued", "created_at": 1,
            }).encode())

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def submit():
        return await litellm.avideo_generation(
            model="openai/test-video", prompt="Keep first frame and identity",
            api_base=f"http://127.0.0.1:{server.server_port}/v1",
            api_key="test-key", seconds="5", timeout=5,
            extra_body=references, num_retries=0,
        )

    try:
        assert asyncio.run(submit()).status == "queued"
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()
    assert len(calls) == 1
    assert calls[0][0] == "application/json"
    assert json.loads(calls[0][1]) == {
        "model": "test-video", "prompt": "Keep first frame and identity", "seconds": "5",
        **references,
    }
