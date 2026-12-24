from __future__ import annotations

from hook_test_utils import *


class RequiredToolCallResponseTests(HookTestCase):
    """A root that still owes its descendants cannot end on a text answer."""

    @staticmethod
    def _root_request() -> dict:
        return {
            "call_type": "aresponses",
            "model": "default-chat",
            "stream": True,
            "model_info": {"supports_responses_web_search": False},
            "instructions": "Keep the requested implementation complete and tested.",
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [
                        {
                            "type": "namespace",
                            "name": "collaboration",
                            "tools": [
                                {"type": "function", "name": "list_agents"},
                                {"type": "function", "name": "interrupt_agent"},
                                {"type": "function", "name": "spawn_agent"},
                            ],
                        }
                    ],
                },
                {
                    "role": "developer",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "You are `/root`, the primary agent in a team of agents.",
                        }
                    ],
                },
                {"role": "user", "content": "Implement the change."},
                {
                    "type": "function_call",
                    "call_id": "call-spawn",
                    "name": "spawn_agent",
                    "namespace": "collaboration",
                    "arguments": '{"task_name":"audit","message":"check"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-spawn",
                    "output": '{"agent_name":"/root/audit"}',
                },
            ],
            "tools": [],
        }

    @classmethod
    def _wait_agent_request(cls) -> dict:
        request = cls._root_request()
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        request["input"][0]["tools"][0]["tools"].extend(
            [
                {"type": "function", "name": "followup_task"},
                {"type": "function", "name": "wait_agent"},
            ]
        )
        request["input"].extend(
            [
                {
                    "type": "function_call",
                    "call_id": "call-before-resume",
                    "name": "list_agents",
                    "namespace": "collaboration",
                    "arguments": '{"path_prefix":"/root"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-before-resume",
                    "output": json.dumps(
                        {
                            "agents": [
                                {"agent_name": "/root", "agent_status": "running"},
                                {"agent_name": "/root/audit", "agent_status": "interrupted"},
                            ]
                        }
                    ),
                },
                {
                    "type": "function_call",
                    "call_id": "call-resume",
                    "name": "followup_task",
                    "namespace": "collaboration",
                    "arguments": '{"target":"/root/audit","message":"Continue the work."}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-resume",
                    "output": '{"status":"running"}',
                },
                {
                    "type": "function_call",
                    "call_id": "call-running",
                    "name": "list_agents",
                    "namespace": "collaboration",
                    "arguments": '{"path_prefix":"/root"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-running",
                    "output": json.dumps(
                        {
                            "agents": [
                                {"agent_name": "/root", "agent_status": "running"},
                                {"agent_name": "/root/audit", "agent_status": "running"},
                            ]
                        }
                    ),
                },
            ]
        )
        return request

    @classmethod
    def _active_list_agents_request(cls) -> dict:
        request = cls._root_request()
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        request["input"].extend(
            [
                {
                    "type": "function_call",
                    "call_id": "call-active-list",
                    "name": "list_agents",
                    "namespace": "collaboration",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-active-list",
                    "output": json.dumps(
                        {
                            "agents": [
                                {
                                    "agent_name": "/root/audit",
                                    "agent_status": "running",
                                }
                            ]
                        }
                    ),
                },
            ]
        )
        return request

    async def _contract_request(self) -> tuple[object, dict]:
        hooks, _ = load_hook_module()
        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            self._root_request(),
            call_type="aresponses",
        )
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            {"type": "function", "name": "list_agents"},
            modified.get("tool_choice"),
        )
        return hooks, modified

    @staticmethod
    def _message_stream(text: str):
        message = {
            "id": "msg-answer",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
        terminal = {
            "id": "resp-answer",
            "object": "response",
            "status": "completed",
            "output": [message],
            "usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
        }

        async def stream():
            yield {"type": "response.created", "response": {"id": "resp-answer"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {**message, "status": "in_progress", "content": []},
            }
            yield {
                "type": "response.output_text.delta",
                "item_id": "msg-answer",
                "output_index": 0,
                "content_index": 0,
                "delta": text,
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": message,
            }
            yield {"type": "response.completed", "response": terminal}

        return stream()

    @staticmethod
    def _reasoning_then_message_stream(text: str):
        reasoning_item = {
            "id": "rs-reasoning",
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "thinking"}],
        }
        message = {
            "id": "msg-answer",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
        terminal = {
            "id": "resp-answer",
            "object": "response",
            "status": "completed",
            "output": [reasoning_item, message],
            "usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
        }

        async def stream():
            yield {"type": "response.created", "response": {"id": "resp-answer"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "rs-reasoning",
                    "type": "reasoning",
                    "summary": [],
                },
            }
            yield {
                "type": "response.reasoning_summary_part.added",
                "item_id": "rs-reasoning",
                "output_index": 0,
                "summary_index": 0,
                "part": {"type": "summary_text", "text": ""},
            }
            yield {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "rs-reasoning",
                "output_index": 0,
                "summary_index": 0,
                "delta": "thinking",
            }
            yield {
                "type": "response.reasoning_summary_text.done",
                "item_id": "rs-reasoning",
                "output_index": 0,
                "summary_index": 0,
                "text": "thinking",
            }
            yield {
                "type": "response.reasoning_summary_part.done",
                "item_id": "rs-reasoning",
                "output_index": 0,
                "summary_index": 0,
                "part": {"type": "summary_text", "text": "thinking"},
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": reasoning_item,
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {**message, "status": "in_progress", "content": []},
            }
            yield {
                "type": "response.content_part.added",
                "item_id": "msg-answer",
                "output_index": 1,
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
            }
            first_fragment = text[:5]
            second_fragment = text[5:]
            for fragment in (first_fragment, second_fragment):
                if not fragment:
                    continue
                yield {
                    "type": "response.output_text.delta",
                    "item_id": "msg-answer",
                    "output_index": 1,
                    "content_index": 0,
                    "delta": fragment,
                }
            yield {
                "type": "response.output_text.done",
                "item_id": "msg-answer",
                "output_index": 1,
                "content_index": 0,
                "text": text,
            }
            yield {
                "type": "response.content_part.done",
                "item_id": "msg-answer",
                "output_index": 1,
                "content_index": 0,
                "part": {"type": "output_text", "text": text, "annotations": []},
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": message,
            }
            yield {"type": "response.completed", "response": terminal}

        return stream()

    async def test_an_ignored_descendant_call_closes_as_commentary(self) -> None:
        hooks, request = await self._contract_request()
        from young_router.proxy import codex_edit_replay

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream('::browser-complete{title="done"}'),
                request,
            )
        ]

        item_phases = [
            chunk.get("item", {}).get("phase")
            for chunk in chunks
            if chunk.get("type") in {"response.output_item.added", "response.output_item.done"}
        ]
        self.assertEqual(["commentary", "commentary"], item_phases)
        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        response = terminal["response"]
        self.assertIs(False, response["end_turn"])
        messages = [
            item for item in response["output"] if item.get("type") == "message"
        ]
        self.assertTrue(messages)
        self.assertTrue(all(item.get("phase") == "commentary" for item in messages))
        self.assertIn(
            codex_edit_replay.REQUIRED_CALL_CONTINUATION_MESSAGE,
            [item["content"][0]["text"] for item in messages],
        )

    async def test_repeated_exact_list_agents_transcript_is_repaired_to_a_real_call(self) -> None:
        hooks, _ = load_hook_module()

        contract = hooks._codex_contract_module
        request = self._root_request()
        request["request_id"] = "req-progress-stream-choice"
        request["reasoning"] = {"effort": "none"}
        transcript = '[{"name":"list_agents","parameters":{}}]'
        request["input"].extend(
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": transcript}],
            }
            for _ in range(2)
        )
        modified = contract.with_progress_message_contract(request)
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            modified["tool_choice"], {"type": "function", "name": "list_agents"}
        )

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream(transcript),
                request,
            )
        ]

        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        tool_items = [
            item
            for item in terminal["response"]["output"]
            if item.get("type") in {"function_call", "custom_tool_call"}
        ]
        self.assertEqual(len(tool_items), 1)
        self.assertEqual(tool_items[0]["name"], "list_agents")
        self.assertEqual(tool_items[0]["namespace"], "collaboration")
        self.assertEqual(tool_items[0]["arguments"], "{}")
        self.assertEqual(
            [
                chunk["type"]
                for chunk in chunks
                if chunk.get("type") in {
                    "response.output_item.added",
                    "response.output_item.done",
                }
            ],
            ["response.output_item.added", "response.output_item.done"],
        )
        self.assertFalse(
            [chunk for chunk in chunks if chunk.get("type") == "response.output_text.delta"]
        )

    async def test_first_exact_lifecycle_call_is_not_streamed_as_text(self) -> None:
        hooks, request = await self._contract_request()
        transcript = '[{"name":"list_agents","parameters":{}}]'

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream(transcript),
                request,
            )
        ]

        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        tool_items = [
            item
            for item in terminal["response"]["output"]
            if item.get("type") == "function_call"
        ]
        self.assertEqual(len(tool_items), 1)
        self.assertEqual(tool_items[0]["name"], "list_agents")
        self.assertEqual(tool_items[0]["namespace"], "collaboration")
        self.assertFalse(
            [chunk for chunk in chunks if chunk.get("type") == "response.output_text.delta"]
        )

    async def test_first_wait_agent_call_is_not_streamed_as_text(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._wait_agent_request()
        modified = contract.with_descendant_cleanup_barrier(request)
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tool_choice"], {"type": "function", "name": "wait_agent"})
        transcript = '[{"name":"wait_agent","parameters":{"timeout_ms":120000}}]'

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream(transcript),
                modified,
            )
        ]

        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        tool_items = [
            item
            for item in terminal["response"]["output"]
            if item.get("type") == "function_call"
        ]
        self.assertEqual(len(tool_items), 1)
        self.assertEqual(tool_items[0]["name"], "wait_agent")
        self.assertEqual(tool_items[0]["namespace"], "collaboration")
        self.assertEqual(json.loads(tool_items[0]["arguments"]), {"timeout_ms": 120000})
        self.assertFalse(
            [chunk for chunk in chunks if chunk.get("type") == "response.output_text.delta"]
        )

    async def test_wait_agent_call_after_reasoning_is_not_streamed_as_text(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._wait_agent_request()
        modified = contract.with_descendant_cleanup_barrier(request)
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            modified["tool_choice"],
            {"type": "function", "name": "wait_agent"},
        )
        transcript = (
            '[\n\n\t\t{\n\t\t\t"name": "wait_agent",\n\t\t\t"parameters": {\n'
            '\t\t\t\t"timeout_ms": 180000\n\t\t\t}\n\t\t}\n\t]'
        )

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._reasoning_then_message_stream(transcript),
                modified,
            )
        ]

        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        tool_items = [
            item
            for item in terminal["response"]["output"]
            if item.get("type") == "function_call"
        ]
        self.assertEqual(len(tool_items), 1)
        self.assertEqual(tool_items[0]["name"], "wait_agent")
        self.assertEqual(tool_items[0]["namespace"], "collaboration")
        self.assertEqual(json.loads(tool_items[0]["arguments"]), {"timeout_ms": 180000})
        self.assertFalse(
            [chunk for chunk in chunks if chunk.get("type") == "response.output_text.delta"]
        )
        self.assertFalse(
            [
                chunk
                for chunk in chunks
                if chunk.get("type") in {
                    "response.output_item.added",
                    "response.output_item.done",
                }
                and chunk.get("item", {}).get("id") == "msg-answer"
            ]
        )

    async def test_a_wait_timeout_lets_the_root_return_a_final_answer(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._wait_agent_request()
        request["input"].extend(
            [
                {
                    "type": "function_call",
                    "call_id": "call-wait-timeout",
                    "name": "wait_agent",
                    "namespace": "collaboration",
                    "arguments": '{"timeout_ms":180000}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-wait-timeout",
                    "output": json.dumps(
                        {"message": "Wait timed out.", "timed_out": True}
                    ),
                },
            ]
        )

        # The root has already waited once. A timeout means the child has not
        # reported yet; it must not turn every subsequent wrap-up attempt into
        # another forced wait_agent call.
        self.assertIsNone(contract.required_tool_call_choice(request))
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream("The report is complete."),
                request,
            )
        ]
        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        messages = [
            item
            for item in terminal["response"]["output"]
            if item.get("type") == "message"
        ]
        self.assertEqual("The report is complete.", messages[0]["content"][0]["text"])
        self.assertNotEqual("commentary", messages[0].get("phase"))
        self.assertNotIn("end_turn", terminal["response"])

    async def test_the_wait_continuation_names_wait_agent(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        from young_router.proxy import codex_edit_replay

        request = self._wait_agent_request()
        modified = contract.with_descendant_cleanup_barrier(request)
        self.assertIsNotNone(modified)
        assert modified is not None

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream("The report is complete."),
                modified,
            )
        ]
        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        texts = [
            part.get("text")
            for item in terminal["response"]["output"]
            if item.get("type") == "message"
            for part in item.get("content") or []
            if isinstance(part, dict)
        ]
        self.assertIn(codex_edit_replay.WAIT_AGENT_CONTINUATION_MESSAGE, texts)

    async def test_generic_required_list_agents_call_is_repaired_after_reasoning(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._active_list_agents_request()
        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "active_descendants",
        )
        modified = contract.with_descendant_cleanup_barrier(request)
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tool_choice"], "required")
        transcript = '[{"name":"list_agents","parameters":{}}]'

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._reasoning_then_message_stream(transcript),
                modified,
            )
        ]

        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        tool_items = [
            item
            for item in terminal["response"]["output"]
            if item.get("type") == "function_call"
        ]
        self.assertEqual(len(tool_items), 1)
        self.assertEqual(tool_items[0]["name"], "list_agents")
        self.assertEqual(tool_items[0]["namespace"], "collaboration")
        self.assertEqual(tool_items[0]["arguments"], "{}")
        self.assertFalse(
            [chunk for chunk in chunks if chunk.get("type") == "response.output_text.delta"]
        )
        self.assertFalse(
            [
                chunk
                for chunk in chunks
                if chunk.get("type") in {
                    "response.output_item.added",
                    "response.output_item.done",
                }
                and chunk.get("item", {}).get("id") == "msg-answer"
            ]
        )

    async def test_textual_tool_search_call_is_recovered_under_required_barrier(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hosted_tool_search = {
            "type": "tool_search",
            "execution": "client",
            "description": "Search deferred tools.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "number"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        }
        bridged_tool_search = {
            "type": "function",
            "name": "tool_search",
            "parameters": {"type": "object"},
        }
        declaration_variants = (
            ("hosted_top_level", lambda request: request["tools"].append(hosted_tool_search)),
            (
                "hosted_additional_tools",
                lambda request: request["input"][0]["tools"].append(hosted_tool_search),
            ),
            ("bridged_function", lambda request: request["tools"].append(bridged_tool_search)),
        )
        transcript_variants = (
            (
                "thread_shape",
                '[\n\n  {  "name": "tool_search",\n    "parameters": {"query":"goal progress update"}\n\n  }\n]',
                {"query": "goal progress update"},
            ),
            (
                "with_limit",
                '[{"name":"tool_search","parameters":{"query":"goal progress update","limit":8}}]',
                {"query": "goal progress update", "limit": 8},
            ),
            (
                "fenced",
                '```json\n[{"name":"tool_search","parameters":{"query":"goal progress update"}}]\n```',
                {"query": "goal progress update"},
            ),
        )
        for declaration_name, add_declaration in declaration_variants:
            for transcript_name, transcript, expected_arguments in transcript_variants:
                with self.subTest(
                    declaration=declaration_name,
                    transcript=transcript_name,
                ):
                    request = self._active_list_agents_request()
                    add_declaration(request)
                    self.assertTrue(contract.declares_tool_search(request))
                    modified = contract.with_descendant_cleanup_barrier(request)
                    self.assertIsNotNone(modified)
                    assert modified is not None
                    self.assertEqual(modified["tool_choice"], "required")

                    chunks = [
                        chunk
                        async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                            None,
                            self._reasoning_then_message_stream(transcript),
                            modified,
                        )
                    ]

                    terminal = chunks[-1]
                    self.assertEqual("response.completed", terminal["type"])
                    self.assertIs(False, terminal["response"]["end_turn"])
                    self.assertFalse(
                        [
                            chunk
                            for chunk in chunks
                            if chunk.get("type") == "response.output_text.delta"
                        ]
                    )
                    output = terminal["response"]["output"]
                    tool_search_calls = [
                        item
                        for item in output
                        if item.get("type") == "tool_search_call"
                    ]
                    self.assertEqual(len(tool_search_calls), 1)
                    call = tool_search_calls[0]
                    self.assertEqual(call["execution"], "client")
                    self.assertEqual(call["status"], "completed")
                    self.assertEqual(call["arguments"], expected_arguments)
                    self.assertTrue(str(call["call_id"]).startswith("call_recovered_"))
                    self.assertFalse(
                        [item for item in output if item.get("type") == "message"]
                    )
                    self.assertEqual(
                        [
                            chunk["type"]
                            for chunk in chunks
                            if chunk.get("type")
                            in {"response.output_item.added", "response.output_item.done"}
                            and chunk.get("item", {}).get("type") == "tool_search_call"
                        ],
                        ["response.output_item.added", "response.output_item.done"],
                    )

    async def test_textual_tool_search_is_not_recovered_outside_a_required_barrier(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hosted_tool_search = {"type": "tool_search", "execution": "client"}
        transcript = '[{"name":"tool_search","parameters":{"query":"goal progress update"}}]'

        cases = []
        undeclared = self._active_list_agents_request()
        cases.append(("undeclared_tool_search", contract.with_descendant_cleanup_barrier(undeclared)))
        named = self._root_request()
        named["tools"] = [hosted_tool_search]
        named_modified = contract.with_descendant_cleanup_barrier(named)
        self.assertEqual(named_modified.get("tool_choice"), {"type": "function", "name": "list_agents"})
        cases.append(("named_lifecycle_barrier", named_modified))

        for case_name, modified in cases:
            with self.subTest(case=case_name):
                assert modified is not None
                chunks = [
                    chunk
                    async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                        None,
                        self._message_stream(transcript),
                        modified,
                    )
                ]
                terminal = chunks[-1]
                self.assertEqual("response.completed", terminal["type"])
                self.assertIs(False, terminal["response"]["end_turn"])
                self.assertFalse(
                    [
                        item
                        for item in terminal["response"]["output"]
                        if item.get("type") == "tool_search_call"
                    ]
                )
                self.assertEqual(
                    transcript,
                    "".join(
                        chunk.get("delta", "")
                        for chunk in chunks
                        if chunk.get("type") == "response.output_text.delta"
                    ),
                )

    async def test_textual_tool_search_recovery_rejects_invalid_parameters(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        invalid_transcripts = (
            '[{"name":"tool_search","parameters":{}}]',
            '[{"name":"tool_search","parameters":{"query":"   "}}]',
            '[{"name":"tool_search","parameters":{"query":"x","extra":true}}]',
            '[{"name":"tool_search","parameters":{"query":"x","limit":0}}]',
            '[{"name":"tool_search","parameters":{"query":"x","limit":1.5}}]',
            '[{"name":"tool_search","parameters":{"query":"x","query":"y"}}]',
            '[{"name":"tool_search","parameters":{"query":"x"}},{"name":"tool_search","parameters":{"query":"y"}}]',
        )
        for transcript in invalid_transcripts:
            with self.subTest(transcript=transcript):
                request = self._active_list_agents_request()
                request["tools"] = [{"type": "tool_search", "execution": "client"}]
                modified = contract.with_descendant_cleanup_barrier(request)
                self.assertIsNotNone(modified)
                assert modified is not None
                chunks = [
                    chunk
                    async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                        None,
                        self._message_stream(transcript),
                        modified,
                    )
                ]
                terminal = chunks[-1]
                self.assertEqual("response.completed", terminal["type"])
                self.assertIs(False, terminal["response"]["end_turn"])
                self.assertFalse(
                    [
                        item
                        for item in terminal["response"]["output"]
                        if item.get("type") == "tool_search_call"
                    ]
                )

    async def test_reasoning_then_plain_message_still_streams_after_lifecycle_gate(self) -> None:
        hooks, request = await self._contract_request()
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        text = "still working"

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._reasoning_then_message_stream(text),
                request,
            )
        ]

        deltas = [
            chunk.get("delta", "")
            for chunk in chunks
            if chunk.get("type") == "response.output_text.delta"
        ]
        self.assertEqual("".join(deltas), text)
        message_item_ids = [
            chunk.get("item", {}).get("id")
            for chunk in chunks
            if chunk.get("type") in {
                "response.output_item.added",
                "response.output_item.done",
            }
            and chunk.get("item", {}).get("type") == "message"
        ]
        self.assertEqual(["msg-answer", "msg-answer"], message_item_ids)
        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        self.assertIs(False, terminal["response"]["end_turn"])

    async def test_unrepaired_lifecycle_transcript_streams_model_commentary(self) -> None:
        from young_router.proxy import codex_edit_replay

        transcript = '[{"name":"exec_command","parameters":{"cmd":"ls"}}]'
        for stream_name, stream_factory in (
            ("start_buffer", self._message_stream),
            ("after_reasoning", self._reasoning_then_message_stream),
        ):
            with self.subTest(stream=stream_name):
                hooks, request = await self._contract_request()
                chunks = [
                    chunk
                    async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                        None,
                        stream_factory(transcript),
                        request,
                    )
                ]

                terminal = chunks[-1]
                self.assertEqual("response.completed", terminal["type"])
                self.assertIs(False, terminal["response"]["end_turn"])
                self.assertEqual(
                    transcript,
                    "".join(
                        chunk.get("delta", "")
                        for chunk in chunks
                        if chunk.get("type") == "response.output_text.delta"
                    ),
                )
                message_frames = [
                    chunk
                    for chunk in chunks
                    if chunk.get("type") in {
                        "response.output_item.added",
                        "response.output_item.done",
                    }
                    and chunk.get("item", {}).get("id") == "msg-answer"
                ]
                self.assertEqual(
                    ["response.output_item.added", "response.output_item.done"],
                    [chunk["type"] for chunk in message_frames],
                )
                self.assertTrue(
                    all(chunk["item"].get("phase") == "commentary" for chunk in message_frames)
                )
                self.assertIn(
                    codex_edit_replay.REQUIRED_CALL_CONTINUATION_MESSAGE,
                    [
                        part.get("text")
                        for item in terminal["response"]["output"]
                        if item.get("type") == "message"
                        for part in item.get("content") or []
                        if isinstance(part, dict)
                    ],
                )

    async def test_nonempty_list_agents_transcript_is_not_repaired(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._root_request()
        request["request_id"] = "req-progress-nonempty-list-agents"
        request["reasoning"] = {"effort": "none"}
        transcript = '[{"name":"list_agents","parameters":{}}]'
        request["input"].extend(
            {"role": "assistant", "content": [{"type": "output_text", "text": transcript}]}
            for _ in range(2)
        )
        self.assertIsNotNone(contract.with_progress_message_contract(request))

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream('[{"name":"list_agents","parameters":{"extra":true}}]'),
                request,
            )
        ]

        terminal = chunks[-1]
        self.assertEqual("response.failed", terminal["type"])
        self.assertEqual(
            '[{"name":"list_agents","parameters":{"extra":true}}]',
            "".join(
                chunk.get("delta", "")
                for chunk in chunks
                if chunk.get("type") == "response.output_text.delta"
            ),
        )
        self.assertFalse(
            [item for item in terminal["response"]["output"] if item.get("type") == "function_call"]
        )

    async def test_repeated_exact_followup_task_is_repaired_after_restart(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._root_request()
        request["request_id"] = "req-progress-followup-task"
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        request["input"][0]["tools"][0]["tools"].append(
            {"type": "function", "name": "followup_task"}
        )
        request["input"].extend(
            [
                {
                    "type": "function_call",
                    "call_id": "call-list-before-restart",
                    "name": "list_agents",
                    "namespace": "collaboration",
                    "arguments": '{"path_prefix":"/root"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-list-before-restart",
                    "output": json.dumps(
                        {
                            "agents": [
                                {"agent_name": "/root", "agent_status": "running"},
                                {"agent_name": "/root/audit", "agent_status": "running"},
                            ]
                        }
                    ),
                },
                {
                    "type": "function_call",
                    "call_id": "call-list-after-restart",
                    "name": "list_agents",
                    "namespace": "collaboration",
                    "arguments": '{"path_prefix":"/root"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-list-after-restart",
                    "output": json.dumps(
                        {"agents": [{"agent_name": "/root", "agent_status": "running"}]}
                    ),
                },
            ]
        )
        parameters = {
            "target": "/root/audit",
            "message": "Continue the original investigation.",
        }
        transcript = json.dumps(
            [{"name": "followup_task", "parameters": parameters}],
            ensure_ascii=False,
        )
        request["input"].extend(
            {"role": "assistant", "content": [{"type": "output_text", "text": transcript}]}
            for _ in range(2)
        )
        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "interrupted_descendants",
        )
        modified = contract.with_progress_message_contract(request)
        self.assertIsNotNone(modified)

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream(transcript),
                request,
            )
        ]

        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        tool_items = [
            item
            for item in terminal["response"]["output"]
            if item.get("type") == "function_call"
        ]
        self.assertEqual(len(tool_items), 1)
        self.assertEqual(tool_items[0]["name"], "followup_task")
        self.assertEqual(tool_items[0]["namespace"], "collaboration")
        self.assertEqual(json.loads(tool_items[0]["arguments"]), parameters)
        self.assertFalse(
            [chunk for chunk in chunks if chunk.get("type") == "response.output_text.delta"]
        )

    async def test_two_ignored_descendant_calls_stop_the_replay(self) -> None:
        hooks, request = await self._contract_request()

        # Codex replays the model's commentary, not the terminal-only
        # continuation text, so the replay tail is the bound.
        request["input"] = [
            *request["input"],
            {
                "role": "assistant",
                "phase": "commentary",
                "content": [{"type": "output_text", "text": "progress one"}],
            },
            {
                "role": "assistant",
                "phase": "commentary",
                "content": [{"type": "output_text", "text": "progress two"}],
            },
        ]

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream("still working"),
                request,
            )
        ]

        self.assertEqual("response.failed", chunks[-1]["type"])
        error = chunks[-1]["response"]["error"]
        self.assertEqual("invalid_prompt", error["code"])
        self.assertIn("list_agents", error["message"])
        self.assertIn("continued the step twice", error["message"])

    async def test_a_descendant_call_the_route_makes_is_delivered(self) -> None:
        hooks, request = await self._contract_request()

        call = {
            "id": "fc-list",
            "call_id": "call-list",
            "type": "function_call",
            "name": "list_agents",
            "namespace": "collaboration",
            "arguments": '{"path_prefix":"/root"}',
            "status": "completed",
        }
        terminal = {
            "id": "resp-call",
            "object": "response",
            "status": "completed",
            "output": [call],
            "usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
        }

        async def stream():
            yield {"type": "response.created", "response": {"id": "resp-call"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {**call, "arguments": "", "status": "in_progress"},
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": call,
            }
            yield {"type": "response.completed", "response": terminal}

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                stream(),
                request,
            )
        ]

        self.assertEqual("response.completed", chunks[-1]["type"])
        response = chunks[-1]["response"]
        self.assertEqual([call], response["output"])
        self.assertNotIn("end_turn", response)
        self.assertFalse(
            any(
                item.get("type") == "message"
                and item.get("phase") == "commentary"
                for item in response["output"]
            )
        )

    async def test_descendant_final_releases_the_stream_after_a_running_snapshot(self) -> None:
        for api_base in ("https://api.openai.com/v1", "https://gateway.example/v1"):
            with self.subTest(api_base=api_base):
                hooks, _ = load_hook_module()
                request = self._root_request()
                request.update({"api_base": api_base, "tool_choice": "auto"})
                request["input"].extend([
                    {
                        "type": "function_call", "call_id": "call-list",
                        "name": "list_agents", "namespace": "collaboration",
                        "arguments": "{}",
                    },
                    {
                        "type": "function_call_output", "call_id": "call-list",
                        "output": json.dumps({"agents": [{
                            "agent_name": "/root/audit", "agent_status": "running",
                        }]}),
                    },
                    {
                        "type": "message", "role": "user",
                        "content": [{"type": "input_text", "text":
                            '<send_user_message_question_reply>\n'
                            '[{"questionItemId":"question-1","answer":"Continue"}]\n'
                            '</send_user_message_question_reply>\n'}],
                    },
                    {
                        "type": "agent_message", "id": "amsg_audit_final",
                        "author": "/root/audit", "recipient": "/root",
                        "content": [{"type": "input_text", "text":
                            "Message Type: FINAL_ANSWER\nTask name: /root\n"
                            "Sender: /root/audit\nPayload:\nAudit complete."}],
                    },
                ])
                modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
                    request, call_type="aresponses"
                )
                assert modified is not None
                self.assertEqual(modified["tool_choice"], "auto")
                self.assertIsNone(hooks._codex_contract_module.required_tool_call_choice(modified))

                chunks = [
                    chunk
                    async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                        None, self._message_stream("done"), modified
                    )
                ]
                self.assertEqual(chunks[-1]["type"], "response.completed")
                response = chunks[-1]["response"]
                self.assertNotIn("end_turn", response)
                self.assertEqual(len(response["output"]), 1)
                self.assertEqual(response["output"][0]["content"][0]["text"], "done")
                self.assertFalse(any(
                    item.get("phase") == "commentary"
                    for item in response["output"]
                ))

    async def test_a_clients_own_forced_choice_is_not_a_descendant_barrier(self) -> None:
        hooks, _ = load_hook_module()
        request = self._root_request()
        # No descendant history: the client's own named choice is the only
        # reason to call list_agents, and that is not the router's barrier.
        request["input"] = request["input"][:-2]
        request["tool_choice"] = {"type": "function", "name": "list_agents"}

        self.assertIsNone(
            hooks._codex_contract_module.required_tool_call_choice(request)
        )

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream("final answer"),
                request,
            )
        ]
        self.assertEqual("response.completed", chunks[-1]["type"])
        response = chunks[-1]["response"]
        self.assertNotIn("end_turn", response)
        self.assertFalse(
            any(item.get("phase") == "commentary" for item in response["output"])
        )

    async def test_an_explicit_none_choice_is_not_overridden(self) -> None:
        for choice in ("none", {"type": "none"}):
            with self.subTest(choice=choice):
                hooks, request = await self._contract_request()
                request["tool_choice"] = choice

                self.assertIsNone(
                    hooks._codex_contract_module.required_tool_call_choice(request)
                )

                chunks = [
                    chunk
                    async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                        None,
                        self._message_stream("final answer"),
                        request,
                    )
                ]
                self.assertEqual("response.completed", chunks[-1]["type"])
                response = chunks[-1]["response"]
                self.assertNotIn("end_turn", response)
                self.assertFalse(
                    any(
                        item.get("phase") == "commentary"
                        for item in response["output"]
                    )
                )

    async def test_the_replay_states_the_barrier_without_contract_metadata(self) -> None:
        hooks, _ = load_hook_module()
        request = self._root_request()

        self.assertIsNone(
            hooks._request_context_module._request_metadata_dict(
                request, "litellm_metadata"
            )
        )
        self.assertEqual(
            "list_agents",
            hooks._codex_contract_module.required_tool_call_choice(request),
        )
        # The replay says which call the lifecycle owes; the request half is
        # what puts it on the wire.  Without the metadata marker the state is
        # still readable from the calls, but the choice must actually be sent
        # for the response half to hold the answer open.
        request["tool_choice"] = {"type": "function", "name": "list_agents"}

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream("::browser-complete"),
                request,
            )
        ]
        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        self.assertIs(False, terminal["response"]["end_turn"])
        self.assertTrue(
            any(
                item.get("phase") == "commentary"
                for item in terminal["response"]["output"]
            )
        )

    async def test_a_barrier_the_wire_could_not_carry_keeps_the_answer(self) -> None:
        """A route that refused the forced choice never asked for the call.

        Official DeepSeek thinking rejects named and required choices, so the
        request side deliberately leaves ``tool_choice`` automatic while the
        lifecycle metadata still says the root owes an account.  The response
        side used to read that state as an ignored demand, convert the answer
        to commentary, and fail the turn as ``invalid_prompt`` (live
        2026-12-04).  The wire never asked for a call, so the text is the
        answer.
        """

        from young_router.proxy import codex_edit_replay

        hooks, _ = load_hook_module()
        request = self._root_request()
        request["litellm_params"] = {"api_base": "https://api.deepseek.com/v1"}
        request["reasoning"] = {"effort": "max"}
        request["tool_choice"] = "auto"
        request["input"].extend(
            [
                {
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": "progress one"}],
                },
                {
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": "progress two"}],
                },
            ]
        )

        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            request,
            call_type="aresponses",
        )
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual("auto", modified.get("tool_choice"))
        self.assertEqual(
            "snapshot_invalidated",
            modified["litellm_metadata"][
                hooks._CODEX_DESCENDANT_CLEANUP_METADATA_KEY
            ]["state"],
        )
        self.assertEqual(
            "list_agents",
            hooks._codex_contract_module.required_tool_call_choice(modified),
        )
        self.assertIsNone(
            hooks._codex_contract_module.required_tool_call_choice_on_wire(modified)
        )

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream("final answer"),
                modified,
            )
        ]
        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        response = terminal["response"]
        self.assertNotIn("end_turn", response)
        text_items = [
            item
            for item in response["output"]
            if item.get("type") == "message"
        ]
        self.assertTrue(text_items)
        self.assertFalse(
            any(item.get("phase") == "commentary" for item in text_items)
        )
        self.assertIn(
            "final answer",
            [item["content"][0]["text"] for item in text_items],
        )
        self.assertNotIn(
            codex_edit_replay.REQUIRED_CALL_CONTINUATION_MESSAGE,
            [item["content"][0]["text"] for item in text_items],
        )

    async def test_injected_choice_is_enforced_on_the_client_body(self) -> None:
        """The stream sees the client body, not the deployment hook's copy.

        Live 2026-12-22: after ``spawn_agent`` the hook injected
        ``list_agents`` onto the copy sent upstream, the proxy stream still
        held ``tool_choice=auto``, and a text answer ended the turn.
        """

        hooks, _ = load_hook_module()
        request = self._root_request()
        request["request_id"] = "req-barrier-client-body"
        request["tool_choice"] = "auto"

        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            request,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            {"type": "function", "name": "list_agents"},
            modified.get("tool_choice"),
        )
        self.assertEqual("auto", request.get("tool_choice"))
        self.assertEqual(
            "list_agents",
            hooks._codex_contract_module.required_tool_call_choice_on_wire(request),
        )

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream("final answer"),
                request,
            )
        ]
        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        self.assertIs(False, terminal["response"]["end_turn"])
        self.assertTrue(
            any(
                item.get("phase") == "commentary"
                for item in terminal["response"]["output"]
                if item.get("type") == "message"
            )
        )

    async def test_printed_json_tool_transcript_is_not_executed(self) -> None:
        """Arbitrary and large printed tool transcripts stay inert.

        A relay returned a JSON transcript of ``followup_task`` calls. The
        previous repair promoted every array entry, so a 631-entry transcript
        became 631 parallel calls and amplified the loop. Only the exact
        repeated empty-argument list_agents lifecycle transcript is repaired
        under its named call barrier.
        """

        hooks, request = await self._contract_request()
        printed = json.dumps(
            [
                {
                    "name": "followup_task" if index % 2 == 0 else "list_agents",
                    "parameters": (
                        {"target": "/root/b7h4_class_deepening", "message": "continue"}
                        if index % 2 == 0
                        else {}
                    ),
                }
                for index in range(631)
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream(printed),
                request,
            )
        ]
        output = chunks[-1]["response"]["output"]
        self.assertFalse(
            [item for item in output if item.get("type") in {"function_call", "custom_tool_call"}]
        )
        texts = [
            part.get("text")
            for item in output
            if item.get("type") == "message"
            for part in item.get("content") or []
            if isinstance(part, dict)
        ]
        self.assertIn(printed, texts)

    async def test_codex_whitespace_only_text_does_not_create_blank_activity_rows(self) -> None:
        hooks, _ = load_hook_module()
        phase = hooks._codex_message_phase_module

        async def stream():
            yield {
                "type": "response.output_text.delta",
                "output_index": 0,
                "delta": " ",
            }
            yield {
                "type": "response.output_text.done",
                "output_index": 0,
                "text": " ",
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "msg-whitespace-only-done",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": " "}],
                },
            }
            yield {
                "type": "response.completed",
                "response": {"output": []},
            }

        chunks = [
            chunk
            async for chunk in phase.drop_empty_activity_messages(stream())
        ]
        self.assertEqual([chunk["type"] for chunk in chunks], ["response.completed"])
        self.assertEqual(chunks[0]["response"]["output"], [])

    async def test_codex_descendant_loop_exhaustion_is_terminal_response(self) -> None:
        hooks, request = await self._contract_request()
        snapshot = '{"agents":[{"agent_name":"/root","agent_status":"running"},' \
                   '{"agent_name":"/root/audit","agent_status":"running"}]}'
        for index in range(
            hooks._codex_contract_module._CODEX_DESCENDANT_TOOL_LOOP_EXHAUSTED_THRESHOLD
        ):
            call_id = f"call-list-loop-{index}"
            request["input"].extend(
                [
                    {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": "list_agents",
                        "namespace": "collaboration",
                        "arguments": '{"path_prefix":"/root"}',
                        "status": "completed",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": snapshot,
                    },
                ]
            )

        self.assertTrue(
            hooks._codex_contract_module.descendant_tool_loop_exhausted(request)
        )
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream("ignored upstream answer"),
                request,
            )
        ]
        terminal = chunks[-1]
        self.assertEqual("response.failed", terminal["type"])
        self.assertEqual("invalid_prompt", terminal["response"]["error"]["code"])
        self.assertIn("descendant lifecycle", terminal["response"]["error"]["message"])

    async def test_alternating_descendant_calls_are_terminal_after_no_progress(self) -> None:
        hooks, request = await self._contract_request()
        snapshot = '{"agents":[{"agent_name":"/root","agent_status":"running"},' \
                   '{"agent_name":"/root/audit","agent_status":"running"}]}'
        sequence = (
            ("followup_task", '{"target":"/root/audit"}', ""),
            ("list_agents", '{"path_prefix":"/root"}', snapshot),
        )
        for index in range(
            hooks._codex_contract_module._CODEX_DESCENDANT_TOOL_LOOP_EXHAUSTED_THRESHOLD
        ):
            call_id = f"call-alternating-loop-{index}"
            name, arguments, output = sequence[index % len(sequence)]
            request["input"].extend(
                [
                    {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": name,
                        "namespace": "collaboration",
                        "arguments": arguments,
                        "status": "completed",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": output,
                        "status": "completed",
                    },
                ]
            )

        self.assertTrue(
            hooks._codex_contract_module.descendant_tool_loop_exhausted(request)
        )
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                self._message_stream("ignored upstream answer"),
                request,
            )
        ]
        terminal = chunks[-1]
        self.assertEqual("response.failed", terminal["type"])
        self.assertEqual("invalid_prompt", terminal["response"]["error"]["code"])
