from __future__ import annotations

from copy import deepcopy

from hook_test_utils import *

from young_router import runtime_store


class HookResponsesToolBridgeTests(HookTestCase):
    async def test_generic_native_function_results_deliver_images_without_an_adapter(self) -> None:
        hooks, _ = load_hook_module()
        image = {
            "type": "input_image",
            "image_url": f"data:image/png;base64,{VALID_IMAGE_RESULT}",
            "detail": "high",
        }
        calls = [
            {
                "type": "function_call",
                "call_id": call_id,
                "name": "view_image",
                "arguments": "{}",
            }
            for call_id in ("call-image", "call-text")
        ]
        outputs = [
            {
                "type": "function_call_output",
                "call_id": "call-image",
                "output": [{"type": "input_text", "text": "figure"}, image],
            },
            {
                "type": "function_call_output",
                "call_id": "call-text",
                "output": "second result",
            },
        ]
        for use_previous_response in (False, True):
            with self.subTest(use_previous_response=use_previous_response):
                request = {
                    "call_type": "aresponses",
                    "model": "native-images",
                    "api_base": "https://gateway.example/v1",
                    "model_info": {
                        "id": "native-images",
                        "upstream_url_surface": "openai/responses",
                        "supports_responses_client_tools": True,
                    },
                    "input": deepcopy(outputs if use_previous_response else calls + outputs),
                }
                if use_previous_response:
                    request["previous_response_id"] = "resp-previous"
                else:
                    request["tools"] = [{"type": "function", "name": "view_image"}]
                original = deepcopy(request)
                dispatched = []

                async def original_function(**kwargs):
                    dispatched.append(deepcopy(kwargs))
                    return {"ok": True}

                wrapped = hooks._wrap_generic_function_for_deployment_failover(original_function)
                self.assertEqual(await wrapped(**request), {"ok": True})
                self.assertEqual(request, original)
                sent = dispatched[0]
                self.assertEqual(sent.get("tools"), request.get("tools"))
                self.assertFalse(sent.get("use_chat_completions_api"))
                self.assertNotIn(hooks._RESPONSES_TOOL_ADAPTER_METADATA_KEY, sent.get("litellm_metadata", {}))
                self.assertEqual(sent["input"][-2], outputs[-1])
                self.assertEqual(sent["input"][-1]["content"][1], image)
                self.assertEqual(sent["input"][-3]["output"][0]["text"], "figure")
                self.assertEqual(sent["input"][-3]["output"][1]["text"], "Tool result call-image, image 1.")
                self.assertEqual(await wrapped(**sent), {"ok": True})
                self.assertEqual(len(dispatched), 2)
                self.assertEqual(dispatched[1]["input"], sent["input"])

    async def test_generic_native_custom_images_preserve_the_native_history(self) -> None:
        hooks, _ = load_hook_module()
        call = {
            "type": "custom_tool_call",
            "id": "ctc-image",
            "call_id": "call-custom",
            "namespace": "native",
            "name": "render",
            "input": "draw(figure)",
            "status": "completed",
        }
        image = {"type": "input_image", "file_id": "file-image", "detail": "original"}
        output = {
            "type": "custom_tool_call_output",
            "id": "ctco-image",
            "call_id": "call-custom",
            "output": [image],
        }
        blank_message = {"type": "message", "role": "assistant", "content": " "}
        request = {
            "call_type": "aresponses",
            "model": "native-custom-images",
            "api_base": "https://gateway.example/v1",
            "model_info": {
                "id": "native-custom-images",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": True,
            },
            "tools": [{
                "type": "namespace",
                "name": "native",
                "tools": [{"type": "custom", "name": "render"}],
            }],
            "input": [blank_message, call, output],
        }
        original = deepcopy(request)
        dispatched = []

        async def original_function(**kwargs):
            dispatched.append(kwargs)
            return {"ok": True}

        wrapped = hooks._wrap_generic_function_for_deployment_failover(original_function)
        self.assertEqual(await wrapped(**request), {"ok": True})
        self.assertEqual(request, original)
        self.assertEqual(len(dispatched), 1)
        sent = dispatched[0]
        self.assertEqual(sent["tools"], request["tools"])
        self.assertEqual(sent["extra_body"]["tools"], request["tools"])
        self.assertEqual(sent["input"][:2], [blank_message, call])
        self.assertEqual(sent["input"][2], {**output, "output": [sent["input"][3]["content"][0]]})
        self.assertEqual(sent["input"][3]["content"][1], image)
        self.assertNotIn(hooks._RESPONSES_TOOL_ADAPTER_METADATA_KEY, sent["litellm_metadata"])

    async def test_deployment_hook_lifts_native_function_result_images(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "call_type": "aresponses",
            "model": "native-images",
            "api_base": "https://gateway.example/v1",
            "input": [{
                "type": "function_call_output",
                "call_id": "call-image",
                "output": [{"type": "input_image", "file_id": "file-image"}],
            }],
        }
        original = deepcopy(request)
        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(request, call_type="aresponses")
        self.assertIsNotNone(modified)
        self.assertEqual(request, original)
        self.assertEqual(modified["input"][1]["content"][1], original["input"][0]["output"][0])

    def test_native_image_lift_respects_wire_and_compaction_boundaries(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "call_type": "aresponses",
            "api_base": "https://gateway.example/v1",
            "input": [{
                "type": "function_call_output",
                "call_id": "call-image",
                "output": [{"type": "input_image", "file_id": "file-image"}],
            }],
        }
        for changes in (
            {"api_base": "https://api.openai.com/v1"},
            {"api_base": None},
            {"call_type": "acompletion"},
            {"use_chat_completions_api": True},
            {"_young_router_upstream_url_surface": "openai/chat"},
            {"client_metadata": {"x-codex-turn-metadata": '{"request_kind":"compaction"}'}},
        ):
            with self.subTest(changes=changes):
                candidate = deepcopy({**request, **changes})
                original = deepcopy(candidate)
                self.assertIsNone(hooks._responses_surfaces_module._with_responses_native_tool_output_images(candidate))
                self.assertEqual(candidate, original)

    def test_native_image_lift_keeps_the_signed_prefix_and_is_idempotent(self) -> None:
        hooks, _ = load_hook_module()
        image = {"type": "input_image", "file_id": "file-image"}
        output = {"type": "function_call_output", "call_id": "call-image", "output": [image]}
        prefix = [output, {"type": "reasoning", "encrypted_content": "opaque-signature"}]
        request = {
            "call_type": "aresponses",
            "api_base": "https://gateway.example/v1",
            "input": deepcopy(prefix + [output]),
        }
        original = deepcopy(request)
        lift = hooks._responses_surfaces_module._with_responses_native_tool_output_images
        modified = lift(request)
        self.assertIsNotNone(modified)
        self.assertEqual(request, original)
        self.assertEqual(modified["input"][:2], prefix)
        self.assertEqual(modified["input"][-1]["content"][1], image)
        self.assertIsNone(lift(modified))
        self.assertIsNone(lift({**request, "input": prefix}))
        self.assertIsNone(lift({**request, "input": [{**output, "output": [{"type": "input_text", "text": "text only"}]}]}))

    def test_tool_adapter_preserves_provider_native_search_with_client_tools(self) -> None:
        hooks, _ = load_hook_module()
        native_search = {"type": "openrouter:web_search"}
        request = {
            "call_type": "aresponses",
            "model": "x-ai/grok-4.6",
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
                            ],
                        }
                    ],
                },
                {"role": "user", "content": "Search."},
            ],
            "tools": [native_search],
            "client_metadata": {
                "x-codex-turn-metadata": "{\"request_kind\":\"turn\"}",
            },
            "model_info": {
                "provider": "openrouter",
                "upstream_url_surface": "openai/responses",
            },
        }

        bridged = hooks._responses_tool_adapter_preemptive_kwargs(request)

        self.assertIsNotNone(bridged)
        assert bridged is not None
        self.assertEqual(bridged["tools"][0], native_search)
        self.assertEqual(bridged["tools"][1]["name"], "list_agents")
        self.assertNotIn("web_search", {tool.get("name") for tool in bridged["tools"]})

    def test_tool_adapter_drops_defer_loading_with_the_tool_search_it_needs(self) -> None:
        """A rebuilt tool list may not keep a flag whose tool did not survive.

        Live 2026-11-19 on ``gpt-6.2-astra``: Codex declared a hosted
        ``tool_search``, 58 namespace tools, and ``defer_loading`` on the
        deferred ones, while its history already carried a
        ``tool_search_output`` -- so the adapter suppressed the bridge function
        and kept the flags.  Every turn of that session answered HTTP 400
        ``Invalid Value: 'tools.defer_loading'. Deferred tools require
        tools.tool_search.``, and Codex reconnected five times over a body it
        would send again unchanged.

        Measured against that route: only the hosted ``{"type":
        "tool_search"}`` declaration satisfies the validator; a function named
        ``tool_search`` does not, and the flag alone is refused.  The adapter
        emits plain functions, so the flag has to go with the declaration it
        cannot carry -- and the caller's own structures stay untouched.
        """

        hooks, _ = load_hook_module()
        deferred = {
            "type": "function",
            "name": "list_agents",
            "defer_loading": True,
            "parameters": {"type": "object", "properties": {}},
        }
        request = {
            "call_type": "aresponses",
            "model": "gpt-6.2-astra",
            "input": [
                {
                    "type": "tool_search_output",
                    "id": "ts_1",
                    "call_id": "call_1",
                    "status": "completed",
                    "tools": [
                        {
                            "type": "namespace",
                            "name": "collaboration",
                            "tools": [
                                {
                                    "type": "function",
                                    "name": "spawn_agent",
                                    "defer_loading": True,
                                    "parameters": {
                                        "type": "object",
                                        "properties": {},
                                    },
                                }
                            ],
                        }
                    ],
                },
                {"role": "user", "content": "Continue."},
            ],
            "tools": [
                {"type": "tool_search"},
                deferred,
            ],
            "client_metadata": {
                "x-codex-turn-metadata": "{\"request_kind\":\"turn\"}",
            },
            "model_info": {
                "provider": "youyangai",
                "upstream_url_surface": "openai/responses",
                "supports_responses_function_tools": True,
            },
        }

        bridged = hooks._responses_tool_adapter_preemptive_kwargs(request)

        self.assertIsNotNone(bridged)
        assert bridged is not None
        tools = bridged["tools"]
        self.assertEqual(
            [tool.get("name") for tool in tools],
            ["list_agents", "spawn_agent"],
        )
        self.assertTrue(all("defer_loading" not in tool for tool in tools))
        stats = bridged["litellm_metadata"][
            "responses_tool_adapter_tool_sanitized"
        ]
        self.assertEqual(stats["suppressed_tool_search_tools"], 1)
        self.assertEqual(stats["dropped_defer_loading_tools"], 2)
        # The request this caller handed in is not the body the adapter owns.
        self.assertTrue(deferred["defer_loading"])

    def test_tool_adapter_drops_unpaired_defer_loading_after_bridging_tool_search(self) -> None:
        """The bridged ``tool_search`` function does not satisfy the flag."""

        hooks, _ = load_hook_module()

        sanitized, _options, stats = hooks._responses_chat_bridge_sanitize_tools(
            [
                {
                    "type": "function",
                    "name": "spawn_agent",
                    "defer_loading": True,
                    "parameters": {"type": "object", "properties": {}},
                },
                {"type": "tool_search"},
            ],
            keep_hosted_web_search=True,
        )

        self.assertIsNotNone(sanitized)
        assert sanitized is not None
        self.assertEqual(
            [tool.get("name") for tool in sanitized],
            ["spawn_agent", "tool_search"],
        )
        self.assertTrue(all("defer_loading" not in tool for tool in sanitized))
        self.assertEqual(stats["bridged_tool_search_tools"], 1)
        self.assertEqual(stats["dropped_defer_loading_tools"], 1)

    def test_hosted_bridge_does_not_replace_provider_native_search(self) -> None:
        hooks, _ = load_hook_module()
        native_search = {"type": "openrouter:web_search"}

        sanitized, _options, stats = hooks._responses_chat_bridge_sanitize_tools(
            [native_search, {"type": "web_search"}],
        )

        self.assertIsNotNone(sanitized)
        assert sanitized is not None
        self.assertIn(native_search, sanitized)
        self.assertNotIn("web_search", {tool.get("name") for tool in sanitized})
        self.assertEqual(stats["dropped_web_search_tools"], 1)
        self.assertIn("web_search", stats["dropped_types"])

    def test_tool_adapter_keeps_hosted_search_declaration(self) -> None:
        hooks, _ = load_hook_module()
        hosted = {"type": "web_search"}

        sanitized, _options, stats = hooks._responses_chat_bridge_sanitize_tools(
            [hosted, {"type": "function", "name": "list_agents"}],
            keep_hosted_web_search=True,
        )

        self.assertIsNotNone(sanitized)
        assert sanitized is not None
        self.assertEqual(sanitized[0], hosted)
        self.assertEqual(stats["dropped_web_search_tools"], 0)
        self.assertNotIn("web_search", stats["dropped_types"])

    def test_provider_native_tool_choice_is_not_rewritten_to_pi(self) -> None:
        hooks, _ = load_hook_module()
        choice = {"type": "openrouter:web_search"}

        self.assertEqual(
            hooks._responses_chat_bridge_sanitize_tool_choice(choice, {"list_agents"}),
            choice,
        )
        self.assertEqual(
            hooks._responses_tool_adapter_sanitize_tool_choice(
                choice, {"list_agents"}
            ),
            choice,
        )


    def test_tool_adapter_drops_type_sibling_beside_ref(self) -> None:
        hooks, _ = load_hook_module()

        converted = hooks._responses_bridge_function_tool(
            {
                "type": "function",
                "name": "capture_screen_context",
                "parameters": {
                    "type": "object",
                    "$defs": {
                        "__schema20": {
                            "type": "object",
                            "properties": {"window_title": {"type": "string"}},
                        }
                    },
                    "properties": {
                        "frontmost": {"$ref": "#/$defs/__schema20", "type": "object"},
                        "path": {"type": "string"},
                    },
                    "required": ["path"],
                },
            }
        )

        self.assertIsNotNone(converted)
        assert converted is not None
        parameters = converted["parameters"]
        self.assertEqual(
            {"$ref": "#/$defs/__schema20"},
            parameters["properties"]["frontmost"],
        )
        self.assertEqual("string", parameters["properties"]["path"]["type"])
        self.assertIn("__schema20", parameters["$defs"])

    def test_tool_adapter_normalizes_missing_parameter_object_members(self) -> None:
        hooks, _ = load_hook_module()

        bare = hooks._responses_bridge_function_tool(
            {
                "type": "function",
                "name": "noop",
                "parameters": {},
            }
        )
        existing = hooks._responses_bridge_function_tool(
            {
                "type": "function",
                "name": "inspect",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            }
        )

        self.assertIsNotNone(bare)
        self.assertIsNotNone(existing)
        assert bare is not None
        assert existing is not None
        self.assertEqual(
            bare["parameters"],
            {"type": "object", "properties": {}, "required": []},
        )
        self.assertEqual(
            existing["parameters"]["required"],
            ["path"],
        )

    def test_forced_choice_auto_retry_clears_nested_choice_copies(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "tool_choice": {"type": "function", "name": "inspect"},
            "tools": [{"type": "function", "name": "inspect"}],
            "extra_body": {
                "tool_choice": {"type": "function", "name": "inspect"},
                "function_call": {"name": "inspect"},
                "client_metadata": {"request": "kept"},
            },
            "litellm_params": {
                "api_base": "https://api.deepseek.com/v1",
                "tool_choice": {"type": "function", "name": "inspect"},
                "function_call": {"name": "inspect"},
                "reasoning_effort": "max",
            },
        }
        error = RuntimeError("请求参数组合无效")
        error.status_code = 400

        # Only a choice introduced by the contract may be relaxed.
        self.assertIsNone(hooks._forced_tool_choice_auto_retry_kwargs(error, request))
        request = hooks._codex_contract_module._with_injected_tool_choice(
            {**request, "tool_choice": "auto"}, request["tool_choice"]
        )
        retry = hooks._forced_tool_choice_auto_retry_kwargs(error, request)

        self.assertIsNotNone(retry)
        assert retry is not None
        self.assertEqual(retry["tool_choice"], "auto")
        self.assertNotIn("tool_choice", retry["extra_body"])
        self.assertNotIn("function_call", retry["extra_body"])
        self.assertEqual(
            retry["extra_body"]["client_metadata"],
            {"request": "kept"},
        )
        self.assertNotIn("tool_choice", retry["litellm_params"])
        self.assertNotIn("function_call", retry["litellm_params"])
        self.assertEqual(retry["litellm_params"]["reasoning_effort"], "max")
        self.assertEqual(
            request["extra_body"]["tool_choice"],
            {"type": "function", "name": "inspect"},
        )
        self.assertEqual(
            request["litellm_params"]["function_call"],
            {"name": "inspect"},
        )

    async def test_thinking_forced_choice_refusal_retries_once_with_tools_and_reasoning(self) -> None:
        for choice in ("required", {"type": "function", "name": "inspect"}):
            for succeeds in (True, False):
                with self.subTest(choice=choice, succeeds=succeeds):
                    hooks, _ = load_hook_module()
                    request = hooks._codex_contract_module._with_injected_tool_choice(
                        {
                            "call_type": "aresponses",
                            "input": "Use the function.",
                            "tool_choice": "auto",
                            "tools": [{"type": "function", "name": "inspect"}],
                            "reasoning": {"effort": "high"},
                        },
                        choice,
                    )
                    error = RuntimeError(
                        "Request field tool_choice cannot force a tool while thinking "
                        "is enabled. Use auto or disable thinking."
                    )
                    error.status_code = 400
                    attempts = []

                    async def upstream(**kwargs):
                        attempts.append(kwargs)
                        if len(attempts) == 1 or not succeeds:
                            raise error
                        return {"ok": True}

                    if succeeds:
                        result = await hooks._execute_responses_tool_adapter_call(upstream, request)
                        self.assertEqual(result, {"ok": True})
                    else:
                        with self.assertRaises(RuntimeError) as raised:
                            await hooks._execute_responses_tool_adapter_call(upstream, request)
                        self.assertIs(raised.exception, error)

                    self.assertEqual([attempt["tool_choice"] for attempt in attempts], [choice, "auto"])
                    self.assertIs(attempts[1]["tools"], request["tools"])
                    self.assertEqual(attempts[1]["reasoning"], request["reasoning"])

    async def test_named_function_thinking_refusal_retries_the_adapter_once(self) -> None:
        for succeeds in (True, False):
            with self.subTest(succeeds=succeeds):
                hooks, _ = load_hook_module()
                choice = {"type": "function", "name": "inspect"}
                request = hooks._codex_contract_module._with_injected_tool_choice({
                    "call_type": "aresponses",
                    "model": "fixture",
                    "input": "Inspect the fixture.",
                    "tool_choice": "auto",
                    "tools": [{"type": "function", "name": "inspect"}],
                    "reasoning": {"effort": "high", "summary": "auto"},
                    "extra_body": {"tool_choice": choice, "temperature": 0.5},
                }, choice)
                error = RuntimeError(
                    "Named function tool_choice is not supported when thinking is enabled"
                )
                error.status_code = 400
                attempts = []

                async def upstream(**kwargs):
                    attempts.append(kwargs)
                    if len(attempts) == 1 or not succeeds:
                        raise error
                    return {"ok": True}

                if succeeds:
                    self.assertEqual({"ok": True}, await hooks._execute_responses_tool_adapter_call(upstream, request))
                else:
                    with self.assertRaises(RuntimeError) as raised:
                        await hooks._execute_responses_tool_adapter_call(upstream, request)
                    self.assertIs(error, raised.exception)
                self.assertEqual([choice, "auto"], [attempt["tool_choice"] for attempt in attempts])
                self.assertIs(request["tools"], attempts[1]["tools"])
                self.assertIs(request["input"], attempts[1]["input"])
                self.assertEqual(request["reasoning"], attempts[1]["reasoning"])
                self.assertEqual({"temperature": 0.5}, attempts[1]["extra_body"])
                self.assertIsNone(hooks._forced_tool_choice_auto_retry_kwargs(error, attempts[1], request))

    async def test_late_descendant_choice_refusal_retries_the_wire_as_auto(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "request_id": "late-descendant-tool-choice",
            "call_type": "aresponses",
            "model": "fixture",
            "api_base": "https://relay.example/v1",
            "model_info": {
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": True,
            },
            "tool_choice": "auto",
            "reasoning": {"effort": "high", "summary": "auto"},
            "client_metadata": {"x-codex-turn-metadata": '{"request_kind":"turn"}'},
            "tools": [{
                "type": "namespace", "name": "collaboration",
                "tools": [
                    {"type": "function", "name": name, "parameters": {"type": "object"}}
                    for name in ("spawn_agent", "list_agents")
                ],
            }],
            "input": [
                {"role": "developer", "content": "You are `/root`, the primary agent in a team of agents."},
                {"role": "user", "content": "Check the agent status."},
                {"type": "function_call", "call_id": "spawn", "name": "spawn_agent",
                 "namespace": "collaboration", "arguments": '{"task_name":"audit","message":"check"}'},
                {"type": "function_call_output", "call_id": "spawn",
                 "output": '{"agent_name":"/root/audit"}'},
            ],
        }
        error = RuntimeError(
            "Named function tool_choice is not supported when thinking is enabled"
        )
        error.status_code = 400
        sent = []

        async def provider(**kwargs):
            wire = await hooks.YoungRouterHook().async_pre_call_deployment_hook(kwargs, "aresponses")
            wire = wire or kwargs
            sent.append(wire)
            if wire.get("tool_choice") != "auto":
                raise error
            return {"ok": True}

        wrapped = hooks._wrap_generic_function_for_deployment_failover(provider)
        self.assertEqual({"ok": True}, await wrapped(**request))
        self.assertEqual(
            [{"type": "function", "name": "list_agents"}, "auto"],
            [wire["tool_choice"] for wire in sent],
        )
        self.assertEqual(request["reasoning"], sent[-1]["reasoning"])
        self.assertEqual("auto", request["tool_choice"])
        self.assertEqual({"spawn_agent", "list_agents"}, {tool["name"] for tool in sent[-1]["tools"]})
        self.assertIsNone(hooks._codex_contract_module._remembered_descendant_wire_choice(request))

    def test_function_schema_retry_drops_only_explicit_false_strict(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "tools": [
                {
                    "type": "function",
                    "name": "loose",
                    "strict": False,
                    "parameters": {"type": "object", "properties": {}},
                },
                {
                    "type": "function",
                    "name": "strict",
                    "strict": True,
                    "parameters": {"type": "object", "properties": {}},
                },
            ]
        }

        retry = hooks._responses_function_tool_schema_compat_retry_kwargs(request)

        self.assertIsNotNone(retry)
        assert retry is not None
        self.assertNotIn("strict", retry["tools"][0])
        self.assertTrue(retry["tools"][1]["strict"])
        self.assertFalse(
            hooks._responses_function_tool_schema_compat_retry_kwargs(retry)
            is not None
        )
        self.assertFalse(request["tools"][0]["strict"])

    async def test_function_bridge_schema_retry_precedes_protocol_change(self) -> None:
        hooks, _ = load_hook_module()
        attempts = []
        request = {
            "call_type": "aresponses",
            "input": "Use the function.",
            "tool_choice": "auto",
            "tools": [
                {
                    "type": "function",
                    "name": "inspect",
                    "strict": False,
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
        }

        async def original_function(**kwargs):
            tools = kwargs.get("tools") or []
            attempts.append(tools)
            if tools and "strict" in tools[0]:
                error = RuntimeError("请求参数组合无效")
                error.status_code = 400
                raise error
            return {"ok": True}

        result = await hooks._execute_responses_tool_adapter_call(
            original_function,
            request,
        )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(attempts), 2)
        self.assertIs(attempts[0][0].get("strict"), False)
        self.assertFalse("strict" in attempts[1][0])

    async def test_agent_message_handoff_refusal_retries_the_same_route(
        self,
    ) -> None:
        """A refused hand-off is converted and replayed on the same route.

        The preemptive adapter is the deployment's first call for Codex
        namespace tools.  When the route refuses the OpenAI-only
        ``agent_message`` item, the replay is repaired in place and the same
        route is asked again; the turn neither spends a sibling route nor
        switches to Chat for an item that has a portable message form.
        """

        hooks, _proxy_server = load_hook_module()
        attempts = []
        request = {
            "call_type": "aresponses",
            "model": "deepseek-v4.1-flash",
            "input": [
                {
                    "type": "agent_message",
                    "id": "amsg_1",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "Message Type: NEW_TASK\nTask name: "
                            "/root/child\nSender: /root\nPayload:\n",
                        },
                        {
                            "type": "encrypted_content",
                            "encrypted_content": "Run the digest test.",
                        },
                    ],
                },
                {"type": "message", "role": "user", "content": "hello"},
            ],
            "tools": [
                {
                    "type": "namespace",
                    "name": "functions",
                    "tools": [
                        {
                            "type": "function",
                            "name": "exec_command",
                            "parameters": {
                                "type": "object",
                                "properties": {},
                            },
                        }
                    ],
                }
            ],
            "stream": True,
            "_young_router_upstream_url_surface": "openai/responses",
            "_young_router_attempted_upstream_url_surfaces": [
                "openai/responses"
            ],
            "_young_router_upstream_url_surface_deployment_id": (
                "hanbao-route"
            ),
            "model_info": {
                "id": "hanbao-route",
                "order": 0,
                "provider": "hanbao",
                "upstream_url_surface": "openai/chat",
                "upstream_protocol_mode": "fallback",
                "supports_responses_client_tools": False,
            },
            "litellm_params": {
                "api_base": "https://hanbao.party/v1",
                "model": "openai/deepseek-v4.1-flash-1017",
                "order": 0,
            },
        }

        async def original_generic_function(**kwargs):
            # The repair edits the shared input list in place, so record the
            # item types before the retry can rewrite the first attempt.
            attempts.append(
                [item.get("type") for item in kwargs.get("input") or []]
            )
            if len(attempts) == 1:
                error = RuntimeError(
                    "litellm.BadRequestError: OpenAIException - request "
                    "field input must be a string. {'message': 'request "
                    "field input must be a string.', 'type': "
                    "'invalid_request_error'}"
                )
                error.status_code = 400
                raise error
            self.assertNotIn("agent_message", json.dumps(kwargs["input"]))
            self.assertEqual(kwargs["input"][0]["type"], "message")
            self.assertEqual(kwargs["input"][0]["role"], "user")
            self.assertIn("Run the digest test.", json.dumps(kwargs["input"]))
            return {"ok": True}

        wrapped = hooks._wrap_generic_function_for_deployment_failover(
            original_generic_function
        )
        result = await wrapped(**request)

        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], ["agent_message", "message"])
        self.assertEqual(attempts[1], ["message", "message"])


    def test_chat_bridge_input_converts_agent_message_handoff(self) -> None:
        hooks, _ = load_hook_module()
        items = [
            {
                "type": "agent_message",
                "id": "amsg_1",
                "content": [
                    {
                        "type": "input_text",
                        "text": "Message Type: NEW_TASK\nPayload:\n",
                    },
                    {
                        "type": "encrypted_content",
                        "encrypted_content": "Run the digest test.",
                    },
                ],
            }
        ]

        converted, stats = hooks._responses_chat_bridge_input(items)

        self.assertTrue(stats["changed"])
        self.assertEqual(stats.get("bridged_agent_messages"), 1)
        self.assertEqual(converted[0]["type"], "message")
        self.assertEqual(converted[0]["role"], "user")
        self.assertIn("Run the digest test.", json.dumps(converted))
        self.assertNotIn("agent_message", json.dumps(converted))
        # The caller's history is untouched.
        self.assertEqual(items[0]["type"], "agent_message")

    def test_bridge_carries_relaxed_choice_marker_into_metadata(self) -> None:
        hooks, _ = load_hook_module()
        request = hooks._codex_contract_module._with_injected_tool_choice({
            "call_type": "aresponses",
            "input": "Use the tool.",
            "tools": [
                {
                    "type": "namespace",
                    "name": "collaboration",
                    "tools": [
                        {"type": "function", "name": "list_agents"},
                    ],
                }
            ],
            "tool_choice": "auto",
            hooks._PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY: True,
        }, {"type": "function", "name": "list_agents"})

        metadata = {}
        hooks._with_responses_tool_adapter_compatible_tools(
            request,
            metadata,
        )

        self.assertTrue(
            metadata[hooks._PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY]
        )
        self.assertEqual(request["tool_choice"], "auto")

    def test_chat_bridge_converts_custom_tool_history_to_function_history(self) -> None:
        hooks, _ = load_hook_module()
        source = 'text(await tools.exec_command({"cmd":"pwd"}));'
        canonical = [
            {
                "type": "custom_tool_call",
                "id": "ctc_exec",
                "call_id": "call_exec",
                "name": "exec",
                "input": source,
                "status": "completed",
            },
            {
                "type": "custom_tool_call_output",
                "id": "ctco_exec",
                "call_id": "call_exec",
                "output": "ok",
            },
        ]

        bridged, stats = hooks._responses_chat_bridge_input(canonical)

        self.assertEqual(canonical[0]["type"], "custom_tool_call")
        self.assertEqual(canonical[0]["id"], "ctc_exec")
        self.assertEqual(canonical[0]["input"], source)
        self.assertEqual(canonical[1]["id"], "ctco_exec")
        self.assertEqual(bridged[0]["type"], "function_call")
        self.assertEqual(bridged[0]["id"], "fc_exec")
        self.assertNotIn("input", bridged[0])
        self.assertEqual(json.loads(bridged[0]["arguments"]), {"input": source})
        self.assertEqual(bridged[1]["type"], "function_call_output")
        self.assertEqual(bridged[1]["id"], "fco_exec")
        self.assertEqual(bridged[1]["output"], "ok")
        self.assertEqual(
            stats,
            {
                "changed": True,
                "dropped_tool_search_items": 0,
                "converted_custom_tool_calls": 1,
                "converted_custom_tool_outputs": 1,
            },
        )

    def test_chat_bridge_drops_blank_assistant_turns(self) -> None:
        """A tool-only turn's placeholder must not reach a chat surface.

        Codex replays a turn that only calls tools as an assistant message whose
        text is a single space, because the Responses surface needs a carrier
        for its phase.  A reasoning model answers such an assistant turn with a
        lone ``.`` of its own, the client renders that as a stray dot, and the
        dot is then replayed in every later request.  The turn states nothing by
        construction, so the bridge drops it instead of passing it on.
        """

        hooks, _ = load_hook_module()
        canonical = [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "continue"}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": " "}]},
            {
                "type": "function_call",
                "id": "fc_exec",
                "call_id": "call_exec",
                "name": "exec_command",
                "arguments": '{"cmd":"pwd"}',
            },
            {
                "type": "function_call_output",
                "id": "fco_exec",
                "call_id": "call_exec",
                "output": "/tmp",
            },
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": ""}]},
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "looked at it"}],
            },
        ]

        bridged, stats = hooks._responses_chat_bridge_input(canonical)

        self.assertEqual(len(bridged), 4)
        self.assertEqual(
            [item.get("type") for item in bridged],
            ["message", "function_call", "function_call_output", "message"],
        )
        self.assertEqual(stats["dropped_blank_assistant_messages"], 2)
        self.assertEqual(
            bridged[-1]["content"][0]["text"],
            "looked at it",
        )

    def test_chat_bridge_keeps_parallel_tool_results_with_their_call_group(self) -> None:
        """A message may not split the results of one parallel tool-call batch.

        Codex can replay a resize notice between the two image outputs of one
        parallel ``view_image`` batch.  LiteLLM turns that notice into a
        developer message, so the later output no longer immediately follows
        the assistant message that carries the batch.  WorkBuddy rejects that
        history with HTTP 400 ``工具记录不完整，请新建任务``.  Moving the
        barrier after the completed batch keeps the calls, results, and notice
        without teaching the upstream an incomplete record.
        """

        hooks, _ = load_hook_module()
        canonical = [
            {
                "type": "function_call",
                "id": "fc_first",
                "call_id": "call_first",
                "name": "view_image",
                "arguments": '{"path":"first.png"}',
            },
            {
                "type": "function_call",
                "id": "fc_second",
                "call_id": "call_second",
                "name": "view_image",
                "arguments": '{"path":"second.png"}',
            },
            {
                "type": "function_call_output",
                "id": "fco_first",
                "call_id": "call_first",
                "output": "first",
            },
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "resize notice"}],
            },
            {
                "type": "function_call_output",
                "id": "fco_second",
                "call_id": "call_second",
                "output": "second",
            },
        ]

        bridged, stats = hooks._responses_chat_bridge_input(canonical)

        self.assertEqual(
            [item.get("type") for item in bridged],
            [
                "function_call",
                "function_call",
                "function_call_output",
                "function_call_output",
                "message",
            ],
        )
        self.assertEqual(
            [item.get("call_id") for item in bridged if item.get("type") == "function_call_output"],
            ["call_first", "call_second"],
        )
        self.assertEqual(bridged[-1]["content"][0]["text"], "resize notice")
        self.assertEqual(stats["moved_tool_record_barriers"], 1)

    def test_chat_bridge_leaves_an_incomplete_tool_group_unchanged(self) -> None:
        """Only a complete parallel batch is safe to reorder."""

        hooks, _ = load_hook_module()
        canonical = [
            {
                "type": "function_call",
                "call_id": "call_first",
                "name": "view_image",
                "arguments": '{"path":"first.png"}',
            },
            {
                "type": "function_call",
                "call_id": "call_second",
                "name": "view_image",
                "arguments": '{"path":"second.png"}',
            },
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "resize notice"}],
            },
            {
                "type": "function_call_output",
                "call_id": "call_first",
                "output": "first",
            },
        ]

        bridged, stats = hooks._responses_chat_bridge_input(canonical)

        self.assertEqual(bridged, canonical)
        self.assertFalse(stats["changed"])

    def test_chat_bridge_preserves_legacy_exec_patch_arguments(self) -> None:
        hooks, _ = load_hook_module()
        patch = "*** Begin Patch\n*** Update File: a.js\n*** End Patch"
        source = "text(await tools.apply_patch(patch));"
        canonical = [
            {
                "type": "custom_tool_call",
                "id": "ctc_exec_patch",
                "call_id": "call_exec_patch",
                "name": "exec",
                "input": source,
                "arguments": {"patch": patch},
                "status": "completed",
            }
        ]

        bridged, _ = hooks._responses_chat_bridge_input(canonical)

        self.assertEqual(
            json.loads(bridged[0]["arguments"]),
            {"patch": patch, "input": source},
        )
        self.assertEqual(canonical[0]["arguments"], {"patch": patch})

    def test_chat_bridge_flattens_replayed_namespace_calls_to_the_declared_names(self) -> None:
        hooks, _ = load_hook_module()
        tools = [
            {
                "type": "namespace",
                "name": "functions",
                "tools": [
                    {"type": "function", "name": "exec_command"},
                ],
            },
            {
                "type": "namespace",
                "name": "clock",
                "tools": [
                    {"type": "function", "name": "sleep"},
                ],
            },
        ]
        # The first call is an item still carrying its namespace; the second
        # one is a name an earlier bridged turn already qualified. Both must
        # reach the upstream as the bare chat tool name the bridge declared.
        canonical = [
            {
                "type": "function_call",
                "name": "exec_command",
                "namespace": "functions",
                "arguments": '{"cmd":"pwd"}',
                "call_id": "c1",
            },
            {
                "type": "function_call_output",
                "call_id": "c1",
                "output": "ok",
            },
            {
                "type": "function_call",
                "name": "functions__exec_command",
                "arguments": '{"cmd":"ls"}',
                "call_id": "c2",
            },
            {
                "type": "function_call",
                "name": "clock__sleep",
                "arguments": '{"duration_ms":1}',
                "call_id": "c3",
            },
        ]

        bridged, stats = hooks._responses_chat_bridge_input(canonical, tools)

        self.assertEqual(
            [item.get("name") for item in bridged if "name" in item],
            ["exec_command", "exec_command", "sleep"],
        )
        for item in bridged:
            self.assertNotIn("namespace", item)
        self.assertEqual(stats["flattened_namespace_calls"], 3)
        # A namespace whose every child was deduplicated away declares none of
        # its own, so only the declared child can answer the call.
        deduped = [
            {
                "type": "namespace",
                "name": "mcp__node_repl",
                "tools": [{"type": "function", "name": "js"}],
            },
            {
                "type": "namespace",
                "name": "mcp__cua_repl",
                "tools": [{"type": "function", "name": "js"}],
            },
        ]
        node_repl_call, node_repl_stats = hooks._responses_chat_bridge_input(
            [{"type": "function_call", "name": "mcp__node_repl__js", "call_id": "c5"}],
            deduped,
        )
        self.assertEqual(node_repl_call[0]["name"], "js")
        self.assertEqual(node_repl_stats["flattened_namespace_calls"], 1)
        # A call whose tool the bridge never declared keeps its recorded name
        # and its namespace: nothing here declares that tool to flatten by.
        untouched, untouched_stats = hooks._responses_chat_bridge_input(
            [
                {
                    "type": "function_call",
                    "name": "other__tool",
                    "namespace": "other",
                    "call_id": "c4",
                }
            ],
            tools,
        )
        self.assertEqual(untouched[0]["name"], "other__tool")
        self.assertEqual(untouched[0]["namespace"], "other")
        self.assertEqual(untouched_stats["changed"], False)

    def test_responses_tool_bridge_describes_codex_local_file_workflow(self) -> None:
        hooks, _ = load_hook_module()

        exec_tool = hooks._responses_bridge_function_tool(
            {
                "type": "function",
                "name": "exec_command",
                "description": "Run a command.",
                "parameters": {
                    "type": "object",
                    "properties": {"cmd": {"type": "string"}},
                    "required": ["cmd"],
                },
            }
        )
        patch_tool = hooks._responses_bridge_custom_tool(
            {
                "type": "custom",
                "name": "apply_patch",
                "description": "Apply a patch. This is a FREEFORM tool, so do not wrap the patch in JSON.",
            }
        )
        code_exec_tool = hooks._responses_bridge_custom_tool(
            {
                "type": "custom",
                "name": "exec",
                "description": "Run code.",
            }
        )

        self.assertIsNotNone(exec_tool)
        self.assertIsNotNone(patch_tool)
        self.assertIsNotNone(code_exec_tool)
        assert exec_tool is not None
        assert patch_tool is not None
        assert code_exec_tool is not None
        self.assertIn("inspect repository files", exec_tool["description"])
        self.assertIn("run project commands", exec_tool["description"])
        self.assertIn("file reads in one command", exec_tool["description"])
        self.assertIn("Use this for file edits", patch_tool["description"])
        patch_description = patch_tool["description"].casefold()
        self.assertIn("apply a patch.", patch_description)
        self.assertNotIn("do not wrap the patch in json", patch_description)
        self.assertIn("string in the input field", patch_description)
        self.assertEqual(patch_tool["parameters"]["properties"]["input"]["type"], "string")
        self.assertRegex(patch_description, r"\b(?:one|single)\s+patch\b")
        self.assertIn("multiple files", patch_description)
        self.assertIn("multiple hunks", patch_description)
        self.assertRegex(
            patch_description,
            r"(?:fail\w*|does not apply|cannot be applied)",
        )
        self.assertRegex(patch_description, r"re[- ]?read")
        self.assertIn("executable JavaScript", code_exec_tool["description"])
        self.assertIn("Promise.allSettled", code_exec_tool["description"])
        self.assertIn("Never pass a bare *** Begin Patch", code_exec_tool["description"])
        self.assertIn("tools.apply_patch", code_exec_tool["description"])

    def test_responses_tool_bridge_repairs_complete_bare_exec_patch(self) -> None:
        hooks, _ = load_hook_module()
        patch = """*** Begin Patch
*** Update File: example.txt
@@
-before
+after
*** End Patch"""

        restored = hooks._restore_response_custom_tool_call(
            {
                "type": "function_call",
                "id": "fc_exec",
                "call_id": "call_exec",
                "name": "exec",
                "arguments": json.dumps({"input": patch}),
                "status": "completed",
            },
            {"exec"},
        )

        self.assertEqual(restored["type"], "custom_tool_call")
        self.assertEqual(restored["id"], "ctc_exec")
        self.assertEqual(
            restored["input"],
            f"text(await tools.apply_patch({json.dumps(patch, ensure_ascii=False)}));",
        )

    def test_responses_tool_bridge_restores_namespace_on_custom_tool_call(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "input": [
                {
                    "type": "additional_tools",
                    "tools": [
                        {
                            "type": "namespace",
                            "name": "functions",
                            "tools": [{"type": "custom", "name": "exec"}],
                        }
                    ],
                }
            ]
        }
        retry_kwargs = {"input": request["input"]}
        metadata = {"responses_chat_bridge": True}
        hooks._with_responses_chat_bridge_compatible_tools(retry_kwargs, metadata)

        mapping = hooks._responses_namespace_tool_map(
            request["input"],
            retry_kwargs,
        )
        self.assertEqual(mapping.get("exec"), "functions")
        restored = hooks._restore_response_custom_tool_call(
            {
                "type": "function_call",
                "id": "fc_exec",
                "call_id": "call_exec",
                "name": "exec",
                "arguments": '{"input":"text(await tools.exec_command({\\"cmd\\":\\"pwd\\"}));"}',
                "status": "completed",
            },
            {"exec"},
        )
        restored = hooks._restore_response_function_call_namespace(
            restored,
            mapping,
        )
        self.assertEqual(restored["type"], "custom_tool_call")
        self.assertEqual(restored["namespace"], "functions")
        self.assertEqual(restored["name"], "exec")

    def test_exec_patch_repair_leaves_javascript_and_partial_patch_unchanged(self) -> None:
        hooks, _ = load_hook_module()
        javascript = 'text(await tools.exec_command({"cmd":"pwd"}));'
        partial_patch = "*** Begin Patch\n*** Update File: example.txt"

        self.assertEqual(hooks._normalize_exec_custom_tool_input(javascript), javascript)
        self.assertEqual(
            hooks._normalize_exec_custom_tool_input(partial_patch),
            partial_patch,
        )

    def test_trace_tool_summary_expands_namespace_children(self) -> None:
        hooks, _ = load_hook_module()

        tools = [
            {"type": "function", "name": "exec_command"},
            {
                "type": "namespace",
                "name": "codex_app",
                "tools": [
                    {
                        "type": "function",
                        "name": "read_thread",
                        "parameters": {"type": "object"},
                    },
                    {
                        "type": "function",
                        "function": {"name": "set_thread_title"},
                    },
                ],
            },
        ]

        self.assertEqual(
            hooks._trace_tool_names(tools),
            ["exec_command", "codex_app", "read_thread", "set_thread_title"],
        )
        exposed = hooks._trace_tools_summary({"tools": tools})["exposed"]
        self.assertEqual(exposed[1], {"type": "namespace", "name": "codex_app"})
        self.assertEqual(
            exposed[2],
            {"type": "function", "name": "read_thread", "namespace": "codex_app"},
        )
        self.assertEqual(
            exposed[3],
            {"type": "function", "name": "set_thread_title", "namespace": "codex_app"},
        )

    def test_selected_deployment_metadata_is_remembered_for_stream_timeouts(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {"model": "default-chat", "litellm_metadata": {"headers": {"session-id": "s1"}}}
        deployment = {
            "litellm_params": {
                "model": "openai/default-chat",
                "order": 3,
                "api_base": "https://headers.example/v1",
            },
            "model_info": {
                "id": "pro",
                "provider": "compat_provider",
                "api_key_name": "x-pro",
                "route_key": "compat_provider / openai/default-chat / key=x-pro / order=3",
            },
        }

        hooks._remember_selected_deployment_for_request(request_kwargs, deployment)

        metadata = request_kwargs["litellm_metadata"]
        self.assertEqual(metadata["headers"], {"session-id": "s1"})
        self.assertEqual(metadata["api_base"], "https://headers.example/v1")
        self.assertEqual(metadata["model_info"]["id"], "pro")
        self.assertEqual(metadata["model_info"]["order"], 3)
        self.assertEqual(metadata["model_info"]["model"], "openai/default-chat")

    def test_third_party_responses_route_bridges_client_tools_to_responses_functions(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "balanced-chat",
            "input": "简单运行一下websearch，搜Sample City weather",
            "stream": True,
            "reasoning": {"effort": "xhigh"},
            "tools": [
                {"type": "web_search"},
                {"type": "custom", "name": "apply_patch", "description": "Edit files."},
                {"type": "tool_search"},
                {
                    "type": "namespace",
                    "name": "multi_agent_v2",
                    "tools": [
                        {
                            "type": "function",
                            "name": "spawn_agent",
                            "parameters": {"type": "object"},
                        }
                    ],
                },
            ],
            "model_info": {
                "id": "provider_beta-generic-chat",
                "provider": "provider_beta",
                "route_key": "provider_beta / openai/vendor-chat / key=default",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": True,
                "supports_responses_web_search": False,
                "supported_upstream_url_surfaces": [
                    "openai/chat",
                    "openai/responses",
                    "anthropic",
                ],
            },
        }

        # The Hosted declaration is the caller's tool: the tool adapter
        # forwards it untouched and never substitutes proxy-side search.
        self.assertIsNone(
            hooks._responses_chat_bridge_preemptive_kwargs(
                request_kwargs,
                include_hosted_web_search_unsupported=True,
                include_client_tool_unsupported=True,
            )
        )

        responses_bridge_kwargs = (
            hooks._responses_tool_adapter_preemptive_kwargs(request_kwargs)
        )
        self.assertIsNotNone(responses_bridge_kwargs)
        assert responses_bridge_kwargs is not None
        self.assertNotIn("use_chat_completions_api", responses_bridge_kwargs)
        self.assertFalse(responses_bridge_kwargs["parallel_tool_calls"])
        metadata = responses_bridge_kwargs["litellm_metadata"]
        self.assertTrue(metadata[hooks._RESPONSES_TOOL_ADAPTER_METADATA_KEY])
        self.assertFalse(
            metadata[
                "responses_tool_adapter_parallel_tool_calls_defaulted"
            ]
        )
        self.assertEqual(
            metadata["responses_tool_adapter_preemptive_reason"],
            "client_tools_need_responses_tool_adapter",
        )
        self.assertEqual(
            [tool.get("type") for tool in responses_bridge_kwargs["tools"]],
            ["web_search", "function", "function", "function"],
        )
        self.assertEqual(
            [tool.get("name") for tool in responses_bridge_kwargs["tools"]],
            [None, "apply_patch", "tool_search", "spawn_agent"],
        )
        self.assertEqual(
            responses_bridge_kwargs["tools"][0],
            {"type": "web_search"},
        )
        stats = metadata["responses_tool_adapter_tool_sanitized"]
        self.assertEqual(stats["bridged_custom_tools"], 1)
        self.assertEqual(stats["bridged_tool_search_tools"], 1)
        self.assertEqual(stats["bridged_namespace_tools"], 1)
        self.assertEqual(stats["dropped_web_search_tools"], 0)

    def test_responses_tool_adapter_preserves_explicit_parallel_tool_calls(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "use tools",
            "tools": [
                {
                    "type": "namespace",
                    "name": "browser",
                    "tools": [
                        {
                            "type": "function",
                            "name": "open_page",
                            "parameters": {"type": "object"},
                        }
                    ],
                }
            ],
            "parallel_tool_calls": True,
            "model_info": {
                "id": "third-party-responses",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": True,
            },
        }

        bridge_kwargs = hooks._responses_tool_adapter_preemptive_kwargs(
            request_kwargs
        )

        self.assertIsNotNone(bridge_kwargs)
        assert bridge_kwargs is not None
        self.assertTrue(bridge_kwargs["parallel_tool_calls"])
        self.assertNotIn(
            "responses_tool_adapter_parallel_tool_calls_defaulted",
            bridge_kwargs["litellm_metadata"],
        )

    def test_responses_tool_adapter_preserves_named_snapshot_choice(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "check descendants",
            "tools": [
                {
                    "type": "namespace",
                    "name": "collaboration",
                    "tools": [
                        {"type": "function", "name": "list_agents"},
                        {"type": "function", "name": "interrupt_agent"},
                    ],
                }
            ],
            "tool_choice": {"type": "function", "name": "list_agents"},
            "model_info": {
                "id": "third-party-responses",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": True,
            },
        }

        bridge_kwargs = hooks._responses_tool_adapter_preemptive_kwargs(
            request_kwargs
        )

        self.assertIsNotNone(bridge_kwargs)
        assert bridge_kwargs is not None
        self.assertEqual(
            bridge_kwargs["tool_choice"],
            {"type": "function", "name": "list_agents"},
        )
        self.assertEqual(
            [tool["name"] for tool in bridge_kwargs["tools"]],
            ["list_agents", "interrupt_agent"],
        )

    async def test_textual_lifecycle_recovery_choice_reaches_adapter_provider(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "request_id": "req-textual-lifecycle-adapter-wire",
            "model": "default-chat",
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
                                {"type": "function", "name": "followup_task"},
                            ],
                        }
                    ],
                },
                {"role": "user", "content": "Check the running agents."},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": '[{"name":"list_agents","parameters":{}}]',
                        }
                    ],
                },
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": '[{"name":"list_agents","parameters":{}}]',
                        }
                    ],
                },
            ],
            "tools": [],
            "tool_choice": "auto",
            "litellm_params": {"tool_choice": "auto"},
            "stream": True,
            "client_metadata": {"x-codex-turn-metadata": '{"request_kind":"turn"}'},
            "model_info": {
                "id": "third-party-responses",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": True,
            },
        }

        recovered = hooks._codex_contract_module.with_progress_message_contract(
            request_kwargs
        )
        self.assertIsNotNone(recovered)
        assert recovered is not None
        expected_choice = {"type": "function", "name": "list_agents"}
        self.assertEqual(recovered["tool_choice"], expected_choice)
        self.assertEqual(recovered["extra_body"]["tool_choice"], expected_choice)
        self.assertEqual(request_kwargs["tool_choice"], expected_choice)
        self.assertEqual(request_kwargs["extra_body"]["tool_choice"], expected_choice)
        self.assertEqual(recovered["litellm_params"]["tool_choice"], expected_choice)
        self.assertEqual(request_kwargs["litellm_params"]["tool_choice"], expected_choice)

        bridge_kwargs = hooks._responses_tool_adapter_preemptive_kwargs(recovered)
        self.assertIsNotNone(bridge_kwargs)
        assert bridge_kwargs is not None
        provider_requests = []

        async def fake_provider(**kwargs):
            provider_requests.append(kwargs)
            return {"ok": True}

        result = await hooks._execute_responses_tool_adapter_call(
            fake_provider,
            bridge_kwargs,
            original_request_kwargs=request_kwargs,
        )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(provider_requests), 1)
        self.assertEqual(provider_requests[0]["tool_choice"], expected_choice)
        self.assertEqual(provider_requests[0]["extra_body"]["tool_choice"], expected_choice)
        self.assertEqual(provider_requests[0]["litellm_params"]["tool_choice"], expected_choice)
        self.assertNotIn("parameters", provider_requests[0]["tool_choice"])

    def test_unknown_client_tool_support_does_not_preemptively_bridge(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "use tools",
            "tools": [
                {"type": "custom", "name": "apply_patch"},
                {"type": "tool_search"},
                {
                    "type": "namespace",
                    "name": "browser",
                    "tools": [
                        {
                            "type": "function",
                            "name": "open_page",
                            "parameters": {"type": "object"},
                        }
                    ],
                },
            ],
            "model_info": {
                "id": "third-party-responses",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
            },
        }

        self.assertIsNone(
            hooks._responses_tool_adapter_preemptive_kwargs(
                request_kwargs
            )
        )

    def test_unknown_codex_client_tool_support_preemptively_bridges(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "use tools",
            "tools": [
                {
                    "type": "namespace",
                    "name": "functions",
                    "tools": [
                        {"type": "custom", "name": "exec"},
                    ],
                }
            ],
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "model_info": {
                "id": "third-party-responses",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
            },
        }

        bridge_kwargs = hooks._responses_tool_adapter_preemptive_kwargs(
            request_kwargs
        )

        self.assertIsNotNone(bridge_kwargs)
        assert bridge_kwargs is not None
        self.assertEqual(
            [tool["name"] for tool in bridge_kwargs["tools"]],
            ["exec"],
        )

    def test_unknown_nested_custom_tool_support_tries_native_first(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "use tools",
            "tools": [
                {
                    "type": "namespace",
                    "name": "functions",
                    "tools": [
                        {
                            "type": "custom",
                            "name": "exec",
                            "description": "Run JavaScript.",
                        }
                    ],
                }
            ],
            "model_info": {
                "id": "third-party-responses",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
            },
        }

        self.assertIsNone(
            hooks._responses_tool_adapter_preemptive_kwargs(
                request_kwargs
            )
        )

    def test_responses_tool_adapter_converts_namespace_custom_tool(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "use tools",
            "tools": [
                {
                    "type": "namespace",
                    "name": "functions",
                    "tools": [
                        {
                            "type": "custom",
                            "name": "exec",
                            "description": "Run JavaScript.",
                        }
                    ],
                }
            ],
            "model_info": {
                "id": "third-party-responses",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": True,
            },
        }

        bridge_kwargs = hooks._responses_tool_adapter_preemptive_kwargs(
            request_kwargs
        )

        self.assertIsNotNone(bridge_kwargs)
        assert bridge_kwargs is not None
        self.assertEqual([tool["name"] for tool in bridge_kwargs["tools"]], ["exec"])
        self.assertTrue(
            bridge_kwargs["tools"][0][hooks._RESPONSES_BRIDGE_CUSTOM_TOOL_KEY]
        )
        self.assertEqual(
            bridge_kwargs["tools"][0]["parameters"]["required"],
            ["input"],
        )

    def test_explicit_function_tool_unsupported_disables_bridge(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "use tools",
            "tools": [{"type": "custom", "name": "apply_patch"}],
            "model_info": {
                "id": "third-party-responses",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": False,
            },
        }

        self.assertIsNone(
            hooks._responses_tool_adapter_preemptive_kwargs(
                request_kwargs
            )
        )

    def test_explicit_client_tool_support_does_not_preemptively_chat_bridge(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "balanced-chat",
            "input": "use tools",
            "tools": [
                {"type": "custom", "name": "apply_patch", "description": "Edit files."},
                {"type": "tool_search"},
            ],
            "model_info": {
                "id": "third-party-native-client-tools",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": True,
            },
        }

        bridge_kwargs = hooks._responses_chat_bridge_preemptive_kwargs(
            request_kwargs,
            include_hosted_web_search_unsupported=True,
            include_client_tool_unsupported=True,
        )

        self.assertIsNone(bridge_kwargs)

    def test_codex_additional_tools_are_lifted_for_responses_tool_adapter(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "balanced-chat",
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [
                        {
                            "type": "custom",
                            "name": "apply_patch",
                            "description": "Edit files.",
                        }
                    ],
                },
                {"role": "user", "content": "Edit the file."},
            ],
            "stream": True,
            "tools": [],
            "model_info": {
                "id": "third-party-responses",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": True,
            },
        }

        bridge_kwargs = hooks._responses_tool_adapter_preemptive_kwargs(
            request_kwargs
        )

        self.assertIsNotNone(bridge_kwargs)
        assert bridge_kwargs is not None
        self.assertEqual([tool["name"] for tool in bridge_kwargs["tools"]], ["apply_patch"])
        self.assertTrue(
            bridge_kwargs["tools"][0][hooks._RESPONSES_BRIDGE_CUSTOM_TOOL_KEY]
        )
        self.assertNotIn(
            "additional_tools",
            json.dumps(bridge_kwargs["input"], ensure_ascii=False),
        )
        metadata = bridge_kwargs["litellm_metadata"]
        self.assertEqual(
            metadata["responses_tool_adapter_input_sanitized"],
            {
                "changed": True,
                "dropped_tool_search_items": 0,
                "dropped_additional_tools_items": 1,
            },
        )

    def test_native_openai_route_does_not_preemptively_bridge_codex_tools(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "use tools",
            "tools": [
                {"type": "web_search"},
                {"type": "tool_search"},
                {
                    "type": "namespace",
                    "name": "multi_agent_v2",
                    "tools": [{"type": "function", "name": "spawn_agent"}],
                },
            ],
            "model_info": {
                "id": "openai-native",
                "provider": "openai",
                "supports_responses_hosted_tools": True,
                "supports_responses_client_tools": True,
            },
        }

        bridge_kwargs = hooks._responses_chat_bridge_preemptive_kwargs(
            request_kwargs,
            include_hosted_web_search_unsupported=True,
            include_client_tool_unsupported=True,
        )

        self.assertIsNone(bridge_kwargs)

    def test_selected_chat_route_does_not_honor_stale_function_bridge_marker(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "openai/oai-deepseek-v4-pro",
            "input": "use tools",
            "tools": [
                {
                    "type": "namespace",
                    "name": "collaboration",
                    "tools": [{"type": "function", "name": "list_agents"}],
                }
            ],
            "model_info": {
                "id": "chat-route",
                "provider": "atlas",
                "upstream_url_surface": "openai/chat",
                "supported_upstream_url_surfaces": ["openai/chat"],
            },
            "litellm_metadata": {
                hooks._RESPONSES_TOOL_ADAPTER_PREEMPTIVE_METADATA_KEY: True,
            },
        }

        self.assertIsNone(
            hooks._responses_tool_adapter_preemptive_kwargs(request_kwargs)
        )
        chat_bridge_kwargs = hooks._responses_chat_bridge_preemptive_kwargs(
            request_kwargs,
            include_client_tool_unsupported=True,
            allow_selected_marker=True,
        )
        self.assertIsNotNone(chat_bridge_kwargs)
        assert chat_bridge_kwargs is not None
        self.assertTrue(chat_bridge_kwargs["use_chat_completions_api"])

    async def test_successful_chat_bridge_remembers_protocol_fallback(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "routing.json"
            self.set_env(hooks._DEPLOYMENT_COOLDOWN_FILE_ENV, str(state_path))
            self.set_env(hooks._PROTOCOL_FALLBACK_TTL_SECONDS_ENV, "600")
            bridge_kwargs = {
                "call_type": "aresponses",
                "model": "openai/oai-deepseek-v4-pro",
                "input": "hello",
                "use_chat_completions_api": True,
                "_young_router_upstream_url_surface": "openai/chat",
                "_young_router_upstream_url_surface_deployment_id": "chat-route",
                "_young_router_protocol_fallback_from_surface": "openai/responses",
                "_young_router_protocol_fallback_client_surface": "openai/responses",
                "model_info": {
                    "id": "chat-route",
                    "upstream_url_surface": "openai/chat",
                    "upstream_protocol_mode": "fallback",
                },
            }

            async def original_function(**_kwargs):
                return {
                    "id": "resp_ok",
                    "object": "response",
                    "status": "completed",
                    "output_text": "ok",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "ok"}],
                        }
                    ],
                }

            response = await hooks._execute_responses_chat_bridge_call(
                original_function,
                bridge_kwargs,
                original_request_kwargs=bridge_kwargs,
                start_event="responses_chat_bridge_preemptive_start",
                error_event="responses_chat_bridge_preemptive_error",
            )

            self.assertEqual(response["output_text"], "ok")
            self.assertEqual(
                bridge_kwargs["_young_router_protocol_fallback_from_surface"],
                "openai/responses",
            )
            deployment = {
                "litellm_params": {"model": "openai/oai-deepseek-v4-pro"},
                "model_info": bridge_kwargs["model_info"],
            }
            self.assertEqual(
                hooks._request_surface_for_deployment(
                    {"call_type": "aresponses", "input": "again"},
                    deployment,
                ),
                "openai/chat",
            )

    async def test_chat_bridge_inherits_protocol_fallback_state_from_outer_request(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "routing.json"
            self.set_env(hooks._DEPLOYMENT_COOLDOWN_FILE_ENV, str(state_path))
            self.set_env(hooks._PROTOCOL_FALLBACK_TTL_SECONDS_ENV, "600")
            bridge_kwargs = {
                "call_type": "aresponses",
                "model": "openai/oai-deepseek-v4-pro",
                "input": "hello",
                "use_chat_completions_api": True,
                "_young_router_upstream_url_surface": "openai/chat",
                "_young_router_upstream_url_surface_deployment_id": "chat-route",
                "model_info": {
                    "id": "chat-route",
                    "upstream_url_surface": "openai/chat",
                    "upstream_protocol_mode": "fallback",
                },
            }
            outer_request = {
                "_young_router_protocol_fallback_from_surface": "openai/responses",
                "_young_router_protocol_fallback_client_surface": "openai/responses",
                "_young_router_upstream_url_surface_deployment_id": "chat-route",
                "model_info": bridge_kwargs["model_info"],
            }

            async def original_function(**_kwargs):
                return {
                    "id": "resp_outer_state_ok",
                    "object": "response",
                    "status": "completed",
                    "output_text": "ok",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "ok"}],
                        }
                    ],
                }

            response = await hooks._execute_responses_chat_bridge_call(
                original_function,
                bridge_kwargs,
                original_request_kwargs=outer_request,
                start_event="responses_chat_bridge_preemptive_start",
                error_event="responses_chat_bridge_preemptive_error",
            )

            self.assertEqual(response["output_text"], "ok")
            payload = runtime_store.read_document(state_path)
            self.assertEqual(
                payload["protocol_fallbacks"]["chat-route|openai/responses"][
                    "fallback_surface"
                ],
                "openai/chat",
            )

    async def test_selected_chat_surface_retries_xhigh_only_after_explicit_error(self) -> None:
        hooks, _ = load_hook_module()
        calls = []

        class ProviderBadRequest(Exception):
            status_code = 400

        async def original_generic_function(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise ProviderBadRequest(
                    "OpenAIException - level \"xhigh\" not supported, "
                    "valid levels: low, medium, high"
                )
            return {"ok": True}

        request_kwargs = {"original_generic_function": original_generic_function}
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)

        response = await request_kwargs["original_generic_function"](
            call_type="aresponses",
            model="balanced-chat",
            input="试一下computeruse",
            reasoning={"effort": "xhigh"},
            use_chat_completions_api=True,
            _young_router_upstream_url_surface="openai/chat",
            tools=[
                {"type": "tool_search"},
                {
                    "type": "namespace",
                    "name": "multi_agent_v2",
                    "tools": [
                        {
                            "type": "function",
                            "name": "spawn_agent",
                            "parameters": {"type": "object"},
                        }
                    ],
                },
            ],
            model_info={
                "id": "provider_beta-generic-chat",
                "provider": "provider_beta",
                "route_key": "provider_beta / openai/vendor-chat / key=default",
                "upstream_url_surface": "openai/chat",
                "supported_upstream_url_surfaces": [
                    "openai/chat",
                    "anthropic",
                ],
            },
        )

        self.assertEqual(response, {"ok": True})
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0]["use_chat_completions_api"])
        self.assertEqual(calls[0]["reasoning"]["effort"], "xhigh")
        self.assertEqual(calls[1]["reasoning"]["effort"], "high")
        self.assertTrue(
            calls[1]["litellm_metadata"][
                hooks._XHIGH_REASONING_COMPAT_RETRY_METADATA_KEY
            ]
        )
        self.assertEqual(
            [tool.get("type") for tool in calls[1]["tools"]],
            ["tool_search", "namespace"],
        )

    async def test_generic_response_wrapper_does_not_retry_non_responses_404(self) -> None:
        hooks, _ = load_hook_module()
        calls = []

        class PlainNotFound(Exception):
            status_code = 404

        error = PlainNotFound('{"detail":"Not Found"}')

        async def original_generic_function(**kwargs):
            calls.append(kwargs)
            raise error

        request_kwargs = {"original_generic_function": original_generic_function}
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)

        with self.assertRaises(PlainNotFound):
            await request_kwargs["original_generic_function"](
                model="balanced-chat",
                messages=[{"role": "user", "content": "hi"}],
            )

        self.assertEqual(len(calls), 1)

    async def test_generic_response_wrapper_does_not_loop_chat_bridge_retry(self) -> None:
        hooks, _ = load_hook_module()
        calls = []

        class ResponsesNotFound(Exception):
            status_code = 404

        error = ResponsesNotFound('OpenAIException - {"detail":"Not Found"}')

        async def original_generic_function(**kwargs):
            calls.append(kwargs)
            raise error

        request_kwargs = {"original_generic_function": original_generic_function}
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)

        with self.assertRaises(ResponsesNotFound):
            await request_kwargs["original_generic_function"](
                call_type="aresponses",
                model="balanced-chat",
                input="hi",
                use_chat_completions_api=True,
            )

        self.assertEqual(len(calls), 1)

    def test_xhigh_reasoning_retry_requires_explicit_unsupported_error(self) -> None:
        hooks, _ = load_hook_module()

        class ProviderBadRequest(Exception):
            status_code = 400

        request_kwargs = {
            "model": "default-chat",
            "reasoning": {"effort": "xhigh"},
        }

        generic_error = ProviderBadRequest(
            "invalid_request_error: bad reasoning_effort xhigh"
        )
        self.assertIsNone(
            hooks._xhigh_reasoning_compat_retry_kwargs(generic_error, request_kwargs)
        )

        missing_high_list_error = ProviderBadRequest(
            "invalid_request_error: valid values are low, medium; got xhigh"
        )
        self.assertIsNone(
            hooks._xhigh_reasoning_compat_retry_kwargs(
                missing_high_list_error,
                request_kwargs,
            )
        )

        unsupported_error = ProviderBadRequest(
            "invalid_request_error: xhigh is not supported for reasoning.effort"
        )
        retry_kwargs = hooks._xhigh_reasoning_compat_retry_kwargs(
            unsupported_error,
            request_kwargs,
        )
        self.assertIsNotNone(retry_kwargs)
        assert retry_kwargs is not None
        self.assertEqual(retry_kwargs["reasoning"]["effort"], "high")
        self.assertTrue(
            retry_kwargs["litellm_metadata"][
                hooks._XHIGH_REASONING_COMPAT_RETRY_METADATA_KEY
            ]
        )

        allowed_values_error = ProviderBadRequest(
            "invalid_request_error: reasoning.effort must be one of low, medium, high; got xhigh"
        )
        retry_kwargs = hooks._xhigh_reasoning_compat_retry_kwargs(
            allowed_values_error,
            request_kwargs,
        )
        self.assertIsNotNone(retry_kwargs)
        assert retry_kwargs is not None
        self.assertEqual(retry_kwargs["reasoning"]["effort"], "high")

        pydantic_literal_error = ProviderBadRequest(
            "1 validation error: {'type': 'literal_error', "
            "'loc': ('body', 'reasoning_effort'), "
            "\"msg\": \"Input should be 'none', 'low', 'medium', 'high' or 'max'\", "
            "'input': 'xhigh'}"
        )
        retry_kwargs = hooks._xhigh_reasoning_compat_retry_kwargs(
            pydantic_literal_error,
            {
                "model": "balanced-chat",
                "reasoning": {"effort": "xhigh"},
                "reasoning_effort": "xhigh",
            },
        )
        self.assertIsNotNone(retry_kwargs)
        assert retry_kwargs is not None
        self.assertEqual(retry_kwargs["reasoning"]["effort"], "max")
        self.assertEqual(retry_kwargs["reasoning_effort"], "max")

    def test_tool_search_function_call_rewrites_to_response_tool_search_call(self) -> None:
        hooks, _ = load_hook_module()

        converted = hooks._responses_tool_search_call_from_function_call(
            {
                "type": "function_call",
                "id": "call_search",
                "call_id": "call_search",
                "name": "tool_search",
                "arguments": '{"query":"spawn agent","limit":8}',
                "status": "completed",
            }
        )

        dumped = hooks._jsonable(converted)
        self.assertEqual(dumped["type"], "tool_search_call")
        self.assertEqual(dumped["id"], "call_search")
        self.assertEqual(dumped["call_id"], "call_search")
        self.assertEqual(dumped["execution"], "client")
        self.assertEqual(dumped["status"], "completed")
        self.assertEqual(dumped["arguments"], {"query": "spawn agent", "limit": 8})

    def test_reasoning_summary_is_preserved_while_duplicate_message_is_stripped(self) -> None:
        hooks, _ = load_hook_module()
        response = {
            "id": "resp_chat",
            "object": "response",
            "status": "completed",
            "output_text": "Let me check the current",
            "output": [
                {
                    "id": "rs_1",
                    "type": "reasoning",
                    "summary": [
                        {"type": "summary_text", "text": "Let me check the current"}
                    ],
                },
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "Let me check the current"}
                    ],
                },
                {
                    "id": "msg_blank",
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "\n\n"}],
                },
                {
                    "id": "call_1",
                    "type": "function_call",
                    "name": "exec_command",
                    "arguments": '{"cmd":"pwd"}',
                    "status": "completed",
                },
            ],
        }

        # A public reasoning summary is delivered only to a client that asked
        # for raw reasoning: non-final thinking is not assistant output, so the
        # unrequested default hides it instead of pasting it into the turn.
        sanitized = hooks._sanitize_response_reasoning_items(
            response,
            {"reasoning": {"summary": "raw"}},
        )

        self.assertNotIn("output_text", sanitized)
        self.assertEqual(
            sanitized["output"],
            [
                {
                    "id": "rs_1",
                    "type": "reasoning",
                    "summary": [
                        {"type": "summary_text", "text": "Let me check the current"}
                    ],
                    # The same thinking on the field the next replay is read
                    # from: a client stores what it was given, and replays it
                    # verbatim on the following turn.
                    "content": [
                        {"type": "reasoning_text", "text": "Let me check the current"}
                    ],
                },
                {
                    "id": "call_1",
                    "type": "function_call",
                    "name": "exec_command",
                    "arguments": '{"cmd":"pwd"}',
                    "status": "completed",
                }
            ],
        )

    async def test_responses_api_proxy_request_path_does_not_change_deployment_order(self) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()

        deployments = [
            {
                "litellm_params": {
                    "api_base": "https://api.primary.example/v1",
                    "order": 1,
                },
                "model_info": {"id": "primary_provider", "supports_responses_image_generation_tool": False},
            },
            {
                "litellm_params": {
                    "api_base": "https://headers.example/v1",
                    "order": 2,
                },
                "model_info": {"id": "compat_provider-normal", "supports_responses_image_generation_tool": False},
            },
            {
                "litellm_params": {
                    "api_base": "https://api.backup.example/v1",
                    "order": 3,
                },
                "model_info": {"id": "backup_provider", "supports_responses_image_generation_tool": True},
            },
        ]

        filtered = await hook.async_filter_deployments(
            "runtime-model-alias",
            deployments,
            messages=None,
            request_kwargs={
                "input": [{"role": "user", "content": "Say pong only."}],
                "proxy_server_request": {
                    "url": "http://127.0.0.1:4000/v1/responses",
                    "method": "POST",
                },
            },
        )

        self.assertEqual(filtered, deployments)

    async def test_responses_api_non_string_type_does_not_break_routing(self) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()

        def aresponses():
            pass

        deployments = [
            {
                "litellm_params": {"api_base": "https://api.primary.example/v1"},
                "model_info": {"id": "primary_provider", "supports_vision": False},
            },
            {
                "litellm_params": {"api_base": "https://headers.example/v1"},
                "model_info": {"id": "compat_provider-normal", "supports_vision": True},
            },
        ]

        filtered = await hook.async_filter_deployments(
            "runtime-model-alias",
            deployments,
            messages=None,
            request_kwargs={
                "original_generic_function": aresponses,
                "input": [
                    {
                        "type": ["message"],
                        "content": [
                            {"type": ["input_text"], "text": "Say pong only."},
                        ],
                    }
                ],
            },
        )

        self.assertEqual(filtered, deployments)


if __name__ == "__main__":
    unittest.main()
