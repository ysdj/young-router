from __future__ import annotations

from hook_test_utils import *

import importlib

import re

from unittest import mock


class HookStreamingResponseEventTests(HookTestCase):

    async def test_synthetic_timeout_notice_is_not_delivered(self) -> None:
        """A relay's timeout guard is an answer-shaped failure, not an answer.

        flux-code answers an over-long turn with a normal completion whose id
        is ``chatcmpl-timeout-guard`` and whose text is a billing notice.  The
        stream must fail before that text reaches the client, so routing can
        cool the route and serve the turn elsewhere.
        """

        load_hook_module()
        from young_router.proxy import streaming

        notice = (
            "[req_ed0265f2] [deepseek-v4.1-flash-mod]\n"
            "**Request exceeded 570s limit**\n"
            "**Recommended tools:**\n"
            "- These responses are optimized for opencode, Claude Code, and Codex."
        )
        chunk = {
            "id": "chatcmpl-timeout-guard",
            "object": "chat.completion.chunk",
            "model": "deepseek-v4.1-flash-mod",
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": notice},
                    "finish_reason": "stop",
                }
            ],
        }

        async def source():
            yield chunk

        delivered = []
        with self.assertRaises(Exception) as raised:
            async for delivered_chunk in streaming._stream_with_idle_timeout(
                source(),
                {"model": "deepseek-v4.1-flash", "stream": True},
            ):
                delivered.append(delivered_chunk)

        self.assertEqual(delivered, [])
        self.assertIn("synthetic timeout notice", str(raised.exception))

    async def test_an_answer_quoting_the_notice_is_delivered(self) -> None:
        load_hook_module()
        from young_router.proxy import streaming

        chunk = {
            "id": "chatcmpl-normal",
            "object": "chat.completion.chunk",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "content": (
                            "The relay's **Request exceeded 570s limit** notice "
                            "is not an answer."
                        )
                    },
                    "finish_reason": "stop",
                }
            ],
        }

        async def source():
            yield chunk

        delivered = []
        async for delivered_chunk in streaming._stream_with_idle_timeout(
            source(),
            {"model": "deepseek-v4.1-flash", "stream": True},
        ):
            delivered.append(delivered_chunk)

        self.assertEqual(1, len(delivered))

    def test_encoded_timeout_guard_response_id_is_recognized(self) -> None:
        load_hook_module()
        from young_router.proxy import streaming
        import base64

        def encoded(upstream_id: str) -> str:
            raw = (
                "litellm:custom_llm_provider:openai;model_id:3c115d5f;"
                f"response_id:{upstream_id}"
            )
            return "resp_" + base64.b64encode(raw.encode()).decode()

        self.assertTrue(
            streaming._synthetic_timeout_notice_id(
                encoded("chatcmpl-timeout-guard")
            )
        )
        self.assertFalse(
            streaming._synthetic_timeout_notice_id(encoded("chatcmpl-6ae8a53a"))
        )
        # The id recorded by Pi on 2026-11-02, unpadded, exactly as delivered.
        self.assertTrue(
            streaming._synthetic_timeout_notice_id(
                "resp_bGl0ZWxsbTpjdXN0b21fbGxtX3Byb3ZpZGVyOm9wZW5haTttb2Rl"
                "bF9pZDozYzExNWQ1ZjtyZXNwb25zZV9pZDpjaGF0Y21wbC10aW1lb3V0"
                "LWd1YXJk"
            )
        )

    async def test_non_streaming_timeout_guard_is_rejected(self) -> None:
        load_hook_module()
        from young_router.proxy import streaming

        response = {
            "id": "chatcmpl-timeout-guard",
            "object": "chat.completion",
            "model": "deepseek-v4.1-flash-mod",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": (
                            "[req_x] [deepseek-v4.1-flash-mod]\n"
                            "**Request exceeded 570s limit**\n"
                            "**Recommended tools:**\n"
                            "- These responses are optimized for opencode, "
                            "Claude Code, and Codex."
                        ),
                    }
                }
            ],
        }

        with self.assertRaises(Exception) as raised:
            async for _ in streaming._non_streaming_response_as_stream(
                response,
                {"model": "deepseek-v4.1-flash", "stream": False},
            ):
                pass
        self.assertIn("synthetic timeout notice", str(raised.exception))

    async def test_chat_bridge_rejects_the_notice_before_its_text(self) -> None:
        load_hook_module()
        from young_router.proxy import responses_execution

        notice = (
            "[req_x] [deepseek-v4.1-flash-mod]\n"
            "**Request exceeded 570s limit**\n"
            "**Recommended tools:**\n"
            "- These responses are optimized for opencode, Claude Code, and Codex."
        )

        class MarkedChatStream:
            _young_router_selected_deployment_marker = {
                "model_info": {
                    "id": "3c115d5f",
                    "model_group": "deepseek-v4.1-flash",
                },
                "litellm_params": {"model": "deepseek-v4.1-flash"},
            }

            def __aiter__(self):
                return self._iterate()

            async def _iterate(self):
                yield {
                    "id": "chatcmpl-timeout-guard",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": notice},
                            "finish_reason": None,
                        }
                    ],
                }

        events = []
        with self.assertRaises(Exception) as raised:
            async for event in responses_execution.responses_chat_bridge_stream(
                {"model": "deepseek-v4.1-flash", "stream": True},
                MarkedChatStream(),
            ):
                events.append(event)

        self.assertNotIn(
            "response.output_text.delta",
            [event.get("type") for event in events if isinstance(event, dict)],
        )
        self.assertEqual(
            "3c115d5f",
            getattr(raised.exception, "failed_deployment_id", None),
        )
        self.assertIn("synthetic timeout notice", str(raised.exception))

    async def test_leaked_tool_call_markup_is_rejected_in_the_bridge(self) -> None:
        """A route that leaks DSML tags as text must fail, not answer.

        flux-code's ``-mod`` variant returns DeepSeek's tool-call closing tags
        in ``content``; Codex then renders a call it cannot execute and the
        turn stops.  The bridge rejects the leak before the delta carrying it
        reaches the client.
        """

        load_hook_module()
        from young_router.proxy import responses_execution

        leaked = (
            '[{"text": "版式参数已确认。", "text": "收集字体"}]'
            "</| DSLM | invoke>\n</| DSLM | calls>"
        )

        class MarkedChatStream:
            _young_router_selected_deployment_marker = {
                "model_info": {
                    "id": "3c115d5f",
                    "model_group": "deepseek-v4.1-flash",
                },
                "litellm_params": {"model": "deepseek-v4.1-flash"},
            }

            def __aiter__(self):
                return self._iterate()

            async def _iterate(self):
                yield {
                    "id": "chatcmpl-normal",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": leaked},
                            "finish_reason": None,
                        }
                    ],
                }

        events = []
        with self.assertRaises(Exception) as raised:
            async for event in responses_execution.responses_chat_bridge_stream(
                {"model": "deepseek-v4.1-flash", "stream": True},
                MarkedChatStream(),
            ):
                events.append(event)

        deltas = [
            event.get("delta")
            for event in events
            if isinstance(event, dict)
            and event.get("type") == "response.output_text.delta"
        ]
        self.assertFalse(
            any("</| DSLM | calls>" in str(delta) for delta in deltas)
        )
        self.assertEqual(
            "3c115d5f",
            getattr(raised.exception, "failed_deployment_id", None),
        )
        self.assertIn("tool-call markup", str(raised.exception))

    async def test_split_tool_call_markup_is_still_rejected(self) -> None:
        load_hook_module()
        from young_router.proxy import responses_execution

        async def chat_stream():
            yield {
                "id": "chatcmpl-normal",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "prefix </| DSLM | in"},
                        "finish_reason": None,
                    }
                ],
            }
            yield {
                "id": "chatcmpl-normal",
                "object": "chat.completion.chunk",
                "choices": [
                    {"index": 0, "delta": {"content": "voke>"}, "finish_reason": None}
                ],
            }

        with self.assertRaises(Exception) as raised:
            async for _ in responses_execution.responses_chat_bridge_stream(
                {"model": "deepseek-v4.1-flash", "stream": True},
                chat_stream(),
            ):
                pass
        self.assertIn("tool-call markup", str(raised.exception))

    async def test_discussing_dsml_is_not_rejected(self) -> None:
        load_hook_module()
        from young_router.proxy import responses_execution

        async def chat_stream():
            yield {
                "id": "chatcmpl-normal",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "content": (
                                "DeepSeek V4 emits DSML tool calls; a native "
                                "route parses them into tool_calls."
                            )
                        },
                        "finish_reason": "stop",
                    }
                ],
            }

        events = [
            event
            async for event in responses_execution.responses_chat_bridge_stream(
                {"model": "deepseek-v4.1-flash", "stream": True},
                chat_stream(),
            )
        ]
        text = "".join(
            event.get("delta", "")
            for event in events
            if isinstance(event, dict)
            and event.get("type") == "response.output_text.delta"
        )
        self.assertIn("DSML", text)

    async def test_stream_funnel_rejects_leaked_tool_call_markup(self) -> None:
        load_hook_module()
        from young_router.proxy import streaming

        async def source():
            yield {
                "id": "chatcmpl-normal",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "done</| DSLM | calls>"},
                        "finish_reason": "stop",
                    }
                ],
            }

        delivered = []
        with self.assertRaises(Exception) as raised:
            async for chunk in streaming._stream_with_idle_timeout(
                source(),
                {"model": "deepseek-v4.1-flash", "stream": True},
            ):
                delivered.append(chunk)
        self.assertEqual([], delivered)
        self.assertIn("tool-call markup", str(raised.exception))

    async def test_content_array_text_is_unwrapped(self) -> None:
        """flux-code serializes the Responses content array as the answer.

        The client must receive the inner text, not the JSON wrapper, and the
        answer may arrive split across several chat deltas.
        """

        load_hook_module()
        from young_router.proxy import responses_execution

        async def chat_stream():
            yield {
                "id": "chatcmpl-normal",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "content": '[{"type":"text","text":"Investigation'
                        },
                        "finish_reason": None,
                    }
                ],
            }
            yield {
                "id": "chatcmpl-normal",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": ' complete.\\n\\nDone."}]'},
                        "finish_reason": "stop",
                    }
                ],
            }

        events = [
            event
            async for event in responses_execution.responses_chat_bridge_stream(
                {"model": "deepseek-v4.1-flash", "stream": True},
                chat_stream(),
            )
        ]
        deltas = "".join(
            event.get("delta", "")
            for event in events
            if isinstance(event, dict)
            and event.get("type") == "response.output_text.delta"
        )
        self.assertNotIn('"type":"text"', deltas)
        self.assertEqual("Investigation complete.\n\nDone.", deltas)

    async def test_a_normal_bracket_answer_is_not_held(self) -> None:
        load_hook_module()
        from young_router.proxy import responses_execution

        async def chat_stream():
            yield {
                "id": "chatcmpl-normal",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "[1, 2, 3]"},
                        "finish_reason": "stop",
                    }
                ],
            }

        events = [
            event
            async for event in responses_execution.responses_chat_bridge_stream(
                {"model": "deepseek-v4.1-flash", "stream": True},
                chat_stream(),
            )
        ]
        deltas = "".join(
            event.get("delta", "")
            for event in events
            if isinstance(event, dict)
            and event.get("type") == "response.output_text.delta"
        )
        self.assertEqual("[1, 2, 3]", deltas)

    async def test_context_failed_terminal_propagates_without_replay(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-original",
                    "status": "failed",
                    "error": {
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                        "message": "Your input exceeds the context window of this model.",
                    },
                },
            }

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                raise AssertionError("context failure must not be replayed")

        proxy_server.llm_router = FakeRouter()
        first_output = [
            {"type": "input_text", "text": "alpha-" + ("a" * 125000)},
            {"type": "input_text", "text": "-omega"},
        ]
        second_output = [
            {"type": "input_text", "text": "start-" + ("b" * 125000)},
            {"type": "input_text", "text": "-finish"},
        ]
        request_data = {
            "model": "default-chat",
            "input": [
                {"type": "message", "role": "user", "content": "Continue."},
                {
                    "type": "custom_tool_call",
                    "id": "ctc_keep",
                    "call_id": "call_keep",
                    "name": "exec",
                    "input": "const result = await tools.exec_command({});",
                },
                {
                    "type": "custom_tool_call_output",
                    "id": "ctco_keep",
                    "call_id": "call_keep",
                    "output": first_output,
                },
                {
                    "type": "custom_tool_call_output",
                    "id": "ctco_second",
                    "call_id": "call_second",
                    "output": second_output,
                },
            ],
            "stream": True,
            "client_metadata": {
                "thread_id": "thread-context-stream-retry",
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "model_info": {
                "id": "same-deployment",
                "route_key": "provider / default-chat / key=primary",
            },
        }

        with self.assertRaises(RuntimeError) as raised:
            async for _chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            ):
                pass

        self.assertTrue(hooks._is_context_size_error(raised.exception))
        self.assertEqual(calls, [])
        self.assertEqual(request_data["input"][2]["output"], first_output)
        self.assertFalse(hasattr(raised.exception, "failed_deployment_id"))
        self.assertNotIn("_excluded_deployment_ids", request_data)

    async def test_context_failed_terminal_propagates_second_context_error_without_looping(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        def context_failed_stream(response_id):
            async def stream():
                yield {"type": "response.created", "response": {"id": response_id}}
                yield {
                    "type": "response.failed",
                    "response": {
                        "id": response_id,
                        "status": "failed",
                        "error": {
                            "type": "invalid_request_error",
                            "code": "context_length_exceeded",
                            "message": "Your input exceeds the context window of this model.",
                        },
                    },
                }
            return stream()

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                return context_failed_stream("resp-retry")

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [
                {"type": "message", "role": "user", "content": "Continue."},
                {
                    "type": "function_call_output",
                    "call_id": "call_large",
                    "output": "x" * 250000,
                },
            ],
            "stream": True,
            "client_metadata": {
                "thread_id": "thread-context-stream-retry",
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "model_info": {
                "id": "same-deployment",
                "route_key": "provider / default-chat / key=primary",
            },
        }

        with self.assertRaises(RuntimeError) as raised:
            chunks = []
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=context_failed_stream("resp-original"),
                request_data=request_data,
            ):
                chunks.append(chunk)

        self.assertTrue(hooks._is_context_size_error(raised.exception))
        self.assertEqual(getattr(raised.exception, "status_code", None), 400)
        self.assertEqual(calls, [])
        self.assertFalse(hasattr(raised.exception, "failed_deployment_id"))
        self.assertNotIn("_excluded_deployment_ids", request_data)
    async def test_the_turn_opens_before_the_upstream_speaks(self) -> None:
        """A Responses client's clock starts at ``response.created``.

        The routes serving these models answer on the Chat wire, and LiteLLM
        yields the first event only once the model has written its first token:
        measured on the live host, the upstream's own ``response.created``
        reached the process 230 ms in while the client still held nothing at
        900-1300 ms, against 170 ms at the official endpoint.  So the router
        opens the turn itself, before it has read anything, and keeps that id
        for every frame that follows.
        """

        hooks, _proxy_server = load_hook_module()
        hook = hooks.YoungRouterHook()
        released = asyncio.Event()

        async def slow_upstream():
            # Nothing at all until the test says so: exactly the window a client
            # spends staring at an empty turn.
            await released.wait()
            yield {"type": "response.created", "response": {"id": "resp-upstream"}}
            yield {"type": "response.output_text.delta", "delta": "hello"}
            yield {
                "type": "response.completed",
                "response": {"id": "resp-upstream", "status": "completed"},
            }

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Say hello."}],
            "stream": True,
            "model_info": {"id": "chat-route", "order": 1},
        }

        stream = hook.async_post_call_streaming_iterator_hook(
            user_api_key_dict=None,
            response=slow_upstream(),
            request_data=request_data,
        )

        # The opening frames must arrive while the upstream has said nothing.
        first = await asyncio.wait_for(stream.__anext__(), timeout=5)
        second = await asyncio.wait_for(stream.__anext__(), timeout=5)
        self.assertEqual(first["type"], "response.created")
        self.assertEqual(second["type"], "response.in_progress")
        self.assertFalse(released.is_set())

        announced_id = first["response"]["id"]
        self.assertTrue(announced_id)

        released.set()
        rest = [chunk async for chunk in stream]

        self.assertEqual(
            [chunk["type"] for chunk in rest],
            ["response.output_text.delta", "response.completed"],
        )
        # The upstream's own opening frame does not survive: one turn, one id.
        self.assertEqual(rest[-1]["response"]["id"], announced_id)
        self.assertNotIn("resp-upstream", json.dumps(rest))

    async def test_responses_stream_with_text_delta_is_not_buffered_until_completed(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("active text streams must not invoke fallback")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            yield {"type": "response.output_text.delta", "delta": "hello"}
            yield {"type": "response.completed", "response": {"id": "resp-original"}}

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Say hello."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        # The turn opens under the router's own id, and the upstream's own
        # ``response.created`` does not survive it: one turn, one id.
        self.assertEqual(
            [chunk["type"] for chunk in chunks],
            [
                "response.created",
                "response.in_progress",
                "response.output_text.delta",
                "response.completed",
            ],
        )
        announced_id = chunks[0]["response"]["id"]
        self.assertTrue(announced_id)
        self.assertEqual(
            [chunk["response"]["id"] for chunk in chunks if "response" in chunk],
            [announced_id, announced_id, announced_id],
        )

    async def test_hook_streaming_boundary_never_forwards_a_dropped_chunk(self) -> None:
        """Dropping a frame and sending "nothing" are different answers.

        The delivery pipeline drops a frame this client must not see by
        answering ``None``.  Forwarded as a chunk, that ``None`` is neither a
        model, bytes, a string, nor a dict, so LiteLLM's serializer writes it as
        the literal ``data: None``.  No Responses client parses that body: the
        live symptom was a turn aborted with "Error reading response: malformed
        server-sent event JSON" while the route was being recovered.
        """

        hooks, _proxy_server = load_hook_module()
        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        async def pipeline_with_a_dropped_chunk(*_args, **_kwargs):
            yield {"type": "response.created", "response": {"id": "resp-1"}}
            yield None
            yield {"type": "response.output_text.delta", "delta": "the answer"}
            yield {"type": "response.completed", "response": {"id": "resp-1"}}

        hook._post_call_streaming_iterator_pipeline = pipeline_with_a_dropped_chunk

        chunks = [
            chunk
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=None,
                request_data=request_data,
            )
        ]

        self.assertNotIn(
            None,
            chunks,
            "a dropped chunk must never reach the wire: LiteLLM writes it as `data: None`",
        )
        self.assertEqual(
            [chunk.get("type") for chunk in chunks if isinstance(chunk, dict)],
            ["response.created", "response.output_text.delta", "response.completed"],
        )

    async def test_responses_stream_text_plan_completed_is_passed_through(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("completed text streams must not be reinterpreted by phrase matching")

        proxy_server.llm_router = FakeRouter()

        text = "I'll start by reading the skill, then executing the canonical entry command."

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-preamble"}}
            yield {"type": "response.output_text.delta", "delta": text}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-preamble",
                    "object": "response",
                    "status": "completed",
                    "output_text": text,
                    "output": [
                        {
                            "id": "msg-preamble",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": text, "annotations": []}
                            ],
                        }
                    ],
                },
            }

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "legacy-chat",
            "input": [{"role": "user", "content": "Use the provided local document context only"}],
            "stream": True,
            "tools": [{"type": "function", "name": "exec_command"}],
            "model_info": {"id": "chatroute", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        dumped = json.dumps(chunks, ensure_ascii=False)
        self.assertIn("I'll start by reading the skill", dumped)
        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertIn(
            text,
            chunks[-1]["response"]["output"][0]["content"][0]["text"],
        )

    async def test_a_completed_responses_stream_names_the_route_that_served_it(self) -> None:
        """A Responses answer must reach the route trace as a success.

        A Responses stream reports its outcome with a terminal ``completed``
        event, which never reaches LiteLLM's stream-completion callback, so
        the serving route was never named and a perfectly answered request
        stayed indistinguishable from one that never came back.
        """

        hooks, _proxy_server = load_hook_module()
        routing = sys.modules["young_router.proxy.routing"]
        with routing._TRACED_DEPLOYMENT_SUCCESSES_LOCK:
            routing._TRACED_DEPLOYMENT_SUCCESSES.clear()
        self.addCleanup(routing._TRACED_DEPLOYMENT_SUCCESSES.clear)

        text = "The answer is four."

        async def upstream_stream():
            yield {"type": "response.created", "response": {"id": "resp-1"}}
            yield {
                "type": "response.output_text.delta",
                "delta": text,
                "output_index": 0,
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-1",
                    "object": "response",
                    "status": "completed",
                    "output": [
                        {
                            "id": "msg-1",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": text, "annotations": []}
                            ],
                        }
                    ],
                },
            }

        request_data = {
            "model": "public-agent",
            "request_id": "req-responses-success",
            "stream": True,
            "input": [{"role": "user", "content": "How many legs does a spider have?"}],
            "custom_llm_provider": "provider_alpha",
            "litellm_params": {
                "model": "openai/default-chat",
                "api_base": "https://relay.example/v1",
            },
            "model_info": {
                "id": "deployment-responses",
                "provider": "provider_alpha",
                "api_key_name": "team",
                "order": 0,
            },
        }

        with self.assertLogs("young_router.route_trace", level="WARNING") as captured:
            recorded: list = []
            chunks = [
                jsonable_stream_chunk(chunk)
                async for chunk in hooks._yield_guarded_original_stream(
                    [],
                    upstream_stream(),
                    request_data,
                    on_responses_completed=lambda: recorded.append(
                        routing._record_deployment_success_for_cooldown(request_data)
                    ),
                )
            ]

        self.assertEqual("response.completed", chunks[-1]["type"])
        successes = [
            json.loads(line.split("litellm_route_trace ", 1)[1])
            for line in captured.output
        ]
        events = [record["event"] for record in successes]
        self.assertIn("deployment_success", events)
        served = next(r for r in successes if r["event"] == "deployment_success")
        self.assertEqual("deployment-responses", served["deployment_id"])
        self.assertEqual("req-responses-success", served["request_id"])
        self.assertEqual(
            "model=public-agent / provider=provider_alpha / upstream=openai/default-chat"
            " / host=relay.example / key=team / order=0",
            served["route_key"],
        )

    async def test_responses_stream_serializes_upstream_completed_event_as_json(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("complete streams must not replay")

        class ResponseEvent(str, Enum):
            COMPLETED = "response.completed"

        class FakeCompletedEvent:
            def model_dump(self, *args, **kwargs):
                return {
                    "type": ResponseEvent.COMPLETED,
                    "response": {
                        "id": "resp-original",
                        "object": "response",
                        "status": "completed",
                        "output": [
                            {
                                "id": "msg-1",
                                "type": "message",
                                "status": "completed",
                                "role": "assistant",
                                "content": [
                                    {"type": "output_text", "text": "HI_OK"},
                                ],
                            }
                        ],
                    },
                    "model": "default-chat",
                }

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.output_text.delta", "delta": "HI_OK"}
            yield FakeCompletedEvent()

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Say HI_OK."}],
            "stream": True,
            "model_info": {"id": "order3-x-pro", "order": 3},
        }

        chunks = [
            chunk
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        self.assertIsInstance(chunks[-1], dict)
        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertNotIn("<ResponseEvent", str(chunks[-1]))
        json.dumps(chunks[-1])

    async def test_responses_stream_completed_usage_is_codex_compatible(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("complete streams must not replay")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.output_text.delta", "delta": "done"}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-original",
                    "object": "response",
                    "status": "completed",
                    "output": [],
                    "usage": {
                        "prompt_tokens": 7,
                        "completion_tokens": 3,
                        "total_tokens": 10,
                    },
                },
            }

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Say done."}],
            "stream": True,
            "model_info": {"id": "order3-x-pro", "order": 3},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        usage = chunks[-1]["response"]["usage"]
        self.assertEqual(
            usage,
            {
                "input_tokens": 7,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "output_tokens": 3,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 10,
            },
        )

    async def test_responses_stream_completed_usage_is_normalized_inside_sse_text(self) -> None:
        hooks, _proxy_server = load_hook_module()
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp-sse",
                "object": "response",
                "status": "completed",
                "output": [],
                "usage": {
                    "prompt_tokens": 17,
                    "completion_tokens": 4,
                    "total_tokens": 21,
                },
            },
        }
        chunk = f"data: {json.dumps(event)}\n\n"

        normalized = hooks._responses_stream_chunk_for_delivery(chunk)
        parsed = jsonable_stream_chunk(normalized)

        self.assertEqual(
            parsed["response"]["usage"],
            {
                "input_tokens": 17,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "output_tokens": 4,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 21,
            },
        )

    async def test_responses_stream_completed_usage_is_normalized_inside_sse_bytes(self) -> None:
        hooks, _proxy_server = load_hook_module()
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp-sse-bytes",
                "object": "response",
                "status": "completed",
                "output": [],
                "usage": {
                    "prompt_tokens": 19,
                    "completion_tokens": 6,
                    "total_tokens": 25,
                },
            },
        }
        chunk = f"data: {json.dumps(event)}\n\n".encode("utf-8")

        normalized = hooks._responses_stream_chunk_for_delivery(chunk)
        parsed = jsonable_stream_chunk(normalized.decode("utf-8"))

        self.assertEqual(parsed["response"]["usage"]["input_tokens"], 19)
        self.assertEqual(parsed["response"]["usage"]["output_tokens"], 6)

    async def test_codex_completed_usage_ignores_impossible_input_count(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("complete streams must not replay")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.output_text.delta", "delta": "done"}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-impossible-usage",
                    "object": "response",
                    "status": "completed",
                    "output": [],
                    "usage": {
                        "input_tokens": 300_000,
                        "input_tokens_details": {"cached_tokens": 250_000},
                        "output_tokens": 7,
                        "total_tokens": 300_007,
                    },
                },
            }

        request_data = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": [{"role": "user", "content": "Say done."}],
            "stream": True,
            "tools": [{"type": "function", "name": "sample_tool"}],
            "proxy_server_request": {
                "headers": {"Originator": "Codex Desktop"},
            },
        }
        upper_bound = hooks._codex_request_input_token_upper_bound(request_data)
        self.assertIsNotNone(upper_bound)

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        usage = chunks[-1]["response"]["usage"]
        self.assertEqual(usage["input_tokens"], upper_bound)
        self.assertEqual(usage["input_tokens_details"]["cached_tokens"], upper_bound)
        self.assertEqual(usage["output_tokens"], 7)
        self.assertEqual(usage["total_tokens"], upper_bound + 7)

    async def test_provider_cache_hit_tokens_reach_the_client(self) -> None:
        # A relay that answers a bridged chat request reports the same fact
        # under its own name and leaves ``prompt_tokens_details.cached_tokens``
        # at zero.  DeepSeek is the one this app routes: it answers
        # ``prompt_cache_hit_tokens`` and ``cache_read_input_tokens``.  Reading
        # only the OpenAI-shaped field told Codex ``cached_tokens: 0`` on a
        # thread whose prefix the upstream had in fact reused -- and Codex's
        # turn meter and its compaction both read this number, so a zero there
        # is not a harmless zero.
        hooks, _proxy_server = load_hook_module()

        for provider_usage, expected in (
            (
                {
                    "prompt_tokens": 15_007,
                    "completion_tokens": 4,
                    "prompt_cache_hit_tokens": 14_848,
                    "prompt_cache_miss_tokens": 159,
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
                14_848,
            ),
            (
                {
                    "input_tokens": 15_007,
                    "output_tokens": 4,
                    "input_tokens_details": {"cached_tokens": 0},
                    "cache_read_input_tokens": 14_848,
                },
                14_848,
            ),
            (
                {
                    "prompt_tokens": 15_007,
                    "completion_tokens": 4,
                    "prompt_tokens_details": {"cached_tokens": 14_848},
                },
                14_848,
            ),
            (
                # What the DeepSeek route actually answers: the real count in
                # the OpenAI-shaped field *and* a zero in the Anthropic-shaped
                # one.  LiteLLM's own mapping lets that zero win, so the reader
                # here must not.
                {
                    "prompt_tokens": 15_007,
                    "completion_tokens": 4,
                    "prompt_tokens_details": {"cached_tokens": 14_848},
                    "prompt_cache_hit_tokens": 14_848,
                    "cache_read_input_tokens": 0,
                },
                14_848,
            ),
            (
                {
                    "prompt_tokens": 15_007,
                    "completion_tokens": 4,
                },
                0,
            ),
        ):
            event = {
                "type": "response.completed",
                "response": {"id": "resp-provider-cache", "usage": provider_usage},
            }

            normalized = hooks._responses_stream_chunk_for_delivery(
                event,
                {"call_type": "aresponses", "input": "short request"},
            )

            self.assertEqual(
                normalized["response"]["usage"]["input_tokens_details"]["cached_tokens"],
                expected,
                provider_usage,
            )

    async def test_non_codex_completed_usage_remains_unchanged(self) -> None:
        hooks, _proxy_server = load_hook_module()
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp-non-codex-usage",
                "usage": {
                    "input_tokens": 300_000,
                    "input_tokens_details": {"cached_tokens": 250_000},
                    "output_tokens": 7,
                    "total_tokens": 300_007,
                },
            },
        }

        normalized = hooks._responses_stream_chunk_for_delivery(
            event,
            {"call_type": "aresponses", "input": "short request"},
        )

        self.assertEqual(normalized["response"]["usage"]["input_tokens"], 300_000)
        self.assertEqual(
            normalized["response"]["usage"]["input_tokens_details"]["cached_tokens"],
            250_000,
        )

    async def test_codex_usage_guard_skips_remote_response_context(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "call_type": "aresponses",
            "input": "short continuation",
            "previous_response_id": "resp-remote-context",
            "proxy_server_request": {
                "headers": {"Originator": "Codex Desktop"},
            },
        }

        self.assertIsNone(
            hooks._codex_request_input_token_upper_bound(request_data)
        )

    async def test_codex_usage_guard_skips_unserializable_request_fields(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "call_type": "aresponses",
            "input": "short request",
            "tools": [object()],
            "proxy_server_request": {
                "headers": {"Originator": "Codex Desktop"},
            },
        }

        self.assertIsNone(
            hooks._codex_request_input_token_upper_bound(request_data)
        )

    async def test_responses_stream_terminal_event_after_text_yields_failed_event(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("partial streams must not replay after yielding")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            yield {"type": "response.output_text.delta", "delta": "12345"}
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-original",
                    "status": "failed",
                    "error": {"message": "upstream stopped early"},
                },
            }

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Print 12345."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]
        json_chunks = [jsonable_stream_chunk(chunk) for chunk in chunks]

        self.assertEqual(
            [chunk["type"] for chunk in json_chunks],
            [
                "response.created",
                "response.in_progress",
                "response.output_text.delta",
                "response.failed",
            ],
        )
        self.assertEqual(json_chunks[2]["delta"], "12345")
        self.assertEqual(json_chunks[-1]["response"]["status"], "failed")

    async def test_mixed_route_failures_keep_the_final_audio_diagnosis(self) -> None:
        hooks, _proxy_server = load_hook_module()
        from young_router.proxy import audio_input

        request = {"model": "fixture", "stream": True, "input": [{
            "role": "user", "content": [{"type": "input_audio"}],
        }]}
        network = Exception("upstream network error")
        network.status_code = 500
        hooks._remember_audio_input_refusal(network, {**request, "model_info": {"id": "offline"}})
        self.assertNotIn("offline", audio_input.blocked_deployments(request))
        refusal = Exception("OpenAIException - Audio input is not supported by this model. invalid_request_error")
        refusal.status_code = 400
        event = jsonable_stream_chunk(hooks._synthesized_failed_response_event(request, refusal))
        self.assertEqual(event["response"]["error"]["message"], audio_input.REFUSAL_MESSAGE)
        self.assertEqual(hooks._native_stream_error_message("fixture", refusal, request), audio_input.REFUSAL_MESSAGE)
        self.assertEqual(hooks._native_stream_error_code(refusal, request), "invalid_prompt")

        limited = Exception("User subscription sharing supports text, image, and file input. Remove unsupported content or use an API key instead.")
        limited.status_code = 400
        self.assertFalse(hooks._is_image_parameter_or_capability_bad_request_error(limited))
        self.assertFalse(hooks._is_audio_input_unsupported_error(limited, {"input": "text"}))
        self.assertTrue(hooks._is_audio_input_unsupported_error(limited, request))

    async def test_unreadable_audio_data_has_an_audio_error_not_a_body_shape_error(self) -> None:
        hooks, _proxy_server = load_hook_module()
        from young_router.proxy import audio_input

        request = {
            "model": "fixture",
            "stream": True,
            "input": [{"role": "user", "content": [{"type": "input_audio"}]}],
        }
        failure = Exception("OpenAIException - invalid_audio_data: we couldn't read the audio input")
        failure.status_code = 400
        self.assertTrue(hooks._is_unreadable_audio_input_error(failure))
        self.assertFalse(hooks._is_audio_input_unsupported_error(failure, request))
        event = jsonable_stream_chunk(hooks._synthesized_failed_response_event(request, failure))
        self.assertEqual(event["type"], "response.failed")
        self.assertEqual(event["response"]["error"]["code"], "invalid_prompt")
        self.assertEqual(event["response"]["error"]["message"], audio_input.UNREADABLE_MESSAGE)
        self.assertEqual(hooks._native_stream_error_message("fixture", failure, request), audio_input.UNREADABLE_MESSAGE)

    async def test_streamed_audio_refusal_from_every_route_completes_with_notice(self) -> None:
        hooks, proxy_server = load_hook_module()
        from young_router.proxy import audio_input

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {"model_name": model_name, "model_info": {"id": "audio-a"}},
                    {"model_name": model_name, "model_info": {"id": "audio-b"}},
                ]

        proxy_server.llm_router = FakeRouter()
        refusal_token = audio_input.refusals.set({"audio-b"})

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-audio"}}
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-audio",
                    "status": "failed",
                    "error": {
                        "type": "invalid_request_error",
                        "code": "invalid_request_error",
                        "message": "Audio input is not supported by this model.",
                    },
                },
            }

        request_data = {
            "model": "audio-model",
            "input": [{
                "role": "user",
                "content": [{
                    "type": "input_audio",
                    "input_audio": {"data": "ZmFrZQ==", "format": "mp3"},
                }],
            }],
            "stream": True,
            "model_info": {"id": "audio-a"},
        }
        try:
            chunks = [
                jsonable_stream_chunk(chunk)
                async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                    None,
                    original_stream(),
                    request_data,
                )
            ]
        finally:
            audio_input.refusals.reset(refusal_token)

        self.assertEqual(
            [chunk["type"] for chunk in chunks],
            [
                "response.created",
                "response.in_progress",
                "response.output_item.added",
                "response.content_part.added",
                "response.output_text.delta",
                "response.output_text.done",
                "response.content_part.done",
                "response.output_item.done",
                "response.completed",
            ],
        )
        self.assertNotIn("response.failed", [chunk["type"] for chunk in chunks])
        self.assertEqual("resp_", chunks[-1]["response"]["id"][:5])
        self.assertIn(audio_input.UNAVAILABLE_MESSAGE, json.dumps(chunks[-1]))

    async def test_streamed_audio_refusal_keeps_failure_when_a_route_remains(self) -> None:
        hooks, proxy_server = load_hook_module()
        from young_router.proxy import audio_input

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {"model_name": model_name, "model_info": {"id": "audio-a"}},
                    {"model_name": model_name, "model_info": {"id": "audio-b"}},
                ]

        proxy_server.llm_router = FakeRouter()
        refusal_token = audio_input.refusals.set(set())

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-audio"}}
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-audio",
                    "status": "failed",
                    "error": {
                        "type": "invalid_request_error",
                        "code": "invalid_request_error",
                        "message": "Audio input is not supported by this model.",
                    },
                },
            }

        request_data = {
            "model": "audio-model",
            "input": [{
                "role": "user",
                "content": [{
                    "type": "input_audio",
                    "input_audio": {"data": "ZmFrZQ==", "format": "mp3"},
                }],
            }],
            "stream": True,
            "model_info": {"id": "audio-a"},
        }
        try:
            chunks = [
                jsonable_stream_chunk(chunk)
                async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                    None,
                    original_stream(),
                    request_data,
                )
            ]
        finally:
            audio_input.refusals.reset(refusal_token)

        self.assertEqual("response.failed", chunks[-1]["type"])
        self.assertNotIn(audio_input.UNAVAILABLE_MESSAGE, json.dumps(chunks[-1]))

    async def test_streamed_non_audio_failure_does_not_remember_audio_refusal(self) -> None:
        hooks, proxy_server = load_hook_module()
        from young_router.proxy import audio_input

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {"model_name": model_name, "model_info": {"id": "audio-a"}},
                    {"model_name": model_name, "model_info": {"id": "audio-b"}},
                ]

        proxy_server.llm_router = FakeRouter()
        refusal_token = audio_input.refusals.set(set())

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-audio"}}
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-audio",
                    "status": "failed",
                    "error": {
                        "type": "invalid_request_error",
                        "code": "upstream_stream_idle_timeout",
                        "message": "The upstream stream timed out.",
                    },
                },
            }

        request_data = {
            "model": "audio-model",
            "input": [{
                "role": "user",
                "content": [{
                    "type": "input_audio",
                    "input_audio": {"data": "ZmFrZQ==", "format": "mp3"},
                }],
            }],
            "stream": True,
            "model_info": {"id": "audio-a"},
            "_excluded_deployment_ids": ["audio-b"],
        }
        try:
            chunks = [
                jsonable_stream_chunk(chunk)
                async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                    None,
                    original_stream(),
                    request_data,
                )
            ]
            self.assertEqual("response.failed", chunks[-1]["type"])
            self.assertEqual(set(), audio_input.refusals.get())
            self.assertNotIn(audio_input.REQUEST_REFUSALS_KEY, request_data)
        finally:
            audio_input.refusals.reset(refusal_token)

    async def test_streamed_audio_refusal_remembers_only_the_refusing_route(self) -> None:
        hooks, proxy_server = load_hook_module()
        from young_router.proxy import audio_input

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {"model_name": model_name, "model_info": {"id": "audio-a"}},
                    {"model_name": model_name, "model_info": {"id": "audio-b"}},
                ]

        proxy_server.llm_router = FakeRouter()
        refusal_token = audio_input.refusals.set(set())

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-audio"}}
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-audio",
                    "status": "failed",
                    "error": {
                        "type": "invalid_request_error",
                        "code": "invalid_request_error",
                        "message": "Audio input is not supported by this model.",
                    },
                },
            }

        request_data = {
            "model": "audio-model",
            "input": [{
                "role": "user",
                "content": [{
                    "type": "input_audio",
                    "input_audio": {"data": "ZmFrZQ==", "format": "mp3"},
                }],
            }],
            "stream": True,
            "model_info": {"id": "audio-a"},
            "_excluded_deployment_ids": ["audio-b"],
        }
        try:
            chunks = [
                jsonable_stream_chunk(chunk)
                async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                    None,
                    original_stream(),
                    request_data,
                )
            ]
            self.assertEqual("response.failed", chunks[-1]["type"])
            self.assertEqual({"audio-a"}, audio_input.refusals.get())
            self.assertEqual(
                ["audio-a"],
                request_data[audio_input.REQUEST_REFUSALS_KEY],
            )
        finally:
            audio_input.refusals.reset(refusal_token)

    async def test_exhausted_single_audio_route_completes_without_route_recovery(self) -> None:
        hooks, proxy_server = load_hook_module()
        from young_router.proxy import audio_input

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [{"model_name": model_name, "model_info": {"id": "audio-only"}}]

        proxy_server.llm_router = FakeRouter()
        refusal_token = audio_input.refusals.set({"audio-only"})
        request_data = {
            "model": "audio-model",
            "input": [{
                "role": "user",
                "content": [{
                    "type": "input_audio",
                    "input_audio": {"data": "ZmFrZQ==", "format": "mp3"},
                }],
            }],
            "stream": True,
            "model_info": {"id": "audio-only", "model_group": "audio-model"},
        }

        try:
            chunks = [
                jsonable_stream_chunk(chunk)
                async for chunk in hooks._yield_streaming_error_fallback_or_raise(
                    request_data,
                    RuntimeError("Audio input is not supported by this model."),
                )
            ]
        finally:
            audio_input.refusals.reset(refusal_token)

        self.assertEqual(
            ["response.created", "response.output_item.added", "response.content_part.added",
             "response.output_text.delta", "response.output_text.done", "response.content_part.done",
             "response.output_item.done", "response.completed"],
            [chunk["type"] for chunk in chunks],
        )
        self.assertNotIn("response.failed", [chunk["type"] for chunk in chunks])
        self.assertIn(audio_input.UNAVAILABLE_MESSAGE, json.dumps(chunks[-1]))

    async def test_responses_stream_output_limit_incomplete_with_output_completes_without_retry(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("output-token terminal events with output must not replay")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-original",
                    "object": "response",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [
                        {
                            "id": "msg-summary",
                            "type": "message",
                            "status": "incomplete",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Compaction summary is usable.",
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                },
            }

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [
                {
                    "role": "user",
                    "content": "Create a compact handoff summary for resuming this Codex session.",
                }
            ],
            "stream": True,
            "tools": [],
            "tool_choice": "auto",
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(
            [chunk["type"] for chunk in chunks],
            ["response.created", "response.in_progress", "response.completed"],
        )
        completed = chunks[-1]
        self.assertEqual(completed["response"]["status"], "completed")
        self.assertNotIn("incomplete_details", completed["response"])
        self.assertEqual(completed["response"]["output"][0]["status"], "completed")
        self.assertIn("Compaction summary is usable.", json.dumps(completed))

    async def test_responses_stream_output_limit_below_the_client_budget_fails_instead_of_completing(self) -> None:
        """A relay's own cap is not the client's limit.

        flux-code reports its cap as ``reason: max_output_tokens`` while the
        client asked for 393216.  Completing that terminal delivered half an
        answer with no error; the truncation must reach the client as a
        failure so the turn can be retried on another route.
        """

        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("a cut answer must not be replayed")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-cut"}}
            yield {"type": "response.output_text.delta", "delta": "Plan, part one. "}
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-cut",
                    "object": "response",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [
                        {
                            "id": "msg-cut",
                            "type": "message",
                            "status": "incomplete",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Plan, part one. ",
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                    "usage": {"input_tokens": 44459, "output_tokens": 1770, "total_tokens": 46229},
                },
            }

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue the plan."}],
            "stream": True,
            "max_output_tokens": 393216,
            "tools": [],
            "tool_choice": "auto",
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        types = [chunk["type"] for chunk in chunks]
        self.assertNotIn("response.completed", types)
        self.assertEqual(types[-1], "response.failed")
        self.assertIn("Plan, part one.", json.dumps(chunks))
        # A stop the route caused must keep Pi's retry classifier engaged:
        # "ended without" is the phrase it matches.
        self.assertIn(
            "ended without",
            chunks[-1]["response"]["error"]["message"],
        )

    async def test_responses_stream_output_limit_at_the_client_budget_still_completes(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("the client's own limit is not a route failure")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-limit"}}
            yield {"type": "response.output_text.delta", "delta": "Short but complete."}
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-limit",
                    "object": "response",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [
                        {
                            "id": "msg-limit",
                            "type": "message",
                            "status": "incomplete",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Short but complete.",
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                    "usage": {"input_tokens": 12, "output_tokens": 2048, "total_tokens": 2060},
                },
            }

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Answer within the budget."}],
            "stream": True,
            "max_output_tokens": 2048,
            "tools": [],
            "tool_choice": "auto",
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual([chunk["type"] for chunk in chunks][-1], "response.completed")
        self.assertNotIn("incomplete_details", chunks[-1]["response"])

    async def test_responses_stream_a_budget_spent_on_thinking_is_not_completed(self) -> None:
        """A turn that answered nothing must not leave as a normal completion.

        Live 2026-12-10 05:58: the output budget went entirely to reasoning, the
        route ended with ``response.incomplete`` / ``max_output_tokens``, and
        that terminal was rewritten into ``response.completed``.  The request
        had used its stated budget, so the compatibility path had no shortfall
        to object to -- and the reasoning it counted as output is not an answer.
        The reader saw a compaction card and then nothing: no answer, no error,
        no retry.  A terminal with no answer text is the route's stop and must
        reach the client as one.
        """

        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("a thinking-only stop has no answer to replay")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-thinking"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "rs-thinking",
                    "type": "reasoning",
                    "summary": [],
                },
            }
            yield {
                "type": "response.reasoning_summary_text.delta",
                "output_index": 0,
                "item_id": "rs-thinking",
                "summary_index": 0,
                "delta": "Weighing the two options.",
            }
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-thinking",
                    "object": "response",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [
                        {
                            "id": "rs-thinking",
                            "type": "reasoning",
                            "status": "completed",
                            "summary": [
                                {"type": "summary_text", "text": "Weighing the two options."}
                            ],
                        },
                        {
                            "id": "msg-thinking",
                            "type": "message",
                            "status": "incomplete",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": "", "annotations": []}
                            ],
                        },
                    ],
                    "usage": {
                        "input_tokens": 480000,
                        "output_tokens": 12459,
                        "total_tokens": 492459,
                    },
                },
            }

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Decide which option wins."}],
            "stream": True,
            "max_output_tokens": 12459,
            "tools": [],
            "tool_choice": "auto",
            "model_info": {"id": "order1-a", "order": 1},
            "reasoning": {"summary": "auto"},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        types = [chunk["type"] for chunk in chunks]
        self.assertNotIn("response.completed", types)
        self.assertEqual(types[-1], "response.failed")
        # Pi retries on this phrase; without it the turn is simply over.
        self.assertIn("ended without", chunks[-1]["response"]["error"]["message"])
        # The thinking the reader already watched stays in the transcript.
        self.assertIn("Weighing the two options.", json.dumps(chunks))

    async def test_responses_stream_output_limit_error_message_after_text_completes_without_retry(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("max_output_tokens terminal events with text must not replay")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            yield {"type": "response.output_text.delta", "delta": "Partial summary that Codex can store."}
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-original",
                    "status": "failed",
                    "error": {
                        "message": (
                            "stream disconnected before completion: "
                            "Incomplete response returned, reason: max_output_tokens"
                        )
                    },
                },
            }

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Compact this session."}],
            "stream": True,
            "tools": [],
            "tool_choice": "auto",
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(
            [chunk["type"] for chunk in chunks],
            [
                "response.created",
                "response.in_progress",
                "response.output_text.delta",
                "response.completed",
            ],
        )
        self.assertEqual(chunks[-1]["response"]["status"], "completed")
        self.assertIn("Partial summary that Codex can store.", json.dumps(chunks[-1]))

    async def test_responses_stream_tool_call_terminal_completes_without_route_recovery(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("complete tool calls must not enter route recovery")

        proxy_server.llm_router = FakeRouter()

        tool_item = {
            "id": "call_exec",
            "call_id": "call_exec",
            "type": "function_call",
            "name": "exec_command",
            "arguments": '{"cmd":"pwd"}',
            "status": "completed",
        }

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": tool_item | {"status": "in_progress"},
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": tool_item,
            }
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-original",
                    "status": "failed",
                    "error": {"message": "terminal event before response.completed"},
                },
            }

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Run pwd."}],
            "stream": True,
            "tools": [{"type": "function", "name": "exec_command"}],
            "tool_choice": "auto",
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertEqual(chunks[-1]["response"]["status"], "completed")
        self.assertEqual(chunks[-1]["response"]["output"], [tool_item])

    async def test_responses_stream_buffered_output_limit_terminal_with_tool_call_completes_without_recovery(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("buffered max-output terminal streams must not enter route recovery")

        proxy_server.llm_router = FakeRouter()

        tool_item = {
            "id": "call_exec",
            "call_id": "call_exec",
            "type": "function_call",
            "name": "exec_command",
            "arguments": '{"cmd":"pwd"}',
            "status": "completed",
        }

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": tool_item,
            }
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-original",
                    "status": "failed",
                    "error": {
                        "message": (
                            "stream disconnected before completion: "
                            "Incomplete response returned, reason: max_output_tokens"
                        )
                    },
                },
            }

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Run pwd."}],
            "stream": True,
            "tools": [{"type": "function", "name": "exec_command"}],
            "tool_choice": "auto",
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertEqual(chunks[-1]["response"]["status"], "completed")
        self.assertEqual(chunks[-1]["response"]["output"], [tool_item])

    async def test_responses_stream_output_limit_terminal_without_output_falls_back_without_compacting_turn(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)

                async def fallback_stream():
                    yield {
                        "type": "response.completed",
                        "response": {
                            "id": "resp-fallback",
                            "status": "completed",
                            "output": [
                                {
                                    "id": "msg-fallback",
                                    "type": "message",
                                    "status": "completed",
                                    "role": "assistant",
                                    "content": [
                                        {
                                            "type": "output_text",
                                            "text": "Recovered after compacting history.",
                                            "annotations": [],
                                        }
                                    ],
                                }
                            ],
                        },
                    }

                return fallback_stream()

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-original",
                    "status": "failed",
                    "error": {
                        "message": (
                            "stream disconnected before completion: "
                            "Incomplete response returned, reason: max_output_tokens"
                        )
                    },
                },
            }

        hook = hooks.YoungRouterHook()
        first_output = "alpha-" + ("a" * 125000) + "-omega"
        second_output = "start-" + ("b" * 125000) + "-finish"
        request_data = {
            "model": "default-chat",
            "input": [
                {"type": "message", "role": "user", "content": "Compact this session."},
                {
                    "type": "function_call",
                    "call_id": "call_keep",
                    "name": "exec_command",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_keep",
                    "output": first_output,
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_second",
                    "output": second_output,
                },
            ],
            "stream": True,
            "tools": [],
            "tool_choice": "auto",
            "client_metadata": {
                "thread_id": "thread-test-0002",
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertEqual(chunks[-1]["response"]["status"], "completed")
        self.assertEqual(len(calls), 1)
        retry_input = calls[0]["input"]
        self.assertEqual(retry_input[1], request_data["input"][1])
        self.assertEqual(retry_input[2]["call_id"], "call_keep")
        self.assertEqual(retry_input[2]["output"], first_output)
        self.assertEqual(request_data["input"][2]["output"], first_output)

    async def test_responses_stream_error_after_text_yields_failed_event_without_retry(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class GatewayTimeout(Exception):
            status_code = 504

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                raise AssertionError("visible partial streams must not invoke fallback")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            yield {"type": "response.output_text.delta", "delta": "partial answer"}
            raise GatewayTimeout("upstream-status-504")

        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Print a partial answer."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(calls, [])
        self.assertEqual(
            [chunk["type"] for chunk in chunks],
            [
                "response.created",
                "response.in_progress",
                "response.output_text.delta",
                "response.failed",
            ],
        )
        self.assertEqual(chunks[2]["delta"], "partial answer")
        self.assertEqual(chunks[-1]["response"]["status"], "failed")

    async def test_streaming_hook_normalizes_completed_usage_at_delivery_boundary(self) -> None:
        hooks, _proxy_server = load_hook_module()
        original_yield_start_buffered = hooks._yield_start_buffered_stream_with_error_fallback

        async def fake_yield_start_buffered(response, request_data):
            yield {"type": "response.output_text.delta", "delta": "done"}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-boundary",
                    "object": "response",
                    "status": "completed",
                    "output": [],
                    "usage": {
                        "prompt_tokens": 13,
                        "completion_tokens": 8,
                        "total_tokens": 21,
                    },
                },
            }

        hooks._yield_start_buffered_stream_with_error_fallback = fake_yield_start_buffered
        self.addCleanup(
            setattr,
            hooks,
            "_yield_start_buffered_stream_with_error_fallback",
            original_yield_start_buffered,
        )

        hook = hooks.YoungRouterHook()
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=object(),
                request_data={"model": "legacy-chat", "input": "Say done.", "stream": True},
            )
        ]

        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertEqual(
            chunks[-1]["response"]["usage"],
            {
                "input_tokens": 13,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "output_tokens": 8,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 21,
            },
        )

    async def test_image_streaming_temporary_error_while_buffering_replays_via_router(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class ProviderConcurrencyError(Exception):
            pass

        async def original_stream():
            yield {"type": "response.output_text.delta", "delta": "warming up"}
            raise ProviderConcurrencyError("Concurrency limit exceeded, try again later")

        async def fallback_stream():
            yield {"type": "image_generation_call", "result": VALID_IMAGE_RESULT}

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                return fallback_stream()

        proxy_server.llm_router = FakeRouter()
        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "画一张图。"}],
            "tools": [{"type": "image_generation"}],
            "tool_choice": "auto",
            "stream": True,
            "model_info": {"id": "image-deployment-a", "order": 3},
        }

        chunks = [
            chunk
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(chunks, [{"type": "image_generation_call", "result": VALID_IMAGE_RESULT}])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["model"], "default-chat")
        self.assertEqual(calls[0]["tool_choice"], "auto")
        self.assertNotIn("_excluded_deployment_ids", calls[0])
        self.assertTrue(calls[0]["litellm_metadata"][hooks._STREAM_ERROR_FALLBACK_METADATA_KEY])

    async def test_image_streaming_error_chunk_while_buffering_replays_via_router(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def original_stream():
            yield {"type": "response.output_text.delta", "delta": "warming up"}
            yield {
                "error": {
                    "message": "Concurrency limit exceeded, try again later",
                    "type": "rate_limit_error",
                }
            }

        async def fallback_stream():
            yield {"type": "image_generation_call", "result": VALID_IMAGE_RESULT}

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                return fallback_stream()

        proxy_server.llm_router = FakeRouter()
        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "画一张图。"}],
            "tools": [{"type": "image_generation"}],
            "tool_choice": "auto",
            "stream": True,
            "model_info": {"id": "image-deployment-a", "order": 3},
        }

        chunks = [
            chunk
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(chunks, [{"type": "image_generation_call", "result": VALID_IMAGE_RESULT}])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["model"], "default-chat")
        self.assertNotIn("_excluded_deployment_ids", calls[0])
        self.assertTrue(calls[0]["litellm_metadata"][hooks._STREAM_ERROR_FALLBACK_METADATA_KEY])

    async def test_streaming_capacity_error_chunk_replays_via_router(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            yield {
                "error": {
                    "message": "Selected model is at capacity. Please try a different model.",
                    "type": "server_error",
                }
            }

        async def fallback_stream():
            yield {"type": "response.output_text.delta", "delta": "fallback ok"}

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                return fallback_stream()

        proxy_server.llm_router = FakeRouter()
        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Say pong only."}],
            "stream": True,
            "model_info": {"id": "capacity-full-deployment", "order": 2},
        }

        chunks = [
            chunk
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        # The turn was opened by the router before either route answered, so
        # the replayed answer arrives inside a turn the client already has.
        self.assertEqual(
            [chunk["type"] for chunk in chunks],
            [
                "response.created",
                "response.in_progress",
                "response.output_text.delta",
                "response.completed",
            ],
        )
        self.assertEqual(
            chunks[2],
            {"type": "response.output_text.delta", "delta": "fallback ok"},
        )
        self.assertEqual(jsonable_stream_chunk(chunks[-1])["type"], "response.completed")
        self.assertEqual(
            jsonable_stream_chunk(chunks[-1])["response"]["output"][0]["content"][0]["text"],
            "fallback ok",
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["model"], "default-chat")
        self.assertNotIn("_excluded_deployment_ids", calls[0])
        self.assertTrue(calls[0]["litellm_metadata"][hooks._STREAM_ERROR_FALLBACK_METADATA_KEY])

    async def test_streaming_non_temporary_error_is_not_replayed(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("non-temporary stream errors must not invoke fallback")

        proxy_server.llm_router = FakeRouter()
        hook = hooks.YoungRouterHook()
        error = ValueError("malformed local stream chunk")

        async def original_stream():
            raise error
            yield {"type": "response.output_text.delta", "delta": "unreachable"}

        with self.assertRaises(ValueError):
            [
                chunk
                async for chunk in hook.async_post_call_streaming_iterator_hook(
                    user_api_key_dict=None,
                    response=original_stream(),
                    request_data={
                        "model": "default-chat",
                        "input": [{"role": "user", "content": "Say pong only."}],
                        "stream": True,
                    },
                )
            ]

    def test_function_arguments_helper_normalizes_common_malformed_objects(self) -> None:
        hooks, _proxy_server = load_hook_module()
        cases = {
            "{'cmd':'x'}": {"cmd": "x"},
            "{cmd:'x'}": {"cmd": "x"},
            "```json\n{\"cmd\":\"x\",}\n```": {"cmd": "x"},
            '{}{"cmd":"x"}': {"cmd": "x"},
            "{}": {},
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                normalized, valid = hooks._codex_normalized_function_arguments(
                    raw
                )
                self.assertTrue(valid)
                self.assertEqual(json.loads(normalized), expected)
                repaired = hooks._codex_repaired_function_arguments(raw)
                if repaired is not None:
                    self.assertEqual(json.loads(repaired), expected)

        normalized, valid = hooks._codex_normalized_function_arguments("not json at all")
        self.assertFalse(valid)
        self.assertIsNone(normalized)
        self.assertIsNone(hooks._codex_repaired_function_arguments("not json at all"))

    async def test_guarded_responses_stream_keeps_unrepairable_arguments(self) -> None:
        hooks, _proxy_server = load_hook_module()

        async def upstream_stream():
            yield {"type": "response.created", "response": {"id": "resp_bad"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_bad",
                    "call_id": "call_bad",
                    "name": "exec_command",
                    "arguments": "",
                },
            }
            yield {
                "type": "response.function_call_arguments.done",
                "output_index": 0,
                "item_id": "fc_bad",
                "call_id": "call_bad",
                "arguments": "{broken json",
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_bad",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_bad",
                            "call_id": "call_bad",
                            "name": "exec_command",
                            "arguments": "{broken json",
                        }
                    ],
                },
            }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                {
                    "model": "default-chat",
                    "input": "run a command",
                    "stream": True,
                    "tools": [{"type": "function", "name": "exec_command"}],
                },
            )
        ]

        self.assertTrue(chunks)
        # The stream reaches its own terminal: unreadable arguments are not a
        # reason to replace the turn with a failed response.
        self.assertFalse(
            any(chunk.get("type") == "response.failed" for chunk in chunks)
        )
        self.assertEqual(chunks[-1].get("type"), "response.completed")
        for chunk in chunks:
            json.dumps(chunk)
            for item in [chunk.get("item")]:
                if isinstance(item, dict):
                    json.dumps(item.get("arguments", ""))

    async def test_local_shutdown_after_visible_output_keeps_the_partial_turn(self) -> None:
        """A replaced worker's teardown closes the turn; it never fails it.

        The worker is stopped while it drains, so a turn still being written can
        lose its upstream mid-answer.  No upstream refused, so there is nothing
        for the user to act on -- but ending the stream with no terminal at all
        is what the client renders as ``upstream_route_failure``, interrupting a
        turn the user was already reading.  The answer text that did arrive is
        real output, so the turn closes the way a finished one does and the
        conversation continues.
        """
        hooks, _proxy_server = load_hook_module()

        async def upstream_stream():
            yield {
                "type": "response.output_text.delta",
                "delta": "partial answer",
            }
            exception = RuntimeError("peer closed while the worker was replaced")
            hooks._mark_exception_as_local_shutdown(exception)
            raise exception

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                {
                    "model": "default-chat",
                    "input": "continue",
                    "stream": True,
                    "proxy_server_request": {"path": "/v1/responses"},
                },
            )
        ]

        types = [chunk.get("type") for chunk in chunks]
        self.assertEqual(types[0], "response.output_text.delta")
        # The turn ends as completed, not as an interruption the client has to
        # answer.
        self.assertEqual(types[-1], "response.completed")
        self.assertFalse(
            any(chunk.get("type") == "response.failed" for chunk in chunks)
        )
        # The partial answer the user already saw is carried into the terminal,
        # so nothing that arrived is dropped when the stream closes.
        response = chunks[-1].get("response") or {}
        output = response.get("output") or []
        self.assertTrue(output, "the delivered answer must survive into the terminal")
        self.assertIn(
            "partial answer",
            json.dumps(output, ensure_ascii=False),
        )

    async def test_local_shutdown_before_an_answer_states_the_restart(self) -> None:
        """A restart that cuts a thinking-only turn must not finish it.

        Observed live 2026-11-04: a Codex main thread had started subagents and
        was still streaming when the router restarted.  The only output that had
        arrived was a reasoning item, so the local-shutdown branch found nothing
        usable and closed the body silently.  A Responses client reads a clean
        end of body as a finished turn: the main thread ended with no answer
        while its subagents kept running with nobody to report back to.  The
        restart is now a retryable terminal event instead.
        """
        hooks, _proxy_server = load_hook_module()

        async def upstream_stream():
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "rs_restart",
                    "type": "reasoning",
                    "status": "in_progress",
                    "summary": [],
                },
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "rs_restart",
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": " "}],
                },
            }
            exception = RuntimeError("peer closed while the worker was replaced")
            hooks._mark_exception_as_local_shutdown(exception)
            raise exception

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                {
                    "model": "default-chat",
                    "input": "continue",
                    "stream": True,
                    "proxy_server_request": {"path": "/v1/responses"},
                },
            )
        ]

        types = [chunk.get("type") for chunk in chunks]
        self.assertEqual(types[-1], "response.failed")
        restart_error = (chunks[-1].get("response") or {}).get("error") or {}
        self.assertEqual(restart_error.get("code"), "router_restarting")
        self.assertIn("terminated", restart_error.get("message", ""))

    async def test_a_terminal_fabricated_during_shutdown_is_not_an_answer(self) -> None:
        """A terminal invented while the worker exits must not close the turn.

        A bridged chat route that stops mid-thinking leaves LiteLLM's completion
        bridge to fabricate ``response.completed`` from whatever it collected --
        a reasoning item and nothing else.  Handing that to the client is a
        finished turn that states no outcome, so while this worker is shutting
        down the restart is stated as a retryable stop instead.
        """
        hooks, _proxy_server = load_hook_module()

        async def upstream_stream():
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_fabricated",
                    "object": "response",
                    "status": "completed",
                    "output": [
                        {
                            "id": "rs_fabricated",
                            "type": "reasoning",
                            "status": "completed",
                            "summary": [{"type": "summary_text", "text": " "}],
                        }
                    ],
                },
            }

        hooks._begin_proxy_shutdown()
        try:
            chunks = [
                jsonable_stream_chunk(chunk)
                async for chunk in hooks._yield_guarded_original_stream(
                    [],
                    upstream_stream(),
                    {
                        "model": "default-chat",
                        "input": "continue",
                        "stream": True,
                        "proxy_server_request": {"path": "/v1/responses"},
                    },
                )
            ]
        finally:
            hooks._end_proxy_shutdown()

        types = [chunk.get("type") for chunk in chunks]
        self.assertEqual(types[-1], "response.failed")
        restart_error = (chunks[-1].get("response") or {}).get("error") or {}
        self.assertEqual(restart_error.get("code"), "router_restarting")
        self.assertIn("terminated", restart_error.get("message", ""))

    async def test_a_cancelled_worker_still_closes_the_turn(self) -> None:
        """This worker's own teardown cancels the stream; it must still close it.

        Uvicorn cancels every task still running when its graceful timeout
        expires, and a cancellation is a ``BaseException``: the ``except
        Exception`` that closes a locally-cut stream never sees it.  A stream
        destroyed that way closes its socket with no terminal, which the client
        shows as a failed route and asks the user to send again -- so a
        cancellation that belongs to this worker's app exit has to close the
        turn the same way the error path does.
        """
        hooks, _proxy_server = load_hook_module()

        async def upstream_stream():
            for index in range(100):
                yield {
                    "type": "response.output_text.delta",
                    "item_id": "msg_1",
                    "output_index": 0,
                    "delta": f"tok{index} ",
                }
                await asyncio.sleep(0.05)

        async def drain() -> list[dict]:
            chunks: list[dict] = []

            async def collect() -> None:
                async for chunk in hooks._yield_guarded_original_stream(
                    [],
                    upstream_stream(),
                    {
                        "model": "default-chat",
                        "input": "continue",
                        "stream": True,
                        "proxy_server_request": {"path": "/v1/responses"},
                    },
                ):
                    chunks.append(jsonable_stream_chunk(chunk))

            task = asyncio.create_task(collect())
            await asyncio.sleep(0.3)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return chunks

        hooks._begin_proxy_shutdown()
        try:
            chunks = await drain()
        finally:
            hooks._end_proxy_shutdown()

        types = [chunk.get("type") for chunk in chunks]
        self.assertEqual(types[-1], "response.completed")
        self.assertFalse(any(kind == "response.failed" for kind in types))



