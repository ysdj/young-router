from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.generic_tasks import (
    documented_task_models,
    is_missing_task,
    tasks_url,
)


def test_recognizes_explicit_task_api_roots_only() -> None:
    assert tasks_url("https://www.runlive.top/mnmx") == (
        "https://www.runlive.top/mnmx/api/v1/tasks"
    )
    assert tasks_url("https://api.example.test/api/v1/tasks") == (
        "https://api.example.test/api/v1/tasks"
    )
    assert tasks_url("https://api.example.test/v1") is None
    assert tasks_url("https://api.example.test") is None


def test_discovers_task_models_from_public_protocol_tables() -> None:
    mark = chr(96)
    doc = (
        "X-Card-Key POST /api/v1/tasks GET /api/v1/tasks/{task_id} /file-url\n"
        "Video tasks\n| task_name | use |\n|---|---|\n"
        + "| "
        + mark
        + "new_video"
        + mark
        + " | generate |\n"
        + "Image tasks\n| task_name | use |\n|---|---|\n"
        + "| "
        + mark
        + "new_image"
        + mark
        + " | generate |"
    ).encode()
    modes = documented_task_models(doc, "https://www.runlive.top/mnmx/api/v1/tasks")
    assert modes == {"new_video": "video_generation", "new_image": "image_generation"}
    assert documented_task_models(doc, "https://other.example/api/v1/tasks") == {}


def test_recognizes_only_task_not_found_envelope() -> None:
    assert is_missing_task(
        404, json.dumps({"success": False, "error": "任务不存在"}).encode()
    )
    assert not is_missing_task(404, b"not found")
    assert not is_missing_task(401, '{"success":false,"error":"任务不存在"}'.encode())
    assert not is_missing_task(404, '{"success":true,"error":"任务不存在"}'.encode())


def test_discovered_task_names_are_classified_by_their_official_tables() -> None:
    mark = chr(96)
    doc = (
        "X-Card-Key POST /api/v1/tasks GET /api/v1/tasks/{task_id} /file-url\n"
        "Video tasks\n| task_name | use |\n|---|---|\n"
        + "| "
        + mark
        + "minimax_h3_multi_ref"
        + mark
        + " | - |"
    ).encode()
    assert documented_task_models(doc, "https://www.runlive.top/mnmx/api/v1/tasks") == {
        "minimax_h3_multi_ref": "video_generation"
    }


def test_reachability_probe_uses_safe_task_lookup_not_generation() -> None:
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.command)
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write('{"success":false,"error":"任务不存在"}'.encode())

        def do_POST(self) -> None:
            requests.append(self.command)
            self.send_response(500)
            self.end_headers()

        def log_message(self, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = ProvidersModelsDomain._surface_probe(
            surface=ProvidersModelsDomain._VIDEO_PROBE_SURFACE,
            api_base=f"http://127.0.0.1:{server.server_port}/mnmx",
            credential="probe-key",
            model_name="custom-video-model",
            timeout=2,
        )
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()

    assert requests == ["GET"]
    assert result["available"] is True
    assert result["status"] == "ok"
    assert "probe-key" not in str(result["original_request"])
    assert result["original_request"]["url"].endswith(
        "/api/v1/tasks/ping-connectivity-check"
    )
