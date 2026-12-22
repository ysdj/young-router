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
        """Assistant prose must never become executable tool calls.

        A relay returned a JSON transcript of ``followup_task`` calls. The
        previous repair promoted every array entry, so a 631-entry transcript
        became 631 parallel calls and amplified the loop. Keep the transcript
        as text; only real structured Responses tool items are executable.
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