class HookStreamingToolCallArgumentsTests(HookTestCase):
    """Delivery guards for a tool call's arguments and its identity."""

    def request_data(self) -> dict:
        return {
            "call_type": "aresponses",
            "model": "default-chat",
            "stream": True,
            "input": "run a command",
        }

    async def test_unreadable_arguments_do_not_end_the_turn(self) -> None:
        """Arguments no parser accepts are reported, never fatal.

        Naming this shape precisely (once ``upstream_tool_call_arguments_invalid``)
        still ended the turn, and the Codex client treats a failed terminal as
        fatal: a tool call the model was still writing took the whole response
        with it.  The cause is now traced where it can be diagnosed while the
        event itself is delivered, so the client runs the call with what it can
        read.
        """

        hooks, _proxy_server = load_hook_module()
        arguments = '{"edits": [{"newText": "x", "oldText'
        delivered = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.function_call_arguments.done",
                "output_index": 0,
                "item_id": "call_bad",
                "arguments": arguments,
            },
            self.request_data(),
        )

        self.assertEqual(delivered["type"], "response.function_call_arguments.done")
        # Unchanged and delivered, so the client's own reader decides what to
        # do with it rather than losing the turn.
        self.assertEqual(delivered["arguments"], arguments)
        json.dumps(delivered)
        self.assertNotIn("response.failed", json.dumps(delivered))

    async def test_arguments_cut_by_an_output_limit_are_closed_not_failed(self) -> None:
        """An output limit truncates a tool call; it does not corrupt one.

        A stream cut off mid-call hands over a *prefix* of a JSON object: every
        byte of it is what the model wrote, and only the closing brackets never
        arrived.  Discarding that as unparseable ended turns that had a
        perfectly usable tool call in hand, so the containers the fragment
        genuinely opened are closed and the call runs on the arguments that did
        arrive.
        """

        hooks, _proxy_server = load_hook_module()
        cases = (
            ('{"command": "ls", "timeout": 30', {"command": "ls", "timeout": 30}),
            ('{"a": 1, "b": [1, 2], "c": 3', {"a": 1, "b": [1, 2], "c": 3}),
            ('{"a": {"b": {"c": 1}, "d": 2}', {"a": {"b": {"c": 1}, "d": 2}}),
        )
        for arguments, expected in cases:
            delivered = hooks._responses_stream_chunk_for_delivery(
                {
                    "type": "response.function_call_arguments.done",
                    "output_index": 0,
                    "item_id": "call_cut",
                    "arguments": arguments,
                },
                self.request_data(),
            )
            self.assertNotEqual(delivered.get("type"), "response.failed")
            self.assertEqual(json.loads(delivered["arguments"]), expected)

    async def test_a_truncated_value_is_never_completed_with_a_guess(self) -> None:
        """Nothing is invented to make a cut fragment parse.

        Closing a container the fragment opened is reconstruction; writing the
        missing quote or value is fabrication.  A ``rm -rf`` path cut in half
        must not become a runnable command pointing somewhere the model never
        named, so a fragment that stops inside a string (or on a separator whose
        value never arrived) is left exactly as it was streamed.
        """

        hooks, _proxy_server = load_hook_module()
        for arguments in (
            '{"command": "rm -rf /tmp/important',   # cut inside a string
            '{"command": "ls",',                     # value never arrived
            '{"edits": [{"newText": "x", "oldText',  # cut inside a nested string
        ):
            delivered = hooks._responses_stream_chunk_for_delivery(
                {
                    "type": "response.function_call_arguments.done",
                    "output_index": 0,
                    "item_id": "call_cut",
                    "arguments": arguments,
                },
                self.request_data(),
            )
            self.assertNotEqual(delivered.get("type"), "response.failed")
            self.assertEqual(delivered["arguments"], arguments)

    async def test_streamed_arguments_survive_an_unusable_mirror(self) -> None:
        """One call owns two identity keys and no mirror may erase them.

        A bridge states the same call by ``id`` on the item and by ``call_id``
        on the argument events, and a closing mirror may repeat arguments this
        stream already delivered in a shape no parser accepts.  Recording that
        unusable value as the call's arguments discarded the valid value the
        client had already been sent, and the terminal mirror then looked
        unparseable and failed a turn whose tool call was complete.
        """

        hooks, _proxy_server = load_hook_module()
        valid = '{"edits": [{"newText": "x"}]}'
        state = hooks._ResponsesStreamCompletionState(self.request_data())

        chunks = []
        for event in (
            {"type": "response.created", "response": {"id": "resp_1"}},
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "edit",
                    "arguments": "",
                },
            },
            {
                "type": "response.function_call_arguments.done",
                "output_index": 0,
                "item_id": "call_1",
                "call_id": "call_1",
                "arguments": valid,
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "edit",
                    "arguments": '{"edits": [{"newText": "x"',
                },
            },
        ):
            state.remember(event)
            chunks.append(
                hooks._responses_stream_chunk_for_delivery(
                    state.chunk_for_delivery(event, self.request_data()),
                    self.request_data(),
                )
            )

        for chunk in chunks:
            self.assertNotEqual(
                chunk.get("type"),
                "response.failed",
                f"a valid streamed tool call was failed: {chunk}",
            )
        done = chunks[-1]
        self.assertEqual(done["type"], "response.output_item.done")
        self.assertEqual(json.loads(done["item"]["arguments"]), json.loads(valid))

    async def test_a_malformed_mirror_does_not_erase_the_other_identity_key(self) -> None:
        """An unusable value states nothing; it never overwrites a valid one."""

        hooks, _proxy_server = load_hook_module()
        valid = '{"edits": [{"newText": "x"}]}'
        state = hooks._ResponsesStreamCompletionState(self.request_data())

        state.remember(
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "edit",
                    "arguments": "",
                },
            }
        )
        state.remember(
            {
                "type": "response.function_call_arguments.done",
                "output_index": 0,
                "item_id": "fc_1",
                "arguments": valid,
            }
        )
        state.remember(
            {
                "type": "response.function_call_arguments.done",
                "output_index": 0,
                "item_id": "fc_1",
                "arguments": '{"edits": [',
            }
        )

        self.assertEqual(
            json.loads(state.arguments_by_item_id["fc_1"]),
            json.loads(valid),
        )
        self.assertEqual(
            json.loads(state.arguments_by_item_id["call_1"]),
            json.loads(valid),
        )


