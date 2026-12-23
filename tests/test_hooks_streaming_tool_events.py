from __future__ import annotations

from hook_test_utils import *


class HookStreamingToolEventTests(HookTestCase):
    def test_chat_bridge_does_not_start_message_for_role_only_chunk(self) -> None:
        hooks, _ = load_hook_module()
        responses_module = types.ModuleType("litellm.responses")
        bridge_module = types.ModuleType("litellm.responses.litellm_completion_transformation")
        streaming_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        )

        class LiteLLMCompletionStreamingIterator:
            def _ensure_output_item_for_chunk(self, chunk):
                self.called = getattr(self, "called", 0) + 1
                self.sent_output_item_added_event = True

        streaming_module.LiteLLMCompletionStreamingIterator = LiteLLMCompletionStreamingIterator
        sys.modules["litellm.responses"] = responses_module
        sys.modules["litellm.responses.litellm_completion_transformation"] = bridge_module
        sys.modules[
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        ] = streaming_module

        hooks._install_responses_completion_stream_patch()
        iterator = LiteLLMCompletionStreamingIterator()

        iterator._ensure_output_item_for_chunk(
            {"choices": [{"delta": {"role": "assistant"}}]}
        )
        self.assertEqual(getattr(iterator, "called", 0), 0)
        self.assertFalse(getattr(iterator, "sent_output_item_added_event", False))

        iterator._ensure_output_item_for_chunk(
            {"choices": [{"delta": {"tool_calls": [{"id": "call_1"}]}}]}
        )
        self.assertEqual(iterator.called, 1)
        self.assertTrue(iterator.sent_output_item_added_event)

    def test_responses_completion_stream_patch_adds_completed_response(self) -> None:
        hooks, _ = load_hook_module()
        responses_module = types.ModuleType("litellm.responses")
        bridge_module = types.ModuleType("litellm.responses.litellm_completion_transformation")
        streaming_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        )

        class LiteLLMCompletionStreamingIterator:
            def __init__(self, value):
                self.value = value

        streaming_module.LiteLLMCompletionStreamingIterator = LiteLLMCompletionStreamingIterator
        sys.modules["litellm.responses"] = responses_module
        sys.modules["litellm.responses.litellm_completion_transformation"] = bridge_module
        sys.modules[
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        ] = streaming_module

        hooks._install_responses_completion_stream_patch()
        iterator = LiteLLMCompletionStreamingIterator("stream")

        self.assertEqual(iterator.value, "stream")
        self.assertIsNone(iterator.completed_response)
        self.assertTrue(
            getattr(
                LiteLLMCompletionStreamingIterator.__init__,
                hooks._RESPONSES_COMPLETION_STREAM_PATCH_ATTR,
            )
        )

    def test_responses_completion_stream_patch_covers_the_renamed_terminal_emitter(self) -> None:
        """The completed-event patch must follow the emitter's current name.

        LiteLLM renamed ``_emit_response_completed_event`` to
        ``_emit_terminal_response_event`` in the release this bundle stages.
        The managed WebSocket transport
        bypasses the SSE pipeline that normalizes ``response.completed``, so a
        patch guarding only the old name left that transport without the
        client's usage shape and with the empty assistant message the SSE path
        strips.
        """

        hooks, _ = load_hook_module()
        responses_module = types.ModuleType("litellm.responses")
        bridge_module = types.ModuleType("litellm.responses.litellm_completion_transformation")
        streaming_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        )

        class LiteLLMCompletionStreamingIterator:
            def _emit_terminal_response_event(self, litellm_model_response):
                return {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_renamed_emitter",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call_1",
                                "name": "shell",
                                "arguments": "{}",
                            },
                            {"type": "message", "role": "assistant", "content": []},
                        ],
                        "usage": {
                            "input_tokens": 10,
                            "output_tokens": 2,
                            "total_tokens": 12,
                        },
                    },
                }

        streaming_module.LiteLLMCompletionStreamingIterator = LiteLLMCompletionStreamingIterator
        sys.modules["litellm.responses"] = responses_module
        sys.modules["litellm.responses.litellm_completion_transformation"] = bridge_module
        sys.modules[
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        ] = streaming_module

        hooks._install_responses_completion_stream_patch()
        self.assertTrue(
            getattr(
                LiteLLMCompletionStreamingIterator._emit_terminal_response_event,
                hooks._RESPONSES_COMPLETION_STREAM_COMPLETED_PATCH_ATTR,
            )
        )

        event = LiteLLMCompletionStreamingIterator()._emit_terminal_response_event(None)
        self.assertEqual(
            [item["type"] for item in event["response"]["output"]],
            ["function_call"],
        )
        self.assertEqual(
            event["response"]["usage"]["input_tokens_details"],
            {"cached_tokens": 0, "cache_write_tokens": 0},
        )

    def test_responses_tool_search_bridge_patch_rewrites_non_streaming_tool_calls(self) -> None:
        hooks, _ = load_hook_module()
        responses_module = types.ModuleType("litellm.responses")
        bridge_module = types.ModuleType("litellm.responses.litellm_completion_transformation")
        transform_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation.transformation"
        )
        streaming_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        )

        class LiteLLMCompletionResponsesConfig:
            @staticmethod
            def transform_chat_completion_response_to_responses_api_response(*args, **kwargs):
                return types.SimpleNamespace(
                    output=[
                        {
                            "type": "function_call",
                            "id": "call_search",
                            "call_id": "call_search",
                            "name": "tool_search",
                            "arguments": '{"query":"multi_agent_v1 spawn_agent"}',
                            "status": "completed",
                        },
                        {
                            "type": "function_call",
                            "id": "call_spawn",
                            "call_id": "call_spawn",
                            "name": "spawn_agent",
                            "arguments": "{}",
                            "status": "completed",
                        },
                    ]
                )

        class LiteLLMCompletionStreamingIterator:
            def _queue_tool_call_delta_events(self):
                pass

            def _queue_final_tool_call_done_events(self):
                pass

        transform_module.LiteLLMCompletionResponsesConfig = LiteLLMCompletionResponsesConfig
        streaming_module.LiteLLMCompletionStreamingIterator = LiteLLMCompletionStreamingIterator
        sys.modules["litellm.responses"] = responses_module
        sys.modules["litellm.responses.litellm_completion_transformation"] = bridge_module
        sys.modules[
            "litellm.responses.litellm_completion_transformation.transformation"
        ] = transform_module
        sys.modules[
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        ] = streaming_module

        hooks._install_responses_tool_search_bridge_patch()

        response = LiteLLMCompletionResponsesConfig.transform_chat_completion_response_to_responses_api_response(
            [],
            {
                "tools": [
                    {
                        "type": "function",
                        "name": "spawn_agent",
                        "parameters": {"type": "object"},
                        hooks._RESPONSES_BRIDGE_NAMESPACE_KEY: "multi_agent_v1",
                    }
                ]
            },
            {},
        )
        dumped = [hooks._jsonable(item) for item in response.output]

        self.assertEqual(dumped[0]["type"], "tool_search_call")
        self.assertEqual(dumped[0]["execution"], "client")
        self.assertEqual(
            dumped[0]["arguments"],
            {"query": "multi_agent_v1 spawn_agent"},
        )
        self.assertEqual(dumped[1]["type"], "function_call")
        self.assertEqual(dumped[1]["name"], "spawn_agent")
        self.assertEqual(dumped[1]["namespace"], "multi_agent_v1")

    async def test_native_responses_stream_rewrites_tool_search_function_call(self) -> None:
        hooks, _ = load_hook_module()

        async def upstream_stream():
            yield {
                "type": "response.created",
                "response": {
                    "id": "resp_native",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "call_search",
                    "call_id": "call_search",
                    "name": "tool_search",
                    "arguments": '{"query":"node repl","limit":3}',
                    "status": "in_progress",
                },
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "call_search",
                    "call_id": "call_search",
                    "name": "tool_search",
                    "arguments": '{"query":"node repl","limit":3}',
                    "status": "completed",
                },
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_native",
                    "object": "response",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "call_search",
                            "call_id": "call_search",
                            "name": "tool_search",
                            "arguments": '{"query":"node repl","limit":3}',
                            "status": "completed",
                        }
                    ],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": "use tool search",
            "stream": True,
            "tools": [{"type": "tool_search"}],
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                request_data,
            )
        ]

        added_item = chunks[1]["item"]
        done_item = chunks[2]["item"]
        completed_item = chunks[-1]["response"]["output"][0]
        self.assertEqual(added_item["type"], "tool_search_call")
        self.assertEqual(done_item["type"], "tool_search_call")
        self.assertEqual(completed_item["type"], "tool_search_call")
        self.assertEqual(
            done_item["arguments"],
            {"query": "node repl", "limit": 3},
        )
        self.assertEqual(completed_item["execution"], "client")

    async def test_native_responses_stream_maps_openrouter_hosted_search_item(self) -> None:
        hooks, _ = load_hook_module()

        async def upstream_stream():
            yield {
                "type": "response.created",
                "response": {
                    "id": "resp_native",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "or_search_1",
                    "type": "openrouter:web_search",
                    "status": "in_progress",
                    "query": "latest Python release",
                    "results": [
                        {
                            "type": "search",
                            "url": "https://www.python.org/downloads/",
                        }
                    ],
                },
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "or_search_1",
                    "type": "openrouter:web_search",
                    "status": "completed",
                    "query": "latest Python release",
                    "results": [
                        {
                            "type": "search",
                            "url": "https://www.python.org/downloads/",
                        }
                    ],
                },
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_native",
                    "object": "response",
                    "status": "completed",
                    "output": [
                        {
                            "id": "or_search_1",
                            "type": "openrouter:web_search",
                            "status": "completed",
                            "query": "latest Python release",
                            "results": [
                                {
                                    "type": "search",
                                    "url": "https://www.python.org/downloads/",
                                }
                            ],
                        }
                    ],
                },
            }

        request_data = {
            "model": "legacy-chat",
            "input": "latest Python release",
            "stream": True,
            "tools": [{"type": "web_search"}],
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                request_data,
            )
        ]

        self.assertEqual(chunks[1]["item"]["type"], "web_search_call")
        self.assertEqual(chunks[2]["item"]["type"], "web_search_call")
        self.assertEqual(chunks[2]["item"]["query"], "latest Python release")
        self.assertEqual(
            chunks[2]["item"]["action"]["sources"][0]["url"],
            "https://www.python.org/downloads/",
        )
        # The provider already ran the search: the stream is translated, then
        # delivered as-is. Nothing re-executes it locally.
        self.assertEqual(chunks[-1]["type"], "response.completed")

    async def test_native_responses_stream_strips_raw_openrouter_tool_call_text(self) -> None:
        hooks, _ = load_hook_module()

        async def upstream_stream():
            yield {
                "type": "response.created",
                "response": {
                    "id": "resp_raw_tool_text",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            }
            yield {"type": "response.output_text.delta", "delta": "让我再搜索。\n<tool"}
            yield {
                "type": "response.output_text.delta",
                "delta": (
                    "_call>openrouter_web_search<arg_key>query</arg_key>"
                    "<arg_value>sample marker listing</arg_value></tool_call>"
                ),
            }
            yield {"type": "response.output_text.delta", "delta": "\n结论可见。"}
            yield {
                "type": "response.output_text.done",
                "text": (
                    "让我再搜索。\n<tool_call>openrouter_web_search"
                    "<arg_key>query</arg_key><arg_value>sample marker listing</arg_value>"
                    "</tool_call>\n结论可见。"
                ),
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_raw_tool_text",
                    "object": "response",
                    "status": "completed",
                    "output_text": (
                        "让我再搜索。\n<tool_call>openrouter_web_search"
                        "<arg_key>query</arg_key><arg_value>sample marker listing</arg_value>"
                        "</tool_call>\n结论可见。"
                    ),
                    "output": [
                        {
                            "id": "msg_raw_tool_text",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": (
                                        "让我再搜索。\n<tool_call>openrouter_web_search"
                                        "<arg_key>query</arg_key>"
                                        "<arg_value>sample marker listing</arg_value>"
                                        "</tool_call>\n结论可见。"
                                    ),
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                },
            }

        request_data = {
            "model": "legacy-chat",
            "input": "需要联网搜索后回答。",
            "stream": True,
            "tools": [{"type": "web_search"}],
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                request_data,
            )
        ]

        visible_text = "\n".join(
            str(chunk.get("delta") or chunk.get("text") or "")
            for chunk in chunks
            if isinstance(chunk, dict)
            and chunk.get("type") in {"response.output_text.delta", "response.output_text.done"}
        )
        serialized = json.dumps(chunks, ensure_ascii=False)
        self.assertIn("让我再搜索", visible_text)
        self.assertIn("结论可见", visible_text)
        self.assertNotIn("<tool_call>", serialized)
        self.assertNotIn("openrouter_web_search", serialized)
        completed = [chunk for chunk in chunks if chunk.get("type") == "response.completed"][-1]
        self.assertEqual(
            completed["response"]["output"][0]["content"][0]["text"],
            "让我再搜索。\n\n结论可见。",
        )

    def test_raw_dsml_tool_call_does_not_leave_orphan_period(self) -> None:
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        content = [
            ".\n\n",
            "<" + marker + " calls>\n",
            "<" + marker + " invoke name=\"exec_command\">\n",
            "<" + marker + " parameter name=\"cmd\">sleep 295</" + marker + " parameter>\n",
            "</" + marker + " invoke>\n</" + marker + " calls>",
        ]
        text_filter = hooks._RawToolCallTextFilter()
        visible = []
        for delta in content:
            chunk = hooks._sanitize_raw_tool_call_text_stream_chunk(
                {"type": "response.output_text.delta", "delta": delta},
                text_filter,
            )
            if chunk is not None:
                visible.append(chunk.get("delta", ""))

        self.assertEqual("".join(visible), "")
        self.assertEqual(
            [item["name"] for item in text_filter.take_raw_tool_call_items()],
            ["exec_command"],
        )
        self.assertEqual(
            hooks._strip_raw_tool_call_blocks(".\n\n" + "".join(content[1:])),
            "",
        )

    async def test_guarded_stream_promotes_raw_dsml_call_to_function_call(self) -> None:
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        raw = (
            ".\n\n<" + marker + " calls>\n<" + marker
            + " invoke name=\"exec_command\">\n<" + marker
            + " parameter name=\"cmd\">sleep 295</" + marker
            + " parameter>\n</" + marker + " invoke>\n</" + marker + " calls>"
        )

        async def upstream_stream():
            yield {"type": "response.created", "response": {"id": "resp_dsml", "status": "in_progress", "output": []}}
            yield {"type": "response.output_text.delta", "delta": raw}
            yield {"type": "response.output_text.done", "text": raw}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_dsml",
                    "status": "completed",
                    "output_text": raw,
                    "output": [
                        {
                            "id": "msg_dsml",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": raw}],
                        }
                    ],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": "run a command",
            "stream": True,
            "tools": [{"type": "function", "name": "exec_command", "parameters": {"type": "object"}}],
        }
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [], upstream_stream(), request_data
            )
        ]
        completed = chunks[-1]["response"]
        self.assertIsNone(completed.get("output_text"))
        self.assertEqual(
            sum(item.get("type") == "function_call" for item in completed["output"]),
            1,
        )
        self.assertEqual(completed["output"][0]["type"], "function_call")
        self.assertEqual(completed["output"][0]["name"], "exec_command")
        self.assertEqual(
            json.loads(completed["output"][0]["arguments"]),
            {"cmd": "sleep 295"},
        )
        self.assertNotIn(".\n\n", json.dumps(chunks, ensure_ascii=False))
        self.assertNotIn(marker, json.dumps(chunks, ensure_ascii=False))

    async def test_guarded_stream_recovers_dsml_call_omitted_from_completed_payload(self) -> None:
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        deltas = [
            ".\n\n",
            "<" + marker + " calls>\n<" + marker + " invoke name=\"exec_command\">\n",
            "<" + marker + " parameter name=\"cmd\">sleep 295</" + marker + " parameter>\n",
            "</" + marker + " invoke>\n</" + marker + " calls>",
        ]

        async def upstream_stream():
            yield {"type": "response.created", "response": {"id": "resp_dsml_missing", "status": "in_progress", "output": []}}
            for delta in deltas:
                yield {"type": "response.output_text.delta", "delta": delta}
            yield {
                "type": "response.output_text.done",
                "text": "".join(deltas),
            }
            # This relay omits its text delta and tool markup from the terminal
            # payload, but the tool call was already present on the wire.
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_dsml_missing",
                    "status": "completed",
                    "output": [],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": "run a command",
            "stream": True,
            "tools": [{"type": "function", "name": "exec_command", "parameters": {"type": "object"}}],
        }
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [], upstream_stream(), request_data
            )
        ]
        completed = chunks[-1]["response"]
        self.assertEqual(completed["output"][0]["type"], "function_call")
        self.assertEqual(completed["output"][0]["name"], "exec_command")
        self.assertEqual(
            json.loads(completed["output"][0]["arguments"]),
            {"cmd": "sleep 295"},
        )
        self.assertNotIn(marker, json.dumps(chunks, ensure_ascii=False))
        self.assertNotIn(".\n\n", json.dumps(chunks, ensure_ascii=False))

    async def test_guarded_stream_hides_dsml_invoke_without_calls_wrapper(self) -> None:
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        raw = (
            '<' + marker + ' invoke name="exec">\n'
            '<' + marker + ' parameter name="cmd" string="true">ls /tmp</' + marker + ' parameter>\n'
            '<' + marker + ' parameter name="max_output_tokens" string="false">5000</' + marker + ' parameter>'
        )
        deltas = [raw[index:index + 7] for index in range(0, len(raw), 7)]

        async def upstream_stream():
            yield {"type": "response.created", "response": {"id": "resp_dsml_invoke", "status": "in_progress", "output": []}}
            for delta in deltas:
                yield {"type": "response.output_text.delta", "delta": delta}
            yield {"type": "response.output_text.done", "text": raw}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_dsml_invoke",
                    "status": "completed",
                    "output_text": raw,
                    "output": [
                        {
                            "id": "msg_dsml_invoke",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": raw}],
                        }
                    ],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": "run a command",
            "stream": True,
            "tools": [{"type": "function", "name": "exec", "parameters": {"type": "object"}}],
        }
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [], upstream_stream(), request_data
            )
        ]
        serialized = json.dumps(chunks, ensure_ascii=False)
        self.assertNotIn("DSML", serialized)
        visible = "".join(
            str(chunk.get("delta") or "")
            for chunk in chunks
            if isinstance(chunk, dict)
            and chunk.get("type") == "response.output_text.delta"
        )
        self.assertEqual("", visible)
        completed = chunks[-1]["response"]
        self.assertIsNone(completed.get("output_text"))
        function_calls = [
            item for item in completed["output"] if item.get("type") == "function_call"
        ]
        self.assertEqual(1, len(function_calls))
        self.assertEqual("exec", function_calls[0]["name"])
        self.assertEqual(
            {"cmd": "ls /tmp", "max_output_tokens": 5000},
            json.loads(function_calls[0]["arguments"]),
        )

    async def test_guarded_stream_strips_dsml_from_reasoning_summary(self) -> None:
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        leaked = (
            '<' + marker + ' invoke name="exec">'
            '<' + marker + ' parameter name="cmd">ls</' + marker + ' parameter>'
        )
        deltas = [leaked[index:index + 9] for index in range(0, len(leaked), 9)]

        async def upstream_stream():
            yield {"type": "response.created", "response": {"id": "resp_reason", "status": "in_progress", "output": []}}
            for delta in deltas:
                yield {"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "summary_index": 0, "delta": delta}
            yield {"type": "response.reasoning_summary_text.done", "item_id": "rs_1", "summary_index": 0, "text": leaked}
            yield {"type": "response.reasoning_summary_part.done", "item_id": "rs_1", "summary_index": 0, "part": {"type": "summary_text", "text": leaked}}
            yield {"type": "response.output_item.done", "output_index": 0, "item": {"id": "rs_1", "type": "reasoning", "status": "completed", "summary": [{"type": "summary_text", "text": leaked}]}}
            yield {"type": "response.output_text.delta", "delta": "done"}
            yield {"type": "response.output_text.done", "text": "done"}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_reason",
                    "status": "completed",
                    "output_text": "done",
                    "output": [
                        {"id": "rs_1", "type": "reasoning", "status": "completed", "summary": [{"type": "summary_text", "text": leaked}]},
                        {"id": "msg_1", "type": "message", "status": "completed", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
                    ],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": "think",
            "stream": True,
            "reasoning": {"summary": "detailed"},
        }
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [], upstream_stream(), request_data
            )
        ]
        serialized = json.dumps(chunks, ensure_ascii=False)
        self.assertNotIn("DSML", serialized)
        visible = "".join(
            str(chunk.get("delta") or "")
            for chunk in chunks
            if isinstance(chunk, dict)
            and chunk.get("type") == "response.output_text.delta"
        )
        self.assertEqual("done", visible)

    async def test_start_buffered_stream_keeps_dsml_call_when_reasoning_follows(self) -> None:
        hooks, _ = load_hook_module()
        streaming = hooks._streaming_module
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        raw = (
            '<' + marker + ' invoke name="exec">\n'
            '<' + marker + ' parameter name="cmd">ls /tmp</' + marker + ' parameter>'
        )
        deltas = [raw[index:index + 8] for index in range(0, len(raw), 8)]

        async def upstream_stream():
            yield {"type": "response.created", "response": {"id": "resp_handoff", "status": "in_progress", "output": []}}
            for delta in deltas:
                yield {"type": "response.output_text.delta", "delta": delta}
            yield {"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "summary_index": 0, "delta": "still thinking"}
            yield {"type": "response.reasoning_summary_text.done", "item_id": "rs_1", "summary_index": 0, "text": "still thinking"}
            yield {"type": "response.output_text.done", "text": raw}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_handoff",
                    "status": "completed",
                    "output": [
                        {"id": "rs_1", "type": "reasoning", "status": "completed", "summary": [{"type": "summary_text", "text": "still thinking"}]},
                    ],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": "run a command",
            "stream": True,
            "reasoning": {"summary": "detailed"},
            "tools": [{"type": "function", "name": "exec", "parameters": {"type": "object"}}],
        }
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in streaming._yield_start_buffered_stream_with_error_fallback(
                upstream_stream(), request_data
            )
        ]
        serialized = json.dumps(chunks, ensure_ascii=False)
        self.assertNotIn("DSML", serialized)
        completed = [
            chunk for chunk in chunks if chunk.get("type") == "response.completed"
        ][-1]["response"]
        calls = [
            item for item in completed.get("output", [])
            if item.get("type") == "function_call"
        ]
        self.assertEqual(["exec"], [call["name"] for call in calls])
        self.assertEqual("ls /tmp", json.loads(calls[0]["arguments"])["cmd"])

    async def test_guarded_responses_stream_error_after_search_tool_only_output_does_not_recover(self) -> None:
        hooks, proxy_server = load_hook_module()
        recovery_calls = []
        # A web_search_call-only prefix is not deliverable recovery output, so the
        # router must never be asked to replay it and this answer must not surface.

        async def recovery_stream():
            yield {
                "type": "response.output_text.delta",
                "delta": "Recovered answer after search. https://example.test/sample-subject",
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_recovered_search_only",
                    "object": "response",
                    "status": "completed",
                    "output_text": "Recovered answer after search. https://example.test/sample-subject",
                    "output": [
                        {
                            "id": "msg_recovered_search_only",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Recovered answer after search. https://example.test/sample-subject",
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                },
            }

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "order1-search"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "order2-search"},
                    },
                ]

            async def aresponses(self, **payload):
                recovery_calls.append(payload)
                return recovery_stream()

        proxy_server.llm_router = FakeRouter()

        async def upstream_stream():
            yield {
                "type": "response.created",
                "response": {
                    "id": "resp_search_only",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "ws_1",
                    "type": "web_search_call",
                    "status": "in_progress",
                    "action": {"type": "search", "query": "sample subject factor A"},
                },
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "ws_1",
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "query": "sample subject factor A"},
                },
            }
            raise TimeoutError("idle after web_search_call only output")

        request_data = {
            "call_type": "aresponses",
            "model": "balanced-chat",
            "input": "Search sample subject factor A",
            "stream": True,
            "model_info": {"id": "order1-search", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                request_data,
            )
        ]

        dumped = json.dumps(chunks)
        self.assertEqual(recovery_calls, [])
        self.assertEqual(chunks[-1]["type"], "response.failed")
        self.assertNotIn("Recovered answer after search. https://example.test/sample-subject", dumped)
        self.assertIn('"type": "response.failed"', dumped)
        self.assertFalse(
            any(
                chunk.get("type") == "response.completed"
                and chunk.get("response", {}).get("output")
                and all(
                    item.get("type") == "web_search_call"
                    for item in chunk["response"]["output"]
                    if isinstance(item, dict)
                )
                for chunk in chunks
            )
        )

    async def test_guarded_responses_stream_search_only_runtime_error_does_not_external_bridge(self) -> None:
        hooks, _ = load_hook_module()
        streaming_module = hooks._owners["_yield_guarded_original_stream"]
        original_route_recovery_poll = streaming_module._stream_route_recovery_poll
        recovery_requests = []

        async def fake_route_recovery_poll(request_data, exception):
            recovery_requests.append(request_data.copy())
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_search_only_recovered",
                    "object": "response",
                    "status": "completed",
                    "output_text": "Recovered search-only answer.",
                    "output": [
                        {
                            "id": "msg_search_only_recovered",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Recovered search-only answer.",
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                },
            }

        streaming_module._stream_route_recovery_poll = fake_route_recovery_poll
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_route_recovery_poll",
            original_route_recovery_poll,
        )

        async def upstream_stream():
            yield {
                "type": "response.created",
                "response": {
                    "id": "resp_search_only_timeout",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "ws_timeout",
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "query": "sample subject factor A"},
                },
            }
            raise TimeoutError("idle after web_search_call only output")

        request_data = {
            "call_type": "aresponses",
            "model": "balanced-chat",
            "input": "Search sample subject factor A",
            "stream": True,
            "tools": [
                {"type": "web_search"},
                {"type": "function", "name": "exec_command"},
            ],
            "model_info": {"id": "order1-search", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                request_data,
            )
        ]

        dumped = json.dumps(chunks)
        self.assertEqual(recovery_requests, [])
        self.assertEqual(chunks[-1]["type"], "response.failed")
        self.assertNotIn("Recovered search-only answer.", dumped)
        self.assertNotIn('\"type\": \"function_call\"', dumped)
        self.assertNotIn("external_web_search_continuation", dumped)
        self.assertIn('"type": "response.failed"', dumped)
        self.assertNotIn("Temporary upstream route failure", dumped)
        self.assertNotIn("Top results:", dumped)

    def test_responses_tool_search_bridge_patch_rewrites_streaming_tool_events(self) -> None:
        hooks, _ = load_hook_module()
        responses_module = types.ModuleType("litellm.responses")
        bridge_module = types.ModuleType("litellm.responses.litellm_completion_transformation")
        transform_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation.transformation"
        )
        streaming_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        )

        class LiteLLMCompletionResponsesConfig:
            @staticmethod
            def transform_chat_completion_response_to_responses_api_response(*args, **kwargs):
                return types.SimpleNamespace(output=[])

        class LiteLLMCompletionStreamingIterator:
            def __init__(self):
                self._pending_tool_events = []

            def _queue_tool_call_delta_events(self, tool_calls):
                self._pending_tool_events.extend(
                    [
                        {
                            "type": "response.output_item.added",
                            "item": {
                                "type": "function_call",
                                "id": "call_search",
                                "call_id": "call_search",
                                "name": "tool_search",
                                "arguments": "",
                                "status": "in_progress",
                            },
                        },
                        {
                            "type": "response.output_item.done",
                            "item": {
                                "type": "function_call",
                                "id": "call_search",
                                "call_id": "call_search",
                                "name": "tool_search",
                                "arguments": '{"query":"spawn_agent"}',
                                "status": "completed",
                            },
                        },
                    ]
                )

            def _queue_final_tool_call_done_events(self, response):
                self._pending_tool_events.extend(
                    [
                        {
                            "type": "response.output_item.done",
                            "item": {
                                "type": "function_call",
                                "id": "call_regular",
                                "call_id": "call_regular",
                                "name": "get_app_state",
                                "arguments": "{}",
                                "status": "completed",
                            },
                        },
                        {
                            "type": "response.output_item.done",
                            "item": {
                                "type": "function_call",
                                "id": "call_patch",
                                "call_id": "call_patch",
                                "name": "apply_patch",
                                "arguments": '{"input":"*** Begin Patch"}',
                                "status": "completed",
                            },
                        },
                    ]
                )

        transform_module.LiteLLMCompletionResponsesConfig = LiteLLMCompletionResponsesConfig
        streaming_module.LiteLLMCompletionStreamingIterator = LiteLLMCompletionStreamingIterator
        sys.modules["litellm.responses"] = responses_module
        sys.modules["litellm.responses.litellm_completion_transformation"] = bridge_module
        sys.modules[
            "litellm.responses.litellm_completion_transformation.transformation"
        ] = transform_module
        sys.modules[
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        ] = streaming_module

        hooks._install_responses_tool_search_bridge_patch()

        iterator = LiteLLMCompletionStreamingIterator()
        iterator.request_input = []
        iterator.responses_api_request = {
            "tools": [
                {
                    "type": "function",
                    "name": "get_app_state",
                    "parameters": {"type": "object"},
                    hooks._RESPONSES_BRIDGE_NAMESPACE_KEY: "mcp__computer_use",
                },
                {
                    "type": "function",
                    "name": "apply_patch",
                    "parameters": {"type": "object"},
                    hooks._RESPONSES_BRIDGE_CUSTOM_TOOL_KEY: True,
                },
            ]
        }
        iterator._queue_tool_call_delta_events([])
        added_item = hooks._jsonable(iterator._pending_tool_events[0]["item"])
        done_item = hooks._jsonable(iterator._pending_tool_events[1]["item"])

        self.assertEqual(added_item["type"], "tool_search_call")
        self.assertEqual(added_item["execution"], "client")
        self.assertEqual(added_item["arguments"], {})
        self.assertEqual(done_item["type"], "tool_search_call")
        self.assertEqual(done_item["arguments"], {"query": "spawn_agent"})

        iterator._queue_final_tool_call_done_events(None)
        regular_item = hooks._jsonable(iterator._pending_tool_events[2]["item"])
        self.assertEqual(regular_item["type"], "function_call")
        self.assertEqual(regular_item["name"], "get_app_state")
        self.assertEqual(regular_item["namespace"], "mcp__computer_use")
        custom_item = hooks._jsonable(iterator._pending_tool_events[3]["item"])
        self.assertEqual(custom_item["type"], "custom_tool_call")
        self.assertEqual(custom_item["name"], "apply_patch")
        self.assertEqual(custom_item["input"], "*** Begin Patch")

    def test_responses_tool_bridge_restores_streaming_custom_tool_input_events(self) -> None:
        hooks, _ = load_hook_module()
        responses_module = types.ModuleType("litellm.responses")
        bridge_module = types.ModuleType("litellm.responses.litellm_completion_transformation")
        transform_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation.transformation"
        )
        streaming_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        )

        class LiteLLMCompletionResponsesConfig:
            @staticmethod
            def transform_chat_completion_response_to_responses_api_response(*args, **kwargs):
                return types.SimpleNamespace(output=[])

        class LiteLLMCompletionStreamingIterator:
            def __init__(self):
                self._pending_tool_events = []

            def _queue_tool_call_delta_events(self, tool_calls):
                self._pending_tool_events.extend(
                    [
                        {
                            "type": "response.output_item.added",
                            "output_index": 1,
                            "item": {
                                "type": "function_call",
                                "id": "fc_patch",
                                "call_id": "call_patch",
                                "name": "apply_patch",
                                "arguments": "",
                                "status": "in_progress",
                            },
                        },
                        {
                            "type": "response.function_call_arguments.delta",
                            "item_id": "fc_patch",
                            "output_index": 1,
                            "delta": '{"input":"*** Begin',
                        },
                        {
                            "type": "response.function_call_arguments.delta",
                            "item_id": "fc_patch",
                            "output_index": 1,
                            "delta": ' Patch\\n*** End Patch"}',
                        },
                        {
                            "type": "response.function_call_arguments.done",
                            "item_id": "fc_patch",
                            "output_index": 1,
                            "arguments": '{"input":"*** Begin Patch\\n*** End Patch"}',
                        },
                    ]
                )

            def _queue_final_tool_call_done_events(self, response):
                pass

        transform_module.LiteLLMCompletionResponsesConfig = LiteLLMCompletionResponsesConfig
        streaming_module.LiteLLMCompletionStreamingIterator = LiteLLMCompletionStreamingIterator
        sys.modules["litellm.responses"] = responses_module
        sys.modules["litellm.responses.litellm_completion_transformation"] = bridge_module
        sys.modules[
            "litellm.responses.litellm_completion_transformation.transformation"
        ] = transform_module
        sys.modules[
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        ] = streaming_module

        hooks._install_responses_tool_search_bridge_patch()

        iterator = LiteLLMCompletionStreamingIterator()
        iterator.request_input = []
        iterator.responses_api_request = {
            "tools": [
                {
                    "type": "function",
                    "name": "apply_patch",
                    "parameters": {"type": "object"},
                    hooks._RESPONSES_BRIDGE_CUSTOM_TOOL_KEY: True,
                }
            ]
        }
        iterator._queue_tool_call_delta_events([])
        events = [hooks._jsonable(event) for event in iterator._pending_tool_events]

        self.assertEqual(events[0]["type"], "response.output_item.added")
        self.assertEqual(events[0]["item"]["type"], "custom_tool_call")
        self.assertEqual(events[0]["item"]["id"], "ctc_patch")
        self.assertEqual(events[1]["type"], "response.custom_tool_call_input.delta")
        self.assertEqual(events[1]["item_id"], "ctc_patch")
        self.assertEqual(events[1]["delta"], "*** Begin")
        self.assertEqual(events[2]["type"], "response.custom_tool_call_input.delta")
        self.assertEqual(events[2]["delta"], " Patch\n*** End Patch")
        self.assertEqual(events[3]["type"], "response.custom_tool_call_input.done")
        self.assertEqual(events[3]["input"], "*** Begin Patch\n*** End Patch")
        self.assertNotIn("arguments", events[3])

    def test_responses_tool_bridge_preserves_streaming_bare_exec_patch_protocol(self) -> None:
        hooks, _ = load_hook_module()
        tracker = hooks._CustomToolInputDeltaTracker()
        patch = "*** Begin Patch\n*** Update File: example.txt\n*** End Patch"
        added = {
            "type": "response.output_item.added",
            "item": {
                "type": "function_call",
                "id": "fc_exec",
                "call_id": "call_exec",
                "name": "exec",
                "arguments": "",
                "status": "in_progress",
            },
        }
        done = {
            "type": "response.function_call_arguments.done",
            "item_id": "fc_exec",
            "arguments": json.dumps({"input": patch}),
        }
        delta = {
            "type": "response.function_call_arguments.delta",
            "item_id": "fc_exec",
            "delta": json.dumps({"input": patch})[:-1],
        }
        custom_tool_item_ids: set[str] = set()

        normalized_added = hooks._normalize_response_stream_tool_bridge_chunk(
            added,
            {},
            {"exec"},
            custom_tool_item_ids,
            tracker,
        )
        normalized_delta = hooks._normalize_response_stream_tool_bridge_chunk(
            delta,
            {},
            {"exec"},
            custom_tool_item_ids,
            tracker,
        )
        normalized_done = hooks._normalize_response_stream_tool_bridge_chunk(
            done,
            {},
            {"exec"},
            custom_tool_item_ids,
            tracker,
        )

        self.assertEqual(normalized_added["item"]["type"], "custom_tool_call")
        self.assertEqual(normalized_delta["type"], "response.custom_tool_call_input.delta")
        self.assertEqual(normalized_delta["delta"], patch)
        self.assertEqual(normalized_done["type"], "response.custom_tool_call_input.done")
        self.assertEqual(normalized_done["input"], patch)

    def test_responses_tool_bridge_preserves_streaming_exec_javascript(self) -> None:
        hooks, _ = load_hook_module()
        tracker = hooks._CustomToolInputDeltaTracker()
        javascript = 'text(await tools.exec_command({"cmd":"pwd"}));'
        custom_tool_item_ids: set[str] = set()

        hooks._normalize_response_stream_tool_bridge_chunk(
            {
                "type": "response.output_item.added",
                "item": {
                    "type": "function_call",
                    "id": "fc_exec_js",
                    "call_id": "call_exec_js",
                    "name": "exec",
                    "arguments": "",
                    "status": "in_progress",
                },
            },
            {},
            {"exec"},
            custom_tool_item_ids,
            tracker,
        )
        normalized_delta = hooks._normalize_response_stream_tool_bridge_chunk(
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_exec_js",
                "delta": json.dumps({"input": javascript})[:-1],
            },
            {},
            {"exec"},
            custom_tool_item_ids,
            tracker,
        )
        normalized_done = hooks._normalize_response_stream_tool_bridge_chunk(
            {
                "type": "response.function_call_arguments.done",
                "item_id": "fc_exec_js",
                "arguments": json.dumps({"input": javascript}),
            },
            {},
            {"exec"},
            custom_tool_item_ids,
            tracker,
        )

        self.assertEqual(normalized_delta["delta"], javascript)
        self.assertEqual(normalized_done["input"], javascript)

    async def test_guarded_responses_stream_restores_custom_tool_input_events(self) -> None:
        hooks, _ = load_hook_module()

        async def upstream_stream():
            yield {
                "type": "response.created",
                "response": {"id": "resp_patch", "status": "in_progress", "output": []},
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "fc_patch",
                    "call_id": "call_patch",
                    "name": "apply_patch",
                    "arguments": "",
                    "status": "in_progress",
                },
            }
            yield {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_patch",
                "output_index": 1,
                "delta": '{"input":"*** Begin',
            }
            yield {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_patch",
                "output_index": 1,
                "delta": ' Patch"}',
            }
            yield {
                "type": "response.function_call_arguments.done",
                "item_id": "fc_patch",
                "output_index": 1,
                "arguments": '{"input":"*** Begin Patch"}',
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "fc_patch",
                    "call_id": "call_patch",
                    "name": "apply_patch",
                    "arguments": '{"input":"*** Begin Patch"}',
                    "status": "completed",
                },
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_patch",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_patch",
                            "call_id": "call_patch",
                            "name": "apply_patch",
                            "arguments": '{"input":"*** Begin Patch"}',
                            "status": "completed",
                        }
                    ],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": "edit a file",
            "stream": True,
            "tools": [
                {
                    "type": "function",
                    "name": "apply_patch",
                    "parameters": {"type": "object"},
                    hooks._RESPONSES_BRIDGE_CUSTOM_TOOL_KEY: True,
                }
            ],
        }

        events = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                request_data,
            )
        ]

        self.assertEqual(events[1]["type"], "response.output_item.added")
        self.assertEqual(events[1]["item"]["type"], "custom_tool_call")
        self.assertEqual(events[1]["item"]["id"], "ctc_patch")
        self.assertEqual(events[2]["type"], "response.custom_tool_call_input.delta")
        self.assertEqual(events[2]["item_id"], "ctc_patch")
        self.assertEqual(events[2]["delta"], "*** Begin")
        self.assertEqual(events[3]["type"], "response.custom_tool_call_input.delta")
        self.assertEqual(events[3]["delta"], " Patch")
        self.assertEqual(events[4]["type"], "response.custom_tool_call_input.done")
        self.assertEqual(events[4]["input"], "*** Begin Patch")
        self.assertEqual(events[5]["type"], "response.output_item.done")
        self.assertEqual(events[5]["item"]["type"], "custom_tool_call")
        self.assertEqual(events[5]["item"]["id"], "ctc_patch")
        self.assertEqual(events[-1]["response"]["output"][0]["type"], "custom_tool_call")
        self.assertEqual(events[-1]["response"]["output"][0]["id"], "ctc_patch")

    async def test_guarded_responses_stream_round_trips_namespaced_multifile_patch(self) -> None:
        hooks, _ = load_hook_module()
        patch = """*** Begin Patch
*** Update File: src/one.txt
@@
-old one
+new one
@@
-old one tail
+new one tail
*** Update File: src/two.txt
@@
-old two
+new two
@@
-old two tail
+new two tail
*** End Patch"""
        arguments = json.dumps({"input": patch}, ensure_ascii=False)
        split_at = arguments.index("*** Update File: src/two.txt")
        argument_deltas = (arguments[:split_at], arguments[split_at:])

        async def upstream_stream():
            yield {
                "type": "response.created",
                "response": {"id": "resp_namespaced_patch", "status": "in_progress", "output": []},
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_apply_patch",
                    "call_id": "call_apply_patch",
                    "name": "apply_patch",
                    "arguments": "",
                    "status": "in_progress",
                },
            }
            for delta in argument_deltas:
                yield {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "fc_apply_patch",
                    "output_index": 0,
                    "delta": delta,
                }
            yield {
                "type": "response.function_call_arguments.done",
                "item_id": "fc_apply_patch",
                "output_index": 0,
                "arguments": arguments,
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_apply_patch",
                    "call_id": "call_apply_patch",
                    "name": "apply_patch",
                    "arguments": arguments,
                    "status": "completed",
                },
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_namespaced_patch",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_apply_patch",
                            "call_id": "call_apply_patch",
                            "name": "apply_patch",
                            "arguments": arguments,
                            "status": "completed",
                        }
                    ],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": "edit both files",
            "stream": True,
            "tools": [
                {
                    "type": "function",
                    "name": "apply_patch",
                    "description": "Apply a patch.",
                    "parameters": {"type": "object"},
                    hooks._RESPONSES_BRIDGE_CUSTOM_TOOL_KEY: True,
                    hooks._RESPONSES_BRIDGE_NAMESPACE_KEY: "functions",
                }
            ],
        }
        events = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [], upstream_stream(), request_data
            )
        ]

        added = next(
            event for event in events if event["type"] == "response.output_item.added"
        )
        delta_events = [
            event
            for event in events
            if event["type"] == "response.custom_tool_call_input.delta"
        ]
        input_done = next(
            event
            for event in events
            if event["type"] == "response.custom_tool_call_input.done"
        )
        item_done = next(
            event for event in events if event["type"] == "response.output_item.done"
        )
        completed = events[-1]["response"]
        completed_item = completed["output"][0]

        self.assertEqual(added["item"]["type"], "custom_tool_call")
        self.assertEqual(added["item"]["id"], "ctc_apply_patch")
        self.assertEqual(added["item"]["call_id"], "call_apply_patch")
        self.assertEqual(added["item"]["name"], "apply_patch")
        self.assertEqual(added["item"]["namespace"], "functions")
        self.assertEqual(
            [event["item_id"] for event in delta_events],
            ["ctc_apply_patch", "ctc_apply_patch"],
        )
        self.assertEqual("".join(event["delta"] for event in delta_events), patch)
        self.assertEqual(input_done["item_id"], "ctc_apply_patch")
        self.assertEqual(input_done["input"], patch)
        self.assertEqual(item_done["item"]["type"], "custom_tool_call")
        self.assertEqual(item_done["item"]["id"], "ctc_apply_patch")
        self.assertEqual(item_done["item"]["call_id"], "call_apply_patch")
        self.assertEqual(item_done["item"]["name"], "apply_patch")
        self.assertEqual(item_done["item"]["namespace"], "functions")
        self.assertEqual(len(completed["output"]), 1)
        self.assertEqual(completed_item["type"], "custom_tool_call")
        self.assertEqual(completed_item["id"], "ctc_apply_patch")
        self.assertEqual(completed_item["call_id"], "call_apply_patch")
        self.assertEqual(completed_item["name"], "apply_patch")
        self.assertEqual(completed_item["namespace"], "functions")
        self.assertEqual(completed_item["input"], patch)
        self.assertNotIn('"name": "exec"', json.dumps(events, ensure_ascii=False))

    async def test_guarded_responses_stream_restores_function_call_from_bare_json_chunks(self) -> None:
        hooks, _ = load_hook_module()

        def wire(payload):
            return json.dumps(payload)

        async def upstream_stream():
            yield wire({
                "type": "response.created",
                "response": {"id": "resp_exec", "status": "in_progress", "output": []},
            })
            yield wire({
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "item_exec",
                    "call_id": "fc_exec",
                    "name": "exec_command",
                    "arguments": "{}",
                    "status": "in_progress",
                },
            })
            yield wire({
                "type": "response.function_call_arguments.delta",
                "item_id": "item_exec",
                "output_index": 1,
                "delta": '{"cmd":"printf ',
            })
            yield wire({
                "type": "response.function_call_arguments.delta",
                "item_id": "item_exec",
                "output_index": 1,
                "delta": 'bridge-ok"}',
            })
            yield wire({
                "type": "response.function_call_arguments.done",
                "item_id": "item_exec",
                "output_index": 1,
                "call_id": "fc_exec",
                "name": "exec_command",
            })
            yield wire({
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "item_exec",
                    "status": "completed",
                },
            })
            yield wire({
                "type": "response.completed",
                "response": {
                    "id": "resp_exec",
                    "status": "completed",
                    "output": [],
                },
            })

        request_data = {
            "model": "default-chat",
            "input": "run a command",
            "stream": True,
            "tools": [
                {
                    "type": "function",
                    "name": "exec_command",
                    "parameters": {"type": "object"},
                }
            ],
        }

        def decoded_stream_chunk(chunk):
            decoded = jsonable_stream_chunk(chunk)
            return json.loads(decoded) if isinstance(decoded, str) else decoded

        events = [
            decoded_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                request_data,
            )
        ]

        added = next(event for event in events if event["type"] == "response.output_item.added")
        arguments_done = next(
            event
            for event in events
            if event["type"] == "response.function_call_arguments.done"
        )
        item_done = next(event for event in events if event["type"] == "response.output_item.done")
        completed = events[-1]["response"]

        self.assertEqual(added["item"]["arguments"], "")
        self.assertEqual(arguments_done["arguments"], '{"cmd":"printf bridge-ok"}')
        self.assertEqual(item_done["item"]["call_id"], "fc_exec")
        self.assertEqual(item_done["item"]["name"], "exec_command")
        self.assertEqual(item_done["item"]["arguments"], '{"cmd":"printf bridge-ok"}')
        self.assertEqual(completed["output"], [item_done["item"]])

    async def test_guarded_responses_stream_repairs_placeholder_in_done_item_without_deltas(self) -> None:
        hooks, _ = load_hook_module()

        def wire(payload):
            return json.dumps(payload)

        async def upstream_stream():
            yield wire({
                "type": "response.created",
                "response": {"id": "resp_exec", "status": "in_progress", "output": []},
            })
            yield wire({
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "item_exec",
                    "call_id": "fc_exec",
                    "name": "exec_command",
                    "arguments": "",
                    "status": "in_progress",
                },
            })
            yield wire({
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "item_exec",
                    "call_id": "fc_exec",
                    "name": "exec_command",
                    "arguments": '{}{"cmd":"printf bridge-ok"}',
                    "status": "completed",
                },
            })
            yield wire({
                "type": "response.completed",
                "response": {
                    "id": "resp_exec",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "item_exec",
                            "call_id": "fc_exec",
                            "name": "exec_command",
                            "arguments": '{}{"cmd":"printf bridge-ok"}',
                            "status": "completed",
                        }
                    ],
                },
            })

        request_data = {
            "model": "default-chat",
            "input": "run a command",
            "stream": True,
            "tools": [
                {
                    "type": "function",
                    "name": "exec_command",
                    "parameters": {"type": "object"},
                }
            ],
        }

        def decoded_stream_chunk(chunk):
            decoded = jsonable_stream_chunk(chunk)
            return json.loads(decoded) if isinstance(decoded, str) else decoded

        events = [
            decoded_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                request_data,
            )
        ]

        item_done = next(event for event in events if event["type"] == "response.output_item.done")
        completed = events[-1]["response"]
        expected = '{"cmd":"printf bridge-ok"}'
        self.assertEqual(item_done["item"]["arguments"], expected)
        self.assertEqual(completed["output"][0]["arguments"], expected)

    def test_responses_delivery_repairs_placeholder_in_done_and_completed_events(self) -> None:
        hooks, _ = load_hook_module()
        expected = '{"cmd":"printf bridge-ok"}'
        done = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "item_exec",
                    "call_id": "fc_exec",
                    "name": "exec_command",
                    "arguments": '{}{"cmd":"printf bridge-ok"}',
                    "status": "completed",
                },
            },
            {"call_type": "aresponses", "stream": True, "input": "run"},
        )
        completed = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_exec",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "item_exec",
                            "call_id": "fc_exec",
                            "name": "exec_command",
                            "arguments": '{}{"cmd":"printf bridge-ok"}',
                            "status": "completed",
                        }
                    ],
                },
            },
            {"call_type": "aresponses", "stream": True, "input": "run"},
        )
        self.assertEqual(done["item"]["arguments"], expected)
        self.assertEqual(completed["response"]["output"][0]["arguments"], expected)

    async def test_guarded_responses_stream_completes_finished_custom_tool_before_terminal_event(self) -> None:
        hooks, _ = load_hook_module()

        for terminal_type in ("response.failed", "response.incomplete"):
            async def upstream_stream():
                yield {
                    "type": "response.created",
                    "response": {
                        "id": "resp_patch",
                        "object": "response",
                        "status": "in_progress",
                        "output": [],
                    },
                }
                yield {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {
                        "type": "function_call",
                        "id": "fc_patch",
                        "call_id": "call_patch",
                        "name": "apply_patch",
                        "arguments": "",
                        "status": "in_progress",
                    },
                }
                yield {
                    "type": "response.function_call_arguments.done",
                    "item_id": "fc_patch",
                    "output_index": 0,
                    "arguments": '{"input":"*** Begin Patch"}',
                }
                yield {
                    "type": terminal_type,
                    "response": {
                        "id": "resp_patch",
                        "status": "incomplete" if terminal_type == "response.incomplete" else "failed",
                        "error": {
                            "message": "upstream stopped before response.completed",
                            **({"status_code": 500} if terminal_type == "response.failed" else {}),
                        },
                    },
                }

            request_data = {
                "model": "default-chat",
                "input": "edit a file",
                "stream": True,
                "tools": [
                    {
                        "type": "function",
                        "name": "apply_patch",
                        "parameters": {"type": "object"},
                        hooks._RESPONSES_BRIDGE_CUSTOM_TOOL_KEY: True,
                    }
                ],
            }

            events = [
                jsonable_stream_chunk(chunk)
                async for chunk in hooks._yield_guarded_original_stream(
                    [],
                    upstream_stream(),
                    request_data,
                )
            ]

            self.assertEqual(
                [event["type"] for event in events],
                [
                    "response.created",
                    "response.output_item.added",
                    "response.custom_tool_call_input.done",
                    "response.output_item.done",
                    "response.completed",
                ],
            )
            self.assertEqual(events[-2]["item"]["type"], "custom_tool_call")
            self.assertEqual(events[-2]["item"]["input"], "*** Begin Patch")
            self.assertEqual(events[-2]["item"]["status"], "completed")
            self.assertEqual(events[-1]["response"]["status"], "completed")
            self.assertEqual(events[-1]["response"]["output"], [events[-2]["item"]])

    async def test_guarded_responses_stream_completes_done_custom_tool_when_stream_stops(self) -> None:
        hooks, _ = load_hook_module()

        async def upstream_stream(*, fail_after_tool: bool):
            yield {
                "type": "response.created",
                "response": {
                    "id": "resp_exec",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "reasoning",
                    "id": "rs_exec",
                    "summary": [],
                    "content": [],
                    "status": "completed",
                },
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "fc_exec",
                    "call_id": "call_exec",
                    "name": "exec",
                    "arguments": "",
                    "status": "in_progress",
                },
            }
            yield {
                "type": "response.function_call_arguments.done",
                "item_id": "fc_exec",
                "output_index": 1,
                "arguments": '{"input":"text(await tools.exec_command({\\"cmd\\":\\"true\\"}));"}',
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "fc_exec",
                    "call_id": "call_exec",
                    "name": "exec",
                    "arguments": '{"input":"text(await tools.exec_command({\\"cmd\\":\\"true\\"}));"}',
                    "status": "completed",
                },
            }
            if fail_after_tool:
                raise TimeoutError("upstream stalled after completed custom tool")

        request_data = {
            "model": "default-chat",
            "input": "run a command",
            "stream": True,
            "tools": [
                {
                    "type": "function",
                    "name": "exec",
                    "parameters": {"type": "object"},
                    hooks._RESPONSES_BRIDGE_CUSTOM_TOOL_KEY: True,
                }
            ],
        }

        for fail_after_tool in (False, True):
            events = [
                jsonable_stream_chunk(chunk)
                async for chunk in hooks._yield_guarded_original_stream(
                    [],
                    upstream_stream(fail_after_tool=fail_after_tool),
                    request_data.copy(),
                )
            ]

            self.assertEqual(events[-1]["type"], "response.completed")
            self.assertEqual(events[-1]["response"]["status"], "completed")
            self.assertEqual(
                [item["type"] for item in events[-1]["response"]["output"]],
                ["reasoning", "custom_tool_call"],
            )
            self.assertEqual(
                [event["type"] for event in events].count("response.output_item.done"),
                2,
            )

    async def test_guarded_responses_stream_completes_image_result_when_upstream_omits_terminal_event(self) -> None:
        hooks, _ = load_hook_module()

        async def upstream_stream():
            yield {
                "type": "response.created",
                "response": {
                    "id": "resp_image",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "ig_image",
                    "type": "image_generation_call",
                    "status": "generating",
                },
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "ig_image",
                    "type": "image_generation_call",
                    "status": "generating",
                    "result": VALID_IMAGE_RESULT,
                },
            }

        request_data = {
            "model": "default-chat",
            "input": "generate an image",
            "stream": True,
        }

        events = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                request_data,
            )
        ]

        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(events[-1]["response"]["status"], "completed")
        self.assertEqual(events[-1]["response"]["output"][0]["type"], "image_generation_call")
        self.assertEqual(events[-1]["response"]["output"][0]["status"], "completed")
        self.assertEqual(events[-1]["response"]["output"][0]["result"], VALID_IMAGE_RESULT)
        done_events = [event for event in events if event.get("type") == "response.output_item.done"]
        self.assertEqual(done_events[-1]["item"]["status"], "completed")

    async def test_guarded_responses_stream_completes_image_result_before_stream_error(self) -> None:
        hooks, _ = load_hook_module()

        async def upstream_stream():
            yield {
                "type": "response.created",
                "response": {
                    "id": "resp_image_error",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "ig_image_error",
                    "type": "image_generation_call",
                    "status": "generating",
                    "result": VALID_IMAGE_RESULT,
                },
            }
            raise TimeoutError("stream ended after completed image output")

        events = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                {
                    "model": "default-chat",
                    "input": "generate an image",
                    "stream": True,
                },
            )
        ]

        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(events[-1]["response"]["output"][0]["status"], "completed")

    async def test_guarded_responses_stream_normalizes_image_result_in_sse_frames(self) -> None:
        hooks, _ = load_hook_module()

        def frame(payload: dict) -> str:
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

        async def upstream_stream():
            yield frame(
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "ig_image_sse",
                        "type": "image_generation_call",
                        "status": "generating",
                        "result": VALID_IMAGE_RESULT,
                    },
                }
            )

        events = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                [],
                upstream_stream(),
                {
                    "model": "default-chat",
                    "input": "generate an image",
                    "stream": True,
                },
            )
        ]

        done_events = [event for event in events if event.get("type") == "response.output_item.done"]
        self.assertEqual(done_events[-1]["item"]["status"], "completed")
        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(events[-1]["response"]["output"][0]["status"], "completed")

    def test_completed_stream_output_does_not_duplicate_custom_tool_call_events(self) -> None:
        hooks, _ = load_hook_module()
        seen_item_ids: set[str] = set()
        pending_tool_items: dict[str, tuple[int, dict]] = {}

        added = {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "id": "call_apply_patch",
                "call_id": "call_apply_patch",
                "type": "custom_tool_call",
                "name": "apply_patch",
                "input": "*** Begin Patch",
                "status": "in_progress",
            },
        }
        completed = {
            "type": "response.completed",
            "response": {
                "id": "resp_1",
                "status": "completed",
                "output": [
                    {
                        "id": "call_apply_patch",
                        "call_id": "call_apply_patch",
                        "type": "custom_tool_call",
                        "name": "apply_patch",
                        "input": "*** Begin Patch",
                        "status": "completed",
                    }
                ],
            },
        }

        hooks._remember_stream_output_item_ids(added, seen_item_ids, pending_tool_items)
        synthetic_events = hooks._synthesized_missing_completed_tool_events(
            completed,
            seen_item_ids,
            pending_tool_items,
        )

        self.assertEqual(len(synthetic_events), 1)
        event = jsonable_stream_chunk(synthetic_events[0])
        self.assertEqual(event["type"], "response.output_item.done")
        self.assertEqual(event["item"]["type"], "custom_tool_call")
        self.assertEqual(event["item"]["name"], "apply_patch")
        self.assertEqual(pending_tool_items, {})
        self.assertIn("call_apply_patch", seen_item_ids)

    def test_completed_stream_output_matches_done_tool_call_by_call_id_alias(self) -> None:
        hooks, _ = load_hook_module()
        seen_item_ids: set[str] = set()
        pending_tool_items: dict[str, tuple[int, dict]] = {}

        done = {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": "fc_exec",
                "call_id": "call_exec",
                "type": "function_call",
                "name": "exec_command",
                "arguments": "{\"cmd\":\"git push origin main\"}",
                "status": "completed",
            },
        }
        completed = {
            "type": "response.completed",
            "response": {
                "id": "resp_1",
                "status": "completed",
                "output": [
                    {
                        "call_id": "call_exec",
                        "type": "function_call",
                        "name": "exec_command",
                        "arguments": "{\"cmd\":\"git push origin main\"}",
                        "status": "completed",
                    }
                ],
            },
        }

        hooks._remember_stream_output_item_ids(done, seen_item_ids, pending_tool_items)
        synthetic_events = hooks._synthesized_missing_completed_tool_events(
            completed,
            seen_item_ids,
            pending_tool_items,
        )

        self.assertEqual(synthetic_events, [])
        self.assertIn("fc_exec", seen_item_ids)
        self.assertIn("call_exec", seen_item_ids)

    def test_completed_stream_output_done_inherits_pending_tool_item_id(self) -> None:
        hooks, _ = load_hook_module()
        seen_item_ids: set[str] = set()
        pending_tool_items: dict[str, tuple[int, dict]] = {}

        added = {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "id": "fc_exec",
                "call_id": "call_exec",
                "type": "function_call",
                "name": "exec_command",
                "arguments": "",
                "status": "in_progress",
            },
        }
        completed = {
            "type": "response.completed",
            "response": {
                "id": "resp_1",
                "status": "completed",
                "output": [
                    {
                        "call_id": "call_exec",
                        "type": "function_call",
                        "name": "exec_command",
                        "arguments": "{\"cmd\":\"git push origin main\"}",
                        "status": "completed",
                    }
                ],
            },
        }

        hooks._remember_stream_output_item_ids(added, seen_item_ids, pending_tool_items)
        synthetic_events = hooks._synthesized_missing_completed_tool_events(
            completed,
            seen_item_ids,
            pending_tool_items,
        )

        self.assertEqual(len(synthetic_events), 1)
        event = jsonable_stream_chunk(synthetic_events[0])
        self.assertEqual(event["type"], "response.output_item.done")
        self.assertEqual(event["item"]["id"], "fc_exec")
        self.assertEqual(event["item"]["call_id"], "call_exec")
        self.assertEqual(pending_tool_items, {})
        self.assertIn("fc_exec", seen_item_ids)
        self.assertIn("call_exec", seen_item_ids)

    async def test_nonstreaming_refusal_retries_same_model_with_forced_tool_choice(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                return {
                    "output": [
                        {
                            "type": "image_generation_call",
                            "result": VALID_IMAGE_RESULT,
                        }
                    ]
                }

        proxy_server.llm_router = FakeRouter()
        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "画一张图：一只猫在桌上写字。"}],
            "tools": [{"type": "image_generation"}],
            "tool_choice": "auto",
            "stream": False,
        }
        original = {"output_text": "IMAGEGEN_RESULT status=FAIL blocker=IMAGEGEN_TOOL_UNAVAILABLE"}

        response = await hook.async_post_call_success_deployment_hook(request_data, original, call_type=None)

        self.assertEqual(response["output"][0]["type"], "image_generation_call")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["model"], "default-chat")
        self.assertEqual(calls[0]["tool_choice"], {"type": "image_generation"})
        self.assertFalse(calls[0]["stream"])
        self.assertNotIn("api_base", calls[0])
        self.assertNotIn("provider", calls[0])

    async def test_nonstreaming_refusal_forces_current_deployment_and_preserves_edit_image(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                return {
                    "output": [
                        {
                            "type": "image_generation_call",
                            "result": VALID_IMAGE_RESULT,
                        }
                    ]
                }

        proxy_server.llm_router = FakeRouter()
        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "model_info": {"id": "route-a", "route_key": "route-a-key", "order": 1},
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "edit this image"},
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64,abc",
                        },
                    ],
                }
            ],
            "tools": [{"type": "image_generation"}],
            "tool_choice": "auto",
            "stream": False,
        }
        original = {"output_text": "IMAGEGEN_RESULT status=FAIL blocker=IMAGEGEN_TOOL_UNAVAILABLE"}

        response = await hook.async_post_call_success_deployment_hook(request_data, original, call_type=None)

        self.assertEqual(response["output"][0]["type"], "image_generation_call")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["input"], request_data["input"])
        self.assertEqual(calls[0]["tool_choice"], {"type": "image_generation"})
        self.assertNotIn("_excluded_deployment_ids", calls[0])
        self.assertEqual(calls[0]["_target_order"], 1)
        self.assertEqual(
            calls[0][hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY],
            ["route-a"],
        )
        self.assertEqual(
            calls[0]["litellm_metadata"][hooks._IMAGE_GENERATION_TOOL_FALLBACK_ATTEMPTS_METADATA_KEY],
            1,
        )

    async def test_nonstreaming_refusal_runs_one_forced_probe_despite_prior_counter(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                return {"output": [{"type": "image_generation_call", "result": VALID_IMAGE_RESULT}]}

        proxy_server.llm_router = FakeRouter()
        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "画一张图"}],
            "tools": [{"type": "image_generation"}],
            "tool_choice": "auto",
            "stream": False,
            "litellm_metadata": {
                hooks._IMAGE_GENERATION_TOOL_FALLBACK_ATTEMPTS_METADATA_KEY: 3,
            },
        }
        original = {"output_text": "IMAGEGEN_RESULT status=FAIL blocker=IMAGEGEN_TOOL_UNAVAILABLE"}

        response = await hook.async_post_call_success_deployment_hook(
            request_data,
            original,
            call_type=None,
        )

        self.assertEqual(response["output"][0]["type"], "image_generation_call")
        self.assertEqual(len(calls), 1)

    async def test_streaming_refusal_retries_same_model_with_forced_tool_choice(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def original_stream():
            yield {"type": "response.output_text.delta", "delta": "IMAGEGEN_RESULT status=FAIL "}
            yield {"type": "response.output_text.delta", "delta": "blocker=IMAGEGEN_TOOL_UNAVAILABLE"}

        async def fallback_stream():
            yield {"type": "image_generation_call", "result": VALID_IMAGE_RESULT}

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                return fallback_stream()

        proxy_server.llm_router = FakeRouter()
        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "画一张图：一只猫在桌上写字。"}],
            "tools": [{"type": "image_generation"}],
            "tool_choice": "auto",
            "stream": True,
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
        self.assertEqual(calls[0]["tool_choice"], {"type": "image_generation"})
        self.assertTrue(calls[0]["stream"])

    async def test_streaming_temporary_error_before_content_replays_via_router(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class ProviderConcurrencyError(Exception):
            pass

        error = ProviderConcurrencyError(
            "stream disconnected before completion: Concurrency limit exceeded for account, please retry later"
        )

        async def original_stream():
            yield {"type": "response.created", "response": {"id": "resp-original"}}
            raise error

        async def fallback_stream():
            yield {"type": "response.output_text.delta", "delta": "fallback ok"}

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                self.seen_model_name = model_name
                self.seen_team_id = team_id
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "order1-a"},
                    },
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "order1-b"},
                    },
                ]

            async def aresponses(self, **payload):
                calls.append(payload)
                return fallback_stream()

        router = FakeRouter()
        proxy_server.llm_router = router
        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Say pong only."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
            "metadata": {"user_api_key_team_id": "team-a"},
        }

        chunks = [
            chunk
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=original_stream(),
                request_data=request_data,
            )
        ]

        # The turn is opened by the router before any route answers.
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
        self.assertEqual(calls[0]["input"], request_data["input"])
        self.assertTrue(calls[0]["stream"])
        self.assertEqual(calls[0]["_target_order"], 1)
        # The default same-route retry budget is zero: after the first
        # recoverable failure, advance directly to the verified peer.
        self.assertEqual(calls[0]["_excluded_deployment_ids"], ["order1-a"])
        self.assertEqual(
            calls[0]["_young_router_verified_fallback_deployment_ids"],
            ["order1-b"],
        )
        self.assertTrue(calls[0]["litellm_metadata"][hooks._STREAM_ERROR_FALLBACK_METADATA_KEY])
        self.assertNotIn("metadata", calls[0])
        self.assertEqual(router.seen_model_name, "default-chat")
        self.assertEqual(router.seen_team_id, "team-a")
        self.assertEqual(error.failed_deployment_id, "order1-a")
        self.assertEqual(error.failed_deployment_order, 1)
        self.assertTrue(hooks._should_retry_same_deployment_before_fallback(error))
        self.assertFalse(hasattr(error, "excluded_deployment_ids"))
        self.assertEqual(error.num_retries, 0)


    async def test_guarded_stream_delivers_deferred_registry_tool_call(self) -> None:
        """A tool from a non-leading ``additional_tools`` item is declared.

        Codex sends its always-on registry first and appends the deferred one
        -- the tools reachable only after a ``tool_search`` -- behind the
        conversation it belongs to.  The undeclared-tool guard read only the
        leading run, so it judged every deferred call a protocol violation and
        answered with ``response.failed``; the client then saw "The model
        called ``view_image``, which this request never declared" and the turn
        ended with the tool never running.  The bridge had already forwarded
        the tool upstream, so the request's declaration is what has to be
        read wherever it appears.
        """

        hooks, _ = load_hook_module()

        async def upstream_stream():
            yield {
                "type": "response.created",
                "response": {
                    "id": "resp_deferred",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_shot",
                    "call_id": "call_shot",
                    "name": "view_image",
                    "arguments": '{"path":"/tmp/shot.png"}',
                    "status": "in_progress",
                },
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_shot",
                    "call_id": "call_shot",
                    "name": "view_image",
                    "arguments": '{"path":"/tmp/shot.png"}',
                    "status": "completed",
                },
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_deferred",
                    "object": "response",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_shot",
                            "call_id": "call_shot",
                            "name": "view_image",
                            "arguments": '{"path":"/tmp/shot.png"}',
                            "status": "completed",
                        }
                    ],
                },
            }

        request_data = {
            "call_type": "aresponses",
            "model": "balanced-chat",
            "stream": True,
            "client_metadata": {"x-codex-turn-metadata": '{"request_kind":"turn"}'},
            "tools": [
                {
                    "type": "namespace",
                    "name": "functions",
                    "tools": [{"type": "function", "name": "exec_command"}],
                }
            ],
            "input": [
                {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "Be helpful."}],
                },
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Look at the screenshot."}],
                },
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [
                        {
                            "type": "namespace",
                            "name": "functions",
                            "tools": [{"type": "function", "name": "view_image"}],
                        }
                    ],
                },
            ],
        }

        # The start buffer is where the guard runs: the real stream released it
        # on the call's own ``output_item.added`` frame, so the rejected call is
        # read from the buffer rather than from a later live frame.
        start_buffer = [
            {
                "type": "response.created",
                "response": {
                    "id": "resp_deferred",
                    "object": "response",
                    "status": "in_progress",
                    "output": [],
                },
            },
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_shot",
                    "call_id": "call_shot",
                    "name": "view_image",
                    "arguments": '{"path":"/tmp/shot.png"}',
                    "status": "in_progress",
                },
            },
        ]

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                start_buffer,
                upstream_stream(),
                request_data,
            )
        ]

        # The call reaches the client, which is the only party that can run it.
        self.assertNotIn("response.failed", [chunk["type"] for chunk in chunks])
        self.assertEqual(chunks[1]["item"]["name"], "view_image")
        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertEqual(chunks[-1]["response"]["output"][0]["name"], "view_image")

    def test_queued_reasoning_item_announces_its_summary_part(self) -> None:
        """A thinking route's item must state the summary array a client fills.

        LiteLLM's Chat-to-Responses iterator builds a reasoning item from a
        delta that carries only ``reasoning_content``: the ``output_item.added``
        frame it queues states ``id``/``type``/``status`` and no ``summary``, and
        the ``reasoning_summary_part.added`` frame that opens summary index 0 is
        never queued at all.  The Codex desktop app renders a summary delta only
        into an item that announced that array, so a route that streamed its
        thinking lost it from the thinking block -- MiniMax answered with its
        thinking under the answer, while DeepSeek happened to survive.  The
        frames are restated here so every thinking route reaches the client in
        the shape this proxy's own chat bridge already produces.
        """

        hooks, _ = load_hook_module()
        responses_module = types.ModuleType("litellm.responses")
        bridge_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation"
        )
        streaming_module = types.ModuleType(
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        )

        class QueuedItem:
            def __init__(self, payload):
                self.__dict__.update(payload)

            def get(self, key, default=None):
                return self.__dict__.get(key, default)

        class LiteLLMCompletionStreamingIterator:
            def _ensure_output_item_for_chunk(self, chunk):
                self.sent_output_item_added_event = True
                # Exactly what the stock iterator queues for a thinking delta:
                # no ``summary`` key on the item, and no part frame beside it.
                self._pending_response_events.append(
                    QueuedItem(
                        {
                            "type": "response.output_item.added",
                            "output_index": 0,
                            "item": QueuedItem(
                                {
                                    "id": "rs_think",
                                    "type": "reasoning",
                                    "status": "in_progress",
                                }
                            ),
                        }
                    )
                )

        LiteLLMCompletionStreamingIterator.__init__ = lambda self: setattr(
            self, "_pending_response_events", []
        )
        streaming_module.LiteLLMCompletionStreamingIterator = LiteLLMCompletionStreamingIterator
        sys.modules["litellm.responses"] = responses_module
        sys.modules["litellm.responses.litellm_completion_transformation"] = bridge_module
        sys.modules[
            "litellm.responses.litellm_completion_transformation.streaming_iterator"
        ] = streaming_module

        hooks._install_responses_completion_stream_patch()
        iterator = LiteLLMCompletionStreamingIterator()
        iterator._ensure_output_item_for_chunk(
            {"choices": [{"delta": {"reasoning_content": "thinking"}}]}
        )

        pending = iterator._pending_response_events
        item = pending[0].get("item")
        self.assertEqual(item.get("summary"), [])
        part = pending[1]
        self.assertEqual(part.get("type"), "response.reasoning_summary_part.added")
        self.assertEqual(part.get("item_id"), "rs_think")
        self.assertEqual(part.get("output_index"), 0)
        self.assertEqual(part.get("summary_index"), 0)
