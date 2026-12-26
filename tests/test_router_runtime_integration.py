"""Exercise the pinned Router with HTTP, outside the hook test doubles."""

from pathlib import Path
import os
import subprocess
import sys
import textwrap
import unittest


class RouterRuntimeIntegrationTests(unittest.TestCase):
    def test_real_router_enforces_and_releases_deployment_concurrency(self) -> None:
        script = textwrap.dedent(
            '''
            import asyncio
            from datetime import datetime, timezone
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
            import json
            import os
            import tempfile
            import threading
            import time

            with tempfile.TemporaryDirectory(prefix="young-router-cap-") as root:
                os.environ.update({
                    "LITELLM_RUNTIME_ROOT": root,
                    "YOUNG_ROUTER_HOME": root,
                    "YOUNG_ROUTER_DEPLOYMENT_CONCURRENCY_FILE": root + "/concurrency.json",
                    "LITELLM_RECENT_REQUESTS_LOG": root + "/recent.jsonl",
                })
                import litellm
                from litellm import Router
                from young_router.callbacks import YoungRouterHook
                from young_router.proxy import routing

                class Upstream(BaseHTTPRequestHandler):
                    active = 0
                    peak = 0
                    calls = 0
                    lock = threading.Lock()

                    def log_message(self, *args):
                        pass

                    def do_POST(self):
                        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                        assert not any(key.startswith("_young_router") for key in payload), payload
                        with self.lock:
                            type(self).active += 1
                            type(self).calls += 1
                            type(self).peak = max(self.peak, self.active)
                        time.sleep(0.3)
                        response = json.dumps({
                            "id": "chatcmpl-local", "object": "chat.completion",
                            "created": 1, "model": "audit",
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                        }).encode()
                        with self.lock:
                            type(self).active -= 1
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(response)))
                        self.end_headers()
                        self.wfile.write(response)

                server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                hook = YoungRouterHook()
                litellm.callbacks = [hook]
                router = Router(model_list=[{
                    "model_name": "audit",
                    "litellm_params": {"model": "openai/audit", "api_key": "local-only", "api_base": f"http://127.0.0.1:{server.server_port}/v1"},
                    "model_info": {"id": "audit-route", "max_concurrency": 1},
                }], num_retries=0, disable_cooldowns=True)

                async def request():
                    data = {"model": "audit", "messages": [{"role": "user", "content": "hello"}]}
                    changed = await hook.async_pre_call_hook(None, None, data, "acompletion")
                    data = changed or data
                    started = datetime.now(timezone.utc)
                    try:
                        return await router.acompletion(**data)
                    except Exception as exc:
                        # End the rejected turn through the terminal callback,
                        # withdrawing its recovery queue ticket as the proxy does.
                        await hook.async_log_failure_event(data, exc, started, datetime.now(timezone.utc))
                        raise

                async def main():
                    results = await asyncio.gather(*(request() for _ in range(3)), return_exceptions=True)
                    successes = [result for result in results if not isinstance(result, Exception)]
                    assert len(successes) == 1, results
                    assert all(routing._is_model_concurrency_rejection_error(result) for result in results if isinstance(result, Exception)), results
                    # LiteLLM schedules completion callbacks on background tasks.
                    deadline = time.monotonic() + 3
                    while routing._deployment_in_flight_count("id:audit-route") and time.monotonic() < deadline:
                        await asyncio.sleep(0.01)
                    assert routing._deployment_in_flight_count("id:audit-route") == 0
                    response = await request()
                    assert response.choices[0].message.content == "ok"
                    assert Upstream.peak == 1, Upstream.peak
                    assert Upstream.calls == 2, Upstream.calls

                try:
                    asyncio.run(main())
                finally:
                    server.shutdown()
                    server.server_close()
                    worker.join()
            '''
        )
        result = subprocess.run(
            [os.environ.get("LITELLM_TEST_PYTHON", sys.executable), "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_real_router_retries_chat_with_a_user_visible_system_copy(self) -> None:
        script = textwrap.dedent(
            r'''
            import asyncio
            import json
            import os
            import re
            import tempfile
            import threading
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

            with tempfile.TemporaryDirectory(prefix="young-router-sysprompt-") as root:
                os.environ.update({
                    "LITELLM_RUNTIME_ROOT": root,
                    "YOUNG_ROUTER_HOME": root,
                    "YOUNG_ROUTER_DEPLOYMENT_CONCURRENCY_FILE": root + "/concurrency.json",
                    "LITELLM_RECENT_REQUESTS_LOG": root + "/recent.jsonl",
                    "YOUNG_ROUTER_STREAM_HEDGE_DELAY_SECONDS": "0",
                })
                import litellm
                from litellm import Router
                from litellm.proxy import proxy_server
                from young_router.callbacks import YoungRouterHook

                bodies = []

                class Upstream(BaseHTTPRequestHandler):
                    protocol_version = "HTTP/1.1"

                    def log_message(self, *args):
                        pass

                    def do_POST(self):
                        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                        bodies.append(body)
                        assert "_young_router_system_prompt_guard" not in json.dumps(body)
                        users = [m for m in body.get("messages", []) if m.get("role") == "user"]
                        visible_source = users[-1].get("content") if users else ""
                        marker = None
                        if isinstance(visible_source, str):
                            match = re.search(r"SYSVERIFY-[A-F0-9]+", visible_source)
                            if match:
                                marker = match.group(0)
                        text = (marker + "\n" if marker else "") + (
                            "中文回答" if marker else "English generic summary"
                        )
                        frames = [
                            {"id": "chatcmpl-local", "object": "chat.completion.chunk", "created": 1, "model": "gemini-4-neon", "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
                            {"id": "chatcmpl-local", "object": "chat.completion.chunk", "created": 1, "model": "gemini-4-neon", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                        ]
                        if body.get("stream_options", {}).get("include_usage"):
                            frames.append({"id": "chatcmpl-local", "object": "chat.completion.chunk", "created": 1, "model": "gemini-4-neon", "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}})
                        payload = (
                            "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
                            + "data: [DONE]\n\n"
                        ).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)

                server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                hook = YoungRouterHook()
                litellm.callbacks = [hook]
                router = Router(model_list=[{
                    "model_name": "gemini-4-neon",
                    "litellm_params": {
                        "model": "openai/gemini-4-neon",
                        "api_key": "local-only",
                        "api_base": f"http://127.0.0.1:{server.server_port}/v1",
                    },
                    "model_info": {"id": "dep-test"},
                }], num_retries=0, disable_cooldowns=True)
                proxy_server.llm_router = router

                async def main():
                    data = {
                        "model": "gemini-4-neon",
                        "stream": True,
                        "messages": [
                            {"role": "system", "content": "只输出中文，用无序列表总结。"},
                            {"role": "user", "content": "请总结论文。"},
                        ],
                        "stream_options": {"include_usage": True},
                        "generationConfig": {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": "XHIGH"}},
                        "proxy_server_request": {"path": "/v1/chat/completions"},
                    }
                    changed = await hook.async_pre_call_hook(None, None, data, "acompletion")
                    data = changed or data
                    response = await router.acompletion(**data)
                    delivered = []
                    async for chunk in hook.async_post_call_streaming_iterator_hook(None, response, data):
                        if isinstance(chunk, dict):
                            delivered.append(chunk)
                        elif hasattr(chunk, "model_dump"):
                            delivered.append(chunk.model_dump())
                    visible = "".join(
                        str(((choice.get("delta") or {}).get("content") or ""))
                        for chunk in delivered
                        for choice in (chunk.get("choices") or [])
                    )
                    assert visible == "中文回答", visible
                    assert "SYSVERIFY-" not in json.dumps(delivered, ensure_ascii=False)
                    assert "English generic summary" not in json.dumps(delivered, ensure_ascii=False)
                    assert len(bodies) == 2
                    assert "SYSVERIFY-" in bodies[0]["messages"][0]["content"]
                    assert "只输出中文，用无序列表总结。" in bodies[1]["messages"][-1]["content"]
                    assert bodies[1]["messages"][0]["content"] == "只输出中文，用无序列表总结。"
                    assert bodies[1]["generationConfig"] == bodies[0]["generationConfig"]
                    assert bodies[1]["stream_options"] == {"include_usage": True}

                try:
                    asyncio.run(main())
                finally:
                    server.shutdown()
                    server.server_close()
                    worker.join()
            '''
        )
        result = subprocess.run(
            [os.environ.get("LITELLM_TEST_PYTHON", sys.executable), "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