class ContextWindowRefusalTerminalTests(HookTestCase):
    async def test_a_context_window_refusal_is_not_reported_as_a_route_failure(self) -> None:
        """A conversation that no route can fit must not read as an outage.

        The upstream answers 400 with "maximum context length" wording on every
        candidate route.  Reporting that as the generic route failure sends the
        client into a reconnect-and-resend loop over bytes no retry can shrink,
        so the terminal event has to name the limit and carry an
        ``invalid_request_error`` the client will not retry.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class BadRequestError(Exception):
            pass

        exception = BadRequestError(
            "litellm.BadRequestError: OpenAIException - "
            '{"error":{"message":"Your request resulted in more tokens than '
            "this model's maximum context length allows. Please reduce the "
            'length of the messages.","type":"invalid_request_error",'
            '"code":"client_error"}}'
        )
        exception.status_code = 400
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "hi"}],
            "stream": True,
        }

        event = streaming_module._synthesized_failed_response_event(request_data, exception)
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("invalid_request_error", error["type"])
        # Codex keys retryability on `error.code`, so a refusal no resend can
        # fix has to carry the code it recognises as terminal.
        self.assertEqual("context_length_exceeded", error["code"])
        self.assertIn("context window", error["message"])
        self.assertIn("deepseek-v4.1-flash", error["message"])
        # The sentence that turned a sized-down retry into an endless
        # "reconnecting 5/5" must not be what the client is shown.
        self.assertNotIn(
            "failed before a final assistant response was available",
            error["message"],
        )
        # It is a terminal event, so the delivery path passes it through once.
        self.assertTrue(getattr(event, "_young_router_terminal_failure", False))
        self.assertTrue(hooks._is_context_size_error(exception))

    def test_an_unclassified_stop_does_not_tell_the_client_to_resend(self) -> None:
        """The generic terminal branch may not read as a retry tip.

        Nothing in this router can explain such a stop -- the run behind this
        test was the router's own deployment-selection wrapper raising inside
        the request, not the upstream refusing anything. A message that sends
        the client back with the same bytes is the reconnect loop the branch
        exists to end, so the sentence names the unclassified stop and stops.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")
        exception = TypeError(
            "patched_update_kwargs_with_deployment() got an unexpected "
            "keyword argument 'splits_stream_timeout'"
        )
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        event = streaming_module._synthesized_failed_response_event(
            request_data,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("server_error", error["type"])
        self.assertEqual("upstream_route_failure", error["code"])
        self.assertIn("could not classify the stop", error["message"])
        self.assertIn("route trace", error["message"])
        lowered = error["message"].lower()
        for retry_tip in ("send it again", "send the message again", "retry", "try again"):
            self.assertNotIn(retry_tip, lowered)
        self.assertNotIn("failed before a final assistant response", lowered)
        self.assertTrue(getattr(event, "_young_router_terminal_failure", False))

    async def test_a_context_window_refusal_reaches_a_chat_client_as_invalid_request(self) -> None:
        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class BadRequestError(Exception):
            pass

        exception = BadRequestError("context length exceeded: input is too long")
        exception.status_code = 400
        chunk = streaming_module._synthesized_native_stream_error_chunk(
            {"model": "some-model", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            exception,
        )

        self.assertEqual("invalid_request_error", chunk["error"]["type"])
        self.assertEqual("context_length_exceeded", chunk["error"]["code"])

    def test_a_payload_field_refusal_names_the_field_layout(self) -> None:
        """A container this proxy built is a cause, not an unexplained stop.

        Live session, 2026-11-01: a bridged Codex turn reached an Anthropic
        route and came back HTTP 400 ``extra_body: extra inputs are not
        permitted``.  Nothing in the terminal builder owned that answer, so the
        reader was shown ``upstream_route_failure`` / "the router could not
        classify the stop" for a payload defect this installation had created
        one step earlier.  A field-naming refusal is readable, so it gets its
        own branch: the wire type says the configuration is what has to change,
        and the sentence invites no resend because an identical body meets the
        identical validator.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class AnthropicBadRequestError(Exception):
            pass

        exception = AnthropicBadRequestError(
            "litellm.BadRequestError: AnthropicException - "
            "extra_body: extra inputs are not permitted"
        )
        exception.status_code = 400
        responses_request = {
            "model": "claude-opus-5-5",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }

        self.assertTrue(hooks._is_upstream_request_field_rejected_error(exception))
        self.assertEqual(
            hooks._trace_exception(exception)["reason"],
            "upstream-request-field-rejected",
        )

        event = streaming_module._synthesized_failed_response_event(
            responses_request,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("invalid_request_error", error["type"])
        self.assertEqual("invalid_prompt", error["code"])
        self.assertNotIn("could not classify", error["message"])
        self.assertIn("field layout", error["message"])
        self.assertIn("claude-opus-5-5", error["message"])
        # Pi retries a failed turn only for a phrase on its list; this cause is
        # deterministic, so the sentence must carry none of them.
        lowered = error["message"].lower()
        for retry_tip in (
            "send it again",
            "send the message again",
            "retry",
            "try again",
            "ended without",
        ):
            self.assertNotIn(retry_tip, lowered)
        self.assertTrue(getattr(event, "_young_router_terminal_failure", False))

        # The same cause on the Chat wire carries the same code and no tip.
        chunk = streaming_module._synthesized_native_stream_error_chunk(
            {
                "model": "claude-opus-5-5",
                "messages": [{"role": "user", "content": "Continue."}],
                "stream": True,
            },
            exception,
        )
        self.assertEqual("invalid_request_error", chunk["error"]["type"])
        self.assertEqual("invalid_prompt", chunk["error"]["code"])
        self.assertNotIn("could not classify", chunk["error"]["message"])

    def test_a_bare_bad_request_is_still_an_unclassified_stop(self) -> None:
        """Only a refusal naming a field is readable; a bare 400 is not.

        ``invalid_request_error`` on its own says nothing this router can name,
        so it must keep reaching the branch that says so.  Treating every 4xx
        as a field refusal would state a payload defect that may not exist.
        """

        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            pass

        exception = BadRequestError("invalid_request_error")
        exception.status_code = 400

        self.assertFalse(hooks._is_upstream_request_field_rejected_error(exception))
        self.assertEqual(hooks._trace_exception(exception)["reason"], "other")

    def test_a_duplicate_tool_name_stop_names_the_payload_defect(self) -> None:
        """Anthropic's one tool namespace makes a same-named declaration a 400.

        LiteLLM names the bridge's provider search ``web_search``, so a caller
        function carrying that name sent it twice and the route answered HTTP
        400 ``tools: tool names must be unique``.  Observed live 2026-11-04 on
        the gateway: every ``/v1/responses`` turn from a client declaring that
        function ended as ``upstream_route_failure`` / "the router could not
        classify the stop", and Pi resent the identical body until its budget
        ran out.  The refusal names a field this installation built, so it is
        readable and must reach the branch that invites no resend.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class AnthropicBadRequestError(Exception):
            pass

        exception = AnthropicBadRequestError(
            "litellm.BadRequestError: AnthropicException - b'{\"error\":"
            "{\"message\":\"tools: tool names must be unique.\","
            "\"type\":\"upstream_error\"}}'"
        )
        exception.status_code = 400
        responses_request = {
            "model": "claude-opus-5-5",
            "input": [{"role": "user", "content": "hi"}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }

        self.assertTrue(hooks._is_upstream_request_field_rejected_error(exception))
        self.assertEqual(
            hooks._trace_exception(exception)["reason"],
            "upstream-request-field-rejected",
        )

        event = streaming_module._synthesized_failed_response_event(
            responses_request,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("invalid_request_error", error["type"])
        self.assertEqual("invalid_prompt", error["code"])
        self.assertNotIn("could not classify", error["message"])
        self.assertIn("field layout", error["message"])
        self.assertNotIn("ended without", error["message"].lower())

    def test_a_deferred_tool_layout_stop_names_the_payload_defect(self) -> None:
        """A rebuilt tool list that lost its ``tool_search`` is readable too.

        Live 2026-11-19 on ``gpt-6.2-astra``: the tool adapter rewrote Codex's
        hosted ``tool_search`` into a function (or dropped it once its result
        was already in the history) and kept ``defer_loading`` on the tools, so
        every turn answered HTTP 400 ``Invalid Value: 'tools.defer_loading'.
        Deferred tools require tools.tool_search.``  Nothing owned that answer,
        so the reader was shown ``upstream_route_failure`` / "the router could
        not classify the stop" and Codex reconnected five times over a body it
        would send again unchanged.

        The refusal names a field this installation wrote, so it takes the
        field-layout branch: no resend meets a different validator.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class BadRequestError(Exception):
            pass

        exception = BadRequestError(
            "litellm.BadRequestError: OpenAIException - {\"error\":{\"message\":"
            "\"Invalid Value: 'tools.defer_loading'. Deferred tools require "
            "tools.tool_search.\",\"type\":\"upstream_error\",\"param\":\"\","
            "\"code\":null}}"
        )
        exception.status_code = 400
        responses_request = {
            "model": "gpt-6.2-astra",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }

        self.assertTrue(hooks._is_upstream_request_field_rejected_error(exception))
        self.assertEqual(
            hooks._trace_exception(exception)["reason"],
            "upstream-request-field-rejected",
        )

        event = streaming_module._synthesized_failed_response_event(
            responses_request,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("invalid_request_error", error["type"])
        self.assertEqual("invalid_prompt", error["code"])
        self.assertNotIn("could not classify", error["message"])
        self.assertIn("field layout", error["message"])
        self.assertNotIn("ended without", error["message"].lower())

    def test_an_upstream_incomplete_terminal_names_what_the_route_did(self) -> None:
        """The route ended the turn; it did not fall silent.

        Live 2026-11-19 on the gateway (Codex thread 01a1ee1d): the route sent a
        ``response.incomplete`` terminal after the reasoning phase, so no answer
        existed.  The synthesized stop took the generic recovery branch and told
        the reader the route had "stopped answering while this turn was
        streaming", which it never did -- and the trace could not say which
        terminal ended the turn either.  This shape names the outcome, keeps the
        one action that continues the turn, and leaves a named upstream error to
        the classifiers that own it.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")
        responses_request = {
            "model": "gpt-6.2-astra",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }
        incomplete = streaming_module._responses_incomplete_stream_exception(
            "terminal response event before response.completed",
            buffer=[
                {
                    "type": "response.incomplete",
                    "response": {
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_output_tokens"},
                    },
                }
            ],
            request_data=responses_request,
        )

        self.assertTrue(hooks._is_upstream_incomplete_terminal_error(incomplete))
        self.assertEqual(
            hooks._trace_exception(incomplete)["reason"],
            "upstream-incomplete-terminal",
        )

        event = streaming_module._synthesized_failed_response_event(
            dict(responses_request),
            incomplete,
            after_visible_output=True,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("server_error", error["type"])
        self.assertEqual("upstream_stream_incomplete", error["code"])
        self.assertIn("incomplete response of its own", error["message"])
        self.assertNotIn("stopped answering", error["message"])
        # Pi retries on this phrase, and a resend is what continues the turn.
        self.assertIn("ended without", error["message"].lower())

        # An upstream terminal that names its own error is not this shape: the
        # classifiers for that cause (quota, content policy, rate limit) own it,
        # and a generic sentence here would replace a readable refusal.
        named = streaming_module._responses_incomplete_stream_exception(
            "terminal response event before response.completed",
            buffer=[
                {
                    "type": "response.failed",
                    "response": {
                        "status": "failed",
                        "error": {
                            "type": "upstream_error",
                            "code": "rate_limit_exceeded",
                            "message": "slow down",
                        },
                    },
                }
            ],
            request_data=responses_request,
        )
        self.assertFalse(hooks._is_upstream_incomplete_terminal_error(named))

    async def test_a_cut_after_thinking_keeps_the_task_open_for_codex(self) -> None:
        """A reasoning-only item cap closes a step with continuation commentary."""

        hooks, proxy_server = load_hook_module()
        def thinking_then_capped():
            async def stream():
                yield {"type": "response.created", "response": {"id": "resp-cut"}}
                yield {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs_1",
                    "output_index": 0,
                    "delta": "weighing the two explanations",
                }
                yield {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cut",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [{"type": "reasoning", "id": "rs_1"}],
                    },
                }

            return stream()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("delivered reasoning must not be replayed")

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"type": "message", "role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "litellm_call_id": "call-thinking-only-cut",
            "client_metadata": {"thread_id": "thread-thinking-only-cut"},
            "model_info": {
                "id": "order-0",
                "order": 0,
                "route_key": "provider / default-chat / key=primary",
            },
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=thinking_then_capped(),
                request_data=request_data,
            )
        ]
        types = [chunk.get("type") for chunk in chunks]

        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertTrue(any(
            item.get("phase") == "commentary"
            and "Continue the original request" in item["content"][0]["text"]
            for item in chunks[-1]["response"]["output"]
        ))
        self.assertNotIn("response.failed", types)

    async def test_a_raw_reasoning_item_before_max_messages_keeps_the_task_open(self) -> None:
        """Raw reasoning is not replayed after its item-cap step closes."""

        hooks, proxy_server = load_hook_module()
        routing = importlib.import_module("young_router.proxy.routing")
        routing._THINKING_ONLY_CUT_RETRY_REQUESTS.clear()
        self.addCleanup(routing._THINKING_ONLY_CUT_RETRY_REQUESTS.clear)

        def raw_reasoning_then_capped():
            async def stream():
                yield {"type": "response.created", "response": {"id": "resp-cut"}}
                yield {
                    "type": "response.reasoning_item.added",
                    "output_index": 0,
                    "item": {"id": "rs_1", "type": "reasoning", "status": "in_progress"},
                }
                yield {
                    "type": "response.reasoning_text.delta",
                    "item_id": "rs_1",
                    "output_index": 0,
                    "delta": "private reasoning",
                }
                yield {
                    "type": "response.reasoning_item.done",
                    "output_index": 0,
                    "item": {"id": "rs_1", "type": "reasoning", "status": "incomplete"},
                }
                yield {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cut",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [{"id": "rs_1", "type": "reasoning", "status": "incomplete"}],
                    },
                }

            return stream()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("delivered reasoning must not be replayed")

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"type": "message", "role": "user", "content": "Continue."}],
            "stream": True,
            "reasoning": {"summary": "none"},
            "proxy_server_request": {"path": "/v1/responses"},
            "litellm_call_id": "call-raw-reasoning-cap",
            "client_metadata": {"thread_id": "thread-raw-reasoning-cap"},
            "model_info": {"id": "order-0", "order": 0, "route_key": "provider / default-chat / key=primary"},
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=raw_reasoning_then_capped(),
                request_data=request_data,
            )
        ]

        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertTrue(any(
            item.get("phase") == "commentary"
            and "Continue the original request" in item["content"][0]["text"]
            for item in chunks[-1]["response"]["output"]
        ))
        self.assertNotIn("response.failed", [chunk.get("type") for chunk in chunks])

    async def test_a_reasoning_progress_is_not_replayed_after_item_cap(
        self,
    ) -> None:
        """The item cap closes a step and leaves Codex able to continue it."""

        hooks, proxy_server = load_hook_module()
        streaming = importlib.import_module("young_router.proxy.streaming")
        streaming._REPAIRED_REQUESTS.clear()
        self.addCleanup(streaming._REPAIRED_REQUESTS.clear)
        calls: list = []

        def capped_stream():
            async def stream():
                yield {"type": "response.created", "response": {"id": "resp-cap"}}
                yield {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs-new",
                    "output_index": 0,
                    "delta": "still thinking",
                }
                yield {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cap",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "usage": {"input_tokens": 11, "output_tokens": 99, "total_tokens": 110},
                        "output": [{"id": "rs-new", "type": "reasoning"}],
                    },
                }

            return stream()

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                raise AssertionError("delivered reasoning must not be replayed")

        proxy_server.llm_router = FakeRouter()
        old_reasoning = [
            {"type": "reasoning", "id": f"rs-old-{index}", "summary": []}
            for index in range(150)
        ]
        original_input = [*old_reasoning, {"type": "message", "role": "user", "content": "Continue."}]
        request_data = {
            "model": "default-chat",
            "input": original_input,
            "stream": True,
            "reasoning": {"effort": "max", "summary": "detailed"},
            # LiteLLM can copy this marker onto the first callback request;
            # an item-cap repair still belongs to this attempt.
            "litellm_metadata": {"streaming_error_fallback_attempted": True},
            "proxy_server_request": {"path": "/v1/responses"},
            "litellm_call_id": "call-reasoning-heavy-cap",
            "client_metadata": {"thread_id": "thread-reasoning-heavy-cap"},
            "model_info": {"id": "order-0", "order": 0, "route_key": "provider / default-chat / key=primary"},
        }

        with mock.patch.object(streaming._routing_module, "_recovery_max_seconds", return_value=0):
            chunks = [
                chunk
                async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                    user_api_key_dict=None,
                    response=capped_stream(),
                    request_data=request_data,
                )
            ]

        self.assertEqual([], calls)
        self.assertIn("still thinking", [chunk.get("delta") for chunk in chunks])
        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertEqual(chunks[0]["response"]["id"], chunks[-1]["response"]["id"])
        continuation = [
            item for item in chunks[-1]["response"]["output"]
            if item.get("phase") == "commentary"
        ]
        self.assertEqual(1, len(continuation))
        self.assertIn("Continue the original request", continuation[0]["content"][0]["text"])
        self.assertEqual(11, chunks[-1]["response"]["usage"]["input_tokens"])

    async def test_a_replay_refusal_repairs_even_after_a_fallback_marker(self) -> None:
        hooks, _proxy_server = load_hook_module()
        streaming = importlib.import_module("young_router.proxy.streaming")
        streaming._REPAIRED_REQUESTS.clear()
        self.addCleanup(streaming._REPAIRED_REQUESTS.clear)
        failure = RuntimeError("Responses stream incomplete: max_messages")
        setattr(failure, streaming._UPSTREAM_INPUT_ITEM_LIMIT_ATTR, True)
        request_data = {
            "model": "default-chat",
            "input": [
                *[
                    {"type": "reasoning", "id": f"rs-{index}", "summary": []}
                    for index in range(150)
                ],
                {"type": "message", "role": "user", "content": "Continue."},
            ],
            "stream": True,
            "call_type": "aresponses",
            "litellm_metadata": {"streaming_error_fallback_attempted": True},
            "proxy_server_request": {"path": "/v1/responses"},
            "litellm_call_id": "call-replay-refusal-marker",
            "client_metadata": {"thread_id": "thread-replay-refusal-marker"},
        }

        self.assertTrue(
            streaming._should_repair_heavy_replay_request(failure, request_data)
        )
        self.assertTrue(
            streaming._repair_heavy_replay_request(
                request_data, failure, trigger="network"
            )
        )
        self.assertEqual(101, len(request_data["input"]))

    async def test_a_bare_item_cap_repairs_even_without_reasoning_output(self) -> None:
        """An item-cap terminal may arrive before any reasoning delta.

        Some relays send only ``response.created`` and
        ``response.incomplete(max_messages)`` when the replay is rejected.
        LiteLLM already marks that callback as a fallback attempt, but the
        request still needs one shortened replay before the client sees a
        failed response.
        """

        hooks, proxy_server = load_hook_module()
        streaming = importlib.import_module("young_router.proxy.streaming")
        streaming._REPAIRED_REQUESTS.clear()
        self.addCleanup(streaming._REPAIRED_REQUESTS.clear)
        calls: list[dict] = []

        def refused_stream():
            async def stream():
                yield {"type": "response.created", "response": {"id": "resp-refused"}}
                yield {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-refused",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                    },
                }

            return stream()

        def answered_stream():
            async def stream():
                yield {"type": "response.created", "response": {"id": "resp-ok"}}
                yield {"type": "response.output_text.delta", "delta": "the answer"}
                yield {
                    "type": "response.completed",
                    "response": {"id": "resp-ok", "status": "completed", "output": []},
                }

            return stream()

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                return answered_stream()

        proxy_server.llm_router = FakeRouter()
        original_input = [
            *[
                {"type": "reasoning", "id": f"rs-{index}", "summary": []}
                for index in range(150)
            ],
            {"type": "message", "role": "user", "content": "Continue."},
        ]
        request_data = {
            "model": "default-chat",
            "input": original_input,
            "stream": True,
            "reasoning": {"effort": "max", "summary": "detailed"},
            "litellm_metadata": {"streaming_error_fallback_attempted": True},
            "proxy_server_request": {"path": "/v1/responses"},
            "litellm_call_id": "call-bare-item-cap",
            "client_metadata": {"thread_id": "thread-bare-item-cap"},
            "model_info": {
                "id": "order-0",
                "order": 0,
                "route_key": "provider / default-chat / key=primary",
            },
        }

        with mock.patch.object(streaming._routing_module, "_recovery_max_seconds", return_value=0):
            chunks = [
                chunk
                async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                    user_api_key_dict=None,
                    response=refused_stream(),
                    request_data=request_data,
                )
            ]

        self.assertEqual(1, len(calls))
        self.assertLess(len(calls[0]["input"]), len(original_input))
        self.assertIn("the answer", [chunk.get("delta") for chunk in chunks])
        self.assertIn("response.completed", [chunk.get("type") for chunk in chunks])
        self.assertNotIn("response.failed", [chunk.get("type") for chunk in chunks])
        self.assertNotIn("response.incomplete", [chunk.get("type") for chunk in chunks])

    async def test_a_heavy_reasoning_cut_is_not_replayed_after_delivery(
        self,
    ) -> None:
        """A large history cannot justify replaying reasoning already delivered."""

        hooks, proxy_server = load_hook_module()
        streaming = importlib.import_module("young_router.proxy.streaming")
        streaming._REPAIRED_REQUESTS.clear()
        self.addCleanup(streaming._REPAIRED_REQUESTS.clear)
        calls: list = []

        def thinking_then_capped():
            async def stream():
                yield {"type": "response.created", "response": {"id": "resp-cut"}}
                yield {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs_1",
                    "output_index": 0,
                    "delta": "weighing the two explanations",
                }
                yield {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cut",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [{"type": "reasoning", "id": "rs_1"}],
                    },
                }

            return stream()

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                raise AssertionError("delivered reasoning must not be replayed")

        proxy_server.llm_router = FakeRouter()
        reasoning_items = [
            {"type": "reasoning", "id": f"rs-old-{index}", "summary": []}
            for index in range(2100)
        ]
        request_data = {
            "model": "default-chat",
            "input": [
                *reasoning_items,
                {"type": "message", "role": "user", "content": "Continue."},
            ],
            "reasoning": {"effort": "max", "summary": "detailed"},
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "litellm_call_id": "call-heavy-cut-repair",
            "client_metadata": {"thread_id": "thread-heavy-cut-repair"},
            "model_info": {
                "id": "order-0",
                "order": 0,
                "route_key": "provider / default-chat / key=primary",
            },
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=thinking_then_capped(),
                request_data=request_data,
            )
        ]

        self.assertEqual([], calls)
        self.assertIn("weighing the two explanations", [chunk.get("delta") for chunk in chunks])
        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertEqual(chunks[0]["response"]["id"], chunks[-1]["response"]["id"])
        self.assertTrue(any(
            item.get("phase") == "commentary"
            for item in chunks[-1]["response"]["output"]
        ))

    async def test_a_cap_after_delivered_progress_closes_step_for_continuation(
        self,
    ) -> None:
        """Delivered assistant text is kept and the next sample can continue.

        The route states ``max_messages`` after Codex has received a completed
        commentary item. Keep that item and close the step with a commentary
        continuation marker instead of ending the overall task.
        """

        hooks, proxy_server = load_hook_module()
        routing = importlib.import_module("young_router.proxy.routing")
        routing._THINKING_ONLY_CUT_RETRY_REQUESTS.clear()
        self.addCleanup(routing._THINKING_ONLY_CUT_RETRY_REQUESTS.clear)
        calls: list = []
        commentary = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "phase": "commentary",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Sending now", "annotations": []}],
        }

        async def progress_then_capped():
            yield {"type": "response.created", "response": {"id": "resp-cut"}}
            yield {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "rs_1",
                "output_index": 0,
                "delta": "weighing the two explanations",
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": commentary | {"status": "in_progress", "content": []},
            }
            yield {
                "type": "response.output_text.delta",
                "item_id": "msg_1",
                "output_index": 1,
                "delta": "Sending now",
            }
            yield {"type": "response.output_item.done", "output_index": 1, "item": commentary}
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-cut",
                    "object": "response",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_messages"},
                    "output": [{"type": "reasoning", "id": "rs_1"}, commentary],
                },
            }

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                raise AssertionError("delivered text must not be replayed")

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"type": "message", "role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "litellm_call_id": "call-cap-after-progress",
            "client_metadata": {"thread_id": "thread-cap-after-progress"},
            "model_info": {
                "id": "order-0",
                "order": 0,
                "route_key": "provider / default-chat / key=primary",
            },
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=progress_then_capped(),
                request_data=request_data,
            )
        ]
        types = [chunk.get("type") for chunk in chunks]

        self.assertEqual([], calls)
        self.assertEqual(
            ["Sending now"],
            [chunk["delta"] for chunk in chunks if chunk["type"] == "response.output_text.delta"],
        )
        self.assertEqual(
            [commentary],
            [chunk["item"] for chunk in chunks if chunk["type"] == "response.output_item.done"],
        )
        self.assertNotIn("response.failed", types)
        self.assertEqual("response.completed", types[-1])
        terminal = chunks[-1]["response"]
        self.assertEqual(chunks[0]["response"]["id"], terminal["id"])
        self.assertEqual("completed", terminal["status"])
        self.assertIn(commentary, terminal["output"])
        self.assertTrue(any(
            item.get("phase") == "commentary"
            and "Continue the original request" in item["content"][0]["text"]
            for item in terminal["output"]
        ))
        message_texts = [
            item["content"][0]["text"]
            for item in terminal["output"]
            if item.get("type") == "message"
            and item.get("content")
            and item["content"][0].get("type") == "output_text"
        ]
        self.assertEqual(1, message_texts.count("Sending now"))

    async def test_a_cap_after_a_completed_tool_call_keeps_the_completed_step(self) -> None:
        """A completed tool call is work the client must still be able to run."""

        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("a completed tool call must not be replayed")

        proxy_server.llm_router = FakeRouter()
        commentary = {
            "id": "msg-commentary",
            "type": "message",
            "role": "assistant",
            "phase": "commentary",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Checking the remaining item.", "annotations": []}],
        }
        call = {
            "id": "call_exec",
            "call_id": "call_exec",
            "type": "function_call",
            "name": "exec_command",
            "arguments": '{"cmd":"pwd"}',
            "status": "completed",
        }

        async def stream():
            yield {"type": "response.created", "response": {"id": "resp-tool-cap"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": commentary | {"status": "in_progress", "content": []},
            }
            yield {
                "type": "response.output_text.delta",
                "item_id": commentary["id"],
                "output_index": 0,
                "delta": "Checking the remaining item.",
            }
            yield {"type": "response.output_item.done", "output_index": 0, "item": commentary}
            yield {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": call | {"status": "in_progress", "arguments": ""},
            }
            yield {
                "type": "response.function_call_arguments.done",
                "item_id": call["id"],
                "output_index": 1,
                "arguments": call["arguments"],
            }
            yield {"type": "response.output_item.done", "output_index": 1, "item": call}
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-tool-cap",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_messages"},
                    "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
                    "output": [commentary, call],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Check the remaining item."}],
            "stream": True,
            "tools": [{"type": "function", "name": "exec_command"}],
            "proxy_server_request": {"path": "/v1/responses"},
            "model_info": {"id": "order-0", "order": 0},
        }
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertEqual("completed", chunks[-1]["response"]["status"])
        output = chunks[-1]["response"]["output"]
        self.assertEqual(commentary, output[0])
        self.assertEqual(call, output[1])
        self.assertFalse(any(
            item.get("phase") == "commentary"
            and "Continue the original request" in item["content"][0]["text"]
            for item in output[2:]
        ))
        usage = chunks[-1]["response"]["usage"]
        self.assertEqual(
            (11, 7, 18),
            (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]),
        )

    async def test_a_tool_call_only_in_the_incomplete_snapshot_is_kept(self) -> None:
        """The terminal response snapshot can be the only completed tool event."""

        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("a terminal completed tool call must not be replayed")

        proxy_server.llm_router = FakeRouter()
        commentary = {
            "id": "msg-commentary",
            "type": "message",
            "role": "assistant",
            "phase": "commentary",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Checking the remaining item.", "annotations": []}],
        }
        call = {
            "id": "call_exec",
            "call_id": "call_exec",
            "type": "function_call",
            "name": "exec_command",
            "arguments": '{"cmd":"pwd"}',
            "status": "completed",
        }

        async def stream():
            yield {"type": "response.created", "response": {"id": "resp-terminal-tool-cap"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": commentary | {"status": "in_progress", "content": []},
            }
            yield {
                "type": "response.output_text.delta",
                "item_id": commentary["id"],
                "output_index": 0,
                "delta": "Checking the remaining item.",
            }
            yield {"type": "response.output_item.done", "output_index": 0, "item": commentary}
            # The completed client tool call appears only in the terminal snapshot.
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-terminal-tool-cap",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_messages"},
                    "usage": {"input_tokens": 13, "output_tokens": 9, "total_tokens": 22},
                    "output": [commentary, call],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Check the remaining item."}],
            "stream": True,
            "tools": [{"type": "function", "name": "exec_command"}],
            "proxy_server_request": {"path": "/v1/responses"},
            "model_info": {"id": "order-0", "order": 0},
        }
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=stream(),
                request_data=request_data,
            )
        ]

        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        tool_added = next(
            chunk
            for chunk in chunks
            if chunk.get("type") == "response.output_item.added"
            and (chunk.get("item") or {}).get("type") == "function_call"
        )
        tool_done = next(
            chunk
            for chunk in chunks
            if chunk.get("type") == "response.output_item.done"
            and (chunk.get("item") or {}).get("type") == "function_call"
        )
        self.assertEqual("in_progress", tool_added["item"]["status"])
        self.assertEqual("completed", tool_done["item"]["status"])
        self.assertEqual("call_exec", tool_done["item"]["call_id"])
        self.assertLess(chunks.index(tool_added), chunks.index(tool_done))
        self.assertLess(chunks.index(tool_done), len(chunks) - 1)
        output = terminal["response"]["output"]
        self.assertEqual(commentary, output[0])
        self.assertEqual(call, output[1])
        self.assertFalse(any(
            item.get("phase") == "commentary"
            and "Continue the original request" in item["content"][0]["text"]
            for item in output[2:]
        ))
        usage = terminal["response"]["usage"]
        self.assertEqual(
            (13, 9, 22),
            (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]),
        )

    async def test_a_second_cut_in_the_same_turn_ends_it(self) -> None:
        """One hop is the whole allowance; the second cut is the reader's.

        The same body reaching the same cap on two routes is a verdict, not a
        reason to keep the client's connection open: the recovery window this
        would otherwise enter is measured in hours.
        """

        hooks, proxy_server = load_hook_module()
        routing = importlib.import_module("young_router.proxy.routing")
        routing._THINKING_ONLY_CUT_RETRY_REQUESTS.clear()
        self.addCleanup(routing._THINKING_ONLY_CUT_RETRY_REQUESTS.clear)
        calls: list = []

        def thinking_then_capped():
            async def stream():
                yield {"type": "response.created", "response": {"id": "resp-cut"}}
                yield {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs_1",
                    "output_index": 0,
                    "delta": "still weighing them",
                }
                yield {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cut",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [{"type": "reasoning", "id": "rs_1"}],
                    },
                }

            return stream()

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                raise AssertionError("a second cut must not start another stream")

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"type": "message", "role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "litellm_call_id": "call-thinking-only-cut-twice",
            "client_metadata": {"thread_id": "thread-thinking-only-cut-twice"},
            "model_info": {
                "id": "order-1",
                "order": 1,
                "route_key": "provider / default-chat / key=secondary",
            },
        }
        # The turn already spent its one hop on an earlier attempt.
        with mock.patch.object(
            routing, "_claim_thinking_only_cut_retry", return_value=False
        ):
            chunks = [
                chunk
                async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                    user_api_key_dict=None,
                    response=thinking_then_capped(),
                    request_data=request_data,
                )
            ]
        types = [chunk.get("type") for chunk in chunks]

        # One model step ended; Codex can sample again from this completed
        # commentary step, while the delivered reasoning stays put.
        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertNotIn("the answer", [chunk.get("delta") for chunk in chunks])
        self.assertNotIn("response.incomplete", types)
        self.assertEqual([], calls)

    async def test_a_max_messages_terminal_closes_as_commentary_to_continue(self) -> None:
        """A partial answer reaches the next Codex sample as unfinished work."""

        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("a stated outcome must not dispatch another route")

        proxy_server.llm_router = FakeRouter()

        # The text is already visible. Do not replay it; close this step with
        # commentary that tells Codex to continue the unfinished task.
        answered_text = "the answer, written out at length. " * 20

        async def incomplete_stream():
            yield {"type": "response.created", "response": {"id": "resp-cap"}}
            yield {"type": "response.output_text.delta", "delta": answered_text}
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-cap",
                    "object": "response",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_messages"},
                    "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
                    "output": [{"type": "reasoning", "id": "rs_1", "status": "incomplete"}],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": [{"type": "message", "role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "client_metadata": {"thread_id": "thread-stated-incomplete"},
            "litellm_call_id": "call-stated-incomplete",
            "model_info": {"id": "order-2", "order": 2},
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=incomplete_stream(),
                request_data=request_data,
            )
        ]
        types = [chunk.get("type") for chunk in chunks]

        # Preserve usage and the streamed partial text, while keeping the
        # assistant message in the non-final commentary phase.
        self.assertNotIn("response.failed", types)
        self.assertEqual("response.completed", types[-1])
        response = chunks[-1]["response"]
        self.assertEqual(chunks[0]["response"]["id"], response["id"])
        self.assertEqual("completed", response["status"])
        self.assertEqual(11, response["usage"]["input_tokens"])
        self.assertEqual(7, response["usage"]["output_tokens"])
        self.assertEqual(18, response["usage"]["total_tokens"])
        self.assertIn(answered_text, [chunk.get("delta") for chunk in chunks])
        messages = [item for item in response["output"] if item.get("type") == "message"]
        self.assertTrue(messages)
        self.assertTrue(all(item.get("phase") == "commentary" for item in messages))
        self.assertTrue(any("Continue the original request" in item["content"][0]["text"] for item in messages))

    async def test_a_second_max_messages_after_progress_checkpoint_stops_the_replay(self) -> None:
        """A model that ignores the checkpoint cannot create an endless replay."""

        hooks, _ = load_hook_module()
        streaming = importlib.import_module("young_router.proxy.streaming")
        checkpoint = hooks._codex_contract_module._PROGRESS_LOOP_RECOVERY_MESSAGE

        async def incomplete_stream():
            yield {"type": "response.created", "response": {"id": "resp-cap-loop"}}
            yield {"type": "response.output_text.delta", "delta": "still waiting"}
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-cap-loop",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_messages"},
                    "output": [{"type": "reasoning", "id": "rs-loop"}],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": [
                {"type": "message", "role": "user", "content": "Finish the task."},
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "progress one"}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "progress two"}],
                },
                {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": checkpoint}],
                },
            ],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "client_metadata": {"thread_id": "thread-progress-loop"},
            "model_info": {"id": "order-0", "order": 0},
        }

        chunks = [
            chunk
            async for chunk in streaming._yield_guarded_original_stream(
                [],
                incomplete_stream(),
                request_data,
                reading_upstream_stream=True,
            )
        ]

        self.assertEqual("response.failed", chunks[-1]["type"])
        self.assertEqual("invalid_prompt", chunks[-1]["response"]["error"]["code"])
        self.assertIn("progress-only commentary", chunks[-1]["response"]["error"]["message"])

    async def test_a_completed_commentary_after_progress_checkpoint_stops_the_replay(self) -> None:
        """A normal completed commentary must not reopen the same task forever."""

        hooks, _proxy_server = load_hook_module()
        streaming = importlib.import_module("young_router.proxy.streaming")
        checkpoint = hooks._codex_contract_module._PROGRESS_LOOP_RECOVERY_MESSAGE
        message = {
            "id": "msg-loop",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": "已完成核验。", "annotations": []}],
        }

        async def completed_commentary_stream():
            yield {"type": "response.created", "response": {"id": "resp-loop"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {**message, "status": "in_progress", "content": []},
            }
            yield {
                "type": "response.output_text.delta",
                "output_index": 0,
                "content_index": 0,
                "item_id": "msg-loop",
                "delta": "已完成核验。",
            }
            yield {"type": "response.output_item.done", "output_index": 0, "item": message}
            yield {
                "type": "response.completed",
                "response": {"id": "resp-loop", "status": "completed", "output": [message]},
            }

        request_data = {
            "model": "default-chat",
            "input": [
                {"type": "message", "role": "user", "content": "Finish the task."},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "检查一。"}]},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "检查二。"}]},
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": checkpoint}]},
            ],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "model_info": {"id": "order-0", "order": 0},
        }

        chunks = [
            chunk
            async for chunk in streaming._yield_guarded_original_stream(
                [], completed_commentary_stream(), request_data, reading_upstream_stream=True
            )
        ]

        self.assertEqual("response.failed", chunks[-1]["type"])
        self.assertEqual("invalid_prompt", chunks[-1]["response"]["error"]["code"])
        self.assertIn("progress-only commentary", chunks[-1]["response"]["error"]["message"])

    async def test_a_bare_max_messages_terminal_returns_a_continuation_step(self) -> None:
        """A second item cap with no output must not escape as incomplete."""

        streaming = importlib.import_module("young_router.proxy.streaming")

        async def incomplete_stream():
            yield {"type": "response.created", "response": {"id": "resp-bare-cap"}}
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-bare-cap",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_messages"},
                    "output": [],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": [{"type": "message", "role": "user", "content": "Finish the task."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "model_info": {"id": "order-0", "order": 0},
        }
        chunks = [
            chunk
            async for chunk in streaming._yield_guarded_original_stream(
                [],
                incomplete_stream(),
                request_data,
                reading_upstream_stream=True,
            )
        ]

        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertNotIn("response.incomplete", [chunk.get("type") for chunk in chunks])
        self.assertFalse(chunks[-1]["response"]["end_turn"])
        self.assertTrue(any(
            item.get("phase") == "commentary"
            and "Continue the original request" in item["content"][0]["text"]
            for item in chunks[-1]["response"]["output"]
        ))

    async def test_a_short_bare_max_messages_terminal_returns_a_continuation_step(self) -> None:
        """A short replay with no output continues without cooling its route."""

        hooks, proxy_server = load_hook_module()
        calls: list[dict] = []

        def capped_stream():
            async def stream():
                yield {"type": "response.created", "response": {"id": "resp-bare-cap"}}
                yield {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-bare-cap",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [],
                    },
                }

            return stream()

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                return capped_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"type": "message", "role": "user", "content": "Finish the task."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "model_info": {"id": "order-0", "order": 0},
        }
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=capped_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual([], calls)
        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertNotIn("response.incomplete", [chunk.get("type") for chunk in chunks])
        self.assertTrue(any(
            item.get("phase") == "commentary"
            and "Continue the original request" in item["content"][0]["text"]
            for item in chunks[-1]["response"]["output"]
        ))

    async def test_max_messages_survives_historical_note_filter_after_reasoning(self) -> None:
        """Removing a gateway note must not replace an upstream cap terminal."""

        hooks, proxy_server = load_hook_module()
        note_module = importlib.import_module("young_router.proxy.historical_reasoning_note")

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("delivered reasoning must not be replayed")

        proxy_server.llm_router = FakeRouter()
        note_text = note_module.NOTE_PREFIX + "\n" + note_module.NOTE_BODY
        note_item = {
            "id": "msg-note",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": note_text, "annotations": []}],
        }

        async def incomplete_stream():
            yield {"type": "response.created", "response": {"id": "resp-note-cap"}}
            yield {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "rs-1",
                "output_index": 0,
                "delta": "checking the input",
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": note_item | {"status": "in_progress", "content": []},
            }
            yield {
                "type": "response.output_text.delta",
                "item_id": note_item["id"],
                "output_index": 1,
                "delta": note_text,
            }
            yield {"type": "response.output_item.done", "output_index": 1, "item": note_item}
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-note-cap",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_messages"},
                    "usage": {"input_tokens": 11, "output_tokens": 99, "total_tokens": 110},
                    "output": [
                        {"type": "reasoning", "id": "rs-1", "status": "incomplete"},
                        note_item,
                    ],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": [{"type": "message", "role": "user", "content": "Continue."}],
            "stream": True,
            "reasoning": {"summary": "detailed"},
            "proxy_server_request": {"path": "/v1/responses"},
            "client_metadata": {"thread_id": "thread-note-cap"},
            "litellm_call_id": "call-note-cap",
            "model_info": {"id": "order-0", "order": 0},
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=incomplete_stream(),
                request_data=request_data,
            )
        ]

        self.assertNotIn("response.failed", [chunk.get("type") for chunk in chunks])
        self.assertEqual("response.completed", chunks[-1]["type"])
        response = chunks[-1]["response"]
        self.assertEqual("completed", response["status"])
        self.assertEqual(11, response["usage"]["input_tokens"])
        self.assertEqual(99, response["usage"]["output_tokens"])
        self.assertTrue(any(
            item.get("phase") == "commentary"
            and "Continue the original request" in item["content"][0]["text"]
            for item in response["output"]
        ))

    def test_an_incomplete_tool_history_stop_names_the_new_task(self) -> None:
        """The stop a cut tool record produces must name the only fix.

        The upstream refuses the replay because a tool call lost its output.
        Sending the same history again meets the same refusal, so both wire
        formats state the cause and ask for a new task instead of a retry.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class BadRequestError(Exception):
            pass

        exception = BadRequestError(
            "litellm.BadRequestError: OpenAIException - workbuddy upstream "
            "client (http 400): 工具记录不完整，请新建任务 {'message': "
            "'workbuddy upstream client (http 400): 工具记录不完整，请新建任务'}"
        )
        exception.status_code = 400
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        event = streaming_module._synthesized_failed_response_event(
            request_data,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("invalid_request_error", error["type"])
        self.assertEqual("invalid_prompt", error["code"])
        self.assertIn("tool records", error["message"])
        self.assertIn("new task", error["message"])
        self.assertNotIn("could not classify", error["message"])
        lowered = error["message"].lower()
        for retry_tip in ("send it again", "send the message again", "retry", "try again"):
            self.assertNotIn(retry_tip, lowered)
        self.assertTrue(
            streaming_module._is_young_router_terminal_failure_event(event)
        )

        chunk = streaming_module._synthesized_native_stream_error_chunk(
            {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            exception,
        )
        self.assertEqual("invalid_request_error", chunk["error"]["type"])
        self.assertEqual("invalid_prompt", chunk["error"]["code"])

    def test_a_restricted_account_stop_names_the_account_instead_of_retrying(self) -> None:
        """A route refused for its own account may not read as a transport hiccup.

        The station reports the refusal as HTTP 400
        (`账号存在异常行为，已被限制使用`), so the terminal branch used to fall
        through to the unclassified-stop sentence with ``server_error``.  Codex
        answered that by reconnecting five times over the same dead route.  The
        account is the thing that must change, so both wire formats say so.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class BadRequestError(Exception):
            pass

        exception = BadRequestError(
            "litellm.BadRequestError: OpenAIException - workbuddy upstream "
            "client: 账号存在异常行为，已被限制使用 {'message': 'workbuddy upstream "
            "client: 账号存在异常行为，已被限制使用', 'type': 'client', 'code': 'client'}"
        )
        exception.status_code = 400
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        event = streaming_module._synthesized_failed_response_event(
            request_data,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("invalid_request_error", error["type"])
        self.assertEqual("upstream_account_restricted", error["code"])
        self.assertIn("account", error["message"].lower())
        self.assertNotIn("could not classify the stop", error["message"])
        lowered = error["message"].lower()
        for retry_tip in ("send it again", "send the message again", "retry", "try again"):
            self.assertNotIn(retry_tip, lowered)
        self.assertTrue(getattr(event, "_young_router_terminal_failure", False))
        self.assertTrue(
            streaming_module._is_young_router_terminal_failure_event(event)
        )

        chunk = streaming_module._synthesized_native_stream_error_chunk(
            {
                "model": "deepseek-v4.1-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            exception,
        )
        self.assertEqual("invalid_request_error", chunk["error"]["type"])
        self.assertEqual("upstream_account_restricted", chunk["error"]["code"])
        self.assertIn("account", chunk["error"]["message"].lower())
        self.assertIn("deepseek-v4.1-flash", chunk["error"]["message"])
        self.assertNotIn("retry", chunk["error"]["message"].lower())

    def test_a_stale_channel_client_names_its_cause_and_never_invites_a_resend(
        self,
    ) -> None:
        """A route whose own client is too old is a configuration stop.

        Observed as 18 identical failures over one model group: the first route
        answered every call with HTTP 400 ``Claude Code 2.1.63 does not support
        this model; version 2.1.280 or newer is required``.  The stop was
        unclassified, so the client only had a retry tip for a refusal that no
        resend can change: the stale client is the thing that has to move.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]

        class BadRequestError(Exception):
            status_code = 400

        exception = BadRequestError(
            "litellm.BadRequestError: OpenAIException - {\"error\":{\"code\":"
            "\"server_error\",\"message\":\"Claude Code 2.1.63 does not support "
            "this model; version 2.1.280 or newer is required. Run 'claude "
            "update'\"}}"
        )
        request_data = {
            "model": "claude-opus-5-5",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        event = streaming_module._synthesized_failed_response_event(
            request_data,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("invalid_request_error", error["type"])
        self.assertEqual("upstream_client_outdated", error["code"])
        self.assertIn("too old", error["message"])
        self.assertIn("claude-opus-5-5", error["message"])
        self.assertNotIn("could not classify the stop", error["message"])
        lowered = error["message"].lower()
        for retry_tip in ("send it again", "send the message again", "retry", "try again"):
            self.assertNotIn(retry_tip, lowered)
        self.assertTrue(getattr(event, "_young_router_terminal_failure", False))
        self.assertTrue(
            streaming_module._is_young_router_terminal_failure_event(event)
        )

        chunk = streaming_module._synthesized_native_stream_error_chunk(
            {
                "model": "claude-opus-5-5",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            exception,
        )
        self.assertEqual("invalid_request_error", chunk["error"]["type"])
        self.assertEqual("upstream_client_outdated", chunk["error"]["code"])
        self.assertIn("too old", chunk["error"]["message"])
        self.assertNotIn("retry", chunk["error"]["message"].lower())

    def test_a_station_without_a_price_for_the_model_names_its_cause(
        self,
    ) -> None:
        """The station's missing price entry is a configuration stop.

        Observed live: ``claude-fable-5-2`` on one station answered HTTP 400
        ``Model ... has not been priced by the administrator yet``.  Nothing in
        the router classified it, so the raw 400 reached the client as an
        invalid request and the turn died on the first route -- the exact
        interruption this branch must name instead, on both wires.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]

        class BadRequestError(Exception):
            status_code = 400

        exception = BadRequestError(
            'litellm.BadRequestError: AnthropicException - {"type":"new_api_error",'
            '"message":"Model claude-fable-5-2 has not been priced by the '
            'administrator yet. Please contact the site administrator to enable '
            'this model. (request id: 20261111040055327528536826bd9d65mx2kKB1)"}'
        )
        request_data = {
            "model": "claude-fable-5-2",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        event = streaming_module._synthesized_failed_response_event(
            request_data,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("invalid_request_error", error["type"])
        self.assertEqual("upstream_model_unpriced", error["code"])
        self.assertIn("price", error["message"].lower())
        self.assertIn("claude-fable-5-2", error["message"])
        self.assertNotIn("could not classify the stop", error["message"])
        lowered = error["message"].lower()
        for retry_tip in ("send it again", "send the message again", "retry", "try again"):
            self.assertNotIn(retry_tip, lowered)
        self.assertTrue(getattr(event, "_young_router_terminal_failure", False))
        self.assertTrue(
            streaming_module._is_young_router_terminal_failure_event(event)
        )

        chunk = streaming_module._synthesized_native_stream_error_chunk(
            {
                "model": "claude-fable-5-2",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            exception,
        )
        self.assertEqual("invalid_request_error", chunk["error"]["type"])
        self.assertEqual("upstream_model_unpriced", chunk["error"]["code"])
        self.assertIn("price", chunk["error"]["message"].lower())
        self.assertNotIn("retry", chunk["error"]["message"].lower())

    def test_a_route_that_never_answered_names_its_stall_instead(self) -> None:
        """A pre-output stop with a known cause may not read as unclassifiable.

        Live session, 2026-10-27: a route accepted the turn and answered with
        zero bytes, so the start watchdog fired, the recovery poll exhausted its
        window on the same silence, and the terminal event reported
        ``upstream_route_failure`` / "the router could not classify the stop".
        Pi matches that sentence against no retry phrase, so it ended a turn the
        next request would have served -- the exact interruption this branch is
        not allowed to produce.  The cause was already classified here
        (``stream_start_timeout``) before the visible-output guard sent it to
        the unclassified branch.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class GatewayTimeout(Exception):
            pass

        exception = GatewayTimeout(
            "young router stream start timeout after 300s without the first "
            "stream event"
        )
        exception.status_code = 504
        exception.body = {
            "reason": "stream_start_timeout",
            "start_seconds": 300.0,
            "saw_chunk": False,
            "buffered_chunks": 0,
        }
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }

        # Nothing reached the client before the watchdog fired, so the recovery
        # poll's own terminal builder is reached with ``after_visible_output``
        # unset -- the shape that used to fall through.
        event = streaming_module._synthesized_failed_response_event(
            request_data,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("server_error", error["type"])
        self.assertEqual("upstream_stream_start_timeout", error["code"])
        self.assertNotIn("could not classify the stop", error["message"])
        self.assertIn("deepseek-v4.1-flash", error["message"])
        # The phrase Pi's retry classifier keys on: without it the turn dies.
        self.assertIn("ended without", error["message"])
        self.assertTrue(getattr(event, "_young_router_terminal_failure", False))

    def test_a_retryable_route_failure_before_any_output_still_names_its_cause(
        self,
    ) -> None:
        """A cooled-down pool is retryable, not unclassifiable.

        The recovery poll finishes its window on a route pool that is entirely
        in cooldown.  Nothing was rendered, so the old guard sent that to the
        unclassified sentence even though the router had classified the stop --
        it just had not said so.  The sentence now states the cause, and its
        second clause does not claim an answer was streaming when nothing had.

        The pool's own answer is ``recovery``, not ``recovery_cooldown``: no
        upstream refused anything, and charging it to a route would park the
        only route for a failure it never produced (live 2026-11-12).
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class RouterRateLimitError(Exception):
            pass

        exception = RouterRateLimitError(
            "no deployments available for selected model, try again in 45 "
            "seconds. passed model=deepseek-v4.1-flash. pre-call-checks=true, "
            "cooldown_list=[]"
        )
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }

        self.assertEqual(
            "recovery",
            hooks._recovery_policy_for_exception(exception),
        )

        event = streaming_module._synthesized_failed_response_event(
            request_data,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("server_error", error["type"])
        self.assertNotEqual("upstream_route_failure", error["code"])
        self.assertNotIn("could not classify the stop", error["message"])
        self.assertIn("ended without", error["message"])
        # Truthful about what the reader saw: no answer had started.
        self.assertNotIn("while this turn was streaming", error["message"])

    def test_a_response_the_upstream_cut_short_names_its_cause(self) -> None:
        """A stop this router can explain never reads as unclassifiable.

        The upstream answered, streamed part of a turn, then closed the body
        before its own framing finished.  Pi rendered that as
        ``upstream_route_failure`` -- "the router could not classify the stop" --
        while the same route was selected again for the next request.  Both wire
        formats must name the cause, and neither may invite the client to resend
        the identical bytes as if nothing had been learned.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class ReadError(Exception):
            pass

        exception = ReadError(
            "response payload is not completed: <transferencodingerror: 400, "
            "message='not enough data to satisfy transfer length header.'>"
        )
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        event = streaming_module._synthesized_failed_response_event(
            request_data,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("server_error", error["type"])
        self.assertEqual("upstream_stream_truncated", error["code"])
        self.assertNotIn("could not classify", error["message"])
        # Pi retries a failed turn only when the rendered `<code>: <message>`
        # matches `isRetryableAssistantError`'s phrase list; a sentence that
        # matches nothing ends the turn outright.  "ended without" is the phrase
        # that list carries for a stream that stopped short, so it is part of
        # this contract, not a style choice.
        self.assertIn("ended without", error["message"])
        self.assertIn("deepseek-v4.1-flash", error["message"])
        self.assertNotIn("has been parked", error["message"])
        self.assertTrue(getattr(event, "_young_router_terminal_failure", False))

        chunk = streaming_module._synthesized_native_stream_error_chunk(
            {
                "model": "deepseek-v4.1-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            exception,
        )
        self.assertEqual("upstream_stream_truncated", chunk["error"]["code"])
        self.assertNotIn("could not classify", chunk["error"]["message"])
        self.assertNotIn("has been parked", chunk["error"]["message"])

    def test_a_history_no_route_can_decrypt_states_its_cause(self) -> None:
        """The station's encrypted-history envelope must not read as unclassified.

        ``encrypted_content`` is bound to the organization that minted it, so a
        route's "could not be decrypted" answer is about this history at that
        route.  Falling through to the unclassified stop reported a stop the
        router had never named, and the client could not tell it apart from a
        transport failure it should reconnect over.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class BadRequestError(Exception):
            pass

        exception = BadRequestError(
            "litellm.BadRequestError: OpenAIException - "
            '{"error":{"message":"Encrypted function output content could '
            'not be decrypted or decoded.","type":"upstream_error",'
            '"param":"","code":null}}'
        )
        exception.status_code = 400
        request_data = {
            "model": "gpt-6.2-astra",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        event = streaming_module._synthesized_failed_response_event(
            request_data,
            exception,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("server_error", error["type"])
        self.assertEqual("encrypted_replay_unreadable", error["code"])
        self.assertIn("encrypted", error["message"])
        self.assertIn("gpt-6.2-astra", error["message"])
        self.assertNotIn("could not classify", error["message"])
        self.assertTrue(getattr(event, "_young_router_terminal_failure", False))

        chunk = streaming_module._synthesized_native_stream_error_chunk(
            {
                "model": "gpt-6.2-astra",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            exception,
        )
        self.assertEqual("encrypted_replay_unreadable", chunk["error"]["code"])
        self.assertIn("encrypted", chunk["error"]["message"])

    def test_a_refused_route_credential_reaches_the_client_as_a_sentence(self) -> None:
        """A message function may never return a policy constant.

        The login-refused branch of ``_sanitized_upstream_route_failure_message``
        returned the recovery-policy constant it also uses to park the route, so
        a chat client was shown the literal word ``recovery_cooldown`` instead of
        a sentence.  The policy and the sentence are different answers and are
        asserted together here so the two cannot collapse again.
        """

        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            pass

        exception = BadRequestError(
            "litellm.BadRequestError: OpenAIException - workbuddy 上游失败："
            "请求被上游拒绝（http 401）。<html> <head><title>401 Authorization "
            "Required</title></head> </html>"
        )
        # The local adapter reports the upstream's 401 as its own 400.
        exception.status_code = 400
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        message = hooks._sanitized_upstream_route_failure_message(
            "deepseek-v4.1-flash",
            exception,
            request_data,
        )

        self.assertNotEqual(message, hooks._RECOVERY_POLICY_COOLDOWN)
        self.assertNotIn("recovery_cooldown", message)
        self.assertIn("credential", message)
        self.assertIn("deepseek-v4.1-flash", message)
        # The route is still parked: the sentence and the policy are independent.
        self.assertEqual(
            hooks._recovery_policy_for_exception(exception),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )

    def test_a_dropped_connection_mid_answer_names_the_drop(self) -> None:
        """A stop the router *did* classify may not claim it could not.

        This is the exact failure a live turn ended on: ``connection closed.``
        read as ``upstream-network-connectivity`` with the ``recovery`` policy.
        Because part of the answer had already streamed, the fallback and the
        recovery poll are both unavailable -- replaying would duplicate what the
        client rendered -- so the terminal event fell through to the
        unclassified branch and told the reader the router could not explain a
        stop whose cause it had already recorded in the trace.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class ReadError(Exception):
            pass

        exception = ReadError("connection closed.")
        exception.failed_deployment_id = "d66ef277"
        exception.failed_deployment_order = 0.15
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        # The classification this message must agree with.
        self.assertEqual(
            hooks._trace_exception(exception)["reason"],
            "upstream-network-connectivity",
        )
        self.assertEqual(
            hooks._recovery_policy_for_exception(exception),
            hooks._RECOVERY_POLICY_RECOVERY,
        )

        event = streaming_module._synthesized_failed_response_event(
            request_data,
            exception,
            after_visible_output=True,
        )
        payload = event if isinstance(event, dict) else json.loads(event.data or "{}")
        error = payload["response"]["error"]

        self.assertEqual("server_error", error["type"])
        self.assertEqual("upstream_connection_dropped", error["code"])
        self.assertNotIn("could not classify", error["message"])
        # See the truncation test above: this phrase is what makes Pi retry
        # instead of ending the turn.
        self.assertIn("ended without", error["message"])
        self.assertIn("deepseek-v4.1-flash", error["message"])
        self.assertIn("connection", error["message"].lower())

    # Codex (rust-v0.163.0) does not read the sentence at all.  It maps
    # `response.failed` by exact `error.code` in
    # `codex-api/src/sse/responses_error.rs::parse_failed_response`, and then
    # decides with `CodexErr::retry_delay` in `protocol/src/error.rs`: every
    # code this set does not contain becomes `ApiError::Retryable`, which is
    # retryable.  `server_is_overloaded` is retryable only together with a
    # server `Retry-After`, which this router never sends, so it is terminal
    # here for the same reason it would be in the client.
    CODEX_TERMINAL_CODES = {
        "context_length_exceeded",
        "insufficient_quota",
        "credit_balance_exhausted",
        "organization_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "usage_not_included",
        "cyber_policy",
        "bio_policy",
        "misalignment_policy_violation",
        "invalid_prompt",
        "flex_unavailable",
        "server_is_overloaded",
    }

    @classmethod
    def _codex_retries(cls, code: str) -> bool:
        """Mirror of Codex's decision: recognise the code, else retry."""
        return code not in cls.CODEX_TERMINAL_CODES

    def test_the_client_retry_contract_holds_on_both_wire_formats(self) -> None:
        """A failed turn is retried only if its sentence is one the client knows.

        Pi decides with ``isRetryableAssistantError`` in
        ``@earendil-works/pi-ai/utils/retry.js``: it regex-matches the rendered
        ``<code>: <message>`` against a phrase list, and a stop matching nothing
        ends the turn with no retry at all.  That is what a live session hit --
        ``upstream_route_failure`` plus "could not classify the stop" read as
        final, so every mid-answer interruption was a dead turn.

        Both halves are asserted, because each is a different failure:

        * a stop that cuts a turn after the route accepted it must carry a
          phrase the client resends on, or the turn dies with no recovery;
        * a stop the user has to fix, or one the router cannot explain, must
          not carry one, or a refusal no resend can change gets looped.

        Which wire format the client uses is the client's choice, so both are
        covered: a phrase that only reaches one of them leaves the other ending
        turns.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        class ReadError(Exception):
            pass

        class BadRequestError(Exception):
            pass

        # The slice of the client's phrase list this router deliberately words
        # into its transient stops.  Mirrored here so the contract fails loudly
        # if a sentence is reworded into something the client reads as final.
        retry_phrases = re.compile(
            r"ended without|connection lost|terminated|timed? out|timeout"
            r"|server error|rate.?limit|too many requests|you can retry your request",
            re.IGNORECASE,
        )

        def error(class_name, text, status=None, body=None):
            exc = type(class_name, (Exception,), {})(text)
            if status is not None:
                exc.status_code = status
            if body is not None:
                exc.body = body
            return exc

        truncated = error(
            "ReadError",
            "response payload is not completed: <transferencodingerror: 400, "
            "message='not enough data to satisfy transfer length header.'>",
        )
        incomplete = RuntimeError(
            "Responses stream incomplete: stream ended before response.completed"
        )
        incomplete.stream_incomplete = True  # type: ignore[attr-defined]
        restarting = ReadError("connection closed.")
        hooks._mark_exception_as_local_shutdown(restarting)

        transient = {
            "dropped connection": (ReadError("connection closed."), {}),
            "truncated body": (truncated, {}),
            "stream ended short": (incomplete, {}),
            "route reported 5xx": (
                error("InternalServerError", "upstream blew up", 500),
                {},
            ),
            "route rate limited": (
                error("RateLimitError", "too many requests", 429),
                {},
            ),
            "stall watchdog": (
                error("Gateway", "stream idle timeout", 504, {"reason": "stream_idle_timeout"}),
                {},
            ),
            "start watchdog": (
                error("Gateway", "stream start timeout", 504, {"reason": "stream_start_timeout"}),
                {},
            ),
            # A route pool that is entirely in cooldown, an exhausted relay
            # channel, and a parked credential are all stops the next request
            # can serve: the failing route is no longer first.  Their sentences
            # must therefore carry a retry phrase too -- the sanitized wording
            # used to end with "Retry later", which reads as advice but matches
            # no phrase in the client's list, so the turn died there.
            "pool in cooldown": (
                error(
                    "RouterRateLimitError",
                    "no deployments available for selected model, try again in "
                    "45 seconds",
                ),
                {},
            ),
            "relay channel exhausted": (
                error(
                    "BadRequestError",
                    '{"error":{"message":"请稍后重试，暂无可用渠道"}}',
                    400,
                ),
                {},
            ),
            "route credential parked": (
                error(
                    "BadRequestError",
                    "workbuddy upstream client (http 401): invalid token",
                    400,
                ),
                {},
            ),
            # A response body that stops arriving is a transport fault of that
            # route, never a verdict on the request: the router validated
            # nothing before it happened.  These two shapes reached the
            # unclassified sentence, whose "could not classify" wording matches
            # no Pi retry phrase, so a live turn on a long history ended there
            # instead of resending onto a sibling route.
            "body cut mid-chunk": (
                error(
                    "RemoteProtocolError",
                    "peer closed connection without sending complete message "
                    "body (incomplete chunked read)",
                ),
                {},
            ),
            # The same failure with an empty message: the class is the only
            # evidence there is, and reading it as a deterministic refusal is
            # what ended the turn.
            "body read failed, no text": (error("ReadError", ""), {}),
            "chunked body incomplete": (
                error("IncompleteReadError", "8 bytes read on a total of 64"),
                {},
            ),
        }

        # Refusals no resend can fix, split by whether the client's own error
        # vocabulary has a name for them.
        user_must_act_mapped = {
            "context too large": error(
                "BadRequestError",
                "context length exceeded: input is too long",
                400,
            ),
            "tool history rejected": error(
                "BadRequestError", "工具记录不完整，请新建任务", 400
            ),
            # The route's own balance is exhausted: a sibling may serve the same
            # bytes, but the account that pays for *this* one cannot be fixed by
            # resending, so the stop keeps Codex's own quota code and carries no
            # Pi retry phrase.
            "route balance exhausted": error(
                "BadRequestError", "insufficient balance", 402
            ),
            # The route judged the prompt under its own content policy.  The
            # trace named this cause and the chat wire already gave it a code,
            # but this side reported "could not classify the stop" -- a sentence
            # Pi matches no retry phrase in, so a refusal the user can act on
            # ended the turn with no explanation.
            "prompt refused by content policy": error(
                "BadRequestError",
                "Your request was rejected by the safety system: content_policy",
                400,
            ),
            # Azure words the same refusal as "content management policy", which
            # matched no marker here and so arrived as an unclassified stop.
            "prompt filtered by azure policy": error(
                "BadRequestError",
                "The response was filtered due to the Azure OpenAI content "
                "management policy",
                400,
            ),
            # A route that no longer serves the model answers 404 for it.  That
            # is a configuration change, and the reader has to be told which
            # model nothing serves.
            "model no longer served": error(
                "NotFoundError", "model deepseek-v4.1-flash not found", 404
            ),
            # The route refused the body this side built, and so did every
            # sibling: resending rebuilds the identical body.
            "request shape refused": error(
                "BadRequestError",
                "litellm.BadRequestError: OpenAIException - invalid_request_error: "
                "unknown field 'reasoning_effort'",
                400,
            ),
        }
        # No Codex error code means this.  Mapping one anyway would tell the user
        # the wrong thing, so these stay unrecognised and the client's own retry
        # budget bounds them; only Pi is asserted to end the turn here.
        user_must_act_unmapped = {
            "account restricted": error(
                "BadRequestError", "账号存在异常行为，已被限制使用", 400
            ),
        }
        # A stop nothing in this module can name is not the same fact as a
        # refusal the request earned: the router has validated nothing and
        # diagnosed nothing.  Both clients must therefore bound it with their own
        # retry budget rather than read the sentence as final -- a live turn on
        # gpt-6.1-sol died on the unclassified sentence, while Codex retried the
        # identical one, because Codex reads the code and Pi reads the sentence.
        unknown_stops = {
            "unexplainable stop": TypeError(
                "patched_update_kwargs_with_deployment() got an unexpected "
                "keyword argument 'splits_stream_timeout'"
            ),
        }

        responses_request = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }
        chat_request = {
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
        }

        def rendered(exception, *, wire, after_visible_output):
            if wire == "responses":
                event = streaming_module._synthesized_failed_response_event(
                    responses_request,
                    exception,
                    after_visible_output=after_visible_output,
                )
                payload = (
                    event
                    if isinstance(event, dict)
                    else json.loads(event.data or "{}")
                )
                err = payload["response"]["error"]
            else:
                err = streaming_module._synthesized_native_stream_error_chunk(
                    chat_request,
                    exception,
                )["error"]
            return f"{err['code']}: {err['message']}"

        def code_of(exception, *, wire):
            return rendered(exception, wire=wire, after_visible_output=True).split(
                ":", 1
            )[0]

        for name, (exception, _kwargs) in transient.items():
            for wire in ("responses", "chat"):
                for after_visible in (True, False):
                    with self.subTest(name=name, wire=wire, visible=after_visible):
                        text = rendered(
                            exception,
                            wire=wire,
                            after_visible_output=after_visible,
                        )
                        # Pi: the sentence decides.
                        self.assertTrue(
                            retry_phrases.search(text),
                            "a transient stop would end the turn on "
                            f"{wire} (visible={after_visible}): {text}",
                        )
                        # A stop whose cause this router already classified may
                        # never be described as one it could not: that sentence
                        # matches none of the client's retry phrases, so it ends
                        # the turn instead of resending it.  This is the live
                        # failure -- a route that never produced a first event
                        # died as "could not classify the stop" while the trace
                        # recorded ``stream_start_timeout``.
                        self.assertNotIn(
                            "could not classify the stop",
                            text,
                            f"a classified stop was reported as unclassifiable: {text}",
                        )
                        # Codex: the code decides, and an unrecognised one retries.
                        self.assertTrue(
                            self._codex_retries(code_of(exception, wire=wire)),
                            f"Codex would drop a transient stop on {wire}: {text}",
                        )

        for name, exception in user_must_act_mapped.items():
            for wire in ("responses", "chat"):
                with self.subTest(name=name, wire=wire):
                    text = rendered(
                        exception,
                        wire=wire,
                        after_visible_output=True,
                    )
                    self.assertIsNone(
                        retry_phrases.search(text),
                        f"{name} would be retried pointlessly by Pi on {wire}: {text}",
                    )
                    # Codex inverts the rule: anything it does not recognise is
                    # retried, so a refusal no resend can fix has to carry a code
                    # it maps to a terminal error.
                    self.assertFalse(
                        self._codex_retries(code_of(exception, wire=wire)),
                        f"Codex would loop over {name} on {wire}: {text}",
                    )
                    # A refusal this router classified may never be reported as
                    # one it could not: the branch for an unclassified stop is
                    # for a cause nothing here owns.
                    self.assertNotIn("could not classify the stop", text)

        for name, exception in user_must_act_unmapped.items():
            for wire in ("responses", "chat"):
                with self.subTest(name=name, wire=wire):
                    text = rendered(
                        exception,
                        wire=wire,
                        after_visible_output=True,
                    )
                    self.assertIsNone(
                        retry_phrases.search(text),
                        f"{name} would be retried pointlessly by Pi on {wire}: {text}",
                    )

        for name, exception in unknown_stops.items():
            for wire in ("responses", "chat"):
                with self.subTest(name=name, wire=wire):
                    text = rendered(
                        exception,
                        wire=wire,
                        after_visible_output=True,
                    )
                    # Pi keeps the turn alive, and its own budget ends it if the
                    # cause repeats.
                    self.assertTrue(
                        retry_phrases.search(text),
                        f"{name} would end a live Pi turn on {wire}: {text}",
                    )
                    # The sentence still says the truth about what it knows, and
                    # it borrows no Codex code, so Codex bounds it with its own
                    # budget exactly as before.
                    self.assertIn("could not classify the stop", text)
                    self.assertTrue(self._codex_retries(code_of(exception, wire=wire)))

        # A restart is the other stop a client must resend through, and it is
        # asserted through the message builders: the terminal path for a local
        # teardown closes the turn as completed instead of failing it.
        for text in (
            streaming_module._native_stream_error_message(
                "deepseek-v4.1-flash", restarting, chat_request
            ),
            hooks._sanitized_upstream_route_failure_message(
                "deepseek-v4.1-flash", restarting, responses_request
            ),
        ):
            self.assertTrue(
                retry_phrases.search(text),
                f"a restart would end the turn: {text}",
            )

    async def test_thinking_reaches_the_client_while_the_model_is_still_thinking(self) -> None:
        """A reasoning frame may not wait for the first answer token.

        The start buffer exists so a route that fails before showing anything can
        be replaced without the reader noticing, and it used to end only on
        *answer* output.  Every reasoning frame of a model that thinks before it
        writes was therefore held until the first answer token arrived, so a live
        session saw the whole thinking block appear in one burst after the model
        had finished thinking, while the answer itself streamed normally.

        Asserted at the buffer itself rather than through the hook: the delivery
        wrapper above it drains an in-process generator eagerly, which would mask
        the decision under test.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")

        delivered: list[str] = []
        # Snapshot taken the instant the upstream is asked for its next frame:
        # anything the client does not hold by then was still being buffered.
        delivered_before_next_frame: list[list[str]] = []

        async def upstream_stream():
            frames = [
                {"type": "response.created", "response": {"id": "resp-think"}},
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {
                        "id": "rs_1",
                        "type": "reasoning",
                        "status": "in_progress",
                        "summary": [],
                    },
                },
                {
                    "type": "response.reasoning_summary_part.added",
                    "item_id": "rs_1",
                    "output_index": 0,
                    "summary_index": 0,
                    "part": {"type": "summary_text", "text": ""},
                },
                {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs_1",
                    "output_index": 0,
                    "summary_index": 0,
                    "delta": "weighing the options",
                },
                {"type": "response.output_text.delta", "delta": "the answer"},
                {
                    "type": "response.completed",
                    "response": {"id": "resp-think", "status": "completed", "output": []},
                },
            ]
            for frame in frames:
                yield frame
                delivered_before_next_frame.append(list(delivered))

        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Think first."}],
            "stream": True,
            "reasoning": {"effort": "medium", "summary": "auto"},
            "proxy_server_request": {"path": "/v1/responses"},
            "model_info": {"id": "order1-a", "order": 1},
        }

        async for chunk in streaming_module._yield_start_buffered_stream_with_error_fallback(
            upstream_stream(),
            request_data,
        ):
            delivered.append(str(jsonable_stream_chunk(chunk).get("type")))

        # Index 3 is the snapshot taken after the reasoning delta was produced
        # and before the answer frame was requested.
        self.assertTrue(
            len(delivered_before_next_frame) > 3,
            "the upstream stream never advanced past thinking",
        )
        self.assertIn(
            "response.reasoning_summary_text.delta",
            delivered_before_next_frame[3],
            "the reasoning frame was still held when the model moved on to the "
            f"answer; delivered so far: {delivered_before_next_frame[3]}",
        )
        self.assertIn("response.reasoning_summary_text.delta", delivered)

    async def test_chat_reasoning_delta_releases_the_start_buffer(self) -> None:
        """A chat-completions thinking delta is output the reader can already see.

        A ``fallback`` route answers on the chat shape, so its thinking arrives
        as ``choices[0].delta.reasoning_content`` rather than as a Responses
        summary event.  The start buffer only released those on its twenty-chunk
        ceiling, so the client was handed the first twenty frames of every
        thinking phase in one burst -- the same failure the Responses summary
        path had, one layer lower.
        """

        streaming_module = importlib.import_module("young_router.proxy.streaming")
        delivered: list[str] = []
        # Snapshot taken the instant the upstream is asked for its next frame:
        # anything the client does not hold by then was still being buffered.
        delivered_before_next_frame: list[list[str]] = []

        async def upstream_stream():
            frames = [
                {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
                {"choices": [{"index": 0, "delta": {"reasoning_content": "step one"}}]},
                {"choices": [{"index": 0, "delta": {"reasoning_content": "step two"}}]},
                {"choices": [{"index": 0, "delta": {"content": "the answer"}}]},
                {
                    "id": "chatcmpl-think",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "total_tokens": 2,
                    },
                },
            ]
            for frame in frames:
                yield frame
                delivered_before_next_frame.append(list(delivered))

        request_data = {
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "Think first."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
            "model_info": {"id": "order1-a", "order": 1},
        }

        async for chunk in streaming_module._yield_start_buffered_stream_with_error_fallback(
            upstream_stream(),
            request_data,
        ):
            payload = jsonable_stream_chunk(chunk)
            delivered.append(str(payload.get("type") or ("chat" if "choices" in payload else "")))
            if "choices" in payload:
                delta = payload["choices"][0].get("delta") or {}
                if delta.get("reasoning_content") == "step one":
                    # The thinking must reach the reader while the upstream is
                    # still producing it, not after the answer starts.
                    delivered.append("first-thinking-frame")

        # Index 1 is the snapshot taken after the first thinking frame was
        # produced and before the next one was requested.
        self.assertTrue(
            len(delivered_before_next_frame) > 1,
            "the upstream stream never advanced past the first thinking frame",
        )
        self.assertIn(
            "first-thinking-frame",
            delivered_before_next_frame[1],
            "the thinking frame was still held when the model moved on to the "
            f"next one; delivered so far: {delivered_before_next_frame[1]}",
        )
        self.assertIn("first-thinking-frame", delivered)

    def test_the_reasoning_predicate_reads_every_protocol_shape(self) -> None:
        streaming_module = importlib.import_module("young_router.proxy.streaming")
        cases = {
            "response summary": (
                {
                    "type": "response.reasoning_summary_text.delta",
                    "delta": "weighing",
                },
                True,
            ),
            "chat reasoning_content": (
                {"choices": [{"index": 0, "delta": {"reasoning_content": "weighing"}}]},
                True,
            ),
            "chat reasoning": (
                {"choices": [{"index": 0, "delta": {"reasoning": "weighing"}}]},
                True,
            ),
            "anthropic thinking": (
                {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "weighing"}},
                True,
            ),
            "empty thinking": (
                {"choices": [{"index": 0, "delta": {"reasoning_content": ""}}]},
                False,
            ),
            "answer text": (
                {"choices": [{"index": 0, "delta": {"content": "answer"}}]},
                False,
            ),
            "done frame": (
                {"type": "response.reasoning_summary_text.done", "text": "weighing"},
                False,
            ),
        }
        for name, (chunk, expected) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(
                    expected,
                    streaming_module._stream_chunk_is_public_reasoning_delta(chunk),
                )


class DeliveredTextFastPathTests(unittest.TestCase):
    """The fast path may only ever say yes; a no belongs to the full predicates."""

    SHAPES = [
        ({"choices": [{"delta": {"content": "abc"}}]}, True),
        ({"choices": [{"delta": {"reasoning_content": "think"}}]}, True),
        ({"choices": [{"delta": {"reasoning": "think"}}]}, True),
        ({"choices": [{"delta": {"content": ""}}]}, None),
        ({"choices": [{"delta": {}}]}, None),
        ({"choices": [{"delta": {"role": "assistant"}}]}, None),
        ({"choices": [{"delta": {"content": [{"type": "text", "text": "x"}]}}]}, True),
        ({"choices": [{"delta": {"content": [{"type": "image_url"}]}}]}, True),
        ({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "x"}}, True),
        ({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "x"}}, True),
        ({"type": "response.reasoning_summary_text.delta", "delta": "x"}, True),
        ({"type": "response.output_item.added", "item": {"type": "message"}}, None),
    ]

    def test_the_fast_path_only_answers_yes(self) -> None:
        streaming_module = importlib.import_module("young_router.proxy.streaming")
        for chunk, expected in self.SHAPES:
            fast = streaming_module._stream_chunk_delivered_text_delta(chunk)
            if expected is True:
                self.assertTrue(fast, f"fast path missed {chunk!r}")
            elif fast:
                self.assertTrue(
                    streaming_module._stream_chunk_has_delivered_output(chunk),
                    f"fast path said yes where the predicate disagrees: {chunk!r}",
                )

    def test_the_fast_path_agrees_with_the_predicate_on_the_chat_shape(self) -> None:
        streaming_module = importlib.import_module("young_router.proxy.streaming")
        for chunk, expected in self.SHAPES[:7]:
            if chunk.get("choices") is None:
                continue
            self.assertEqual(
                streaming_module._stream_chunk_has_delivered_output(chunk),
                expected is True,
                f"predicate disagrees on {chunk!r}",
            )


class WebSearchBeforeAnswerOrderingTests(unittest.TestCase):
    """A provider's search must reach the client before the text it produced.

    Measured live 2026-11-01 in one Codex task: ``claude-opus-5-5`` ran four
    ``web_search`` calls and then wrote the answer, but every search rendered
    *below* the paragraph it had produced.  LiteLLM collects the searches into
    ``provider_specific_fields`` and only emits them when the stream ends, while
    the text streams as it arrives -- so arrival order is answer-first.
    """

    def setUp(self) -> None:
        hooks, _proxy = load_hook_module()
        self.flush = hooks._release_completed_web_search_events

    def _iterator(self, calls, pending_tools, pending_response):
        queued: set[str] = set()

        class _Iterator:
            _web_search_calls = calls
            _queued_web_search_call_ids = queued
            _pending_tool_events = pending_tools
            _pending_response_events = pending_response

            def _queue_web_search_events(self, call_id, item):
                # The real queue emits the whole lifecycle for one call.
                self._pending_tool_events.extend(
                    [
                        {
                            "type": "response.output_item.added",
                            "item": {"type": "web_search_call", "id": f"ws_{call_id}"},
                        },
                        {"type": "response.web_search_call.completed"},
                        {
                            "type": "response.output_item.done",
                            "item": {"type": "web_search_call", "id": f"ws_{call_id}"},
                        },
                    ]
                )

        return _Iterator()

    def _event(self, event_type, item=None):
        return {"type": event_type, "item": item} if item else {"type": event_type}

    def test_a_completed_search_moves_ahead_of_the_answer_text(self) -> None:
        calls = {
            "srvtoolu_1": {"id": "ws_srvtoolu_1", "status": "completed"},
        }
        text_events = [self._event("response.output_text.delta")]
        pending_tools: list = []
        pending_response = list(text_events)
        iterator = self._iterator(calls, pending_tools, pending_response)

        self.flush(iterator)

        self.assertEqual(
            [
                "response.output_item.added",
                "response.web_search_call.completed",
                "response.output_item.done",
            ],
            [event["type"] for event in pending_response[:3]],
        )
        # The text that was already waiting now follows the search it came from.
        self.assertEqual("response.output_text.delta", pending_response[-1]["type"])

    def test_a_search_not_yet_completed_stays_where_it_is(self) -> None:
        calls = {"srvtoolu_1": {"id": "ws_srvtoolu_1", "status": "in_progress"}}
        pending_tools: list = []
        pending_response = [self._event("response.output_text.delta")]
        iterator = self._iterator(calls, pending_tools, pending_response)

        self.flush(iterator)

        self.assertEqual(
            ["response.output_text.delta"],
            [event["type"] for event in pending_response],
        )
        self.assertEqual([], pending_tools)

    def test_an_answer_without_a_search_is_untouched(self) -> None:
        pending_tools: list = []
        pending_response = [self._event("response.output_text.delta")]
        iterator = self._iterator({}, pending_tools, pending_response)

        self.flush(iterator)

        self.assertEqual(
            ["response.output_text.delta"],
            [event["type"] for event in pending_response],
        )


class WebSearchAfterReasoningOrderingTests(unittest.TestCase):
    """A search belongs after the thinking that decided to run it.

    The provider writes its reasoning block first (``output_index`` 0), then the
    search (1), then the answer (2).  Releasing a completed search must keep
    that order, or a client that renders by ``output_index`` puts the thinking
    below the answer -- which is what happened to a ``claude-opus-5-5`` thread
    whose summary landed under the paragraph it had reasoned about.
    """

    def setUp(self) -> None:
        hooks, _proxy = load_hook_module()
        self.release = hooks._release_completed_web_search_events

    def _iterator(self, calls, pending_tools, pending_response):
        queued: set[str] = set()

        class _Iterator:
            _web_search_calls = calls
            _queued_web_search_call_ids = queued
            _pending_tool_events = pending_tools
            _pending_response_events = pending_response

            def _queue_web_search_events(self, call_id, item):
                self._pending_tool_events.extend(
                    [
                        {
                            "type": "response.output_item.added",
                            "output_index": 1,
                            "item": {"type": "web_search_call", "id": f"ws_{call_id}"},
                        },
                        {
                            "type": "response.web_search_call.completed",
                            "output_index": 1,
                        },
                        {
                            "type": "response.output_item.done",
                            "output_index": 1,
                            "item": {"type": "web_search_call", "id": f"ws_{call_id}"},
                        },
                    ]
                )

        return _Iterator()

    def test_a_search_lands_after_the_reasoning_that_asked_for_it(self) -> None:
        calls = {"t1": {"id": "ws_t1", "status": "completed"}}
        reasoning_frames = [
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"type": "reasoning", "id": "rs_1"},
            },
            {"type": "response.reasoning_summary_part.added", "output_index": 0},
            {"type": "response.reasoning_summary_text.done", "output_index": 0},
            {"type": "response.reasoning_summary_part.done", "output_index": 0},
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {"type": "reasoning", "id": "rs_1"},
            },
            {"type": "response.content_part.added", "output_index": 2},
        ]
        iterator = self._iterator(calls, [], list(reasoning_frames))

        self.release(iterator)

        emitted = [
            (event.get("output_index"), event["type"])
            for event in iterator._pending_response_events
        ]
        self.assertEqual(
            [
                (0, "response.output_item.added"),
                (0, "response.reasoning_summary_part.added"),
                (0, "response.reasoning_summary_text.done"),
                (0, "response.reasoning_summary_part.done"),
                (0, "response.output_item.done"),
                (1, "response.output_item.added"),
                (1, "response.web_search_call.completed"),
                (1, "response.output_item.done"),
                (2, "response.content_part.added"),
            ],
            emitted,
        )

    def test_a_search_still_lands_ahead_of_an_answer_that_has_no_reasoning(
        self,
    ) -> None:
        calls = {"t1": {"id": "ws_t1", "status": "completed"}}
        answer_frames = [
            {"type": "response.content_part.added", "output_index": 1},
            {"type": "response.output_text.delta", "output_index": 1},
        ]
        iterator = self._iterator(calls, [], list(answer_frames))

        self.release(iterator)

        self.assertEqual(
            [
                "response.output_item.added",
                "response.web_search_call.completed",
                "response.output_item.done",
                "response.content_part.added",
                "response.output_text.delta",
            ],
            [event["type"] for event in iterator._pending_response_events],
        )


