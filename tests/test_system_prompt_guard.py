from __future__ import annotations

import copy
from hook_test_utils import *


def _chat_request() -> dict:
    return {
        "model": "gemini-4-neon",
        "stream": True,
        "messages": [
            {"role": "system", "content": "只输出中文，并用无序列表。"},
            {"role": "user", "content": "请总结这段论文。"},
        ],
        "generationConfig": {
            "thinkingConfig": {
                "includeThoughts": True,
                "thinkingLevel": "XHIGH",
            }
        },
        "stream_options": {"include_usage": True},
        "proxy_server_request": {"path": "/v1/chat/completions"},
        "litellm_call_id": "sysprompt-test",
        "model_info": {"id": "dep-a", "model_group": "gemini-4-neon"},
        "litellm_params": {
            "model": "openai/gemini-4-neon",
            "api_base": "https://upstream.example/v1",
            "order": 0,
        },
    }


def _visible_content(chunks: list[object]) -> str:
    fragments: list[str] = []
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or choice.get("message") or {}
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                fragments.append(delta["content"])
    return "".join(fragments)


class SystemPromptGuardTests(HookTestCase):
    def _prepared(self) -> tuple[object, dict, dict]:
        hooks, _ = load_hook_module()
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        marker = {"model_info": {"id": "dep-a", "model_group": "gemini-4-neon"}}
        previous = hooks._CURRENT_SELECTED_DEPLOYMENT.get()
        previous_box = hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.get()
        self.addCleanup(hooks._CURRENT_SELECTED_DEPLOYMENT.set, previous)
        self.addCleanup(hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.set, previous_box)
        hooks._CURRENT_SELECTED_DEPLOYMENT.set(marker)
        hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.set({"marker": marker})
        original = _chat_request()
        prepared = guard.prepare_deployment_call(original, "acompletion")
        self.assertIsNotNone(prepared)
        assert prepared is not None
        state = guard.state_for_request(prepared)
        self.assertIsInstance(state, dict)
        assert isinstance(state, dict)
        self.assertIn(guard._STATE_KEY, marker)
        return hooks, original, state

    def test_prepare_appends_a_unique_marker_to_the_system_message(self) -> None:
        hooks, original, _ = self._prepared()
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        prepared = guard.prepare_deployment_call(copy.deepcopy(original), "acompletion")
        self.assertIsNotNone(prepared)
        assert prepared is not None
        state = guard.state_for_request(prepared)
        assert isinstance(state, dict)
        system = prepared["messages"][0]["content"]
        self.assertTrue(system.startswith(original["messages"][0]["content"]))
        self.assertIn(state["marker"], system)
        self.assertIn(guard.marker_instruction(state["marker"]), system)
        self.assertEqual(prepared["messages"][1], original["messages"][1])
        self.assertIsNone(guard.prepare_deployment_call(prepared, "acompletion"))

    def test_retry_messages_copy_the_system_prompt_into_the_last_user_message(self) -> None:
        _, original, state = self._prepared()
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        prepared = guard.prepare_deployment_call(copy.deepcopy(original), "acompletion")
        assert prepared is not None
        prepared_state = guard.state_for_request(prepared)
        assert isinstance(prepared_state, dict)
        messages = guard.inject_system_prompt_for_retry(prepared["messages"], prepared_state)
        self.assertIsNotNone(messages)
        assert messages is not None
        self.assertEqual(messages[0]["content"], original["messages"][0]["content"])
        user = messages[-1]["content"]
        self.assertIn(original["messages"][0]["content"], user)
        self.assertIn(prepared_state["marker"], user)
        self.assertIn(original["messages"][1]["content"], user)

    def test_unsupported_shapes_are_left_alone(self) -> None:
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        request = _chat_request()
        with_tools = copy.deepcopy(request)
        with_tools["tools"] = [{"type": "function", "function": {"name": "x"}}]
        self.assertIsNone(guard.prepare_deployment_call(with_tools, "acompletion"))
        other_endpoint = copy.deepcopy(request)
        other_endpoint["proxy_server_request"] = {"path": "/v1/responses"}
        self.assertIsNone(guard.prepare_deployment_call(other_endpoint, "acompletion"))
        no_system = copy.deepcopy(request)
        no_system["messages"] = [{"role": "user", "content": "hi"}]
        self.assertIsNone(guard.prepare_deployment_call(no_system, "acompletion"))

    def test_gateway_generated_media_tools_do_not_disable_the_guard(self) -> None:
        hooks, original, _ = self._prepared()
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        generation = sys.modules["young_router.proxy.generation_tools"]
        names = ("image_generation", "video_generation", "audio_generation")
        token = generation.owned.set({name: ["model"] for name in names})
        self.addCleanup(generation.owned.reset, token)
        request = copy.deepcopy(original)
        request["tools"] = [
            {
                "type": "function",
                "function": {"name": name, "parameters": {"type": "object"}},
            }
            for name in names
        ]

        prepared = guard.prepare_deployment_call(request, "acompletion")

        self.assertIsNotNone(prepared)
        assert prepared is not None
        state = guard.state_for_request(prepared)
        assert isinstance(state, dict)
        self.assertIn(state["marker"], prepared["messages"][0]["content"])

        with_client_tool = copy.deepcopy(request)
        with_client_tool["tools"].append(
            {
                "type": "function",
                "function": {"name": "client_tool", "parameters": {"type": "object"}},
            }
        )
        self.assertIsNone(guard.prepare_deployment_call(with_client_tool, "acompletion"))

    def test_trimmed_stream_chunk_keeps_litellm_object_type(self) -> None:
        guard = sys.modules["young_router.proxy.system_prompt_guard"]

        class ChunkPart:
            def __init__(self, content: str) -> None:
                self.content = content

        class DecodedChunk:
            def __init__(self, content: str) -> None:
                self.choices = [types.SimpleNamespace(delta=ChunkPart(content))]

            def model_dump(self) -> dict:
                return {
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": self.choices[0].delta.content},
                        }
                    ],
                }

        marker = "SYSVERIFY-ABCDEF"
        chunk = DecodedChunk(f"{marker}\n\n中文答案")
        trimmed, remaining = guard.trim_chat_chunk_prefix(
            chunk,
            len(marker) + 2,
        )

        self.assertEqual(0, remaining)
        self.assertIsInstance(trimmed, DecodedChunk)
        self.assertEqual("中文答案", trimmed.choices[0].delta.content)
        self.assertEqual(
            "中文答案",
            trimmed.model_dump()["choices"][0]["delta"]["content"],
        )

    async def test_stream_marker_is_stripped_before_delivery(self) -> None:
        hooks, original, state = self._prepared()
        streaming = sys.modules["young_router.proxy.streaming"]
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        marker = state["marker"]
        request = copy.deepcopy(original)
        guard.update_request_state(request, state)

        async def upstream():
            yield {"choices": [{"index": 0, "delta": {"content": marker[:8]}}]}
            yield {"choices": [{"index": 0, "delta": {"content": marker[8:] + "\n\n中文答案"}}]}
            yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in streaming._yield_start_buffered_stream_with_error_fallback(
                upstream(),
                request,
            )
        ]
        self.assertEqual(_visible_content(chunks), "中文答案")
        self.assertNotIn(marker, json.dumps(chunks, ensure_ascii=False))

    async def test_missing_marker_retries_the_same_deployment_with_a_visible_system_copy(self) -> None:
        hooks, original, state = self._prepared()
        streaming = sys.modules["young_router.proxy.streaming"]
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        proxy_server = sys.modules["litellm.proxy.proxy_server"]
        marker = state["marker"]

        class RetryRouter:
            def __init__(self) -> None:
                self.calls: list[dict] = []

            async def acompletion(self, **kwargs):
                self.calls.append(kwargs)

                async def stream():
                    yield {"choices": [{"index": 0, "delta": {"content": marker}}]}
                    yield {"choices": [{"index": 0, "delta": {"content": "\n中文答案"}}]}
                    yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

                return stream()

        router = RetryRouter()
        previous_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = router
        self.addCleanup(setattr, proxy_server, "llm_router", previous_router)

        request = copy.deepcopy(original)
        guard.update_request_state(request, state)

        async def upstream():
            yield {"choices": [{"index": 0, "delta": {"content": "英文泛泛总结"}}]}
            yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in streaming._yield_start_buffered_stream_with_error_fallback(
                upstream(),
                request,
            )
        ]
        self.assertEqual(_visible_content(chunks), "中文答案")
        self.assertNotIn("英文泛泛总结", json.dumps(chunks, ensure_ascii=False))
        self.assertNotIn(marker, json.dumps(chunks, ensure_ascii=False))
        self.assertEqual(len(router.calls), 1)

        captured = router.calls[0]
        retry_state = guard.state_for_request(captured)
        self.assertIsInstance(retry_state, dict)
        assert isinstance(retry_state, dict)
        self.assertIs(retry_state.get("injected"), True)
        self.assertEqual(
            captured.get(hooks._SURFACE_TARGET_DEPLOYMENT_ID_KEY),
            "dep-a",
        )
        self.assertEqual(captured.get("generationConfig"), original["generationConfig"])
        self.assertEqual(captured.get("stream_options"), original["stream_options"])
        self.assertEqual(captured["messages"][0]["content"], original["messages"][0]["content"])
        self.assertIn(original["messages"][0]["content"], captured["messages"][-1]["content"])
        self.assertIn(marker, captured["messages"][-1]["content"])
        self.assertIsNot(
            captured["litellm_metadata"].get(hooks._STREAM_ERROR_FALLBACK_METADATA_KEY),
            True,
        )

    async def test_retry_is_not_repeated_when_the_visible_copy_still_has_no_marker(self) -> None:
        hooks, original, state = self._prepared()
        streaming = sys.modules["young_router.proxy.streaming"]
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        proxy_server = sys.modules["litellm.proxy.proxy_server"]
        calls: list[dict] = []

        class RetryRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)

                async def stream():
                    yield {"choices": [{"index": 0, "delta": {"content": "第二次回答"}}]}
                    yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

                return stream()

        router = RetryRouter()
        previous_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = router
        self.addCleanup(setattr, proxy_server, "llm_router", previous_router)
        request = copy.deepcopy(original)
        guard.update_request_state(request, state)

        async def upstream():
            yield {"choices": [{"index": 0, "delta": {"content": "第一次回答"}}]}
            yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in streaming._yield_start_buffered_stream_with_error_fallback(
                upstream(),
                request,
            )
        ]
        self.assertEqual(_visible_content(chunks), "第二次回答")
        self.assertEqual(len(calls), 1)

    async def test_pre_call_hook_applies_the_guard_to_chat_requests(self) -> None:
        hooks, original, _ = self._prepared()
        hook = hooks.YoungRouterHook()
        marker = {"model_info": {"id": "dep-a", "model_group": "gemini-4-neon"}}
        previous = hooks._CURRENT_SELECTED_DEPLOYMENT.get()
        previous_box = hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.get()
        self.addCleanup(hooks._CURRENT_SELECTED_DEPLOYMENT.set, previous)
        self.addCleanup(hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.set, previous_box)
        hooks._CURRENT_SELECTED_DEPLOYMENT.set(marker)
        hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.set({"marker": marker})
        updated = await hook.async_pre_call_deployment_hook(
            copy.deepcopy(original),
            "acompletion",
        )
        self.assertIsNotNone(updated)
        assert updated is not None
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        state = guard.state_for_request(updated)
        self.assertIsInstance(state, dict)
        assert isinstance(state, dict)
        self.assertIn(state["marker"], updated["messages"][0]["content"])
        self.assertIn(guard._STATE_KEY, marker)

    async def test_pre_call_hook_keeps_state_before_a_route_is_selected(self) -> None:
        hooks, original, _ = self._prepared()
        hook = hooks.YoungRouterHook()
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        previous = hooks._CURRENT_SELECTED_DEPLOYMENT.get()
        previous_box = hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.get()
        self.addCleanup(hooks._CURRENT_SELECTED_DEPLOYMENT.set, previous)
        self.addCleanup(hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.set, previous_box)
        hooks._CURRENT_SELECTED_DEPLOYMENT.set(None)
        hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.set(None)

        updated = await hook.async_pre_call_hook(
            None,
            None,
            copy.deepcopy(original),
            "acompletion",
        )

        self.assertIsNotNone(updated)
        assert updated is not None
        state = guard.state_for_request(updated)
        self.assertIsInstance(state, dict)
        assert isinstance(state, dict)
        self.assertIn(state["marker"], updated["messages"][0]["content"])

        marker = {"model_info": {"id": "dep-a", "model_group": "gemini-4-neon"}}
        hooks._CURRENT_SELECTED_DEPLOYMENT.set(marker)
        hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.set({"marker": marker})
        attached = await hook.async_pre_call_deployment_hook(
            updated,
            "acompletion",
        )

        self.assertIsInstance(attached, dict)
        self.assertEqual(state, marker.get(guard._STATE_KEY))

    def test_head_hedge_winner_adopts_guard_state_from_the_route_marker(self) -> None:
        hooks, original, state = self._prepared()
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        streaming = sys.modules["young_router.proxy.streaming"]
        marker = {
            "model_info": {"id": "dep-a", "model_group": "gemini-4-neon"},
            "litellm_params": {
                "model": "openai/gemini-4-neon",
                "api_base": "https://upstream.example/v1",
            },
        }
        marker[guard._STATE_KEY] = copy.deepcopy(state)
        payload = copy.deepcopy(original)
        hooks._apply_selected_deployment_marker_to_request(payload, marker)
        guard.update_request_state(payload, state)
        request = copy.deepcopy(original)

        streaming._adopt_head_hedge_winner(request, object(), payload)

        adopted = guard.state_for_request(request)
        self.assertIsInstance(adopted, dict)
        assert isinstance(adopted, dict)
        self.assertEqual(state["marker"], adopted["marker"])

    async def test_non_streaming_missing_marker_retries_with_a_visible_system_copy(self) -> None:
        hooks, original, _ = self._prepared()
        streaming = sys.modules["young_router.proxy.streaming"]
        guard = sys.modules["young_router.proxy.system_prompt_guard"]
        proxy_server = sys.modules["litellm.proxy.proxy_server"]
        request = copy.deepcopy(original)
        request["stream"] = False
        marker = {"model_info": {"id": "dep-a", "model_group": "gemini-4-neon"}}
        previous = hooks._CURRENT_SELECTED_DEPLOYMENT.get()
        previous_box = hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.get()
        self.addCleanup(hooks._CURRENT_SELECTED_DEPLOYMENT.set, previous)
        self.addCleanup(hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.set, previous_box)
        hooks._CURRENT_SELECTED_DEPLOYMENT.set(marker)
        hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.set({"marker": marker})
        prepared = guard.prepare_deployment_call(request, "acompletion")
        assert prepared is not None
        state = guard.state_for_request(prepared)
        assert isinstance(state, dict)
        token = state["marker"]
        calls: list[dict] = []

        class RetryRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)
                return {
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": f"{token}\n中文答案",
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }

        previous_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = RetryRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", previous_router)
        response = await streaming._verify_system_prompt_non_streaming_response(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "英文回答"},
                        "finish_reason": "stop",
                    }
                ]
            },
            prepared,
        )
        self.assertEqual(
            response["choices"][0]["message"]["content"],
            "中文答案",
        )
        self.assertEqual(len(calls), 1)
        captured = calls[0]
        self.assertIs(captured.get("stream"), False)
        self.assertNotIn("stream_options", captured)
        self.assertEqual(captured.get("model"), "gemini-4-neon")
        self.assertEqual(captured.get(hooks._SURFACE_TARGET_DEPLOYMENT_ID_KEY), "dep-a")
        self.assertEqual(captured["messages"][0]["content"], original["messages"][0]["content"])
        self.assertIn(original["messages"][0]["content"], captured["messages"][-1]["content"])


