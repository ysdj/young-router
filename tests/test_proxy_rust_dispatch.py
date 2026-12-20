from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


class RustDispatchTests(unittest.TestCase):
    def run_router_probe(self, code: str) -> None:
        # Hook tests install a fake LiteLLM in sys.modules. Exercise the
        # installed Router in a fresh process, mocking only the provider call.
        with tempfile.TemporaryDirectory() as state:
            result = subprocess.run(
                [os.environ.get("LITELLM_TEST_PYTHON") or sys.executable, "-c", textwrap.dedent(code)],
                cwd=Path(__file__).resolve().parents[1],
                env={**os.environ, "LITELLM_RUNTIME_ROOT": state, "LITELLM_LOCAL_MODEL_COST_MAP": "True"},
                capture_output=True, text=True, timeout=90,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_audio_tool_preview_repairs_a_wav_mislabeled_as_mp3(self) -> None:
        self.run_router_probe('''
            import asyncio
            import base64
            import copy
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.callbacks import image_generation_routing_hook

            litellm.callbacks = [image_generation_routing_hook]
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/fixture", "api_key": "sk-fake"},
                "model_info": {"id": "wav-route", "upstream_url_surface": "openai/responses"},
            }], num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router
            wav = bytes([82, 73, 70, 70, 4, 0, 0, 0, 87, 65, 86, 69, 102, 109, 116, 32])
            preview = {"type": "input_audio", "audio_url": "data:audio/mpeg;base64," + base64.b64encode(wav).decode()}
            request = {
                "model": "probe",
                "input": [
                    {"role": "user", "content": "Listen to the generated narration."},
                    {"type": "custom_tool_call_output", "call_id": "preview", "output": [
                        {"type": "input_text", "text": "Preview generated as female.mp3"}, preview,
                    ]},
                    {"role": "user", "content": "You are performing a CONTEXT CHECKPOINT COMPACTION."},
                ],
                "client_metadata": {"x-codex-turn-metadata": '{"request_kind":"compaction"}'},
            }
            original = copy.deepcopy(request["input"])

            async def main():
                calls = []

                async def provider(**kwargs):
                    data = next(part["audio_url"] for item in kwargs["input"]
                                if item.get("type") == "custom_tool_call_output"
                                for part in item.get("output", []) if part.get("type") == "input_audio")
                    calls.append(data)
                    if data.startswith("data:audio/mpeg;"):
                        raise litellm.BadRequestError(
                            message="We couldn't read the audio input. invalid_audio_data",
                            model="fixture", llm_provider="openai",
                        )
                    return {"status": "completed", "output": []}

                with patch.object(litellm, "aresponses", provider):
                    result = await router.aresponses(**request)
                assert result["output"] == [], result
                assert calls == ["data:audio/wav;base64," + base64.b64encode(wav).decode()], calls
                assert request["input"] == original

            asyncio.run(main())
        ''')

    def test_codex_can_resume_after_an_old_tool_audio_preview_is_refused(self) -> None:
        self.run_router_probe('''
            import asyncio
            import copy
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import audio_input

            litellm.callbacks = [image_generation_routing_hook]
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/fixture", "api_key": "sk-fake"},
                "model_info": {"id": "relay", "upstream_url_surface": "openai/responses"},
            }], num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router
            audio = {"type": "input_audio", "audio_url": "data:audio/mpeg;base64,ZmFrZQ=="}
            items = [
                {"role": "user", "type": "message", "content": "sample this music"},
                {"type": "custom_tool_call_output", "call_id": "earlier", "output": [
                    {"type": "input_text", "text": "Saved audio preview to a local file"}, audio,
                ]},
                {"role": "user", "type": "message", "content": "continue"},
            ]
            original = copy.deepcopy(items)

            async def main():
                calls = []

                async def provider(**kwargs):
                    calls.append(kwargs["input"])
                    if audio_input.has_audio(kwargs):
                        raise litellm.BadRequestError(
                            message="User subscription sharing supports text, image, and file input. "
                                    "Remove unsupported content or use an API key instead.",
                            model="fixture", llm_provider="openai",
                        )
                    return {"status": "completed", "output": []}

                with patch.object(litellm, "aresponses", provider):
                    result = await router.aresponses(model="probe", input=items, client_metadata={
                        "x-codex-turn-metadata": "probe",
                    })
                    assert result["output"] == [], result
                    assert len(calls) == 2, calls
                    assert audio_input.has_audio({"input": calls[0]}), calls
                    assert not audio_input.has_audio({"input": calls[1]}), calls
                    assert calls[1][-1] == original[-1], calls
                    retained = next(i for i in calls[1] if i.get("call_id") == "earlier")
                    assert retained["output"][0] == original[1]["output"][0], retained
                    assert "unavailable on this route" in retained["output"][1]["text"], retained
                    assert items == original, items

                    calls.clear()
                    await router.aresponses(model="probe", input=items, client_metadata={
                        "x-codex-turn-metadata": "probe",
                    })
                    assert len(calls) == 1 and not audio_input.has_audio({"input": calls[0]}), calls
                    calls.clear()
                    current = [*items, {"role": "user", "content": [audio]}]
                    result = await router.aresponses(model="probe", input=current, client_metadata={
                        "x-codex-turn-metadata": "probe",
                    })
                    assert not calls, calls
                    assert result["output"][0]["content"][0]["text"] == audio_input.UNAVAILABLE_MESSAGE

            asyncio.run(main())
        ''')

    def test_text_compaction_retries_same_route_without_historical_audio(self) -> None:
        self.run_router_probe('''
            import asyncio
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import audio_input

            litellm.callbacks = [image_generation_routing_hook]
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/fixture", "api_key": "sk-fake"},
                "model_info": {"id": "compaction-route", "upstream_url_surface": "openai/responses"},
            }], num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router
            audio = {"type": "input_audio", "audio_url": "data:audio/mpeg;base64,ZmFrZQ=="}
            request = {
                "model": "probe",
                "input": [
                    {"role": "user", "content": "listen to this clip"},
                    {"type": "custom_tool_call_output", "call_id": "preview", "output": [
                        {"type": "input_text", "text": "Transcript: a short greeting"}, audio,
                    ]},
                    {"role": "user", "content": "You are performing a CONTEXT CHECKPOINT COMPACTION."},
                ],
                "client_metadata": {
                    "x-codex-turn-metadata": '{"request_kind":"compaction"}',
                },
            }

            async def main():
                calls = []

                async def provider(**kwargs):
                    calls.append(kwargs["input"])
                    if audio_input.has_audio(kwargs):
                        raise litellm.BadRequestError(
                            message="User subscription sharing supports text, image, and file input. "
                                    "Remove unsupported content or use an API key instead.",
                            model="fixture", llm_provider="openai",
                        )
                    return {"status": "completed", "output": []}

                with patch.object(litellm, "aresponses", provider):
                    result = await router.aresponses(**request)
                assert result["output"] == [], result
                assert len(calls) == 2, calls
                assert audio_input.has_audio({"input": calls[0]}), calls
                assert not audio_input.has_audio({"input": calls[1]}), calls
                latest = next(item for item in reversed(calls[1]) if item.get("role") == "user")
                assert "CONTEXT CHECKPOINT COMPACTION" in str(latest), latest
                output = next(item for item in calls[1] if item.get("call_id") == "preview")
                assert output["output"][0]["text"] == "Transcript: a short greeting", output
                assert "unavailable on this route" in output["output"][1]["text"], output
                assert "compaction-route" in audio_input.blocked_deployments()

            asyncio.run(main())
        ''')

    def test_audio_refusal_moves_to_a_peer_and_remembers_only_audio_requests(self) -> None:
        self.run_router_probe('''
            import asyncio
            import copy
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import audio_input

            litellm.callbacks = [image_generation_routing_hook]
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/fixture", "api_key": "sk-fake", "order": order},
                "model_info": {"id": route},
            } for order, route in enumerate(("refuses", "supports"))],
                num_retries=2, disable_cooldowns=True)
            proxy_server.llm_router = router
            audio = [{"type": "custom_tool_call_output", "call_id": "audio-tool", "output": [
                {"type": "input_audio", "audio_url": "data:audio/mpeg;base64,ZmFrZQ=="},
            ]}]
            original = copy.deepcopy(audio)

            async def main():
                calls = []

                async def provider(**kwargs):
                    route = kwargs["model_info"]["id"]
                    calls.append(route)
                    if audio_input.has_audio(kwargs):
                        assert kwargs["input"] == original, kwargs["input"]
                        if route == "refuses":
                            raise litellm.BadRequestError(
                                message="Audio input is not supported by this model.",
                                model="fixture", llm_provider="openai",
                            )
                    return {"status": "completed", "output": []}

                with patch.object(litellm, "aresponses", provider):
                    await router.aresponses(model="probe", input=audio)
                    assert calls == ["refuses", "supports"], calls
                    assert audio_input.blocked_deployments() == {"refuses"}
                    await router.aresponses(model="probe", input=audio)
                    assert calls == ["refuses", "supports", "supports"], calls
                    await router.aresponses(model="probe", input="ordinary text")
                    assert calls[-1] == "refuses", calls
                    assert audio == original, audio

            asyncio.run(main())
        ''')

    def test_all_audio_refusals_complete_with_a_notice_including_required_tools(self) -> None:
        self.run_router_probe('''
            import asyncio
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import audio_input

            litellm.callbacks = [image_generation_routing_hook]
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/fixture", "api_key": "sk-fake", "order": order},
                "model_info": {"id": route},
            } for order, route in enumerate(("first", "second"))],
                num_retries=2, disable_cooldowns=True)
            proxy_server.llm_router = router
            request = {"model": "probe", "input": [{"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": "ZmFrZQ==", "format": "mp3"}},
            ]}]}

            async def main():
                calls = []

                async def provider(**kwargs):
                    calls.append(kwargs["model_info"]["id"])
                    raise litellm.BadRequestError(
                        message="Audio input is not supported by this model.",
                        model="fixture", llm_provider="openai",
                    )

                with patch.object(litellm, "aresponses", provider):
                    response = await router.aresponses(**request)
                    assert response["status"] == "completed", response
                    assert response["output"][0]["content"][0]["text"] == audio_input.UNAVAILABLE_MESSAGE
                    assert calls == ["first", "second"], calls
                    response = await router.aresponses(**request)
                    assert response["status"] == "completed", response
                    assert calls == ["first", "second"], calls
                    streamed = {**request, "stream": True, "tool_choice": "required", "tools": [{
                        "type": "function", "name": "fixture_tool", "parameters": {"type": "object"},
                    }]}
                    response = await router.aresponses(**streamed)
                    events = [event async for event in image_generation_routing_hook.async_post_call_streaming_iterator_hook(
                        None, response, streamed,
                    )]
                    assert events[-1]["type"] == "response.completed", events
                    assert events[-1]["response"]["status"] == "completed", events[-1]
                    assert events[-1]["response"]["output"][0]["phase"] == "final_answer"
                    assert [event["sequence_number"] for event in events] == list(range(1, len(events) + 1))
                    assert calls == ["first", "second"], calls

            asyncio.run(main())
        ''')

    def test_audio_memory_expires_and_reads_runtime_changes_across_processes(self) -> None:
        self.run_router_probe('''
            import os
            import subprocess
            import sys
            from pathlib import Path
            from unittest.mock import patch

            from young_router.proxy import audio_input, routing

            settings = Path(os.environ["LITELLM_RUNTIME_ROOT"]) / "runtime-settings.env"
            key = "YOUNG_ROUTER_AUDIO_INPUT_UNSUPPORTED_MINUTES"
            settings.write_text(f"{key}=1\\n")
            with patch.object(audio_input.time, "time", return_value=1000):
                audio_input.remember_refusal("first")
                token = audio_input.refusals.set(set())
                try:
                    audio_input.remember_refusal("second")
                    settings.write_text(f"{key}=0\\n")
                    assert audio_input.blocked_deployments() == {"second"}
                finally:
                    audio_input.refusals.reset(token)
                assert audio_input.blocked_deployments() == set()
            settings.write_text(f"{key}=1\\n")
            with patch.object(audio_input.time, "time", return_value=1060):
                assert audio_input.blocked_deployments() == set()
            settings.write_text(f"{key}=2\\n")
            with patch.object(audio_input.time, "time", return_value=1060):
                assert audio_input.blocked_deployments() == {"first", "second"}
            child = subprocess.run([sys.executable, "-c",
                "from young_router.proxy import audio_input; "
                "audio_input.time.time = lambda: 1060; "
                "assert audio_input.blocked_deployments() == {'first', 'second'}"
            ], capture_output=True, text=True, timeout=15)
            assert child.returncode == 0, child.stderr

            class Failure(Exception):
                status_code = 400

            assert routing._is_audio_input_unsupported_error(Failure("Audio input is not supported by this model."))
            for message in ("Invalid audio format", "Authentication failed", "Request timed out"):
                assert not routing._is_audio_input_unsupported_error(Failure(message))
            failure = Failure("Audio input is not supported by this model.")
            failure.status_code = 503
            assert not routing._is_audio_input_unsupported_error(failure)
            assert not audio_input.has_audio({"input": [{"type": "custom_tool_call_output", "output": "source contains input_audio"}]})
        ''')

    def test_responses_replay_keeps_codex_local_tools_after_losing_the_http_path(self) -> None:
        self.run_router_probe('''
            import asyncio
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.proxy import patches, streaming

            patches.install_all()
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/fixture", "api_base": "https://relay.example/v1", "api_key": "sk-fake"},
                "model_info": {"id": "peer", "upstream_protocol_mode": "fallback", "upstream_url_surface": "openai/chat"},
            }], num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router

            permissions = {"type": "message", "role": "developer", "content": [
                {"type": "input_text", "text": "<permissions instructions>Use the local tools under the client policy.</permissions instructions>"},
            ]}
            declarations = {"type": "additional_tools", "tools": [{
                "type": "namespace", "name": "functions", "description": "Local tools", "tools": [
                    {"type": "function", "name": "exec_command", "parameters": {"type": "object"}},
                    {"type": "custom", "name": "apply_patch", "format": {"type": "text"}},
                ],
            }]}
            original = {
                "model": "probe", "input": [declarations, permissions, {"role": "user", "content": "Edit a fixture."}],
                "stream": True, "tool_choice": "auto",
                "proxy_server_request": {"path": "/v1/responses", "headers": {"originator": "Codex Desktop"}},
            }
            payload = streaming._build_streaming_error_fallback_payload(original, method_name="aresponses")
            dispatched = streaming._streaming_error_fallback_dispatch_kwargs(payload)
            assert "proxy_server_request" not in dispatched and "call_type" not in dispatched

            async def main():
                seen = []

                async def provider(**kwargs):
                    seen.append(kwargs)
                    return {"status": "completed", "output": []}

                with patch.object(litellm, "aresponses", provider):
                    await router.aresponses(**dispatched)

                (sent,) = seen
                assert {t["name"] for t in sent.get("tools", []) if t["type"] == "function"} == {"exec_command", "apply_patch"}, sent.get("tools")
                edit = next(t for t in sent["tools"] if t["name"] == "apply_patch")
                assert "input" in edit["parameters"]["properties"], edit
                assert permissions in sent["input"], sent["input"]
                assert all(i.get("type") != "additional_tools" for i in sent["input"]), sent["input"]
                assert sent["tool_choice"] == "auto" and "call_type" not in sent, sent

            asyncio.run(main())
        ''')

    def test_deepseek_forced_choice_keeps_thinking_at_rust_dispatch(self) -> None:
        self.run_router_probe('''
            import asyncio
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.proxy import patches

            patches.install_all()
            router = Router(model_list=[
                {
                    "model_name": "probe",
                    "litellm_params": {"model": "openai/fixture", "api_base": url, "order": order, "api_key": "sk-fake"},
                    "model_info": {"id": route},
                }
                for order, (route, url) in enumerate([
                    ("primary", "https://api.deepseek.com/v1"),
                    ("peer", "https://peer.example/v1"),
                ])
            ], num_retries=2, disable_cooldowns=True)
            proxy_server.llm_router = router

            async def main():
                calls = []

                async def provider(**kwargs):
                    route = kwargs["model_info"]["id"]
                    calls.append((route, kwargs.get("tool_choice"), kwargs.get("reasoning")))
                    return {"output": [], "status": "completed"}

                tools = [{"type": "function", "name": "fixture_tool", "parameters": {"type": "object"}}]
                async def request(choice):
                    return await router.aresponses(
                        model="probe", input="test", tools=tools, tool_choice=choice,
                        reasoning={"effort": "low"},
                    )

                with patch.object(litellm, "aresponses", provider):
                    named = {"type": "function", "name": "fixture_tool"}
                    await request("required")
                    await request(named)
                    await request("auto")
                    assert calls == [
                        ("primary", "auto", {"effort": "low"}),
                        ("primary", "auto", {"effort": "low"}),
                        ("primary", "auto", {"effort": "low"}),
                    ], calls

            asyncio.run(main())
            ''')

    def test_deepseek_refusal_repairs_unknown_route_at_rust_dispatch(self) -> None:
        self.run_router_probe('''
            import asyncio
            from types import SimpleNamespace
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.proxy import patches

            patches.install_all()
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/fixture", "api_key": "sk-fake"},
                "model_info": {"id": "primary"},
            }], num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router

            class Refusal(Exception):
                status_code = 400
                request = SimpleNamespace(
                    method="POST", url="https://api.openai.com/v1"
                )

            class TransportRefusal(Exception):
                request = SimpleNamespace(
                    method="POST", url="https://api.deepseek.com/v1/responses"
                )

            async def main():
                calls = []

                async def provider(**kwargs):
                    calls.append((kwargs["model_info"]["id"], kwargs.get("tool_choice"), kwargs.get("reasoning")))
                    if len(calls) == 1:
                        try:
                            raise TransportRefusal()
                        except TransportRefusal:
                            raise Refusal("thinking mode does not support this tool_choice") from None
                    return {"output": [], "status": "completed"}

                with patch.object(litellm, "aresponses", provider):
                    await router.aresponses(
                        model="probe", input="test",
                        tools=[{"type": "function", "name": "fixture_tool", "parameters": {"type": "object"}}],
                        tool_choice="required", reasoning={"effort": "high"},
                    )
                assert calls == [
                    ("primary", "required", {"effort": "high"}),
                    ("primary", "auto", {"effort": "high"}),
                ], calls

            asyncio.run(main())
            ''')

    def test_chat_gateway_retries_forced_choice_once_at_rust_dispatch(self) -> None:
        self.run_router_probe('''
            import asyncio
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.proxy import patches

            patches.install_all()
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/fixture", "api_base": "https://relay.example/v1", "api_key": "sk-fake"},
                "model_info": {"id": "primary"},
            }], num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router
            tools = [{"type": "function", "function": {"name": "inspect", "parameters": {"type": "object"}}}]
            refusal = litellm.BadRequestError(
                message="Request field tool_choice cannot force a tool while thinking is enabled. Use auto or disable thinking.",
                model="fixture", llm_provider="openai",
            )

            async def main():
                calls = []

                async def provider(**kwargs):
                    calls.append(kwargs)
                    if kwargs["tool_choice"] != "auto" or retry_fails:
                        raise refusal
                    return {"ok": True}

                with patch.object(litellm, "acompletion", provider):
                    for choice in ("required", {"type": "function", "function": {"name": "inspect"}}):
                        for retry_fails in (False, True):
                            calls.clear()
                            try:
                                result = await router.acompletion(
                                    model="probe", messages=[{"role": "user", "content": "inspect"}],
                                    tools=tools, tool_choice=choice, reasoning_effort="high",
                                )
                            except Exception:
                                assert retry_fails, calls
                            else:
                                assert not retry_fails and result.get("ok") is True, result
                            assert [call["tool_choice"] for call in calls] == [choice, "auto"], calls
                            assert all(call["model_info"]["id"] == "primary" for call in calls), calls
                            assert calls[1]["tools"] == tools, calls[1]
                            assert calls[1]["reasoning_effort"] == "high", calls[1]

            asyncio.run(main())
        ''')

    def test_responses_wait_through_an_all_route_network_outage(self) -> None:
        self.run_router_probe('''
            import asyncio
            import os
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from litellm.types.llms.openai import ResponseCompletedEvent, ResponsesAPIResponse
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import routing

            litellm.callbacks = [image_generation_routing_hook]
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/gpt-4o", "order": order, "api_key": "sk-fake"},
                "model_info": {"id": route},
            } for order, route in enumerate(("primary", "peer"))],
                num_retries=0, disable_cooldowns=True,
            )
            proxy_server.llm_router = router
            completed = ResponseCompletedEvent(type="response.completed", response=ResponsesAPIResponse(
                id="resp-probe", created_at=0, status="completed",
                output=[{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "back online"},
                ]}],
                usage={"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
            ))

            async def main():
                attempts = []
                online = False

                async def provider(**kwargs):
                    attempts.append(kwargs["model_info"]["id"])
                    if not online:
                        raise litellm.InternalServerError(
                            message="Cannot connect to host upstream.test:443",
                            model="gpt-4o", llm_provider="openai",
                        )

                    async def stream():
                        yield completed

                    return stream()

                async def request():
                    return await router.aresponses(model="probe", input="test", stream=True)

                with patch.object(litellm, "aresponses", provider), patch.dict(os.environ, {
                    "YOUNG_ROUTER_STREAM_HEDGE_ENABLED": "0",
                    "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FAILURES": "1",
                    "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_SECONDS": "0.5",
                    "YOUNG_ROUTER_RECOVERY_MAX_SECONDS": "0.05",
                    "YOUNG_ROUTER_RECOVERY_INTERVAL_SECONDS": "0.02",
                }):
                    first = await request()
                    assert attempts == ["primary", "peer"], attempts
                    assert routing._is_route_recovery_stream_response(first), first
                    try:
                        # This request has never contacted an upstream. Its
                        # only evidence of the outage is the shared cooldown.
                        fresh = await request()
                        assert routing._is_route_recovery_stream_response(fresh), fresh
                        try:
                            opening = await anext(fresh)
                            assert opening["metadata"]["phase"] == "network", opening
                            async for frame in fresh:
                                if isinstance(frame, dict) and frame.get("metadata", {}).get("phase") == "cooldown":
                                    assert attempts == ["primary", "peer"], attempts
                                    online = True
                                if getattr(frame, "type", None) == "response.completed" or (
                                    isinstance(frame, dict) and frame.get("type") == "response.completed"
                                ):
                                    break
                            else:
                                raise AssertionError("the request did not complete after the upstream recovered")
                            assert online and len(attempts) == 3, attempts
                        finally:
                            await fresh.aclose()
                    finally:
                        await first.aclose()

            asyncio.run(asyncio.wait_for(main(), 5))
            ''')

    def test_a_real_rate_limit_is_not_an_unbounded_network_wait(self) -> None:
        """A genuine 429 waits out its park; the client is never handed the 429.

        The route answered ``upstream quota exceeded`` and was parked for its
        own cooldown.  Re-raising the refusal -- or LiteLLM's own "no
        deployments available" on the client's next attempt -- answered HTTP
        429, and a client that honours that status retries on the router's
        schedule against the same park (live 2026-12-10 13:26-13:29: five 429s
        and ``exceeded retry limit, last status: 429 Too Many Requests``).  The
        turn now holds the connection and waits out the cooldown instead, and
        it is a *bounded* wait: no connectivity marker was recorded, so the
        poll keeps the recovery window's deadline.
        """
        self.run_router_probe('''
            import asyncio
            import os
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import routing

            litellm.callbacks = [image_generation_routing_hook]
            router = Router(model_list=[{
                "model_name": "probe", "model_info": {"id": "only"},
                "litellm_params": {"model": "openai/gpt-4o", "api_key": "sk-fake"},
            }], num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router

            async def main():
                attempts = []
                async def refusal(**kwargs):
                    attempts.append(kwargs["model_info"]["id"])
                    raise litellm.RateLimitError(message="upstream quota exceeded", model="probe", llm_provider="openai")

                with patch.object(litellm, "aresponses", refusal), patch.dict(os.environ, {
                    "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FAILURES": "1",
                    "YOUNG_ROUTER_RECOVERY_INTERVAL_SECONDS": "0.02",
                    "YOUNG_ROUTER_RECOVERY_MAX_SECONDS": "1",
                    "YOUNG_ROUTER_STREAM_HEDGE_ENABLED": "0",
                }):
                    for _ in range(2):
                        response = await router.aresponses(model="probe", input="test", stream=True)
                        assert routing._is_route_recovery_stream_response(response), response
                        try:
                            opening = await anext(response)
                        finally:
                            await response.aclose()
                        # The park is ours, not an outage: waiting on it must not
                        # become the unbounded network wait.
                        assert opening["metadata"]["phase"] == "cooldown", opening
                    assert attempts == ["only"], attempts

            asyncio.run(asyncio.wait_for(main(), 10))
            ''')

    def test_an_all_cooling_pool_waits_instead_of_answering_429(self) -> None:
        """A pool whose every route is parked holds the turn, never 429s it.

        Live 2026-12-10 13:26-13:29 (deepseek-v4.1-flash): the relay route was
        already cooling when the vendor route answered 402 ``insufficient
        balance``, so the next hop found ``filter_deployments`` empty and
        LiteLLM raised its own ``RouterRateLimitError`` -- HTTP 429 "no
        deployments available ... try again in 45 seconds".  The client
        retried on that header five times, met the same park every time and
        ended the task with ``exceeded retry limit, last status: 429 Too Many
        Requests``.  A busy pool is a wait, not an answer: the recovery poll
        serves the earliest cooldown with keepalives and reopens the whole pool
        on the connection the client already holds.
        """
        self.run_router_probe('''
            import asyncio
            import json
            import os
            import time
            from pathlib import Path
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import routing, state as proxy_state

            litellm.callbacks = [image_generation_routing_hook]
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/gpt-4o", "order": order, "api_key": f"sk-fake-{route}"},
                "model_info": {"id": route},
            } for order, route in enumerate(("primary", "peer"))],
                num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router

            cooldown_file = Path(proxy_state._deployment_cooldown_file_path())
            cooldown_file.parent.mkdir(parents=True, exist_ok=True)
            parked_until = time.time() + 0.4
            cooldown_file.write_text(json.dumps({
                "schema_version": 1,
                "cooldowns": {
                    f"id:{route}": {
                        "deployment_id": route,
                        "cooldown_until": parked_until,
                        "failures": 1,
                        "network_failure": False,
                    }
                    for route in ("primary", "peer")
                },
            }))

            async def main():
                attempts = []

                async def provider(**kwargs):
                    attempts.append(kwargs["model_info"]["id"])
                    async def stream():
                        yield {"type": "response.output_text.delta", "delta": "served"}
                        yield {"type": "response.completed", "response": {"id": "resp-reopened"}}
                    return stream()

                with patch.object(litellm, "aresponses", provider), patch.dict(os.environ, {
                    "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FAILURES": "1",
                    "YOUNG_ROUTER_RECOVERY_INTERVAL_SECONDS": "0.02",
                    "YOUNG_ROUTER_RECOVERY_MAX_SECONDS": "5",
                    "YOUNG_ROUTER_STREAM_HEDGE_ENABLED": "0",
                }):
                    response = await router.aresponses(model="probe", input="test", stream=True)
                    assert routing._is_route_recovery_stream_response(response), response
                    phases = []
                    served = False
                    try:
                        async for frame in response:
                            if isinstance(frame, dict) and frame.get("type") == "response.metadata":
                                phases.append(frame["metadata"]["phase"])
                            if isinstance(frame, dict) and frame.get("delta") == "served":
                                served = True
                                break
                    finally:
                        await response.aclose()

                assert "cooldown" in phases, phases
                assert "network" not in phases, phases
                assert served, "the turn was never served after the pool reopened"
                assert attempts == ["primary"], attempts

            asyncio.run(asyncio.wait_for(main(), 15))
            ''')

    def test_real_router_bounds_dispatch_and_races_with_separate_credentials(self) -> None:
        self.run_router_probe('''
            import asyncio
            import os
            from unittest.mock import patch
            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.proxy import patches, routing, trace

            patches.install_all()
            router = Router(model_list=[
                {
                    "model_name": "probe",
                    "litellm_params": {
                        "model": "openai/gpt-4o",
                        "order": order,
                        "api_key": f"sk-replace-{route}",
                    },
                    "model_info": {"id": route},
                }
                for order, route in enumerate(("slow", "fast"))
            ], num_retries=0)
            proxy_server.llm_router = router

            class Stream:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    return {"type": "response.output_text.delta", "delta": "sibling"}

                async def aclose(self):
                    pass

            async def main():
                attempts = []
                cancelled = []

                async def provider(**kwargs):
                    route = kwargs["model_info"]["id"]
                    attempts.append((route, kwargs["api_key"]))
                    if route == "fast":
                        return Stream()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        cancelled.append(route)
                        raise

                with patch.object(litellm, "aresponses", provider), patch.dict(os.environ, {
                    "YOUNG_ROUTER_STREAM_HEDGE_ENABLED": "1",
                    "YOUNG_ROUTER_STREAM_HEDGE_DELAY_SECONDS": "0.01",
                }):
                    response = await asyncio.wait_for(router.aresponses(
                        model="probe", input="test", stream=True, disable_fallbacks=True,
                    ), 3)
                    assert attempts == [("slow", "sk-replace-slow"), ("fast", "sk-replace-fast")], attempts
                    assert cancelled == ["slow"], cancelled
                    assert routing._selected_deployment_marker_from_response(response)["model_info"]["id"] == "fast"
                    assert (await anext(response))["delta"] == "sibling"
                    await response.aclose()

                for endpoint, payload in (
                    ("aresponses", {"input": "test"}),
                    ("acompletion", {"messages": [{"role": "user", "content": "test"}]}),
                    ("anthropic_messages", {"messages": [{"role": "user", "content": "test"}], "max_tokens": 100}),
                ):
                    with patch.object(litellm, endpoint, provider), patch.dict(os.environ, {
                        "YOUNG_ROUTER_STREAM_HEDGE_ENABLED": "0",
                        # This probe is about the dispatch budget, not about what
                        # a cut head means for the client: a cut is parked for
                        # its cooldown by default, and the client-facing
                        # dispatch now holds the turn for that park (see
                        # ``test_an_all_cooling_pool_waits_instead_of_answering_429``).
                        # Pin the policy to ``error`` so the budget itself stays
                        # the thing under test.
                        "YOUNG_ROUTER_RECOVERY_POLICY_STREAM_START_TIMEOUT": "error",
                        # The dispatch budget is the request's first-event
                        # budget, so a short first-event timeout is what makes
                        # these attempts expire.
                        "YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS": "0.02",
                    }):
                        try:
                            async with asyncio.timeout(2):
                                result = await getattr(router, endpoint)(
                                    model="slow", stream=True, disable_fallbacks=True, **payload,
                                )
                        except TimeoutError as exc:
                            assert exc.body["reason"] == "stream_start_timeout", (endpoint, exc)
                            assert exc.body["start_seconds"] < 1, (endpoint, exc)
                            assert exc.failed_deployment_id == "slow", (endpoint, exc)
                        else:
                            raise AssertionError((endpoint, result))

            with patch.object(trace, "_route_trace"):
                asyncio.run(main())
            ''')

    def test_a_chat_head_still_races_after_an_earlier_route_refuses(self) -> None:
        self.run_router_probe('''
            import asyncio
            import os
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import patches, routing, trace

            patches.install_all()
            litellm.callbacks = [image_generation_routing_hook]
            router = Router(model_list=[
                {
                    "model_name": "probe",
                    "litellm_params": {
                        "model": "openai/fixture", "order": order,
                        "api_key": "sk-fake",
                    },
                    "model_info": {
                        "id": route, "order": order,
                        "upstream_url_surface": "openai/chat",
                        "upstream_protocol_mode": "fixed",
                    },
                }
                for order, route in enumerate(("missing", "silent", "timeout", "custom-error", "healthy"))
            ], num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router

            class Refusal(Exception):
                def __init__(self, status):
                    super().__init__(f"HTTP {status}")
                    self.status_code = status

            class Stream:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    return {"choices": [{"delta": {"content": "sibling"}}]}

                async def aclose(self):
                    pass

            async def main():
                attempts = []

                async def provider(**kwargs):
                    route = kwargs["model_info"]["id"]
                    attempts.append(route)
                    if route == "missing":
                        raise Refusal(404)
                    if route == "timeout":
                        raise Refusal(408)
                    if route == "custom-error":
                        raise Refusal(603)
                    if route == "silent":
                        await asyncio.Future()
                    return Stream()

                with patch.object(litellm, "acompletion", provider), patch.dict(os.environ, {
                    "YOUNG_ROUTER_STREAM_HEDGE_ENABLED": "1",
                    "YOUNG_ROUTER_STREAM_HEDGE_DELAY_SECONDS": "0.01",
                    "YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS": "2",
                    "YOUNG_ROUTER_SAME_DEPLOYMENT_RETRIES": "0",
                }):
                    response = await asyncio.wait_for(router.acompletion(
                        model="probe", messages=[{"role": "user", "content": "test"}],
                        stream=True, request_id="chat-after-refusal",
                    ), 1)
                    marker = routing._selected_deployment_marker_from_response(response)
                    assert marker["model_info"]["id"] == "healthy", (marker, attempts)
                    assert attempts == ["missing", "silent", "timeout", "custom-error", "healthy"], attempts
                    await response.aclose()

            with patch.object(trace, "_route_trace"):
                asyncio.run(main())
        ''')

    def test_head_hedge_claim_and_dispatch_count_are_shared_by_workers(self) -> None:
        self.run_router_probe('''
            import concurrent.futures
            import json
            import subprocess
            import sys

            from young_router.proxy import streaming

            request = {"request_id": "shared-hedge-turn"}
            streaming._head_hedge_state_update(lambda requests: None)
            child = (
                'import json; from young_router.proxy import streaming; '
                'print(json.dumps(streaming._claim_head_hedge_race({"request_id": "shared-hedge-turn"})))'
            )

            def claim():
                result = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True)
                assert result.returncode == 0, result.stderr
                return json.loads(result.stdout.strip())

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as workers:
                claims = list(workers.map(lambda _: claim(), range(3)))
            assert claims.count(True) == 1, claims
            streaming._release_head_hedge_race(request)
            assert claim() is True
            streaming._release_head_hedge_race(request)
            assert claim() is True
            streaming._release_head_hedge_race(request)
            assert claim() is False
        ''')

    def test_a_conversation_trace_does_not_block_later_request_hedges(self) -> None:
        self.run_router_probe('''
            from young_router.proxy import streaming

            session = "same-conversation"
            first = {"litellm_trace_id": session, "litellm_call_id": "first-call"}
            second = {"litellm_trace_id": session, "litellm_call_id": "second-call"}
            streaming._head_hedge_state_update(
                lambda requests: requests.update({session: [__import__("time").time(), 1, True]})
            )
            assert streaming._claim_head_hedge_race(first) is True
            assert streaming._claim_head_hedge_race(second) is True
            rebuilt = {
                "litellm_call_id": "peer-call",
                "litellm_params": {"litellm_metadata": second["litellm_metadata"]},
            }
            assert streaming._claim_head_hedge_race(rebuilt) is False
            streaming._release_head_hedge_race(rebuilt)
            assert streaming._claim_head_hedge_race(second) is True
            assert streaming._claim_head_hedge_race(first) is False
            names = streaming._head_hedge_request_names(first)
            streaming._reserve_live_head_hedge_route(names, "reserved-route")
            assert streaming._live_head_hedge_deployment_ids(first) == {"reserved-route"}
            assert streaming._live_head_hedge_deployment_ids(second) == set()
            streaming._release_live_head_hedge_route(names)
        ''')

    def test_a_chat_head_is_raced_through_the_rust_driver(self) -> None:
        """The Rust driver bypasses ``Router.make_call``; the chat wire needs the
        head race too.

        A chat relay writes no response head until it has prefilled, exactly
        like the Responses replays the race was built for.  Measured live
        2026-11-20: a healthy gemini-3.8-flash route's first byte was 13.69 s
        away, while a hung sibling answered 524 after 126 s.
        """

        self.run_router_probe('''
            import asyncio
            import os
            from unittest.mock import patch
            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.proxy import patches, routing, trace

            patches.install_all()
            router = Router(model_list=[
                {
                    "model_name": "probe",
                    "litellm_params": {
                        "model": "openai/gpt-4o",
                        "order": order,
                        "api_key": f"sk-replace-{route}",
                    },
                    "model_info": {"id": route},
                }
                for order, route in enumerate(("slow", "fast"))
            ], num_retries=0)
            proxy_server.llm_router = router

            class Stream:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    return {"choices": [{"delta": {"content": "sibling"}}]}

                async def aclose(self):
                    pass

            async def main():
                attempts = []

                async def provider(**kwargs):
                    route = kwargs["model_info"]["id"]
                    attempts.append(route)
                    if route == "fast":
                        return Stream()
                    await asyncio.Future()

                with patch.object(litellm, "acompletion", provider), patch.dict(os.environ, {
                    "YOUNG_ROUTER_STREAM_HEDGE_ENABLED": "1",
                    "YOUNG_ROUTER_STREAM_HEDGE_DELAY_SECONDS": "0.01",
                }):
                    response = await asyncio.wait_for(router.acompletion(
                        model="probe",
                        messages=[{"role": "user", "content": "test"}],
                        stream=True,
                        disable_fallbacks=True,
                    ), 3)
                    assert attempts == ["slow", "fast"], attempts
                    marker = routing._selected_deployment_marker_from_response(response)
                    assert marker["model_info"]["id"] == "fast", marker
                    chunk = await anext(response)
                    assert chunk["choices"][0]["delta"]["content"] == "sibling", chunk
                    await response.aclose()

            with patch.object(trace, "_route_trace"):
                asyncio.run(main())
            ''')

    def test_a_chat_dispatch_refusal_is_charged_to_its_route(self) -> None:
        """A chat 429 must reach the shared cooldown, not only the request row.

        ``acompletion`` reaches ``_Driver._routed_attempt`` without the
        per-deployment failover wrapper the generic helpers install
        (``bounded_endpoint`` wraps only responses/messages).  Before
        2026-11-28 the failed dispatch only settled the request row, so a
        relay answering ``all available accounts exhausted`` was re-selected
        until the driver's own walk left the order: live 02:54-03:01, nine
        429s and 6.5 minutes to the first frame.
        """

        self.run_router_probe('''
            import asyncio
            import os
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router import runtime_store
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import patches, state as proxy_state

            litellm.callbacks = [image_generation_routing_hook]
            patches.install_all()
            router = Router(model_list=[
                {
                    "model_name": "probe",
                    "litellm_params": {
                        "model": "openai/gpt-4o",
                        "order": order,
                        "api_key": f"sk-fake-{route}",
                    },
                    "model_info": {"id": route},
                }
                for order, route in enumerate(("refusing", "answering"))
            ], num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router

            class Stream:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    return {"choices": [{"delta": {"content": "ok"}}]}

                async def aclose(self):
                    pass

            async def main():
                attempts = []

                async def provider(**kwargs):
                    route = kwargs["model_info"]["id"]
                    attempts.append(route)
                    if route == "refusing":
                        raise litellm.RateLimitError(
                            message="all available accounts exhausted",
                            model="probe",
                            llm_provider="openai",
                        )
                    return Stream()

                with patch.object(litellm, "acompletion", provider), patch.dict(os.environ, {
                    "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FAILURES": "1",
                    "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_SECONDS": "300",
                    "YOUNG_ROUTER_STREAM_HEDGE_ENABLED": "0",
                }):
                    response = await asyncio.wait_for(router.acompletion(
                        model="probe",
                        messages=[{"role": "user", "content": "hi"}],
                        stream=True,
                    ), 20)
                    await response.aclose()

                assert attempts == ["refusing", "answering"], attempts

                path = proxy_state._deployment_cooldown_file_path()
                assert path, "the cooldown document has no path"
                cooldowns = runtime_store.read_document(path).get("cooldowns") or {}
                assert any(
                    entry.get("deployment_id") == "refusing"
                    and entry.get("failures", 0) >= 1
                    for entry in cooldowns.values()
                ), cooldowns

            asyncio.run(main())
            ''')

    def test_an_image_edit_sibling_attempt_closes_its_request_row(self) -> None:
        """Every refused Images attempt states its own failure in the log.

        An Images turn whose group has a sibling is walked again after the first
        route refuses, and LiteLLM's logging object writes only the *first*
        failure of a request.  The second attempt therefore kept the progress
        row its pre-call hook published: the request log read 发送中 for the
        whole stale window while the client had already been answered with the
        404, which reads as a fallback still running after the error was thrown.
        Live 2026-11-29 15:49:48: /v1/images/edits on gemini-nano-banana-2.1,
        both relays answering "Images API is not supported for this platform".

        The same rows name the wire: the pre-call evidence is the client's URL
        and the terminal evidence is LiteLLM's call type, while the Images
        wire's prompt reaches the logging kwargs as ``input`` -- so the two
        rows of one attempt used to read ``C`` and ``R→C``.

        The provider is reached through the real ``aimage_edit`` so the
        deployment hook runs; a patched ``litellm.aimage_edit`` would bypass
        the wrapper that publishes the progress row.  The request carries the
        one logging object the proxy hands its router, which is what makes
        LiteLLM report a single failure for the whole turn.
        """

        self.run_router_probe('''
            import asyncio
            import base64
            import json
            import os
            import threading
            from datetime import datetime
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
            from unittest.mock import patch
            from uuid import uuid4

            os.environ["LITELLM_RECENT_REQUESTS_LOG"] = os.path.join(
                os.environ["LITELLM_RUNTIME_ROOT"], "recent-requests.jsonl"
            )

            import litellm
            import litellm.utils as litellm_utils
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router import runtime_store
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import patches, state as proxy_state, trace

            litellm.callbacks = [image_generation_routing_hook]
            patches.install_all()

            refused = []

            class RefusingRelay(BaseHTTPRequestHandler):
                """What a platform without the Images API answers."""

                def do_POST(self):
                    self.rfile.read(int(self.headers.get("content-length") or 0))
                    refused.append(self.path)
                    body = json.dumps({
                        "error": {
                            "message": "Images API is not supported for this platform",
                            "type": "not_found_error",
                        }
                    }).encode()
                    self.send_response(404)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):
                    pass

            relay = ThreadingHTTPServer(("127.0.0.1", 0), RefusingRelay)
            threading.Thread(target=relay.serve_forever, daemon=True).start()
            api_base = f"http://127.0.0.1:{relay.server_address[1]}/v1"

            router = Router(model_list=[
                {
                    "model_name": "probe-image",
                    "litellm_params": {
                        "model": f"openai/{route}-image",
                        "api_base": api_base,
                        "api_key": f"sk-fake-{route}",
                        "order": 0,
                    },
                    "model_info": {"id": route, "order": 0},
                }
                for route in ("first", "second")
            ], num_retries=2, retry_after=0, enable_weighted_failover=True, disable_cooldowns=True)
            proxy_server.llm_router = router
            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                "+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )

            async def main():
                # What the proxy hands its router: one logging object and one
                # call id for the whole turn, so later hops log no failure.
                call_id = str(uuid4())
                logging_obj, _ = litellm_utils.function_setup(
                    original_function="aimage_edit",
                    rules_obj=litellm_utils.Rules(),
                    start_time=datetime.now(),
                    is_async_call=True,
                    **{
                        "litellm_call_id": call_id,
                        "model": "probe-image",
                        "prompt": "hi",
                        "image": png,
                    },
                )
                router.observe(logging_obj)
                try:
                    with patch.object(trace, "_route_trace"):
                        try:
                            await router.aimage_edit(
                                model="probe-image",
                                image=png,
                                prompt="hi",
                                litellm_call_id=call_id,
                                litellm_logging_obj=logging_obj,
                            )
                        except litellm.NotFoundError:
                            pass
                finally:
                    relay.shutdown()

                # The route refuses the Images API itself, so the attempt is
                # repeated on its conversation wire (the bridge) before the
                # walk moves on: two requests per attempt.
                assert len(refused) == 4, refused

                path = proxy_state._recent_requests_log_path()
                rows = [
                    json.loads(line)
                    for line in runtime_store.read_records(path, limit=1_000)
                    if line.strip()
                ]
                # One progress row and one terminal row per attempt: the
                # driver closes the hop LiteLLM's callback did not.
                assert [row["status"] for row in rows] == [
                    "pending",
                    "failure",
                    "pending",
                    "failure",
                ], rows
                assert all(
                    row["error"]["status_code"] == 404
                    for row in rows
                    if row["status"] == "failure"
                ), rows
                assert all(
                    row["client_surface"] == "image_generation"
                    and row["upstream_surface"] == "image_generation"
                    for row in rows
                ), rows

            asyncio.run(main())
            ''')

    def test_a_cancelled_dispatch_closes_its_request_row(self) -> None:
        """A retired attempt must not leave its row saying 发送中.

        A cancellation is not an ``Exception``, so no failure callback claims
        it: the attempt's progress row stayed in flight while the client was
        shown a bare 500 (live 2026-11-30 03:38:15, a turn cut by a rolling
        restart).  The dispatch knows which attempt it was holding, so it closes
        that row -- as this worker's restart when the teardown is its own, and
        as the reader leaving when it is not.
        """

        self.run_router_probe('''
            import asyncio, json, os, tempfile, threading, time
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
            from unittest.mock import patch

            os.environ["LITELLM_RECENT_REQUESTS_LOG"] = os.path.join(
                os.environ["LITELLM_RUNTIME_ROOT"], "recent-requests.jsonl"
            )

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router import runtime_store
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import base, state as proxy_state, trace

            litellm.callbacks = [image_generation_routing_hook]

            class Silent(BaseHTTPRequestHandler):
                def do_POST(self):
                    # A route that is still pre-filling when the worker retires.
                    self.rfile.read(int(self.headers.get("content-length") or 0))
                    time.sleep(20)

                def log_message(self, *args):
                    pass

            relay = ThreadingHTTPServer(("127.0.0.1", 0), Silent)
            threading.Thread(target=relay.serve_forever, daemon=True).start()
            api_base = f"http://127.0.0.1:{relay.server_address[1]}/v1"

            async def cancel_while_dispatching(restart):
                router = Router(model_list=[{
                    "model_name": "probe",
                    "litellm_params": {
                        "model": "openai/gpt-4o",
                        "api_base": api_base,
                        "api_key": "sk-fake",
                        "order": 0,
                    },
                    "model_info": {"id": "slow", "order": 0},
                }], num_retries=0, disable_cooldowns=True)
                proxy_server.llm_router = router
                task = asyncio.ensure_future(router.acompletion(
                    model="probe",
                    messages=[{"role": "user", "content": "hi"}],
                    stream=True,
                    disable_fallbacks=True,
                ))
                for _ in range(200):
                    await asyncio.sleep(0.05)
                    if runtime_store.read_records(
                        proxy_state._recent_requests_log_path(), limit=50
                    ):
                        break
                if restart:
                    base._begin_proxy_shutdown()
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
                if restart:
                    base._end_proxy_shutdown()

            async def main():
                for restart in (False, True):
                    await cancel_while_dispatching(restart)
                    rows = [
                        json.loads(line)
                        for line in runtime_store.read_records(
                            proxy_state._recent_requests_log_path(), limit=50
                        )
                    ]
                    last = rows[-1]
                    assert last["status"] == "aborted", rows
                    expected = "worker_reload" if restart else "client_disconnect"
                    assert last["aborted"]["reason"] == expected, rows

            with patch.object(trace, "_route_trace"):
                asyncio.run(main())
            relay.shutdown()
        ''')

    def test_an_images_edit_is_served_over_the_routes_conversation_wire(self) -> None:
        """A route without the Images API answers the drawing on its own wire.

        Both relays this model is sold on refuse ``/v1/images/edits`` --
        ``Images API is not supported for this platform`` (wawapii) and
        ``images endpoint requires an image model`` (sisct2) -- while answering
        the same model over chat.  The client asked for a picture, so the route's
        own wire carries it and the picture comes back in the Images envelope.
        The wire is the route's declaration: chat here, Responses when the
        deployment says ``openai/responses`` (the image_generation tool).
        """

        self.run_router_probe('''
            import asyncio
            import base64
            import json
            import os
            import threading
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

            import contextlib

            os.environ["LITELLM_RECENT_REQUESTS_LOG"] = os.path.join(
                os.environ["LITELLM_RUNTIME_ROOT"], "recent-requests.jsonl"
            )

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router import runtime_store
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import patches, state as proxy_state, trace

            litellm.callbacks = [image_generation_routing_hook]
            patches.install_all()

            @contextlib.contextmanager
            def trace_quiet():
                from unittest.mock import patch

                with patch.object(trace, "_route_trace"):
                    yield

            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                "+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            b64 = base64.b64encode(png).decode()
            calls = []

            class Relay(BaseHTTPRequestHandler):
                """An Images API that names the model rather than drawing with it."""

                def do_POST(self):
                    self.rfile.read(int(self.headers.get("content-length") or 0))
                    calls.append(self.path)
                    if self.path.endswith("/images/edits"):
                        self._answer(404, {
                            "error": {
                                "message": "Images API is not supported for this platform",
                                "type": "not_found_error",
                            }
                        })
                    elif self.path.endswith("/chat/completions"):
                        self._answer(200, {
                            "id": "chat-answer",
                            "object": "chat.completion",
                            "created": 1,
                            "model": "banana",
                            "choices": [{
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": f"这是转换后的图片：![image](data:image/png;base64,{b64})",
                                },
                            }],
                        })
                    else:
                        self._answer(200, {
                            "id": "resp-answer",
                            "object": "response",
                            "created_at": 1,
                            "model": "banana",
                            "status": "completed",
                            "output": [{
                                "type": "image_generation_call",
                                "id": "ig-1",
                                "status": "completed",
                                "result": b64,
                            }],
                        })

                def _answer(self, status, payload):
                    body = json.dumps(payload).encode()
                    self.send_response(status)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):
                    pass

            relay = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
            threading.Thread(target=relay.serve_forever, daemon=True).start()
            api_base = f"http://127.0.0.1:{relay.server_address[1]}/v1"

            async def served_over(surface):
                router = Router(model_list=[{
                    "model_name": "probe-image",
                    "litellm_params": {
                        "model": "openai/banana",
                        "api_base": api_base,
                        "api_key": "sk-fake",
                        "order": 0,
                    },
                    "model_info": {
                        "id": "relay",
                        "order": 0,
                        "upstream_url_surface": surface,
                    },
                }], num_retries=0, disable_cooldowns=True)
                proxy_server.llm_router = router
                calls.clear()
                with trace_quiet():
                    answer = await router.aimage_edit(
                        model="probe-image", image=png, prompt="把这张图转成中文"
                    )
                return answer

            async def main():
                try:
                    chat_answer = await served_over("openai/chat")
                    assert calls == ["/v1/images/edits", "/v1/chat/completions"], calls
                    assert chat_answer.data[0].b64_json.strip() == b64, chat_answer

                    # Every turn probes the Images API first: what a relay
                    # answers there is this deployment's fact, and the refused
                    # call is also what the record states before the answer.
                    responses_answer = await served_over("openai/responses")
                    assert calls == ["/v1/images/edits", "/v1/responses"], calls
                    assert responses_answer.data[0].b64_json.strip() == b64, responses_answer

                    rows = [
                        json.loads(line)
                        for line in runtime_store.read_records(
                            proxy_state._recent_requests_log_path(), limit=1_000
                        )
                        if line.strip()
                    ]
                    # The two images turns only: the bridge's own conversation
                    # call is a transport, not a second request row.
                    settled = [row for row in rows if row["status"] == "success"]
                    assert [row["call_type"] for row in settled] == [
                        "aimage_edit",
                        "aimage_edit",
                    ], rows
                    # The refused probe leaves its own refusal in the record --
                    # the answer that ended the turn is the success after it.
                    assert [row["status"] for row in rows] == [
                        "pending",
                        "failure",
                        "success",
                        "pending",
                        "failure",
                        "success",
                    ], rows
                    assert all(
                        row.get("call_type") in (None, "aimage_edit") for row in rows
                    ), rows
                finally:
                    relay.shutdown()

            asyncio.run(main())
            ''')

    def test_a_silent_images_bridge_times_out_and_reaches_a_sibling_route(self) -> None:
        """A conversation wire that never answers cannot hold the Images turn.

        The route refused ``/v1/images/generations`` (404, the platform has no
        Images API) and then stayed silent on ``/v1/chat/completions``.  The
        bridge inherited the Images call's 6000 s timeout, so the deployment
        was still waiting when a worker roll cancelled it -- the sibling route
        was never asked (live 2026-12-21 01:59 and 02:04).  The bridge now
        spends the request's first-event budget, fails as a timeout, and the
        walk asks the healthy sibling before the group's TimeoutErrorRetries
        replays the same silent route.
        """

        self.run_router_probe('''
            import asyncio
            import base64
            import json
            import os
            import threading
            import time
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
            from unittest.mock import patch

            os.environ["LITELLM_RECENT_REQUESTS_LOG"] = os.path.join(
                os.environ["LITELLM_RUNTIME_ROOT"], "recent-requests.jsonl"
            )
            os.environ["YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS"] = "1"

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import patches, trace

            litellm.callbacks = [image_generation_routing_hook]
            patches.install_all()

            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                "+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            b64 = base64.b64encode(png).decode()
            calls = []
            stop = threading.Event()

            def make_relay(name, silent_chat):
                class Relay(BaseHTTPRequestHandler):
                    def do_POST(self):
                        self.rfile.read(int(self.headers.get("content-length") or 0))
                        calls.append((name, self.path))
                        try:
                            if self.path.endswith("/images/generations"):
                                if silent_chat:
                                    self._answer(404, {"error": {
                                        "message": "Images API is not supported for this platform",
                                        "type": "not_found_error",
                                    }})
                                else:
                                    self._answer(200, {"created": 1, "data": [{"b64_json": b64}]})
                            elif self.path.endswith("/chat/completions"):
                                if silent_chat:
                                    stop.wait(15)
                                self._answer(200, {"id": "chat", "object": "chat.completion",
                                    "created": 1, "model": "banana", "choices": [{
                                        "index": 0, "finish_reason": "stop",
                                        "message": {"role": "assistant", "content": "no image"},
                                    }]})
                            else:
                                self._answer(200, {"created": 1, "data": [{"b64_json": b64}]})
                        except (BrokenPipeError, ConnectionResetError):
                            pass

                    def _answer(self, status, payload):
                        body = json.dumps(payload).encode()
                        self.send_response(status)
                        self.send_header("content-type", "application/json")
                        self.send_header("content-length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                    def log_message(self, *args):
                        pass

                relay = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
                threading.Thread(target=relay.serve_forever, daemon=True).start()
                return relay, f"http://127.0.0.1:{relay.server_address[1]}/v1"

            async def main():
                silent, silent_base = make_relay("silent", True)
                healthy, healthy_base = make_relay("healthy", False)
                router = Router(model_list=[
                    {
                        "model_name": "probe-image",
                        "litellm_params": {
                            "model": "openai/gemini-nano-banana-3",
                            "api_base": base,
                            "api_key": f"sk-fake-{name}",
                            "order": 0,
                        },
                        "model_info": {
                            "id": f"route-{name}",
                            "order": 1,
                            "upstream_url_surface": "openai/chat",
                            "upstream_protocol_mode": "fallback",
                        },
                    }
                    for name, base in (("silent", silent_base), ("healthy", healthy_base))
                ], num_retries=2, retry_after=0, enable_weighted_failover=True,
                    disable_cooldowns=True, retry_policy={
                        "TimeoutErrorRetries": 2,
                        "BadRequestErrorRetries": 0,
                        "InternalServerErrorRetries": 2,
                        "RateLimitErrorRetries": 8,
                        "AuthenticationErrorRetries": 0,
                    })
                proxy_server.llm_router = router
                events = []
                try:
                    for _ in range(20):
                        calls.clear()
                        events.clear()
                        started = time.monotonic()
                        with patch.object(trace, "_route_trace", lambda event, **kw: events.append((event, kw))):
                            answer = await asyncio.wait_for(
                                router.aimage_generation(model="probe-image", prompt="a cat"),
                                10,
                            )
                        picked_silent = calls[0][0] == "silent"
                        if picked_silent:
                            break
                    else:
                        raise AssertionError("the weighted shuffle never picked the silent route first")
                finally:
                    stop.set()
                    silent.shutdown()
                    healthy.shutdown()

                assert answer.data[0].b64_json.strip() == b64, answer
                assert calls == [
                    ("silent", "/v1/images/generations"),
                    ("silent", "/v1/chat/completions"),
                    ("healthy", "/v1/images/generations"),
                ], calls
                assert time.monotonic() - started < 8, "the bridge waited longer than its budget"
                failures = [kw for event, kw in events if event == "images_wire_bridge_failed"]
                assert failures and failures[-1]["exception"]["class"] == "Timeout", failures
                assert failures[-1]["exception"]["status_code"] == 504, failures

            asyncio.run(main())
            ''')

    def test_images_generation_sends_the_owned_user_agent_as_a_header_only(self) -> None:
        """The browser User-Agent must not land inside the Images JSON body.

        Young Router gives every outgoing request a browser User-Agent through
        ``extra_headers``.  LiteLLM's Images pipeline also copied unknown kwargs
        into ``extra_body``, so the relay received the mapping twice: once as
        the HTTP header and again as a JSON field named ``extra_headers``.  A
        strict validator rejected that field with 400 (live 2026-12-21 02:21
        on 888api's Images API: ``请求含该型号未支持的字段``) while the same
        request without it returned the picture.
        """

        self.run_router_probe('''
            import asyncio
            import base64
            import json
            import os
            import threading
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
            from unittest.mock import patch

            os.environ["LITELLM_RECENT_REQUESTS_LOG"] = os.path.join(
                os.environ["LITELLM_RUNTIME_ROOT"], "recent-requests.jsonl"
            )

            import litellm
            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.callbacks import image_generation_routing_hook
            from young_router.proxy import patches, trace

            litellm.callbacks = [image_generation_routing_hook]
            patches.install_all()

            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                "+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            b64 = base64.b64encode(png).decode()
            seen = []

            class Relay(BaseHTTPRequestHandler):
                def do_POST(self):
                    raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                    seen.append((self.path, self.headers.get("user-agent"), raw))
                    body = json.dumps({"created": 1, "data": [{"b64_json": b64}]}).encode()
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):
                    pass

            relay = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
            threading.Thread(target=relay.serve_forever, daemon=True).start()
            api_base = f"http://127.0.0.1:{relay.server_address[1]}/v1"

            async def main():
                router = Router(model_list=[{
                    "model_name": "probe-image",
                    "litellm_params": {
                        "model": "openai/MF-NanoBanana-3",
                        "api_base": api_base,
                        "api_key": "sk-fake",
                        "order": 0,
                    },
                    "model_info": {
                        "id": "route-888api",
                        "order": 1,
                        "upstream_url_surface": "openai/chat",
                    },
                }], num_retries=0, disable_cooldowns=True)
                proxy_server.llm_router = router
                try:
                    with patch.object(trace, "_route_trace"):
                        answer = await router.aimage_generation(
                            model="probe-image", prompt="a tiny red dot"
                        )
                finally:
                    relay.shutdown()

                assert answer.data[0].b64_json.strip() == b64, answer
                assert len(seen) == 1, seen
                path, user_agent, raw = seen[0]
                assert path == "/v1/images/generations", seen
                assert isinstance(user_agent, str) and user_agent.startswith("Mozilla/"), user_agent
                sent = json.loads(raw)
                assert sent == {"model": "MF-NanoBanana-3", "prompt": "a tiny red dot"}, sent
                assert "extra_headers" not in sent and "headers" not in sent, sent

            asyncio.run(main())
            ''')

    def test_an_images_content_refusal_advances_to_a_sibling_route(self) -> None:
        """One relay's content-policy 400 is that route's verdict, not the turn's.

        Live 2026-12-09 07:05: ``/v1/images/edits`` on ``gpt-image-2.6-sunburst``
        walked youyangai's timeout and sisct2's "similar to third-party content"
        refusal, then stopped on wawapii's ``ContentPolicyViolationError`` ("this
        request may violate our content policy") while flux-code of the same
        order stood healthy and was never asked -- the client got 400 and litellm
        logged "No fallback was attempted".  The walk reads the exception's class
        name as terminal, which is right for a chat prompt and wrong for an
        Images call: every deployment draws its own picture, so the guard judges
        that route's output.  Each candidate is still asked once, and the caller
        still receives the refusing route's own 400 once all of them have.

        This probe is the incident: two relays on the same order, one refusing
        with the same body wawapii sent, one serving.
        """

        self.run_router_probe('''
            import asyncio
            import base64
            import json
            import threading
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
            from unittest.mock import patch

            from litellm import Router
            from litellm.proxy import proxy_server
            from young_router.proxy import patches, trace

            patches.install_all()

            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                "+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            b64 = base64.b64encode(png).decode()
            # The sentence two relays answered live on 2026-12-09.  Its body is
            # what litellm maps to ContentPolicyViolationError.
            policy_reply = (
                "本次请求可能违反我们的内容政策，因此暂时无法生成结果，请调整内容后重新尝试。"
            )
            # This installation's own router_settings: a 400 gets no retry on the
            # deployment that answered it, and num_retries covers the transports.
            retry_policy = {
                "AuthenticationErrorRetries": 0,
                "BadRequestErrorRetries": 0,
                "TimeoutErrorRetries": 2,
                "RateLimitErrorRetries": 8,
                "InternalServerErrorRetries": 2,
            }

            def relays(kinds):
                """One Images API per route name; ``kinds`` says who refuses."""
                calls, hosts, servers = [], {}, []

                class Relay(BaseHTTPRequestHandler):
                    def do_POST(self):
                        self.rfile.read(int(self.headers.get("content-length") or 0))
                        name = next(
                            route for route, host in hosts.items()
                            if host == self.headers.get("host")
                        )
                        calls.append(name)
                        if kinds[name] == "policy":
                            self._answer(400, {"error": {
                                "message": policy_reply,
                                "type": "invalid_request_error",
                                "code": "content_policy_violation",
                            }})
                        else:
                            self._answer(200, {
                                "created": 1,
                                "data": [{"b64_json": b64}],
                            })

                    def _answer(self, status, payload):
                        body = json.dumps(payload, ensure_ascii=False).encode()
                        self.send_response(status)
                        self.send_header("content-type", "application/json")
                        self.send_header("content-length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                    def log_message(self, *args):
                        pass

                for name in kinds:
                    server = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
                    threading.Thread(target=server.serve_forever, daemon=True).start()
                    servers.append(server)
                    hosts[name] = f"127.0.0.1:{server.server_address[1]}"
                return calls, hosts, servers

            async def ask(kinds):
                calls, hosts, servers = relays(kinds)
                router = Router(model_list=[{
                    "model_name": "probe-image",
                    "litellm_params": {
                        "model": "openai/banana",
                        "api_base": f"http://{hosts[name]}/v1",
                        "api_key": "sk-fake",
                        "order": 1,
                    },
                    "model_info": {
                        "id": f"route-{name}",
                        "order": 1,
                        "upstream_url_surface": "openai/chat",
                    },
                } for name in kinds], num_retries=2, disable_cooldowns=True,
                    enable_weighted_failover=True, retry_policy=retry_policy,
                    max_fallbacks=8)
                proxy_server.llm_router = router
                calls.clear()
                try:
                    answer = await router.aimage_edit(
                        model="probe-image", image=png, prompt="画一只猫"
                    )
                    return "served", list(calls), answer
                except Exception as error:
                    return "raised", list(calls), error
                finally:
                    for server in servers:
                        server.shutdown()

            async def main():
                events = []

                def record(event, **fields):
                    events.append(event)

                with patch.object(trace, "_route_trace", record):
                    # The pick is a weighted shuffle, so the refusing route has
                    # to come first for the walk to be the incident's.
                    for _ in range(20):
                        outcome, calls, answer = await ask({"a": "policy", "b": "ok"})
                        if calls and calls[0] == "a":
                            break
                    else:
                        raise AssertionError("the refusing route was never picked first")
                    assert outcome == "served", (outcome, calls, answer)
                    assert calls == ["a", "b"], calls
                    assert answer.data[0].b64_json.strip() == b64, answer

                    outcome, calls, error = await ask({"a": "policy", "b": "policy"})
                    assert outcome == "raised", (outcome, calls, error)
                    assert type(error).__name__ == "ContentPolicyViolationError", error
                    # Each deployment answered once: no byte replay onto a route
                    # that already refused this picture.
                    assert sorted(calls) == ["a", "b"], calls
                    assert policy_reply.split("，")[0] in str(error), error

                    outcome, calls, error = await ask({"a": "policy"})
                    assert outcome == "raised", (outcome, calls, error)
                    assert calls == ["a"], calls

                assert "images_route_refusal_failover_allowed" in events, events

            asyncio.run(main())
            ''')

    def test_native_responses_retry_retains_usage_and_closes_unread_stream(self) -> None:
        self.run_router_probe('''
            import asyncio
            from unittest.mock import AsyncMock, patch

            import litellm
            from litellm import Router
            from litellm.responses.streaming_iterator import (
                BaseResponsesAPIStreamingIterator, partial_responses_incomplete_event_on_disconnect,
            )
            from litellm.router_rust.core import RustCore
            from litellm.types.llms.openai import (
                ResponseCompletedEvent, ResponseIncompleteEvent, ResponsesAPIResponse,
            )
            from young_router.proxy import patches, trace

            patches.install_all()
            router = Router(model_list=[{
                "model_name": "probe",
                "litellm_params": {"model": "openai/gpt-4o", "api_key": "sk-fake"},
                "model_info": {"id": "route"},
            }], num_retries=0)
            completed = ResponseCompletedEvent(type="response.completed", response=ResponsesAPIResponse(
                id="resp-completed", created_at=0, status="completed",
                output=[{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "done"},
                ]}],
                usage={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
            ))
            partial = ResponseIncompleteEvent(type="response.incomplete", response=ResponsesAPIResponse(
                id="resp-partial", created_at=0, status="incomplete", output=[],
            ))

            class NativeStream(BaseResponsesAPIStreamingIterator):
                def __init__(self, context_error=False):
                    self.context_error = context_error
                    self.completed_response = None
                    self.reads = 0
                    self.closed = False
                    self._hidden_params = {"additional_headers": {"x-probe": "present"}}

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    self.reads += 1
                    if self.context_error:
                        raise litellm.ContextWindowExceededError(
                            message="context_length_exceeded", model="gpt-4o", llm_provider="openai",
                        )
                    assert self.reads == 1, "the router must stop at the terminal event"
                    self.completed_response = completed
                    return completed

                async def aclose(self):
                    self.closed = True

                def partial_response_on_disconnect(self):
                    return partial

            async def main():
                attempts = []

                async def provider(**kwargs):
                    stream = NativeStream(context_error=not attempts)
                    attempts.append((kwargs.get("truncation"), stream))
                    return stream

                reporter = AsyncMock()
                with patch.object(litellm, "aresponses", provider), patch.object(
                    RustCore, "report_stream_success", reporter,
                ):
                    response = await router.aresponses(model="probe", input="test", stream=True)
                    assert isinstance(response, BaseResponsesAPIStreamingIterator)
                    assert response._hidden_params["additional_headers"]["x-probe"] == "present"
                    assert partial_responses_incomplete_event_on_disconnect(response) is partial
                    assert await anext(response) is completed
                    assert response.completed_response is completed
                    await response.aclose()
                    await asyncio.sleep(0)
                    assert [policy for policy, stream in attempts] == [None, "auto"], attempts
                    assert all(stream.closed for policy, stream in attempts)
                    reporter.assert_awaited_once()
                    assert reporter.await_args.args[0]["standard_logging_object"]["total_tokens"] == 7

                    unread = await router.aresponses(model="probe", input="test", stream=True)
                    await unread.aclose()
                    unread_source = attempts[-1][1]
                    assert unread_source.closed and unread_source.reads == 0
                    reporter.assert_awaited_once()

            with patch.object(trace, "_route_trace"):
                asyncio.run(main())
            ''')

    def test_an_order_emptied_by_the_filter_walks_to_the_next_one(self) -> None:
        """A filter that empties the walk's target order must not end the call.

        The head hedge reserves the deployment it is prefilling, and the
        deployment filter is where the walk learns that route is unavailable:
        the walk asks for its target order by name, so an empty answer has to
        mean "next order", not "no route at all".  Live 2026-11-26: the
        order-1 fallback landed on the deployment the hedge had
        been prefilling for ten seconds, and the relay refused both copies of
        the same 50 KB body; this pin is what makes the reservation actually
        change the route instead of ending the turn.
        """

        self.run_router_probe('''
            import asyncio
            from unittest.mock import patch

            import litellm
            from litellm import Router
            from litellm.integrations.custom_logger import CustomLogger
            from litellm.proxy import proxy_server
            from young_router.proxy import patches

            patches.install_all()

            class DropOrderOne(CustomLogger):
                """What the young-router filter does with a live hedge's route."""

                async def async_filter_deployments(
                    self, model, healthy_deployments, messages=None,
                    request_kwargs=None, parent_otel_span=None,
                ):
                    from young_router.proxy import responses_request

                    target_order = (request_kwargs or {}).get("_target_order")
                    if target_order is not None:
                        healthy_deployments = [
                            deployment for deployment in healthy_deployments
                            if responses_request._deployment_order(deployment)
                            == target_order
                        ]
                    return [
                        deployment for deployment in healthy_deployments
                        if responses_request._deployment_id(deployment) != "order1"
                    ]

            litellm.callbacks = [DropOrderOne()]
            router = Router(model_list=[
                {
                    "model_name": "probe",
                    "litellm_params": {"model": "openai/fixture", "api_key": "sk-fake", "order": order},
                    "model_info": {"id": route},
                }
                for order, route in enumerate(["order0", "order1", "order2"])
            ], num_retries=0, disable_cooldowns=True)
            proxy_server.llm_router = router

            class CapacityRefusal(Exception):
                status_code = 503

            async def main():
                calls = []

                async def provider(**kwargs):
                    route = (kwargs.get("model_info") or {}).get("id")
                    calls.append(route)
                    if route != "order2":
                        raise CapacityRefusal("all available accounts exhausted")
                    return {
                        "id": "answer",
                        "choices": [{
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }],
                    }

                with patch.object(litellm, "acompletion", provider):
                    answer = await asyncio.wait_for(
                        router.acompletion(
                            model="probe",
                            messages=[{"role": "user", "content": "hi"}],
                        ),
                        20,
                    )
                assert calls == ["order0", "order2"], calls
                assert answer["_hidden_params"]["model_id"] == "order2", answer

            with patch("young_router.proxy.trace._route_trace"):
                asyncio.run(main())
            ''')