class StreamWithoutTerminalEventTests(HookTestCase):
    """A body that ends after output and before its terminal event.

    A Responses reader has no end-of-body signal: it ends a turn at
    ``response.completed``/``incomplete``/``failed``.  Observed live 2026-11-03,
    a deepseek route answered for seventeen minutes, ended the stream with no
    terminal event, and the reader sat there until a person pressed stop -- its
    own error was "OpenAI Responses stream ended before a terminal response
    event".  The wire boundary owes that reader a stop it can retry.
    """

    async def test_a_stream_that_ends_without_a_terminal_event_is_closed(self) -> None:
        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                raise AssertionError("no sibling may be tried after output")

        proxy_server.llm_router = FakeRouter()

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-partial"}}
            yield {"type": "response.output_text.delta", "delta": "半句"}
            # The route ends the body here, with no response.completed.

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "继续"}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        # The router opens every Responses turn itself, so the frame the
        # upstream also sent is not the first one the client sees.
        self.assertEqual(
            [chunk.get("type") for chunk in chunks],
            [
                "response.created",
                "response.in_progress",
                "response.output_text.delta",
                "response.failed",
            ],
        )
        response = chunks[-1]["response"]
        self.assertEqual(response["status"], "failed")
        # A stop that cut a turn the route had accepted must be one the client
        # retries by itself: the code is the transient one, and the sentence
        # tells the reader to send the message again.
        self.assertEqual(response["error"]["code"], "upstream_stream_interrupted")
        self.assertIn("again", response["error"]["message"])


class StreamNoProgressWatchdogTests(HookTestCase):
    """A turn whose chain stalls while the heartbeat holds the body open.

    Observed live 2026-11-03: a Codex turn's chain recorded its route as
    successful and then delivered nothing for seventeen minutes; the heartbeat
    kept the SSE body alive, so nothing at the wire expired, and the reader sat
    on "waiting for the model" until a person pressed stop.
    """

    def test_default_no_progress_budget_is_two_minutes(self) -> None:
        from young_router.proxy import routing

        with mock.patch.dict("os.environ", {"YOUNG_ROUTER_STREAM_NO_PROGRESS_SECONDS": ""}):
            self.assertEqual(120.0, routing._stream_no_progress_seconds_for_request({}))

    async def test_heavy_replay_turn_is_not_cut_by_the_ordinary_no_progress_cap(self) -> None:
        hooks, _proxy_server = load_hook_module()
        from young_router.proxy import routing, streaming_recovery
        from unittest import mock

        self.set_env(hooks._STALL_TIMEOUT_SECONDS_ENV, "0.4")
        self.set_env(hooks._STREAM_START_TIMEOUT_SECONDS_ENV, "0.4")
        self.set_env(hooks._REQUEST_TIMEOUT_SECONDS_ENV, "0")
        self.set_env(hooks._HEAVY_REPLAY_STREAM_START_TIMEOUT_SECONDS_ENV, "0.8")
        self.set_env(hooks._HEAVY_REPLAY_STREAM_START_THRESHOLD_BYTES_ENV, "1024")
        self.set_env(hooks._STREAM_NO_PROGRESS_SECONDS_ENV, "")

        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "x" * 4096}],
            "stream": True,
            "litellm_metadata": {"stream_keepalive_interval_seconds": 0.02},
        }

        async def slow_but_heavy():
            # Both the first-event wait and the post-first-frame gap exceed the
            # ordinary cap while staying inside the heavy-replay budget.
            await asyncio.sleep(0.12)
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning_content": "thinking"},
                        "finish_reason": None,
                    }
                ]
            }
            await asyncio.sleep(0.12)
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "done"},
                        "finish_reason": "stop",
                    }
                ]
            }

        with mock.patch.object(routing, "_STREAM_NO_PROGRESS_DEFAULT_SECONDS", 0.05):
            observed = [
                chunk
                async for chunk in streaming_recovery._yield_downstream_keepalive_stream(
                    slow_but_heavy(),
                    request_data,
                )
            ]
        answers = [
            chunk
            for chunk in observed
            if isinstance(chunk, dict)
            and chunk.get("choices")
            and chunk["choices"][0].get("delta", {}).get("content") == "done"
        ]
        self.assertEqual(1, len(answers))

    async def test_network_recovery_survives_both_watchdogs_inside_a_wrapped_stream(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "model": "probe", "input": "test", "stream": True,
            "stream_idle_timeout_seconds": 0.025,
            "litellm_metadata": {"stream_keepalive_interval_seconds": 0.01, "stream_no_progress_seconds": 0.025},
        }
        online = asyncio.Event()

        async def wrapped_recovery():
            yield hooks._route_recovery_sse_keepalive(0, request_data=request, phase="network")
            await online.wait()
            yield {"type": "response.completed", "response": {
                "id": "resp-probe", "status": "completed", "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "online"}]}],
            }}

        phases, terminals = [], []
        async with asyncio.timeout(2):
            async for frame in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None, wrapped_recovery(), request,
            ):
                if frame.get("type") == "response.metadata":
                    phases.append(frame["metadata"]["phase"])
                    if phases.count("keepalive") == 5:
                        online.set()
                if frame.get("type") in ("response.completed", "response.failed"):
                    terminals.append(frame["type"])
        self.assertIn("network", phases)
        self.assertTrue(online.is_set())
        self.assertEqual(["response.completed"], terminals)

    async def test_silence_that_outlasts_the_budget_ends_the_turn(self) -> None:
        hooks, _proxy_server = load_hook_module()
        from young_router.proxy import streaming_recovery

        emitted = []

        async def stalled_delivery():
            yield {"type": "response.created", "response": {"id": "resp-stalled"}}
            emitted.append("opened")
            await asyncio.sleep(3600)

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "继续"}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
            "litellm_metadata": {
                "stream_keepalive_interval_seconds": 0.01,
                "stream_no_progress_seconds": 0.05,
            },
        }

        observed = []
        with self.assertRaises(Exception) as raised:
            async for chunk in streaming_recovery._yield_downstream_keepalive_stream(
                stalled_delivery(),
                request_data,
            ):
                observed.append(chunk)

        self.assertTrue(emitted)
        self.assertTrue(hooks._is_local_stream_timeout_error(raised.exception))
        self.assertTrue(
            any(
                streaming_recovery._is_stream_keepalive_chunk(chunk)
                for chunk in observed
            ),
            observed,
        )

    async def test_visible_frames_reset_the_budget(self) -> None:
        hooks, _proxy_server = load_hook_module()
        from unittest import mock
        from young_router.proxy import streaming_recovery

        clock = [0.0]

        class FakeTime:
            @staticmethod
            def monotonic() -> float:
                return clock[0]

        async def slow_but_alive():
            for index in range(4):
                await asyncio.sleep(0.03)
                # The clock advances only as frames are produced. Real time
                # between frames must not be able to spend the budget, or a
                # loaded host fails this as an idle timeout. Four advances
                # still exceed the budget when the frames do not reset it.
                clock[0] += 0.04
                yield {
                    "type": "response.reasoning_summary_text.delta",
                    "delta": "thinking %d" % index,
                }

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "继续"}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
            "litellm_metadata": {
                "stream_keepalive_interval_seconds": 0.01,
                "stream_no_progress_seconds": 0.05,
            },
        }

        with mock.patch.object(streaming_recovery, "time", FakeTime):
            observed = [
                chunk
                async for chunk in streaming_recovery._yield_downstream_keepalive_stream(
                    slow_but_alive(),
                    request_data,
                )
            ]

        deltas = [
            chunk
            for chunk in observed
            if chunk.get("type") == "response.reasoning_summary_text.delta"
        ]
        self.assertEqual(4, len(deltas))

    async def test_the_stalled_turn_reaches_the_reader_as_a_retryable_stop(self) -> None:
        """End to end: the watchdog's stop is delivered, not swallowed."""

        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                raise AssertionError("no sibling may be tried: nothing is owed")

        proxy_server.llm_router = FakeRouter()

        async def stalled_stream():
            yield {"type": "response.created", "response": {"id": "resp-stalled"}}
            await asyncio.sleep(3600)

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "继续"}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
            "litellm_metadata": {
                "stream_keepalive_interval_seconds": 0.01,
                "stream_no_progress_seconds": 0.05,
            },
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=stalled_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual("response.failed", chunks[-1].get("type"), chunks)
        response = chunks[-1]["response"]
        self.assertEqual("failed", response["status"])
        self.assertEqual("upstream_stream_idle_timeout", response["error"]["code"])


if __name__ == "__main__":
    unittest.main()


class TerminalFailureHandoffTests(HookTestCase):
    async def test_the_terminal_verdict_is_found_by_the_logging_copy(self) -> None:
        """A failure has to reach the callback that decides it was a success.

        Live 2026-11-19 09:18: the turn ended in a ``response.failed`` this
        proxy built for route ``a4603dc0``, and 0.4 s later the same request id
        logged ``deployment_success`` and cleared the cooldown just set -- so
        the client's retry went back to the route that cut the turn.  The flag
        on the streaming request copy never reached the callback, which is
        handed a different dict; the verdict has to travel under the turn's
        request identifiers.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = importlib.import_module("young_router.proxy.streaming")
        hooks._TERMINAL_FAILURE_REQUESTS.clear()
        self.addCleanup(hooks._TERMINAL_FAILURE_REQUESTS.clear)

        exception = RuntimeError("upstream ended the turn without a terminal event")
        exception.status_code = 502
        request_data = {
            "model": "gpt-6.2-astra",
            "input": [{"role": "user", "content": "hi"}],
            "stream": True,
            "litellm_params": {"litellm_call_id": "call-terminal-1"},
        }
        streaming_module._synthesized_failed_response_event(
            request_data, exception, after_visible_output=True
        )

        logging_copy = {
            "model": "gpt-6.2-astra",
            "litellm_params": {"litellm_call_id": "call-terminal-1", "model": "openai/gpt"},
        }
        self.assertIs(
            exception, hooks._take_terminal_failure_for_request(logging_copy)
        )


class CodexDesktopMessagePhaseTests(HookTestCase):
    @staticmethod
    def _stream(item, call, release, *, interleaved=False):
        async def upstream():
            response = {"id": "resp-phase", "object": "response", "output": []}
            yield {"type": "response.created", "response": {**response, "status": "in_progress"}}
            yield {
                "type": "response.output_item.added", "output_index": 0,
                "item": {**item, "content": [], "status": "in_progress"},
            }
            text = item["content"][0]["text"]
            for delta in (text[:12], text[12:]):
                yield {
                    "type": "response.output_text.delta", "output_index": 0,
                    "item_id": item["id"], "content_index": 0, "delta": delta,
                }
                await release.wait()
            if call is not None:
                open_call = {
                    "type": "response.output_item.added", "output_index": 1,
                    "item": {**call, "arguments": "", "status": "in_progress"},
                }
                if interleaved:
                    yield open_call
            yield {"type": "response.output_item.done", "output_index": 0, "item": item}
            output = [item]
            if call is not None:
                if not interleaved:
                    yield open_call
                yield {"type": "response.output_item.done", "output_index": 1, "item": call}
                output.append(call)
            yield {
                "type": "response.completed",
                "response": {**response, "output": output, "status": "completed"},
            }

        return upstream()

    async def test_progress_starts_streaming_before_the_tool_and_closes_as_commentary(self):
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        unlabelled = {
            "type": "message", "id": "msg-progress", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "Checking the sample status."}],
        }
        call = {
            "type": "function_call", "id": "fc-check", "call_id": "call-check", "name": "check",
            "arguments": "{}", "status": "completed",
        }
        request = {
            "model": "fixture", "stream": True,
            "input": [{"role": "user", "content": "Check the sample status."}],
            "proxy_server_request": {"path": "/v1/responses", "headers": {"Originator": "Codex Desktop"}},
            "tools": [{"type": "function", "name": "check"}],
        }
        # An upstream can label the note as the answer before the call that
        # follows it (hanbao's native deepseek Responses stream did). Codex
        # Desktop folds each labelled note as a finished answer, which leaves a
        # blank band between notes, so it closes as commentary either way.
        for labelled in ({}, {"phase": "final_answer"}):
            release_tool = asyncio.Event()
            progress = {**unlabelled, **labelled}
            stream = hook.async_post_call_streaming_iterator_hook(None, self._stream(progress, call, release_tool), request)
            try:
                frames = []
                while not frames or frames[-1]["type"] != "response.output_text.delta":
                    frames.append(jsonable_stream_chunk(await asyncio.wait_for(anext(stream), timeout=2)))
                started = next(f for f in frames if f["type"] == "response.output_item.added")
                self.assertEqual("commentary", started["item"]["phase"])
                self.assertEqual(progress["id"], frames[-1]["item_id"])
                release_tool.set()
                frames.extend([jsonable_stream_chunk(frame) async for frame in stream])
            finally:
                await stream.aclose()

            self.assertEqual(progress["content"][0]["text"], "".join(
                f["delta"] for f in frames if f["type"] == "response.output_text.delta"
            ))
            commentary = {**unlabelled, "phase": "commentary"}
            closes = [f["item"] for f in frames if f["type"] == "response.output_item.done"]
            self.assertEqual([commentary, call], closes)
            self.assertEqual("response.completed", frames[-1]["type"])
            self.assertEqual(closes, frames[-1]["response"]["output"])
            if not labelled:
                # The history the answer below continues from.
                turn = closes

        # Some providers open the call before closing the preceding text.
        # The phase follows the output indexes; frame order still follows SSE.
        release_tool = asyncio.Event()
        release_tool.set()
        interleaved = [jsonable_stream_chunk(frame) async for frame in hook.async_post_call_streaming_iterator_hook(
            None, self._stream(unlabelled, call, release_tool, interleaved=True), request.copy(),
        )]
        self.assertEqual([
            ("response.output_item.added", unlabelled["id"], "commentary"),
            ("response.output_item.added", call["id"], None),
            ("response.output_item.done", unlabelled["id"], "commentary"),
            ("response.output_item.done", call["id"], None),
        ], [(f["type"], f["item"]["id"], f["item"].get("phase")) for f in interleaved if "item" in f])
        self.assertEqual([{**unlabelled, "phase": "commentary"}, call], interleaved[-1]["response"]["output"])

        # A new sample in the same turn returns its final answer after the call.
        # Its deltas keep the activity open: the opening frame is commentary
        # for every phase, because a label cannot tell a note before a call
        # from the answer. The completed item retains the upstream phase
        # (including an absent phase).
        reply_request = {**request, "input": [
            *request["input"], *turn,
            {"type": "function_call_output", "call_id": call["call_id"], "output": "Ready."},
        ]}
        for phase in ({}, {"phase": "final_answer"}):
            answer = {**unlabelled, "id": "msg-answer", "content": [{"type": "output_text", "text": "The sample is ready."}], **phase}
            reply = [jsonable_stream_chunk(frame) async for frame in hook.async_post_call_streaming_iterator_hook(
                None, self._stream(answer, None, release_tool), reply_request.copy(),
            )]
            opened = next(f["item"] for f in reply if f["type"] == "response.output_item.added")
            self.assertEqual("commentary", opened["phase"])
            self.assertEqual(answer, next(f["item"] for f in reply if f["type"] == "response.output_item.done"))
            self.assertEqual([answer], reply[-1]["response"]["output"])

        generic = {**request, "proxy_server_request": {"path": "/v1/responses"}}
        generic_frames = [jsonable_stream_chunk(frame) async for frame in hook.async_post_call_streaming_iterator_hook(
            None, self._stream(unlabelled, call, release_tool), generic,
        )]
        self.assertNotIn("phase", next(f["item"] for f in generic_frames if f["type"] == "response.output_item.added"))
        self.assertEqual([unlabelled, call], generic_frames[-1]["response"]["output"])


class CodexRepeatedToolLoopResponseBoundaryTests(HookTestCase):
    def setUp(self) -> None:
        hooks, _ = load_hook_module()
        self.hook = hooks.YoungRouterHook()

    def _request(self, *next_items: dict) -> dict:
        history = [{"role": "user", "content": "List the changed files."}]
        for i in range(3):
            call_id = f"call-check-{i}"
            history.extend((
                {"type": "function_call", "name": "exec_command", "call_id": call_id,
                 "status": "completed", "arguments": '{"cmd":"git diff --check"}'},
                {"type": "function_call_output", "call_id": call_id,
                 "output": f"Wall time: 0.0{i + 1}s\nProcess exited with code 0\nFinal output:\n"},
            ))
        return {
            "model": "default-chat",
            "input": [*history, *next_items],
            "tools": [{"type": "function", "name": "exec_command"}, {"type": "custom", "name": "exec"}],
            "client_metadata": {"x-codex-turn-metadata": '{"request_kind":"turn"}'},
            "stream": True,
            "tool_choice": "auto",
            "call_type": "aresponses",
            "proxy_server_request": {"path": "/v1/responses"},
        }

    async def _deliver(self, request: dict, events: list[dict], snapshot: dict) -> list[dict]:
        async def upstream():
            yield {
                "type": "response.created",
                "response": {"id": snapshot["id"], "object": "response", "status": "in_progress", "output": []},
            }
            for event in events:
                yield event
            yield {"type": f"response.{snapshot['status']}", "response": snapshot}

        return [
            jsonable_stream_chunk(chunk)
            async for chunk in self.hook.async_post_call_streaming_iterator_hook(None, upstream(), request)
        ]

    async def test_streamed_exec_and_its_followup_answer_reach_codex(self) -> None:
        usage = {"input_tokens": 71, "output_tokens": 9, "total_tokens": 80}
        args = ('{"cmd":"git diff', ' --name-only"}')
        call = {
            "type": "function_call", "id": "fc-list", "call_id": "call-list", "name": "exec_command",
            "arguments": "".join(args), "status": "completed",
        }
        pos = {"item_id": call["id"], "output_index": 0}
        tool_events = [
            {"type": "response.output_item.added", "output_index": 0,
             "item": {**call, "arguments": "", "status": "in_progress"}},
            *({"type": "response.function_call_arguments.delta", **pos, "delta": part} for part in args),
            {"type": "response.function_call_arguments.done", **pos, "arguments": call["arguments"]},
            {"type": "response.output_item.done", "output_index": 0, "item": call},
        ]
        chunks = await self._deliver(self._request(), tool_events, {
            "id": "resp-list", "status": "completed", "output": [call], "usage": usage,
        })
        self.assertEqual(tool_events, chunks[2:-1])  # after created/in_progress
        self.assertEqual("response.completed", chunks[-1]["type"])
        step = chunks[-1]["response"]
        self.assertEqual([call], step["output"])
        self.assertFalse(step.get("end_turn"))
        self.assertEqual(usage, {key: step["usage"][key] for key in usage})

        # Codex replies to the delivered call_id in the next sample of this same task.
        request = self._request(*step["output"], {
            "type": "function_call_output", "call_id": step["output"][0]["call_id"], "output": "draft.txt\n",
        })
        text = "Only draft.txt changed."
        answer = {
            "id": "msg-result", "type": "message", "role": "assistant", "status": "completed",
            "phase": "final_answer", "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
        pos = {"item_id": answer["id"], "output_index": 0, "content_index": 0}
        answer_events = [
            {"type": "response.output_item.added", "output_index": 0,
             "item": {**answer, "content": [], "status": "in_progress"}},
            {"type": "response.output_text.delta", **pos, "delta": text},
            {"type": "response.output_text.done", **pos, "text": text},
            {"type": "response.output_item.done", "output_index": 0, "item": answer},
        ]
        chunks = await self._deliver(request, answer_events, {
            "id": "resp-answer", "status": "completed", "end_turn": True, "output": [answer],
        })
        self.assertEqual(answer_events, chunks[2:-1])
        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertIs(True, chunks[-1]["response"]["end_turn"])
        self.assertEqual([answer], chunks[-1]["response"]["output"])

    async def test_custom_tool_snapshot_max_messages_and_failure_preserve_boundary(self) -> None:
        call = {
            "id": "ct-status", "call_id": "call-status", "type": "custom_tool_call", "name": "exec",
            "input": 'text(await tools.exec_command({cmd:"git status --short"}));', "status": "completed",
        }
        progress = {
            "id": "msg-check", "type": "message", "role": "assistant", "status": "completed",
            "phase": "commentary", "content": [{"type": "output_text", "text": "Checking file names."}],
        }
        usage = {"input_tokens": 63, "output_tokens": 12, "total_tokens": 75}
        for status in ("completed", "incomplete"):
            with self.subTest(status=status):
                snapshot = {"id": "resp-status", "status": status, "output": [progress, call], "usage": usage}
                if status == "incomplete":
                    snapshot["incomplete_details"] = {"reason": "max_messages"}
                chunks = await self._deliver(self._request(), [
                    {"type": "response.output_item.done", "output_index": 0, "item": progress},
                ], snapshot)
                self.assertEqual(
                    ["response.output_item.done", "response.output_item.added", "response.output_item.done",
                     "response.completed"], [chunk["type"] for chunk in chunks[2:]],
                )
                self.assertEqual((1, 1), (chunks[-3]["output_index"], chunks[-2]["output_index"]))
                self.assertEqual({**call, "status": "in_progress"}, chunks[-3]["item"])
                self.assertEqual(call, chunks[-2]["item"])
                step = chunks[-1]["response"]
                self.assertEqual([progress, call], step["output"])
                self.assertEqual(usage, {key: step["usage"][key] for key in usage})
                if status == "incomplete":
                    self.assertIs(False, step["end_turn"])

        # A named upstream failure remains a failure even after the same replay
        # has proved a tool loop; the boundary must not turn it into a final answer.
        opening = {
            "type": "response.output_item.added", "output_index": 0,
            "item": {"type": "custom_tool_call", "name": "exec", "id": "ct-partial", "call_id": "call-partial",
                     "input": "", "status": "in_progress"},
        }
        delta = {"type": "response.custom_tool_call_input.delta", "item_id": "ct-partial",
                 "output_index": 0, "delta": "text(await "}
        error = {"code": "insufficient_quota", "message": "This account has no remaining quota."}
        chunks = await self._deliver(self._request(), [opening, delta], {
            "id": "resp-refused", "status": "failed", "output": [], "error": error,
        })
        self.assertEqual([opening, delta], chunks[2:-1])
        self.assertEqual("response.failed", chunks[-1]["type"])
        self.assertEqual(error, chunks[-1]["response"]["error"])

    async def test_an_answer_reusing_a_padding_message_index_is_still_delivered(self) -> None:
        """An upstream bridge can put the real answer at a padding item's index.

        Live 2026-12-14 (tken, ``gpt-6.3-astra``): a leading empty assistant
        message at ``output_index: 0`` whose only delta is a single space, a
        second ``response.created``, and then the real answer as
        ``output_index: 0`` again.  Removing the padding item by index deleted
        the answer's item frames with it, so the client received only
        ``response.completed`` and recorded a finished turn with no message --
        "the thread stopped for no reason".
        """

        padding_id = "msg-padding"
        answer_id = "msg_answer"
        events = [
            {"type": "response.in_progress", "response": {"id": "resp-first", "status": "in_progress"}},
            {"type": "response.output_item.added", "output_index": 0,
             "item": {"type": "message", "id": padding_id, "status": "in_progress",
                      "role": "assistant", "content": []}},
            {"type": "response.content_part.added", "output_index": 0, "content_index": 0,
             "item_id": padding_id, "part": {"type": "output_text", "text": ""}},
            {"type": "response.output_text.delta", "output_index": 0, "content_index": 0,
             "item_id": padding_id, "delta": " "},
            {"type": "response.created", "response": {"id": "resp-second", "status": "in_progress"}},
            {"type": "response.output_item.added", "output_index": 0,
             "item": {"type": "message", "id": answer_id, "status": "in_progress",
                      "role": "assistant", "phase": "final_answer", "content": []}},
            {"type": "response.content_part.added", "output_index": 0, "content_index": 0,
             "item_id": answer_id, "part": {"type": "output_text", "text": ""}},
            {"type": "response.output_text.delta", "output_index": 0, "content_index": 0,
             "item_id": answer_id, "delta": "DONE"},
            {"type": "response.output_text.done", "output_index": 0, "content_index": 0,
             "item_id": answer_id, "text": "DONE"},
            {"type": "response.content_part.done", "output_index": 0, "content_index": 0,
             "item_id": answer_id, "part": {"type": "output_text", "text": "DONE"}},
            {"type": "response.output_item.done", "output_index": 0,
             "item": {"type": "message", "id": answer_id, "status": "completed",
                      "role": "assistant", "phase": "final_answer",
                      "content": [{"type": "output_text", "text": "DONE"}]}},
        ]
        answer = events[-1]["item"]
        chunks = await self._deliver(self._request(), events, {
            "id": "resp-second", "status": "completed", "output": [answer],
            "usage": {"input_tokens": 13, "output_tokens": 5, "total_tokens": 18},
        })
        delivered = [
            (chunk.get("type"), (chunk.get("item") or {}).get("id") or chunk.get("item_id"))
            for chunk in chunks
        ]
        self.assertIn(("response.output_item.added", answer_id), delivered)
        self.assertIn(("response.output_text.delta", answer_id), delivered)
        self.assertIn(("response.output_item.done", answer_id), delivered)
        self.assertNotIn(("response.output_item.added", padding_id), delivered)
        self.assertNotIn(("response.output_text.delta", padding_id), delivered)
        self.assertEqual("response.completed", chunks[-1]["type"])

    async def test_a_tool_call_reusing_a_padding_message_index_keeps_its_item_frames(self) -> None:
        """The item after a padding message is not always a message.

        Live 2026-12-14 (tken, a Codex thread whose ``exec`` is a custom tool
        inside the ``functions`` namespace): a padding message at
        ``output_index: 0``, then the ``function_call`` for ``exec`` at the same
        index.  The empty-message filter dropped every frame at the removed
        index that names no *message*, so the call's ``output_item.added`` and
        ``output_item.done`` went with the padding and the client received
        argument deltas and ``response.completed`` with no item at all -- a
        finished turn with nothing in it.
        """

        padding_id = "msg-padding"
        call_item_id = "fc_exec"
        call_id = "call_exec"
        events = [
            {"type": "response.output_item.added", "output_index": 0,
             "item": {"type": "message", "id": padding_id, "status": "in_progress",
                      "role": "assistant", "content": []}},
            {"type": "response.content_part.added", "output_index": 0, "content_index": 0,
             "item_id": padding_id, "part": {"type": "output_text", "text": ""}},
            {"type": "response.output_text.delta", "output_index": 0, "content_index": 0,
             "item_id": padding_id, "delta": " "},
            {"type": "response.output_item.added", "output_index": 0,
             "item": {"type": "function_call", "id": call_item_id, "call_id": call_id,
                      "name": "exec", "status": "in_progress", "arguments": ""}},
            {"type": "response.function_call_arguments.delta", "output_index": 0,
             "item_id": call_item_id, "delta": '{"cmd":"ls"}'},
            {"type": "response.function_call_arguments.done", "output_index": 0,
             "item_id": call_item_id, "arguments": '{"cmd":"ls"}'},
            {"type": "response.output_item.done", "output_index": 0,
             "item": {"type": "function_call", "id": call_item_id, "call_id": call_id,
                      "name": "exec", "status": "completed", "arguments": '{"cmd":"ls"}'}},
        ]
        call = events[-1]["item"]
        chunks = await self._deliver(self._request(), events, {
            "id": "resp-call", "status": "completed", "output": [call],
            "usage": {"input_tokens": 13, "output_tokens": 5, "total_tokens": 18},
        })
        # The bridge gives the call its own item id, so the frames are read by
        # what they carry: an item of this call, opened and closed.
        item_frames = [
            (chunk.get("type"), (chunk.get("item") or {}).get("type"), (chunk.get("item") or {}).get("name"))
            for chunk in chunks
            if chunk.get("type") in {"response.output_item.added", "response.output_item.done"}
        ]
        self.assertIn(("response.output_item.added", "custom_tool_call", "exec"), item_frames)
        self.assertIn(("response.output_item.done", "custom_tool_call", "exec"), item_frames)
        padding_ids = {
            (chunk.get("item") or {}).get("id") or chunk.get("item_id")
            for chunk in chunks
        }
        self.assertNotIn(padding_id, padding_ids)
        self.assertEqual("response.completed", chunks[-1]["type"])
