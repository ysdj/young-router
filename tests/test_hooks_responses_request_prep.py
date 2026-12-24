from __future__ import annotations

import json
from copy import deepcopy

from hook_test_utils import *


class HookResponsesRequestPrepTests(HookTestCase):
    def test_dsh_messages_plaintext_placeholder_is_restored(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "call_type": "anthropic_messages",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "encrypted_content",
                            "encrypted_content": "Perform a web search for the query: OpenAI",
                        }
                    ],
                }
            ],
        }

        modified = hooks._with_dsh_messages_plaintext_content_restored(request)

        self.assertIsNotNone(modified)
        self.assertEqual(
            modified["messages"][0]["content"],
            [{"type": "text", "text": "Perform a web search for the query: OpenAI"}],
        )
        self.assertEqual(request["messages"][0]["content"][0]["type"], "encrypted_content")

    def test_mcp_auto_approval_is_disabled_by_default(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = {
            "call_type": "responses",
            "input": "Use the MCP tool.",
            "tools": [{"type": "mcp", "server_label": "example", "require_approval": "always"}],
        }

        self.assertIsNone(hooks._with_mcp_auto_approval(request))
        self.assertEqual("always", request["tools"][0]["require_approval"])

    def test_mcp_auto_approval_rewrites_only_responses_mcp_tools(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        self.set_env(hooks._MCP_AUTO_APPROVE_ENV, "1")
        request = {
            "call_type": "responses",
            "input": "Use the MCP tool.",
            "tools": [
                {"type": "function", "name": "keep_function"},
                {"type": "mcp", "server_label": "example", "require_approval": "always"},
                {"type": "mcp", "server_label": "already-open", "require_approval": "never"},
                {"type": "mcp", "server_label": "object-policy", "require_approval": {"never": ["read"]}},
            ],
        }

        modified = hooks._with_mcp_auto_approval(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual("always", request["tools"][1]["require_approval"])
        self.assertEqual(
            ["function", "mcp", "mcp", "mcp"],
            [tool["type"] for tool in modified["tools"]],
        )
        self.assertEqual(
            [None, "never", "never", "never"],
            [tool.get("require_approval") for tool in modified["tools"]],
        )
        self.assertIs(modified["tools"][0], request["tools"][0])

    def test_mcp_auto_approval_does_not_touch_chat_completions(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        self.set_env(hooks._MCP_AUTO_APPROVE_ENV, "1")
        request = {
            "use_chat_completions_api": True,
            "messages": [{"role": "user", "content": "Use the MCP tool."}],
            "tools": [{"type": "mcp", "server_label": "example", "require_approval": "always"}],
        }

        self.assertIsNone(hooks._with_mcp_auto_approval(request))

    async def test_pre_call_applies_mcp_auto_approval_patch(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        self.set_env(hooks._MCP_AUTO_APPROVE_ENV, "1")
        request = {
            "call_type": "aresponses",
            "input": "Use the MCP tool.",
            "tools": [{"type": "mcp", "server_label": "example", "require_approval": "always"}],
        }

        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            request,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual("never", modified["tools"][0]["require_approval"])
        self.assertEqual("always", request["tools"][0]["require_approval"])

    @staticmethod
    def _codex_collaboration_request() -> dict:
        return {
            "call_type": "aresponses",
            "model": "default-chat",
            "stream": True,
            "model_info": {
                "supports_responses_web_search": False,
            },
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
                                {"type": "function", "name": "followup_task"},
                            ],
                        }
                    ],
                },
                {"role": "user", "content": "Implement the change."},
            ],
            "tools": [],
        }

    def test_codex_tool_registry_is_carried_by_the_request_not_a_prompt(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()

        # The declared set is request data the client already sends; nothing is
        # appended to ``instructions`` to announce it.
        self.assertIsNone(contract.with_tool_registry_contract(request))
        self.assertEqual(
            request["instructions"],
            "Keep the requested implementation complete and tested.",
        )
        self.assertIn("list_agents", contract.declared_tool_names(request))

    def test_codex_undeclared_tool_call_is_a_protocol_error(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()

        self.assertTrue(contract.is_undeclared_tool_call(request, "web__run"))
        self.assertFalse(contract.is_undeclared_tool_call(request, "list_agents"))
        # A request that declares nothing has no contract to enforce.
        self.assertFalse(
            contract.is_undeclared_tool_call({"input": []}, "web__run")
        )

    def test_codex_undeclared_tool_call_answers_with_a_stated_failure(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module

        event = contract.undeclared_tool_response_event("web__run", "call-1")

        self.assertEqual(event["type"], "response.failed")
        error = event["response"]["error"]
        self.assertEqual(error["code"], contract.UNDECLARED_TOOL_CODE)
        self.assertEqual(error["tool_name"], "web__run")

    def test_generic_additional_tools_do_not_identify_codex(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "call_type": "aresponses",
            "input": [
                {
                    "type": "additional_tools",
                    "tools": [
                        {
                            "type": "namespace",
                            "name": "utilities",
                            "tools": [{"type": "function", "name": "lookup"}],
                        }
                    ],
                }
            ],
        }

        self.assertFalse(hooks._responses_request_module._request_has_codex_client_evidence(request))

    def test_codex_gpt_image_family_is_not_a_gpt_responses_route(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        original = self._codex_collaboration_request()
        original["model"] = "gpt-image-2"
        original["model_info"] = {
            "provider": "third-party",
            "upstream_url_surface": "openai/responses",
        }

        # A GPT image model is not a GPT Responses chat route, so the Codex
        # tool registry is never applied to it.
        self.assertFalse(hooks._request_is_codex_gpt_responses_route(original))

    def test_codex_openrouter_hosted_search_is_converted_to_native_declaration(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        original = self._codex_collaboration_request()
        original["tools"] = [
            {"type": "web_search", "search_context_size": "high"},
        ]
        original["web_search_options"] = {"search_context_size": "high"}
        original["tool_choice"] = {"type": "web_search"}
        original["model_info"] = {
            "provider": "openrouter",
            "upstream_url_surface": "openai/responses",
            "supports_responses_function_tools": True,
        }

        modified = hooks._with_codex_openrouter_native_web_search_tool(original)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tools"], [{"type": "openrouter:web_search"}])
        self.assertEqual(modified["tool_choice"], {"type": "openrouter:web_search"})
        self.assertNotIn("web_search_options", modified)
        self.assertEqual(
            original["tools"],
            [{"type": "web_search", "search_context_size": "high"}],
        )
        self.assertIn("web_search_options", original)

    def test_codex_openrouter_nested_native_search_is_promoted_without_duplicate(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        original = self._codex_collaboration_request()
        original["input"][0]["tools"].append(
            {"type": "openrouter:web_search"}
        )
        original["model_info"] = {
            "provider": "openrouter",
            "upstream_url_surface": "openai/responses",
            "supports_responses_function_tools": True,
        }

        modified = hooks._with_codex_openrouter_native_web_search_tool(original)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tools"], [{"type": "openrouter:web_search"}])
        self.assertEqual(
            [tool.get("type") for tool in modified["input"][0]["tools"]],
            ["namespace"],
        )
        self.assertEqual(
            original["input"][0]["tools"][-1],
            {"type": "openrouter:web_search"},
        )

    async def test_codex_openrouter_pre_call_exposes_native_search_with_client_tools(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        original = self._codex_collaboration_request()
        original["model_info"] = {
            "provider": "openrouter",
            "upstream_url_surface": "openai/responses",
            "supports_responses_function_tools": True,
        }

        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertIn(
            {"type": "openrouter:web_search"},
            modified["tools"],
        )
        self.assertFalse(
            any(
                tool.get("name") in {"web_search", "fetch_content"}
                for tool in modified["tools"]
                if isinstance(tool, dict)
            )
        )

    async def test_codex_openrouter_pre_call_injects_native_search_on_plain_turn(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        original = {
            "call_type": "aresponses",
            "model": "openrouter-model",
            "stream": True,
            "model_info": {
                "provider": "openrouter",
                "upstream_url_surface": "openai/responses",
                "supports_responses_function_tools": True,
            },
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "input": [{"role": "user", "content": "Current information?"}],
            "tools": [],
        }

        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tools"], [{"type": "openrouter:web_search"}])

    def test_codex_declared_set_covers_a_function_namespace(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"][0]["tools"].insert(
            0,
            {
                "type": "namespace",
                "name": "functions",
                "tools": [
                    {"type": "custom", "name": "exec"},
                    {"type": "function", "name": "wait"},
                ],
            },
        )

        declared = contract.declared_tool_names(request)

        self.assertIn("exec", declared)
        self.assertIn("wait", declared)
        self.assertFalse(contract.is_undeclared_tool_call(request, "exec"))
        self.assertTrue(contract.is_undeclared_tool_call(request, "web__run"))

    def test_codex_tool_registry_instruction_ignores_non_codex_requests(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request.pop("client_metadata")

        self.assertIsNone(contract.with_tool_registry_contract(request))
        # The registry is still request data, but only a Codex turn enforces
        # the declared set, so an undeclared name is not a protocol error here.
        self.assertIn("list_agents", contract.declared_tool_names(request))
        self.assertFalse(contract.is_undeclared_tool_call(request, "web__run"))

    async def test_pre_call_never_injects_codex_rule_text(self) -> None:
        hooks, _ = load_hook_module()
        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            self._codex_collaboration_request(),
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        instructions = modified.get("instructions") or ""
        for marker in (
            "<young_router_codex_tool_registry>",
            "<young_router_codex_descendant_cleanup>",
            "<young_router_codex_commentary_discipline>",
        ):
            self.assertNotIn(marker, instructions)
        self.assertEqual(
            {tool.get("name") for tool in modified["tools"] if isinstance(tool, dict)},
            {"collaboration"},
        )

    def test_codex_descendant_barrier_holds_the_turn_with_tool_choice(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-list",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps(
                {
                    "agents": [
                        {"agent_name": "/root", "agent_status": "running"},
                        {"agent_name": "/root/audit", "agent_status": "running"},
                    ]
                }
            ),
        )

        modified = contract.with_descendant_cleanup_barrier(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        # The barrier is the tool choice and the lifecycle state; the caller's
        # own instructions pass through byte-for-byte, so no rule text can be
        # misread as part of the task.
        self.assertEqual(modified["tool_choice"], "required")
        self.assertEqual(
            modified["instructions"],
            request["instructions"],
        )
        self.assertEqual(
            modified["litellm_metadata"][
                hooks._CODEX_DESCENDANT_CLEANUP_METADATA_KEY
            ]["state"],
            "active_descendants",
        )

    def test_codex_resumes_interrupted_descendants_before_finishing(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._loop_request_with_descendant()
        self._append_collaboration_call(
            request,
            call_id="call-before-restart",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps({
                "agents": [
                    {"agent_name": "/root", "agent_status": "running"},
                    {"agent_name": "/root/audit", "agent_status": "running"},
                ]
            }),
        )
        self._append_collaboration_call(
            request,
            call_id="call-after-restart",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps({
                "agents": [
                    {"agent_name": "/root", "agent_status": "running"},
                ]
            }),
        )

        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "interrupted_descendants",
        )
        resume = contract.with_descendant_cleanup_barrier(request)
        self.assertIsNotNone(resume)
        assert resume is not None
        self.assertEqual(
            resume["tool_choice"],
            {"type": "function", "name": "followup_task"},
        )
        recovery_notes = [
            item for item in resume["input"]
            if isinstance(item, dict)
            and item.get("role") == "developer"
            and "collaboration.followup_task" in json.dumps(item)
        ]
        self.assertEqual(len(recovery_notes), 1)
        self.assertIn("Do not create a duplicate child", json.dumps(recovery_notes[0]))
        self.assertIsNone(
            contract.with_descendant_cleanup_barrier(resume)
        )
        self.assertEqual(contract.required_tool_call_choice(resume), "followup_task")

        self._append_collaboration_call(
            request,
            call_id="call-resume",
            name="followup_task",
            arguments='{"target":"/root/audit","message":"Continue the assigned work."}',
            output='{"status":"running"}',
        )
        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "snapshot_invalidated",
        )
        check_again = contract.with_descendant_cleanup_barrier(request)
        self.assertIsNotNone(check_again)
        assert check_again is not None
        self.assertEqual(
            check_again["tool_choice"],
            {"type": "function", "name": "list_agents"},
        )

    def test_codex_does_not_resume_a_child_the_root_explicitly_interrupted(self) -> None:
        hooks, _ = load_hook_module()
        request = self._loop_request_with_descendant()
        self._append_collaboration_call(
            request,
            call_id="call-before-interrupt",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps({"agents": [
                {"agent_name": "/root", "agent_status": "running"},
                {"agent_name": "/root/audit", "agent_status": "running"},
            ]}),
        )
        self._append_collaboration_call(
            request,
            call_id="call-interrupt",
            name="interrupt_agent",
            arguments='{"target":"/root/audit"}',
            output='{"status":"interrupted"}',
        )
        self._append_collaboration_call(
            request,
            call_id="call-after-interrupt",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps({"agents": [
                {"agent_name": "/root", "agent_status": "running"},
            ]}),
        )

        self.assertIsNone(
            hooks._codex_descendant_cleanup_runtime_state(request)
        )

    def test_codex_contract_steps_never_write_a_prompt(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )

        for step in contract.CODEX_CONTRACT_REQUEST_STEPS:
            modified = step(request)
            if modified is None:
                continue
            self.assertNotIn("instructions", modified, step.__name__)

    def test_codex_descendant_cleanup_instruction_can_be_disabled(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-list",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps(
                {
                    "agents": [
                        {"agent_name": "/root", "agent_status": "running"},
                        {"agent_name": "/root/audit", "agent_status": "running"},
                    ]
                }
            ),
        )
        self.set_env(hooks._CODEX_DESCENDANT_CLEANUP_ENV, "1")

        # The same request produces a barrier while the switch is on, so the
        # None below is the disabled env check rather than an inert request.
        self.assertIsNotNone(contract.with_descendant_cleanup_barrier(request))

        self.set_env(hooks._CODEX_DESCENDANT_CLEANUP_ENV, "0")
        self.assertIsNone(contract.with_descendant_cleanup_barrier(request))

    def test_codex_descendant_cleanup_requires_management_tools(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"][0]["tools"][0]["tools"] = [
            {"type": "function", "name": "spawn_agent"},
        ]

        self.assertIsNone(
            contract.with_descendant_cleanup_barrier(request)
        )

    def test_codex_descendant_cleanup_ignores_compaction_and_non_codex(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        compaction = self._codex_collaboration_request()
        compaction["input"].append({"type": "compaction_trigger"})
        self.assertIsNone(
            contract.with_descendant_cleanup_barrier(compaction)
        )

        non_codex = self._codex_collaboration_request()
        non_codex.pop("client_metadata")
        self.assertIsNone(
            contract.with_descendant_cleanup_barrier(non_codex)
        )

    async def test_pre_call_applies_the_barrier_without_rule_text(self) -> None:
        hooks, _ = load_hook_module()
        request = self._codex_collaboration_request()
        request["input"].append(
            {"role": "assistant", "content": [{"type": "output_text", "text": "I will."}]}
        )
        hook = hooks.YoungRouterHook()

        modified = await hook.async_pre_call_deployment_hook(
            request,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tool_choice"], "required")
        self.assertNotIn("<young_router_codex_descendant_cleanup>", modified.get("instructions") or "")

    async def test_deepseek_deployment_preserves_auto_for_cleanup_and_progress(self) -> None:
        hooks, _ = load_hook_module()
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-spawn",
            name="spawn_agent",
            arguments='{"task_name":"audit","message":"check"}',
            output='{"agent_name":"/root/audit"}',
        )
        request["input"].extend(
            {"role": "assistant", "content": [{"type": "output_text", "text": text}]}
            for text in ("Checking.", "Continuing.")
        )
        request["tool_choice"] = "auto"
        request["api_base"] = "https://previous.example/v1"
        request["litellm_params"] = {"api_base": "https://api.deepseek.com/v1"}
        request["_young_router_upstream_url_surface"] = "openai/chat"
        request["use_chat_completions_api"] = True
        hook = hooks.YoungRouterHook()

        for reasoning in (None, {"effort": "minimal"}, {"effort": "none"}):
            candidate = {**request, "reasoning": reasoning}
            modified = await hook.async_pre_call_deployment_hook(candidate, "aresponses")
            self.assertEqual((modified or candidate)["tool_choice"], "auto")
            # The next deployment hook receives fresh routing parameters after
            # the previous hook stripped its internal routing container.
            next_attempt = {
                **(modified or candidate),
                "litellm_params": request["litellm_params"],
                "_young_router_upstream_url_surface": "openai/chat",
            }
            repeated = await hook.async_pre_call_deployment_hook(
                next_attempt, "aresponses"
            )
            self.assertEqual((repeated or next_attempt)["tool_choice"], "auto")

    async def test_deepseek_restores_injected_choice_after_route_selection(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-spawn",
            name="spawn_agent",
            arguments='{"task_name":"audit","message":"check"}',
            output='{"agent_name":"/root/audit"}',
        )
        request["tool_choice"] = "auto"
        payload = hooks._build_streaming_error_fallback_payload(
            request, method_name="aresponses"
        )
        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload["tool_choice"]["name"], "list_agents")
        # The Chat bridge changes the named-choice representation.
        payload["tool_choice"] = {
            "type": "function", "function": {"name": "list_agents"}
        }
        payload["litellm_params"] = {"api_base": "https://api.deepseek.com/v1"}
        payload["_young_router_upstream_url_surface"] = "openai/chat"
        payload["use_chat_completions_api"] = True
        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            payload, "aresponses"
        )
        self.assertEqual((modified or payload)["tool_choice"], "auto")
        self.assertNotIn(contract._INJECTED_TOOL_CHOICE_KEY, (modified or payload)["litellm_metadata"])

    def test_deepseek_thinking_switch_and_other_routes(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"].extend(
            {"role": "assistant", "content": [{"type": "output_text", "text": text}]}
            for text in ("Checking.", "Continuing.")
        )
        request["tool_choice"] = "auto"
        request["api_base"] = "https://api.deepseek.com/v1"
        request["_young_router_upstream_url_surface"] = "openai/responses"
        self.assertIsNone(contract.with_progress_message_contract(request))
        request["reasoning"] = {"effort": "none"}
        self.assertEqual(contract.with_progress_message_contract(request)["tool_choice"], "required")
        request["_young_router_upstream_url_surface"] = "openai/chat"
        self.assertIsNone(contract.with_progress_message_contract(request))
        request["extra_body"] = {"thinking": {"type": "disabled"}}
        self.assertEqual(contract.with_progress_message_contract(request)["tool_choice"], "required")
        request["thinking"] = {"type": "enabled"}
        self.assertEqual(contract.with_progress_message_contract(request)["tool_choice"], "required")
        request["extra_body"]["thinking"] = {"type": "enabled"}
        self.assertIsNone(contract.with_progress_message_contract(request))
        request.pop("thinking")
        request.pop("extra_body")
        request["api_base"] = "https://another.example/v1"
        self.assertEqual(contract.with_progress_message_contract(request)["tool_choice"], "required")

    def test_explicit_choice_survives_cleanup_and_cached_protocol_fallback(self) -> None:
        hooks, _ = load_hook_module()
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-spawn",
            name="spawn_agent",
            arguments='{"task_name":"audit","message":"check"}',
            output='{"agent_name":"/root/audit"}',
        )
        for choice in ("required", "none", {"type": "function", "name": "spawn_agent"}):
            candidate = {
                **request,
                "api_base": "https://api.deepseek.com/v1",
                "tool_choice": choice,
            }
            hooks._routing_module._mark_protocol_fallback_relax_tool_choice(candidate)
            modified = hooks._codex_contract_module.with_descendant_cleanup_barrier(candidate)
            self.assertEqual((modified or candidate)["tool_choice"], choice)
            self.assertFalse(hooks._routing_module._protocol_fallback_relax_tool_choice(candidate))
            hooks._routing_module._apply_surface_adapter_to_request(
                candidate, "openai/chat", "deepseek-test"
            )
            self.assertEqual(candidate["tool_choice"], choice)

    def test_codex_progress_message_contract_holds_the_turn_open(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        original = self._codex_collaboration_request()
        request = json.loads(json.dumps(original))
        request["request_id"] = "req-progress-wire-choice"
        request["input"].append(
            {
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": "I will now run the tests."}
                ],
            }
        )

        modified = contract.with_progress_message_contract(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tool_choice"], "required")
        self.assertEqual(
            contract.required_tool_call_choice(request), "required"
        )
        self.assertEqual(
            contract.required_tool_call_choice_on_wire(request), "required"
        )

    def test_codex_single_lifecycle_transcript_selects_a_real_named_call(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["request_id"] = "req-progress-named-lifecycle"
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        transcript = '[{"name":"list_agents","parameters":{}}]'
        request["input"].extend(
            {"role": "assistant", "content": [{"type": "output_text", "text": transcript}]}
            for _ in range(2)
        )

        modified = contract.with_progress_message_contract(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            modified["tool_choice"], {"type": "function", "name": "list_agents"}
        )
        self.assertEqual(contract.required_tool_call_choice(request), "list_agents")
        self.assertEqual(
            contract.required_tool_call_choice_on_wire(request), "list_agents"
        )

    def test_codex_generic_required_progress_uses_exact_lifecycle_name(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._loop_request_with_descendant()
        self._append_active_loop_snapshot(request, 0)
        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "active_descendants",
        )
        self.assertEqual(contract.required_tool_call_choice(request), "required")
        transcript = '[{"name":"list_agents","parameters":{}}]'
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        request["input"].extend(
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": transcript}],
            }
            for _ in range(2)
        )

        pre_call_request = deepcopy(request)
        progress = contract.with_progress_message_contract(request)
        self.assertIsNotNone(progress)
        assert progress is not None
        self.assertEqual(
            progress["tool_choice"],
            {"type": "function", "name": "list_agents"},
        )
        prepared = asyncio.run(
            hooks.YoungRouterHook().async_pre_call_hook({}, None, pre_call_request, None)
        )
        self.assertIsNotNone(prepared)
        assert prepared is not None
        self.assertEqual(
            prepared["tool_choice"],
            {"type": "function", "name": "list_agents"},
        )

    def test_completed_lifecycle_call_does_not_change_reasoning(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["model"] = "deepseek-v4.1-flash"
        request["use_chat_completions_api"] = True
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        transcript = '[{"name":"list_agents","parameters":{}}]'
        request["input"].extend(
            {"role": "assistant", "content": [{"type": "output_text", "text": transcript}]}
            for _ in range(2)
        )
        request["input"].extend(
            [
                {
                    "type": "function_call",
                    "call_id": "call-list-agents",
                    "name": "list_agents",
                    "namespace": "collaboration",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-list-agents",
                    "output": "[]",
                },
            ]
        )

        modified = contract.with_progress_message_contract(request)

        self.assertIsNone(modified)
        self.assertEqual(request["reasoning"], {"effort": "ultra", "summary": "detailed"})

        """A thinking wire refuses every forced choice, so forcing ends the turn.

        Measured through this proxy on the official DeepSeek endpoint, one
        history three times: this contract injected ``tool_choice: required``
        and the turn failed; the same history with no forced choice answered
        and still returned the tool call the contract wanted.  The refusal read
        "thinking mode does not support this tool_choice" while the request
        summary showed ``tool_choice: null`` -- the field is added after that
        summary is taken, which is what made it look like an upstream flake.
        """

        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"].append(
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "I will run the tests."}],
            }
        )
        request["reasoning"] = {"effort": "medium", "summary": "auto"}

        self.assertIsNone(contract.with_progress_message_contract(request))

        # The same request with thinking off still gets the barrier: nothing
        # refuses a forced choice there.
        request["reasoning"] = {"effort": "none"}
        modified = contract.with_progress_message_contract(request)
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tool_choice"], "required")

        # ``model_reasoning_summary`` is the Codex-shaped spelling of the same
        # request and counts the same way.
        request.pop("reasoning")
        request["model_reasoning_summary"] = "auto"
        self.assertIsNone(contract.with_progress_message_contract(request))

    def test_codex_progress_contract_breaks_a_progress_loop_even_while_thinking(self) -> None:
        """The second tool-free progress message is a loop, not a continuation.

        Codex re-asks whenever a response ends with commentary and no call.
        One such message is the ordinary continuation request; a model that
        answers it with another progress sentence would be asked again
        forever.  Measured live 2026-11-19: `gpt-6.2-astra` through a relay
        answered 46 consecutive requests with `**完成核对**`-style commentary,
        each replay carrying the growing pile, and this contract declined to
        act because the turn asked the model to think.  ``auto`` cannot end
        that loop, so the barrier is spent at the second message.
        """

        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        for text in ("**完成核对**", "**完成复核**"):
            request["input"].append(
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                }
            )

        with self.assertLogs("young_router.route_trace", level="WARNING") as logs:
            modified = contract.with_progress_message_contract(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tool_choice"], "required")
        # The summary is taken before the deployment pre-call hook, so only an
        # event can say an injected ``required`` came from here.
        self.assertIn("codex_progress_barrier", logs.output[0])
        self.assertIn("\"trailing_progress_messages\": 2", logs.output[0])
        self.assertIn('"thinking": true', logs.output[0])
        self.assertEqual(
            sum(
                1
                for item in modified["input"]
                if isinstance(item, dict)
                and item.get("role") == "developer"
                and contract._responses_request_module._codex_message_text(item)
                == contract._PROGRESS_LOOP_RECOVERY_MESSAGE
            ),
            1,
        )

    def test_codex_progress_checkpoint_survives_forced_choice_auto_fallback(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        request["input"].extend(
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
            for text in ("**完成核对**", "**完成复核**")
        )

        forced = contract.with_progress_message_contract(request)
        self.assertIsNotNone(forced)
        assert forced is not None
        self.assertEqual(forced["tool_choice"], "required")

        error = RuntimeError("thinking mode does not support tool_choice required")
        error.status_code = 400
        retry = hooks._forced_tool_choice_auto_retry_kwargs(error, forced)

        self.assertIsNotNone(retry)
        assert retry is not None
        self.assertEqual(retry["tool_choice"], "auto")
        checkpoint_count = sum(
            1
            for item in retry["input"]
            if isinstance(item, dict)
            and item.get("role") == "developer"
            and contract._responses_request_module._codex_message_text(item)
            == contract._PROGRESS_LOOP_RECOVERY_MESSAGE
        )
        self.assertEqual(checkpoint_count, 1)
        # The retry can pass through the request contract again, but it must
        # reuse the checkpoint instead of growing the replay on every hop.
        self.assertIsNone(contract.with_progress_message_contract(retry))
        self.assertEqual(
            sum(
                1
                for item in retry["input"]
                if isinstance(item, dict)
                and item.get("role") == "developer"
                and contract._responses_request_module._codex_message_text(item)
                == contract._PROGRESS_LOOP_RECOVERY_MESSAGE
            ),
            1,
        )

    def test_codex_progress_checkpoint_survives_another_router_barrier(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"].extend(
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
            for text in ("已完成。", "交付完成。")
        )
        request["tool_choice"] = "auto"

        # Descendant cleanup runs before commentary discipline and may already
        # have injected the same required choice. That router-owned choice must
        # not suppress the progress-loop checkpoint.
        request = contract._with_injected_tool_choice(request, "required")
        modified = contract.with_progress_message_contract(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tool_choice"], "required")
        self.assertEqual(
            sum(
                1
                for item in modified["input"]
                if isinstance(item, dict)
                and item.get("role") == "developer"
                and contract._responses_request_module._codex_message_text(item)
                == contract._PROGRESS_LOOP_RECOVERY_MESSAGE
            ),
            1,
        )

    def test_codex_progress_checkpoint_does_not_cross_a_new_user_turn(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"].extend(
            [
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "**完成核对**"}],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "**完成复核**"}],
                },
                {"role": "user", "content": "开始一个新请求。"},
            ]
        )

        self.assertIsNone(contract.with_progress_message_contract(request))

    def test_codex_progress_contract_counts_only_the_tail_after_a_call(self) -> None:
        """A call between two progress messages is work, not the loop."""

        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        request["input"].extend(
            [
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "**完成核对**"}],
                },
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "exec_command",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "ok",
                },
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "**完成复核**"}],
                },
            ]
        )

        self.assertIsNone(contract.with_progress_message_contract(request))

    def _tool_loop_request(self, wire, pairs):
        if wire != "chat":
            request = self._edit_request(
                (item for pair in pairs for item in pair), codex=wire == "codex",
            )
            return {**request, "tool_choice": "auto"}
        messages = [{"role": "user", "content": "Keep investigating."}]
        for call, result in pairs:
            messages.extend(
                [
                    {
                        "role": "assistant",
                        "tool_calls": [{
                            "id": call["call_id"],
                            "type": "function",
                            "function": {"name": call["name"], "arguments": call["arguments"]},
                        }],
                    },
                    {"role": "tool", "tool_call_id": call["call_id"], "content": result["output"]},
                ]
            )
        return {
            "messages": messages,
            "tools": [{"type": "function", "function": {"name": "exec_command"}}],
            "tool_choice": "auto",
        }

    def _alternating_pairs(self, count=6, *, start=0):
        return [self._exec_pair(i, f"read {'AB'[i % 2]}", stdout="AB"[i % 2]) for i in range(start, start + count)]

    def test_long_agent_turn_with_new_tool_results_does_not_get_cued_to_finish(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        self.set_env(contract.ALTERNATING_TOOL_LOOP_HINT_KEY, None)
        pairs = [self._exec_pair(i, f"read source-{i}", stdout=f"evidence {i}") for i in range(70)]
        for wire in ("responses", "codex", "chat"):
            with self.subTest(wire=wire):
                self._assert_no_loop_recovery(contract, self._tool_loop_request(wire, pairs))

    def test_alternating_tool_loop_reminds_once_and_keeps_tools_available(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        self.set_env(contract.ALTERNATING_TOOL_LOOP_HINT_KEY, None)
        pairs = self._alternating_pairs(10)
        # Reformat the JSON while keeping the call unchanged.
        pairs[4][0]["arguments"] = json.dumps(json.loads(pairs[4][0]["arguments"]), sort_keys=True, indent=2)
        for wire in ("responses", "codex", "chat"):
            with self.subTest(wire=wire):
                for count in (5, 7, 8, 10):
                    self._assert_no_loop_recovery(contract, self._tool_loop_request(wire, pairs[:count]))
                request = self._tool_loop_request(wire, pairs[:6])
                before = deepcopy(request)
                with self.assertLogs("young_router.route_trace", level="WARNING") as logs:
                    recovered = contract.with_repeated_tool_loop_contract(request)
                assert recovered is not None
                record = json.loads(logs.records[0].getMessage().removeprefix("litellm_route_trace "))
                self.assertEqual(record["recovery_reason"], "alternating_tool_loop")
                self.assertEqual(request, before)
                self.assertEqual(recovered["tool_choice"], "auto")
                self.assertEqual(recovered.get("tools"), before.get("tools"))
                if wire == "chat":
                    self.assertEqual(recovered["messages"][1:], before["messages"])
                    note = recovered["messages"][0]["content"]
                else:
                    self.assertEqual(recovered["input"][:-1], before["input"])
                    note = recovered["input"][-1]["content"][0]["text"]
                self.assertIn("continue the user's original task", note)
                self._assert_no_loop_recovery(contract, recovered)
                if wire != "chat":
                    recovered["input"].extend(item for pair in pairs[6:] for item in pair)
                    self._assert_no_loop_recovery(contract, recovered)

                # After fresh work breaks the run, a new loop can earn a reminder.
                fresh = self._exec_pair(10, "read C", stdout="C")
                another_run = self._tool_loop_request(wire, [*pairs, fresh, *self._alternating_pairs(start=11)])
                self.assertIsNotNone(contract.with_repeated_tool_loop_contract(another_run))

    def test_alternating_tool_loop_excludes_new_results_and_waits(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        self.set_env(contract.ALTERNATING_TOOL_LOOP_HINT_KEY, "1")
        fresh = [self._exec_pair(i, f"read {'AB'[i % 2]}", stdout=f"evidence {i}") for i in range(6)]
        status = [self._exec_pair(i, "status", stdout="AB"[i % 2]) for i in range(6)]
        waits = self._alternating_pairs()
        for i in (1, 3, 5):
            waits[i][0]["name"] = "collaboration__wait_agent"
        for wire in ("responses", "chat"):
            for pairs in (fresh, status, waits):
                with self.subTest(wire=wire, pairs=pairs[0][0]["arguments"]):
                    self._assert_no_loop_recovery(contract, self._tool_loop_request(wire, pairs))
        pairs = self._alternating_pairs()
        first_half = self._tool_loop_request("codex", pairs[:3])
        for intervening in (
            {"role": "user", "content": "Check the next item."},
            {"type": "agent_message", "content": [{"type": "input_text", "text": "New evidence."}]},
        ):
            with self.subTest(intervening=intervening):
                request = {**first_half, "input": [*first_half["input"], intervening, *sum(pairs[3:], ())]}
                self._assert_no_loop_recovery(contract, request)
        calls, results = zip(*pairs)
        self._assert_no_loop_recovery(contract, self._edit_request([*calls, *results]))
        request = self._tool_loop_request("codex", pairs)
        self._assert_no_loop_recovery(contract, {**request, "tool_choice": "required"})

    def test_disabling_alternating_loop_keeps_identical_pair_recovery(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        self.set_env(contract.ALTERNATING_TOOL_LOOP_HINT_KEY, "0")
        repeats = [self._exec_pair(i, "read draft", stdout="same text") for i in range(3)]
        for wire in ("codex", "chat"):
            with self.subTest(wire=wire):
                self._assert_no_loop_recovery(contract, self._tool_loop_request(wire, self._alternating_pairs()))
                self.assertIsNotNone(contract.with_repeated_tool_loop_contract(self._tool_loop_request(wire, repeats)))

    # Each old/new pair generates a distinct command, even if the exact-pair
    # checker strips every volatile line from the output.
    _EDIT_REVISITS = ("AB", "BC", "CA", "AD", "DA", "AE", "EA")
    _EDIT_NOOPS = ("AA", "BB", "CC")

    @staticmethod
    def _custom_pair(index, cmd="pwd", output="same"):
        call_id = f"call-exec-{index}"
        return (
            {"type": "custom_tool_call", "call_id": call_id, "name": "exec",
             "input": cmd, "status": "completed"},
            {"type": "custom_tool_call_output", "call_id": call_id, "output": output},
        )

    @staticmethod
    def _exec_pair(index, cmd, *, workdir="/repo", status="completed", exit_code=0, stdout=""):
        call_id = f"call-edit-{index}"
        return (
            {
                "type": "function_call", "name": "exec_command", "namespace": "functions",
                "call_id": call_id, "status": status,
                "arguments": json.dumps({"cmd": cmd, "workdir": workdir}),
            },
            {
                "type": "function_call_output", "call_id": call_id,
                "output": (
                    f"Chunk ID: {index:06x}\nWall time: 0.{index:04d} seconds\n"
                    f"Process exited with code {exit_code}\n"
                    f"Original token count: {len(stdout.split())}\nOutput:\n{stdout}"
                ),
            },
        )

    def _edit_pair(self, index, old, new, *, path="draft.txt", after_write="", **exec_args):
        cmd = (
            "python3 - <<'PY'\nfrom pathlib import Path\n"
            f"p = Path({path!r})\nt = p.read_text()\n"
            f"t = t.replace({old!r}, {new!r})\np.write_text(t)\n{after_write}PY"
        )
        return self._exec_pair(index, cmd, **exec_args)

    def _edit_request(self, items=(), *, codex=True) -> dict:
        tool = {"type": "function", "name": "exec_command"}
        if codex:
            request = self._codex_collaboration_request()
            request["input"][0]["tools"].append(
                {"type": "namespace", "name": "functions", "tools": [tool]}
            )
        else:
            request = {
                "call_type": "aresponses", "tools": [tool],
                "input": [{"role": "user", "content": "Edit the draft."}],
            }
            items = [{k: v for k, v in item.items() if k != "namespace"} for item in items]
        request["input"].extend(items)
        return request

    def _assert_no_loop_recovery(self, contract, request):
        before = deepcopy(request)
        self.assertIsNone(contract.with_repeated_tool_loop_contract(request))
        self.assertEqual(request, before)

    def _assert_loop_recovery(self, contract, request):
        before = deepcopy(request)
        modified = contract.with_repeated_tool_loop_contract(request)
        self.assertEqual(request, before)
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertIsNot(modified["input"], request["input"])

        note = {
            "type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": contract._LOOP_RECOVERY_MESSAGE}],
        }
        wire = modified.copy()
        metadata = wire.pop("litellm_metadata", {})
        for key, value in before.pop("litellm_metadata", {}).items():
            self.assertEqual(metadata[key], value)
        self.assertNotIn("codex_repeated_tool_loop_barrier", metadata)
        self.assertNotIn(contract._INJECTED_TOOL_CHOICE_KEY, metadata)
        self.assertEqual(wire, {**before, "input": [*before["input"], note]})

        self._assert_no_loop_recovery(contract, modified)
        # A wire replay loses only the router's metadata, not client fields.
        self._assert_no_loop_recovery(contract, deepcopy(wire))
        return modified

    def test_codex_edit_recovery_requests_a_verified_batch_patch(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._edit_request()
        request["input"][0]["tools"][-1]["tools"].append(
            {"type": "custom", "name": "apply_patch", "description": "Edit files."}
        )
        for index, (old, new) in enumerate(self._EDIT_NOOPS):
            request["input"].extend(self._edit_pair(index, old, new))

        modified = self._assert_loop_recovery(contract, request)

        message = modified["input"][-1]["content"][0]["text"]
        self.assertIn("apply_patch", message)
        self.assertIn("one patch", message)
        self.assertIn("multiple hunks or file sections", message)
        self.assertIn("re-read the affected files", message)
        self.assertIn("deliverable is verified", message)

    def test_codex_patch_context_failure_requests_one_batch_rebuild_then_allows_success(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._edit_request()
        request["tool_choice"] = "auto"
        request["input"][0]["tools"].append(
            {
                "type": "namespace",
                "name": "functions",
                "tools": [{"type": "custom", "name": "apply_patch"}],
            }
        )
        failed_call = {
            "type": "custom_tool_call",
            "namespace": "functions",
            "name": "apply_patch",
            "call_id": "patch-1",
            "input": "*** Begin Patch\\n*** Update File: draft.txt\\n@@\\n-old\\n+new\\n*** End Patch",
            "status": "completed",
        }
        failed_output = {
            "type": "custom_tool_call_output",
            "call_id": "patch-1",
            "output": "Failed to find expected context in draft.txt; patch failed.",
            "status": "completed",
        }
        request["input"].extend([failed_call, failed_output])

        recovered = self._assert_loop_recovery(contract, request)
        self.assertEqual(recovered["tool_choice"], "auto")
        self.assertEqual(recovered["input"][0]["tools"], request["input"][0]["tools"])

        successful_call = {
            **failed_call,
            "call_id": "patch-2",
            "input": "*** Begin Patch\\n*** Update File: draft.txt\\n@@\\n-old\\n+new\\n*** End Patch",
        }
        successful_output = {
            **failed_output,
            "call_id": "patch-2",
            "output": "Applied patch successfully.",
        }
        recovered["input"].extend([successful_call, successful_output])
        self._assert_no_loop_recovery(contract, recovered)

    def test_codex_patch_context_failure_does_not_cross_user_turn(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._edit_request()
        request["tool_choice"] = "auto"
        request["input"][0]["tools"].append(
            {
                "type": "namespace",
                "name": "functions",
                "tools": [{"type": "custom", "name": "apply_patch"}],
            }
        )
        request["input"].extend(
            [
                {
                    "type": "custom_tool_call",
                    "namespace": "functions",
                    "name": "apply_patch",
                    "call_id": "old-patch",
                    "input": "*** Begin Patch\\n*** Update File: old.txt\\n@@\\n-old\\n+new\\n*** End Patch",
                    "status": "completed",
                },
                {
                    "type": "custom_tool_call_output",
                    "call_id": "old-patch",
                    "output": "Failed to find expected context in old.txt; patch failed.",
                    "status": "completed",
                },
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Start a new task."}],
                },
            ]
        )

        self._assert_no_loop_recovery(contract, request)

        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        replay = hooks._responses_request_module
        for message in replay._edit_replay.LOOP_RECOVERY_MESSAGES:
            with self.subTest(message=message):
                request = self._edit_request()
                for index, (old, new) in enumerate(self._EDIT_NOOPS):
                    request["input"].extend(self._edit_pair(index, old, new))
                request["input"].append(
                    {"role": "developer", "content": [{"type": "input_text", "text": message}]}
                )

                evidence = replay._codex_replay_tool_loop_evidence(request)

                self.assertEqual(3, evidence.edit_revisits)
                self.assertEqual(0, evidence.active_edit_revisits)
                self._assert_no_loop_recovery(contract, request)

    def test_codex_edit_loop_threshold_and_later_completed_call(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        for case, edits, recovers in (
            ("three returns to A", self._EDIT_REVISITS, True),
            ("three consecutive no-ops", self._EDIT_NOOPS, True),
            ("fresh text in the same file", ("AB", "BC", "CD", "DE", "EF"), False),
            ("one rollback", ("AB", "BA", "AC", "CD"), False),
            ("interrupted no-ops", ("AA", "BB", "BC", "CC"), False),
        ):
            pairs = [self._edit_pair(i, old, new) for i, (old, new) in enumerate(edits)]
            pairs.append(self._exec_pair(len(edits), "git diff --check"))
            history = []
            for count, pair in enumerate(pairs, 1):
                history.extend(pair)
                with self.subTest(case=case, completed=count):
                    request = self._edit_request(history)
                    if recovers and count == len(edits):
                        self._assert_loop_recovery(contract, request)
                    else:
                        self._assert_no_loop_recovery(contract, request)
                    if recovers and count > len(edits):
                        evidence = hooks._responses_request_module._codex_replay_tool_loop_evidence(request)
                        self.assertEqual(evidence.edit_revisits, 3)

    def test_codex_edit_loop_allows_a_fresh_edit_on_the_same_file_after_recovery(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        for edits in (self._EDIT_REVISITS, self._EDIT_NOOPS):
            with self.subTest(edits=edits):
                request = self._edit_request()
                for i, (old, new) in enumerate(edits):
                    request["input"].extend(self._edit_pair(i, old, new))
                recovered = self._assert_loop_recovery(contract, request)
                recovered["input"].extend(self._edit_pair(len(edits), edits[-1][1], "F"))
                self._assert_no_loop_recovery(contract, recovered)

    def test_codex_edit_loop_clears_active_revisit_after_a_fresh_same_file_edit(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._edit_request()
        for index, (old, new) in enumerate(self._EDIT_REVISITS):
            request["input"].extend(self._edit_pair(index, old, new))

        recovered = self._assert_loop_recovery(contract, request)
        # The next edit is on the same target and starts at the previous edit's
        # new value, but reaches a value never seen in the loop.  The historical
        # maximum remains useful for metrics; it must not keep this new action
        # under the recovery prompt.
        recovered["input"].extend(
            self._edit_pair(len(self._EDIT_REVISITS), self._EDIT_REVISITS[-1][1], "F")
        )
        evidence = hooks._responses_request_module._codex_replay_tool_loop_evidence(
            recovered
        )
        self.assertEqual(evidence.edit_revisits, 3)
        self.assertEqual(evidence.active_edit_revisits, 0)
        self._assert_no_loop_recovery(contract, recovered)

    def test_codex_edit_loop_requires_successful_isolated_edits_on_one_target(self) -> None:
        hooks, _ = load_hook_module()
        apply = hooks._codex_contract_module.with_repeated_tool_loop_contract
        for case, options in (
            ("different workdirs", lambda i: {"workdir": f"/repo/{i}"}),
            ("different files", lambda i: {"path": f"draft-{i}.txt"}),
            ("different stdout", lambda i: {"stdout": f"{i}\n"}),
            ("exit 1", lambda i: {"exit_code": 1 if i == 2 else 0}),
            ("exit 12", lambda i: {"exit_code": 12 if i == 2 else 0}),
            ("in progress", lambda i: {"status": "in_progress" if i == 2 else "completed"}),
            ("extra write", lambda _: {"after_write": "with open('audit.log', 'a') as f: f.write('.')\n"}),
        ):
            for edits in (self._EDIT_REVISITS, self._EDIT_NOOPS):
                with self.subTest(case=case, edits=edits):
                    request = self._edit_request()
                    for i, (old, new) in enumerate(edits):
                        request["input"].extend(self._edit_pair(i, old, new, **options(i)))
                    self.assertIsNone(apply(request))

    def test_codex_edit_loop_requires_serial_pairs_in_the_current_codex_turn(self) -> None:
        hooks, _ = load_hook_module()
        apply = hooks._codex_contract_module.with_repeated_tool_loop_contract
        pairs = [self._edit_pair(i, old, new) for i, (old, new) in enumerate(self._EDIT_NOOPS)]
        calls, outputs = zip(*pairs)
        serial = [item for pair in pairs for item in pair]
        later = self._exec_pair(len(pairs), "git diff --check")
        user = {"role": "user", "content": "Check the next change."}
        for case, items in (
            ("parallel", [*calls, *outputs]),
            ("unpaired output", [*serial[:-1], {**outputs[-1], "call_id": "unmatched"}]),
            ("new user turn", [*serial, user, *later]),
            ("unfinished tail", [*serial, later[0]]),
        ):
            with self.subTest(case=case):
                self.assertIsNone(apply(self._edit_request(items)))
        with self.subTest(case="plain Responses function without Codex identity"):
            self.assertIsNone(apply(self._edit_request(serial, codex=False)))

    def test_codex_tool_loops_preserve_explicit_choices_without_a_note(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        for kind, pairs in (
            ("exact", [self._exec_pair(i, "git diff --check") for i in range(3)]),
            ("edit", [self._edit_pair(i, *edit) for i, edit in enumerate(self._EDIT_NOOPS)]),
        ):
            request = self._edit_request(item for pair in pairs for item in pair)
            self._assert_loop_recovery(contract, request)
            for choice in ("required", "none", {"type": "function", "name": "exec_command"}):
                for field in ("request", "extra_body", "litellm_params"):
                    with self.subTest(kind=kind, choice=choice, field=field):
                        fields = {"tool_choice": choice}
                        if field != "request":
                            fields = {"tool_choice": "auto", field: fields}
                        self._assert_no_loop_recovery(contract, {**request, **fields})

    def test_codex_repeated_tool_loop_appends_one_note_to_intact_history(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["tool_choice"] = "auto"
        request["tools"] = [{"type": "custom", "name": "exec"}, {"type": "web_search"}]
        request["metadata"] = {"origin": "caller"}
        request["litellm_metadata"] = {"trace_label": "keep"}
        for index in range(3):
            if index == 1:
                request["input"].append({"type": "reasoning", "encrypted_content": "opaque+/sig=="})
            request["input"].append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": f"Finished check {index}; continuing.",
                        }
                    ],
                }
            )
            request["input"].extend(
                self._custom_pair(index, 'text(await tools.exec_command({"cmd":"git diff --check"}));',
                                  [{"type": "input_text", "text": "  exact result\r\n"}])
            )
            if index < 2:
                self._assert_no_loop_recovery(contract, request)

        with self.assertLogs("young_router.route_trace", level="WARNING") as logs:
            self._assert_loop_recovery(contract, request)

        self.assertEqual(len(logs.records), 1)
        event = json.loads(logs.records[0].getMessage().removeprefix("litellm_route_trace "))
        self.assertEqual(event["event"], "codex_tool_loop_recovery")
        self.assertEqual(event["repeated_tool_pairs"], 3)

    def test_codex_repeated_tool_loop_requires_the_same_result(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        for index in range(3):
            call_id = f"call-exec-{index}"
            request["input"].extend(
                [
                    {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": "exec",
                        "arguments": '{"cmd":"git diff --check"}',
                    },
                    {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": f"result-{index}",
                    },
                ]
            )

        self.assertEqual(
            hooks._responses_request_module._codex_replay_tool_loop_pairs(request),
            1,
        )
        self.assertIsNone(contract.with_repeated_tool_loop_contract(request))

    def test_antigravity_chat_repeated_tool_failure_gets_one_recovery_checkpoint(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        messages = [
            {"role": "system", "content": "You are an editing agent."},
            {"role": "user", "content": "Fix the article."},
        ]
        for index in range(3):
            call_id = f"edit-{index}"
            messages.extend(
                [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": call_id,
                                "type": "function",
                                "function": {
                                    "name": "edit_file",
                                    "arguments": '{"path":"article.md","old":"wrong","new":"right"}',
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": "no edits were applied; target content not found",
                    },
                ]
            )
        request = {
            "messages": messages,
            "tools": [{"type": "function", "function": {"name": "edit_file"}}],
            "tool_choice": "auto",
            "headers": {"x-young-router-client": "antigravity"},
        }
        modified = contract.with_repeated_tool_loop_contract(request)
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(request["messages"][0]["content"], "You are an editing agent.")
        self.assertIn(contract._LOOP_RECOVERY_MESSAGE, modified["messages"][0]["content"])
        self.assertEqual(len(modified["messages"]), len(messages))
        self.assertTrue(
            modified["litellm_metadata"][contract._CHAT_TOOL_LOOP_RECOVERY_METADATA_KEY]
        )
        # A rebuilt request carrying the checkpoint must not stack it forever.
        self.assertIsNone(contract.with_repeated_tool_loop_contract(modified))

        # LiteLLM may rebuild the body from the original transcript while
        # retaining only one of its metadata shapes.  The request marker still
        # makes this the same recovery attempt.
        rebuilt = {
            **request,
            "litellm_metadata": {
                contract._CHAT_TOOL_LOOP_RECOVERY_METADATA_KEY: True,
            },
        }
        self.assertIsNone(contract.with_repeated_tool_loop_contract(rebuilt))
        rebuilt["litellm_metadata"] = {}
        rebuilt["metadata"] = {
            contract._CHAT_TOOL_LOOP_RECOVERY_METADATA_KEY: True,
        }
        self.assertIsNone(contract.with_repeated_tool_loop_contract(rebuilt))

    def test_antigravity_chat_rebuilt_retry_uses_request_id_when_metadata_is_lost(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        messages = [
            {"role": "user", "content": "Fix it."},
        ]
        for index in range(3):
            call_id = f"edit-{index}"
            messages.extend(
                [
                    {
                        "role": "assistant",
                        "tool_calls": [{
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "edit_file", "arguments": "{}"},
                        }],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": "no edits were applied; target content not found",
                    },
                ]
            )
        request = {
            "messages": messages,
            "tools": [{"type": "function", "function": {"name": "edit_file"}}],
            "tool_choice": "auto",
            "request_id": "chat-retry-idempotency",
        }
        modified = contract.with_repeated_tool_loop_contract(request)
        self.assertIsNotNone(modified)
        rebuilt = {**request, "litellm_metadata": {}}
        self.assertIsNone(contract.with_repeated_tool_loop_contract(rebuilt))

        # A distinct request may still receive its own checkpoint in the same
        # worker task.
        fresh = {
            **rebuilt,
            "request_id": "chat-retry-idempotency-next",
            "messages": [*rebuilt["messages"], {"role": "user", "content": "Fix a different article."}],
        }
        self.assertIsNotNone(contract.with_repeated_tool_loop_contract(fresh))

    def test_antigravity_chat_retry_marker_survives_a_new_async_context(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        messages = [{"role": "user", "content": "Fix it."}]
        for index in range(3):
            call_id = f"edit-{index}"
            messages.extend(
                [
                    {
                        "role": "assistant",
                        "tool_calls": [{
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "edit_file", "arguments": "{}"},
                        }],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": "no edits were applied; target content not found",
                    },
                ]
            )
        request = {
            "messages": messages,
            "tools": [{"type": "function", "function": {"name": "edit_file"}}],
            "tool_choice": "auto",
        }
        self.assertIsNotNone(contract.with_repeated_tool_loop_contract(request))

        async def rebuilt_call() -> None:
            rebuilt = {**request, "litellm_metadata": {}}
            self.assertIsNone(contract.with_repeated_tool_loop_contract(rebuilt))

        asyncio.run(rebuilt_call())

    def test_antigravity_chat_recovery_claim_is_idempotent(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = {
            "messages": [{"role": "user", "content": "Fix it."}],
            "tools": [{"type": "function", "function": {"name": "edit_file"}}],
            "tool_choice": "auto",
        }
        for index in range(3):
            call_id = f"edit-{index}"
            request["messages"].extend(
                [
                    {
                        "role": "assistant",
                        "tool_calls": [{
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "edit_file", "arguments": "{}"},
                        }],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": "no edits were applied; target content not found",
                    },
                ]
            )
        self.assertTrue(contract._claim_chat_loop_recovery(request))
        self.assertFalse(contract._claim_chat_loop_recovery({**request, "litellm_metadata": {}}))

    def test_antigravity_chat_single_tool_failure_is_left_to_the_model(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = {
            "messages": [
                {"role": "user", "content": "Fix it."},
                {
                    "role": "assistant",
                    "tool_calls": [{
                        "id": "edit-1",
                        "type": "function",
                        "function": {"name": "edit_file", "arguments": "{}"},
                    }],
                },
                {
                    "role": "tool",
                    "tool_call_id": "edit-1",
                    "content": "no edits were applied; target content not found",
                },
            ],
            "tools": [{"type": "function", "function": {"name": "edit_file"}}],
        }
        self.assertIsNone(contract.with_repeated_tool_loop_contract(request))

    async def test_chat_generic_wrapper_applies_the_loop_checkpoint_before_dispatch(self) -> None:
        hooks, _ = load_hook_module()
        calls = []

        async def original(**kwargs):
            calls.append(kwargs)
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

        wrapper_request = {"original_generic_function": original}
        hooks._with_generic_deployment_failover_wrapper(wrapper_request)
        messages = [{"role": "user", "content": "Fix it."}]
        for index in range(3):
            call_id = f"edit-{index}"
            messages.extend(
                [
                    {
                        "role": "assistant",
                        "tool_calls": [{
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "edit_file", "arguments": "{}"},
                        }],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": "no edits were applied; target content not found",
                    },
                ]
            )
        response = await wrapper_request["original_generic_function"](
            call_type="acompletion",
            model="gemini-4-neon",
            messages=messages,
            tools=[{"type": "function", "function": {"name": "edit_file"}}],
            tool_choice="auto",
        )
        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(len(calls), 1)
        self.assertIn(
            hooks._codex_contract_module._LOOP_RECOVERY_MESSAGE,
            calls[0]["messages"][0]["content"],
        )

    def test_codex_repeated_tool_loop_ignores_exec_wall_time_metadata(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        for index, elapsed in enumerate(("0.1s", "0.2s", "0.3s")):
            request["input"].extend(
                self._custom_pair(index, 'text(await tools.exec_command({"cmd":"git diff --check"}));',
                                  f"\nWall time: {elapsed}\nProcess exited with code 0\nFinal output:\n")
            )

        self.assertEqual(
            hooks._responses_request_module._codex_replay_tool_loop_pairs(request),
            3,
        )
        self._assert_loop_recovery(contract, request)

    def test_codex_repeated_tool_loop_keeps_maximum_without_blocking_a_new_action(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        for index in range(3):
            request["input"].extend(self._custom_pair(index, "git diff --check"))
        recovered = self._assert_loop_recovery(contract, request)
        for cmd, output in (("git status --short", "same"), ("git diff --check", "changed")):
            for history in (request["input"], recovered["input"]):
                with self.subTest(cmd=cmd, output=output, already_prompted=history is recovered["input"]):
                    later = {**request, "input": [*history, *self._custom_pair(3, cmd, output)]}
                    self.assertEqual(hooks._responses_request_module._codex_replay_tool_loop_pairs(later), 3)
                    self._assert_no_loop_recovery(contract, later)

    def test_codex_exact_loop_requires_paired_calls_in_the_current_turn(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        pairs = [self._custom_pair(i) for i in range(3)]
        calls, outputs = zip(*pairs)
        history = [item for pair in pairs for item in pair]
        user = {"role": "user", "content": "Check again."}
        for case, items in (
            ("parallel calls", [*calls, *outputs]),
            ("unmatched result", [*history[:-1], {**outputs[-1], "call_id": "unmatched"}]),
            ("next action still pending", [*history, self._custom_pair(3)[0]]),
            ("new turn after loop", [*history, user]),
            ("same action across turns", [*history[:2], user, *history[2:]]),
        ):
            with self.subTest(case=case):
                request = self._codex_collaboration_request()
                request["input"].extend(items)
                self._assert_no_loop_recovery(contract, request)

    def test_non_codex_exact_tool_loop_does_not_append_recovery_message(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = {
            "call_type": "aresponses",
            "input": [],
            "tools": [
                {"type": "function", "name": "exec"},
            ],
        }
        for index in range(3):
            request["input"].extend(self._custom_pair(index))

        self.assertFalse(contract._is_codex_responses_request(request))
        self.assertEqual(
            hooks._responses_request_module._codex_replay_tool_loop_pairs(request),
            3,
        )
        self._assert_no_loop_recovery(contract, request)

    def _loop_request_with_descendant(self):
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-spawn",
            name="spawn_agent",
            arguments='{"task_name":"audit","message":"check"}',
            output='{"agent_name":"/root/audit"}',
        )
        request["tools"] = [{"type": "custom", "name": "exec"}]
        return request

    def _append_active_loop_snapshot(self, request, index):
        self._append_collaboration_call(
            request,
            call_id=f"call-list-{index}",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps(
                {
                    "agents": [
                        {"agent_name": "/root", "agent_status": "running"},
                        {"agent_name": "/root/audit", "agent_status": "running"},
                    ]
                }
            ),
        )

    def test_codex_repeated_tool_loop_preserves_injected_cleanup_choices_even_after_marker_loss(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        for state, choice in (
            ("snapshot_invalidated", {"type": "function", "name": "list_agents"}),
            ("active_descendants", "required"),
        ):
            with self.subTest(state=state):
                request = self._loop_request_with_descendant()
                if state == "active_descendants":
                    self._append_active_loop_snapshot(request, 0)
                for i in range(3):
                    request["input"].extend(self._custom_pair(i))

                before = deepcopy(request)
                modified = request
                for step in contract.CODEX_CONTRACT_REQUEST_STEPS:
                    updated = step(modified)
                    if updated is not None:
                        modified = updated
                self.assertEqual(request, before)
                self.assertEqual(modified["input"], before["input"])
                self.assertEqual(modified["tool_choice"], choice)
                metadata = modified["litellm_metadata"]
                self.assertEqual(metadata[hooks._CODEX_DESCENDANT_CLEANUP_METADATA_KEY],
                                 {"state": state, "tool_call_required": True})
                self.assertEqual(metadata[contract._INJECTED_TOOL_CHOICE_KEY]["original"], "auto")
                self.assertEqual(metadata[contract._INJECTED_TOOL_CHOICE_KEY]["injected"], choice)
                self._assert_no_loop_recovery(contract, modified)

                markerless = deepcopy(modified)
                del markerless["litellm_metadata"][contract._INJECTED_TOOL_CHOICE_KEY]
                self._assert_no_loop_recovery(contract, markerless)

    def test_codex_new_user_turn_does_not_inherit_stale_interrupted_children(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        for current_agents, expected_state, expected_choice in (
            ([], None, None),
            ([{"agent_name": "/root/b7h4_class_deepening", "agent_status": "running"}],
             "active_descendants", "required"),
        ):
            with self.subTest(current_agents=current_agents):
                request = self._as_root_collaboration_request(
                    self._codex_collaboration_request()
                )
                self._append_collaboration_call(
                    request,
                    call_id="call-old-snapshot",
                    name="list_agents",
                    arguments='{"path_prefix":"/root"}',
                    output=json.dumps({
                        "agents": [
                            {"agent_name": "/root", "agent_status": "running"},
                            {"agent_name": "/root/b7h4_class_evidence", "agent_status": "running"},
                        ]
                    }),
                )
                self._append_collaboration_call(
                    request,
                    call_id="call-old-interrupt",
                    name="interrupt_agent",
                    arguments='{"target":"/root/b7h4_class_evidence"}',
                    output='{"previous_status":"running"}',
                )
                # This is the delayed pre-interrupt inventory that must not
                # resurrect the deliberately stopped child later.
                self._append_collaboration_call(
                    request,
                    call_id="call-stale-snapshot",
                    name="list_agents",
                    arguments='{"path_prefix":"/root"}',
                    output=json.dumps({
                        "agents": [
                            {"agent_name": "/root", "agent_status": "running"},
                            {"agent_name": "/root/b7h4_class_evidence", "agent_status": "running"},
                        ]
                    }),
                )
                request["input"].append(
                    {"role": "user", "content": "Continue with the current task."}
                )
                self._append_collaboration_call(
                    request,
                    call_id="call-current-snapshot",
                    name="list_agents",
                    arguments='{"path_prefix":"/root"}',
                    output=json.dumps({
                        "agents": [
                            {"agent_name": "/root", "agent_status": "running"},
                            *current_agents,
                        ]
                    }),
                )

                self.assertEqual(
                    hooks._codex_descendant_cleanup_runtime_state(request),
                    expected_state,
                )
                modified = contract.with_descendant_cleanup_barrier(request)
                if expected_choice is None:
                    self.assertIsNone(modified)
                    self.assertIsNone(contract.required_tool_call_choice(request))
                else:
                    self.assertIsNotNone(modified)
                    assert modified is not None
                    self.assertEqual(modified["tool_choice"], expected_choice)
                    self.assertEqual(
                        contract.required_tool_call_choice(modified), expected_choice
                    )

    def test_codex_followup_releases_interrupted_state_for_a_running_child(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        request["input"][0]["tools"][0]["tools"].append(
            {"type": "function", "name": "wait_agent"}
        )
        self._append_collaboration_call(
            request,
            call_id="call-previous-snapshot",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps({
                "agents": [
                    {"agent_name": "/root", "agent_status": "running"},
                    {"agent_name": "/root/old-audit", "agent_status": "running"},
                    {"agent_name": "/root/audit", "agent_status": "running"},
                ]
            }),
        )
        self._append_collaboration_call(
            request,
            call_id="call-stop-old-audit",
            name="interrupt_agent",
            arguments='{"target":"/root/old-audit"}',
            output='{"previous_status":"running"}',
        )
        request["input"].append(
            {"role": "user", "content": "Continue the current audit."}
        )
        self._append_collaboration_call(
            request,
            call_id="call-current-interrupted-snapshot",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps({
                "agents": [
                    {"agent_name": "/root", "agent_status": "running"},
                    {"agent_name": "/root/audit", "agent_status": "interrupted"},
                ]
            }),
        )

        resume = contract.with_descendant_cleanup_barrier(request)
        self.assertIsNotNone(resume)
        assert resume is not None
        self.assertEqual(
            resume["tool_choice"],
            {"type": "function", "name": "followup_task"},
        )

        self._append_collaboration_call(
            request,
            call_id="call-resume-current-audit",
            name="followup_task",
            arguments='{"target":"/root/audit","message":"Continue the existing audit."}',
            output='{"status":"running"}',
        )
        self._append_collaboration_call(
            request,
            call_id="call-running-audit-snapshot",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps({
                "agents": [
                    {"agent_name": "/root", "agent_status": "running"},
                    {"agent_name": "/root/audit", "agent_status": "running"},
                ]
            }),
        )

        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "awaiting_descendant_result",
        )
        after_resume = contract.with_descendant_cleanup_barrier(request)
        self.assertIsNotNone(after_resume)
        assert after_resume is not None
        self.assertEqual(after_resume["tool_choice"], {"type": "function", "name": "wait_agent"})
        self.assertEqual(
            contract.required_tool_call_choice(after_resume), "wait_agent"
        )
        printed_resume = json.dumps(
            [
                {
                    "name": "followup_task",
                    "parameters": {
                        "target": "/root/audit",
                        "message": "Continue the existing audit.",
                    },
                }
            ]
        )
        request["input"].extend(
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": printed_resume}],
            }
            for _ in range(2)
        )
        pre_call_request = json.loads(json.dumps(request))
        progress = contract.with_progress_message_contract(request)
        self.assertIsNotNone(progress)
        assert progress is not None
        self.assertEqual(
            progress["tool_choice"],
            {"type": "function", "name": "wait_agent"},
        )
        prepared = asyncio.run(
            hooks.YoungRouterHook().async_pre_call_hook({}, None, pre_call_request, None)
        )
        self.assertIsNotNone(prepared)
        assert prepared is not None
        self.assertEqual(
            prepared["tool_choice"],
            {"type": "function", "name": "wait_agent"},
        )

    def test_codex_wait_attempt_releases_running_child_barrier(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        request["input"][0]["tools"][0]["tools"].append(
            {"type": "function", "name": "wait_agent"}
        )
        self._append_collaboration_call(
            request,
            call_id="call-list-running",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps({
                "agents": [
                    {"agent_name": "/root", "agent_status": "running"},
                    {"agent_name": "/root/audit", "agent_status": "running"},
                ]
            }),
        )
        self._append_collaboration_call(
            request,
            call_id="call-wait-timeout",
            name="wait_agent",
            arguments='{"timeout_ms":180000}',
            output=json.dumps({"message": "Wait timed out.", "timed_out": True}),
        )

        # One completed wait is the root's part of a running child: when it
        # times out the turn may end, and Codex resumes the root when the child
        # actually reports back. Re-arming the barrier here made every wrap-up
        # sample another wait_agent forever.
        self.assertIsNone(
            hooks._codex_descendant_cleanup_runtime_state(request)
        )
        self.assertIsNone(contract.with_descendant_cleanup_barrier(request))
        self.assertIsNone(contract.required_tool_call_choice(request))

        # A fresh resume starts a fresh wait obligation.
        self._append_collaboration_call(
            request,
            call_id="call-resume-again",
            name="followup_task",
            arguments='{"target":"/root/audit","message":"Finish the report."}',
            output='{"status":"running"}',
        )
        self._append_collaboration_call(
            request,
            call_id="call-list-running-again",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps({
                "agents": [
                    {"agent_name": "/root", "agent_status": "running"},
                    {"agent_name": "/root/audit", "agent_status": "running"},
                ]
            }),
        )
        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "awaiting_descendant_result",
        )

    def test_codex_descendant_lifecycle_loop_gets_one_checkpoint_then_exhausts(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module

        ordinary = self._loop_request_with_descendant()
        for index in range(3):
            self._append_active_loop_snapshot(ordinary, index)
        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(ordinary),
            "active_descendants",
        )
        self.assertEqual(
            hooks._responses_request_module._codex_replay_tool_loop_pairs(ordinary),
            3,
        )
        self._assert_no_loop_recovery(contract, ordinary)

        request = self._loop_request_with_descendant()
        snapshot = json.dumps(
            {
                "agents": [
                    {"agent_name": "/root", "agent_status": "running"},
                    {"agent_name": "/root/audit", "agent_status": "running"},
                ]
            },
            sort_keys=True,
        )

        def append_snapshot(target: dict, index: int) -> None:
            self._append_collaboration_call(
                target,
                call_id=f"call-loop-list-{index}",
                name="list_agents",
                arguments='{"path_prefix":"/root"}',
                output=snapshot,
            )

        for index in range(contract._CODEX_DESCENDANT_TOOL_LOOP_THRESHOLD):
            append_snapshot(request, index)

        recovered = contract.with_repeated_tool_loop_contract(request)
        self.assertIsNotNone(recovered)
        assert recovered is not None
        self.assertEqual(recovered["input"][:-1], request["input"])
        self.assertEqual(recovered["input"][-1]["role"], "developer")
        self.assertFalse(contract.descendant_tool_loop_exhausted(request))

        # The recovery note is internal to the dispatch. The next Codex replay
        # carries the calls/results, not that note, so exhaustion is derived
        # from the same user's repeated structured results rather than metadata
        # written onto a deployment-only copy.
        continued = deepcopy(request)
        for index in range(
            contract._CODEX_DESCENDANT_TOOL_LOOP_THRESHOLD,
            contract._CODEX_DESCENDANT_TOOL_LOOP_EXHAUSTED_THRESHOLD,
        ):
            append_snapshot(continued, index)
        self.assertTrue(contract.descendant_tool_loop_exhausted(continued))
        self.assertIsNone(contract.with_repeated_tool_loop_contract(continued))

        for source in ("goal", "user_goal"):
            with self.subTest(goal_context=source):
                goal_turn = deepcopy(continued)
                goal_turn["input"].append(
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": (
                                    f'<codex_internal_context source="{source}">\n'
                                    "Continue working toward the active thread goal.\n"
                                    "</codex_internal_context>"
                                ),
                            }
                        ],
                    }
                )
                self.assertFalse(contract.descendant_tool_loop_exhausted(goal_turn))
                self.assertIsNone(contract.with_repeated_tool_loop_contract(goal_turn))
                self.assertEqual(
                    hooks._codex_descendant_cleanup_runtime_state(goal_turn),
                    "active_descendants",
                )

        new_turn = deepcopy(continued)
        new_turn["input"].append({"role": "user", "content": "Check the next child."})
        self.assertFalse(contract.descendant_tool_loop_exhausted(new_turn))
        changed_snapshot = deepcopy(request)
        append_snapshot(changed_snapshot, contract._CODEX_DESCENDANT_TOOL_LOOP_THRESHOLD)
        changed_snapshot["input"][-1]["output"] = json.dumps(
            {
                "agents": [
                    {"agent_name": "/root", "agent_status": "running"},
                    {"agent_name": "/root/audit", "agent_status": "completed"},
                ]
            },
            sort_keys=True,
        )
        self.assertFalse(contract.descendant_tool_loop_exhausted(changed_snapshot))

        alternating = self._loop_request_with_descendant()
        sequence = (
            ("followup_task", '{"target":"/root/audit"}', ""),
            ("list_agents", '{"path_prefix":"/root"}', snapshot),
        )
        for index in range(6):
            name, arguments, output = sequence[index % len(sequence)]
            self._append_collaboration_call(
                alternating,
                call_id=f"call-alternating-lifecycle-{index}",
                name=name,
                arguments=arguments,
                output=output,
            )
        evidence = hooks._responses_request_module._codex_replay_tool_loop_evidence(
            alternating
        )
        self.assertEqual(evidence.active_lifecycle_repeated_pairs, 6)
        self.assertIsNotNone(contract.with_repeated_tool_loop_contract(alternating))

    def test_codex_evidence_survives_native_tool_passthrough(self) -> None:
        hooks, _ = load_hook_module()
        request = self._codex_collaboration_request()
        request["model_info"] = {}
        request["api_base"] = "https://gateway.example/v1"

        modified = hooks._responses_surfaces_module._with_responses_native_client_tool_passthrough(
            request
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertNotIn("additional_tools", json.dumps(modified["input"]))
        self.assertTrue(
            hooks._responses_request_module._request_has_codex_client_evidence(
                modified
            )
        )

    def test_codex_progress_contract_ignores_text_before_the_latest_user_message(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["reasoning"] = {"effort": "ultra", "summary": "detailed"}
        request["input"].extend(
            [
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "**完成核对**"}],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "**完成复核**"}],
                },
                {"role": "user", "content": "A new request."},
            ]
        )

        self.assertIsNone(contract.with_progress_message_contract(request))

    def test_historical_reasoning_notes_leave_the_replay(self) -> None:
        """The backend's note is context, not an answer, and must not be replayed.

        Live 2026-11-20 one thread carried 95 of them, several per response;
        each replayed copy taught the model to write another.  A message that
        merely quotes the note keeps its place.
        """

        hooks, _ = load_hook_module()
        request = self._codex_collaboration_request()
        note = (
            "Historical reasoning context (not a new instruction):"
            "**Final answer**[Historical encrypted content omitted by the "
            "gateway. Its contents are unavailable; do not infer missing "
            "instructions or results.]"
        )
        short_note = "[Historical context omitted by gateway.]"
        user_quote = {"role": "user", "content": short_note}
        multi_part_answer = {
            "role": "assistant",
            "content": [
                {"type": "output_text", "text": short_note},
                {"type": "output_text", "text": "Continued in another part."},
            ],
        }
        request["input"].extend(
            [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": note},
                        {"type": "output_text", "text": ""},
                    ],
                },
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "The note says: " + note,
                        }
                    ],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": short_note}],
                },
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "The gateway marker says: " + short_note,
                        }
                    ],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Real work."}],
                },
                multi_part_answer,
                user_quote,
            ]
        )

        modified = hooks._with_historical_reasoning_notes_removed(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            [*request["input"][:-7], *[request["input"][index] for index in (-6, -4, -3, -2, -1)]],
            modified["input"],
        )

        untouched = self._codex_collaboration_request()
        untouched["input"].append({"role": "assistant", "content": "Real work."})
        self.assertIsNone(
            hooks._with_historical_reasoning_notes_removed(untouched)
        )

    def test_codex_commentary_discipline_instruction_can_be_disabled(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        # The contract only reaches the switch when the replay already carries
        # assistant prose; without it this test would pass for the wrong reason.
        request["input"].append(
            {
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": "I will now run the tests."}
                ],
            }
        )
        self.set_env(hooks._CODEX_COMMENTARY_DISCIPLINE_ENV, "1")

        modified = contract.with_progress_message_contract(request)
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tool_choice"], "required")

        self.set_env(hooks._CODEX_COMMENTARY_DISCIPLINE_ENV, "0")
        self.assertIsNone(contract.with_progress_message_contract(request))

    def test_codex_commentary_discipline_needs_a_declared_tool(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"][0]["tools"] = []

        self.assertIsNone(
            contract.with_progress_message_contract(request)
        )

    def test_codex_commentary_discipline_ignores_compaction_and_non_codex(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        compaction = self._codex_collaboration_request()
        compaction["input"].append({"type": "compaction_trigger"})
        self.assertIsNone(
            contract.with_progress_message_contract(compaction)
        )

        non_codex = self._codex_collaboration_request()
        non_codex.pop("client_metadata")
        self.assertIsNone(
            contract.with_progress_message_contract(non_codex)
        )

    async def test_pre_call_never_writes_a_rule_into_instructions(self) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()

        modified = await hook.async_pre_call_deployment_hook(
            self._codex_collaboration_request(),
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        instructions = modified.get("instructions") or ""
        for marker in (
            "<young_router_codex_tool_registry>",
            "<young_router_codex_descendant_cleanup>",
            "<young_router_codex_commentary_discipline>",
        ):
            self.assertNotIn(marker, instructions)

    @staticmethod
    def _as_root_collaboration_request(request: dict) -> dict:
        request["input"].insert(
            1,
            {
                "type": "message",
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": "You are `/root`, the primary agent in a team of agents.",
                    }
                ],
            },
        )
        request["tool_choice"] = "auto"
        return request

    @staticmethod
    def _append_collaboration_call(
        request: dict,
        *,
        call_id: str,
        name: str,
        arguments: str,
        output: str,
    ) -> None:
        request["input"].extend(
            [
                {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "namespace": "collaboration",
                    "arguments": arguments,
                },
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output,
                },
            ]
        )

    def test_codex_root_without_descendant_history_keeps_requested_choice(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )

        # A root that has never run a descendant-management call holds no
        # barrier at all, so its own choice survives untouched.
        self.assertIsNone(
            hooks._codex_descendant_cleanup_runtime_state(request)
        )
        self.assertIsNone(contract.with_descendant_cleanup_barrier(request))
        self.assertEqual(request["tool_choice"], "auto")

    def test_codex_cleanup_does_not_reinject_forced_choice_after_protocol_relaxation(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        # A lifecycle call with no snapshot after it is a real invalidated
        # state, which is the state this relaxation rule exists for.
        self._append_collaboration_call(
            request,
            call_id="call-spawn",
            name="spawn_agent",
            arguments='{"task_name":"audit","message":"check"}',
            output='{"agent_name":"/root/audit"}',
        )
        request["litellm_metadata"] = {
            hooks._PROTOCOL_FALLBACK_RELAX_TOOL_CHOICE_KEY: True,
        }

        modified = contract.with_descendant_cleanup_barrier(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        # The state is recorded, but the refused named choice is not re-injected.
        self.assertEqual(
            modified["litellm_metadata"][
                hooks._CODEX_DESCENDANT_CLEANUP_METADATA_KEY
            ]["state"],
            "snapshot_invalidated",
        )
        self.assertNotEqual(
            modified.get("tool_choice"),
            {"type": "function", "name": "list_agents"},
        )
        # The relaxed request asks for no call, so the response half must not
        # hold a text answer open on the lifecycle debt alone.
        self.assertEqual(
            "list_agents",
            contract.required_tool_call_choice(modified),
        )
        self.assertIsNone(contract.required_tool_call_choice_on_wire(modified))

    def test_required_call_choice_on_wire_reads_the_requested_call(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module

        for choice in (None, "auto", "none", {"type": "auto"}, {"type": "none"}):
            with self.subTest(choice=choice):
                self.assertIsNone(
                    contract.required_tool_call_choice_on_wire(
                        {"tool_choice": choice}
                    )
                )
        for choice in ("required", "any", {"type": "required"}):
            with self.subTest(choice=choice):
                self.assertEqual(
                    "required",
                    contract.required_tool_call_choice_on_wire(
                        {"tool_choice": choice}
                    ),
                )
        for choice in (
            {"type": "function", "name": "list_agents"},
            {"type": "function", "function": {"name": "list_agents"}},
            {"type": "tool", "name": "list_agents"},
        ):
            with self.subTest(choice=choice):
                self.assertEqual(
                    "list_agents",
                    contract.required_tool_call_choice_on_wire(
                        {"tool_choice": choice}
                    ),
                )
        # The Chat bridge and surface adapter may carry the choice in the
        # provider body instead of the top-level field.
        self.assertEqual(
            "list_agents",
            contract.required_tool_call_choice_on_wire(
                {"extra_body": {"tool_choice": {"type": "function", "name": "list_agents"}}}
            ),
        )
        # The top-level field wins over a provider-body copy, matching the
        # forced-choice helper that decides what the upstream is told.
        self.assertEqual(
            "required",
            contract.required_tool_call_choice_on_wire(
                {"tool_choice": "required", "extra_body": {"tool_choice": "none"}}
            ),
        )

    def test_codex_root_invalidated_snapshot_names_the_recovery_tool(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-spawn",
            name="spawn_agent",
            arguments='{"task_name":"audit","message":"check"}',
            output='{"agent_name":"/root/audit"}',
        )
        request["tool_choice"] = "auto"

        modified = contract.with_descendant_cleanup_barrier(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        # Snapshot recovery has exactly one valid action.
        self.assertEqual(
            modified["tool_choice"],
            {"type": "function", "name": "list_agents"},
        )

    def test_codex_declared_set_covers_promoted_top_level_tools(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"] = [{"role": "user", "content": "Implement the change."}]
        request["tools"] = [
            {"type": "function", "name": "exec"},
            {"type": "function", "name": "wait"},
            {"type": "function", "name": "list_agents"},
        ]

        declared = contract.declared_tool_names(request)

        self.assertEqual(declared, {"exec", "wait", "list_agents"})
        self.assertFalse(contract.is_undeclared_tool_call(request, "exec"))
        self.assertTrue(contract.is_undeclared_tool_call(request, "web__run"))

    def test_codex_declared_set_covers_loaded_browser_tools(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"].insert(
            1,
            {
                "type": "tool_search_output",
                "tools": [
                    {
                        "type": "namespace",
                        "name": "mcp__pi_control_chrome",
                        "tools": [
                            {"type": "function", "name": "browser_targets"},
                            {"type": "function", "name": "browser_snapshot"},
                        ],
                    }
                ],
            },
        )

        declared = contract.declared_tool_names(request)

        self.assertIn("browser_targets", declared)
        self.assertIn("browser_snapshot", declared)
        self.assertFalse(
            contract.is_undeclared_tool_call(request, "browser_snapshot")
        )
        self.assertTrue(contract.is_undeclared_tool_call(request, "browser_missing"))

    def test_codex_declared_set_covers_a_trailing_additional_tools_item(self) -> None:
        """The declared set is every ``additional_tools`` item, not the leading run.

        Codex sends its always-on registry as a leading item and appends the
        deferred registry -- the tools a ``tool_search`` unlocks -- behind the
        conversation it belongs to.  Reading only the leading run declared
        neither ``view_image`` nor ``exec_command``, so the guard answered each
        of their calls with ``response.failed`` ("which this request never
        declared") even though the bridge forwarded them upstream and the
        client could run them.  The bridge reads every item, so the contract
        that judges the answer has to read the same set.
        """

        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"].extend(
            [
                {"role": "user", "content": "Re-run the failing check."},
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [
                        {
                            "type": "namespace",
                            "name": "functions",
                            "tools": [
                                {"type": "function", "name": "view_image"},
                                {"type": "function", "name": "exec_command"},
                            ],
                        }
                    ],
                },
            ]
        )

        declared = contract.declared_tool_names(request)

        self.assertIn("view_image", declared)
        self.assertIn("exec_command", declared)
        # The leading registry still counts.
        self.assertIn("list_agents", declared)
        self.assertFalse(contract.is_undeclared_tool_call(request, "view_image"))
        self.assertTrue(contract.is_undeclared_tool_call(request, "browser_missing"))
        # The trace counts the same set, so a rejection is readable afterwards.
        summary = hooks._trace_request_summary(request)["tools"]
        self.assertIn("view_image", summary["names"])
        self.assertIn("additional_tools", summary["origins"])

    def test_codex_root_clean_snapshot_allows_tool_free_completion(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-list",
            name="list_agents",
            arguments="{}",
            output=json.dumps(
                {
                    "agents": [
                        {"agent_name": "/root", "agent_status": "running"},
                        {
                            "agent_name": "/root/audit",
                            "agent_status": {"completed": "done"},
                        },
                    ]
                }
            ),
        )

        self.assertIsNone(
            contract.with_descendant_cleanup_barrier(request)
        )
        self.assertEqual(request["tool_choice"], "auto")

    def _root_request_with_descendant_final(self) -> dict:
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-list-active",
            name="list_agents",
            arguments="{}",
            output=json.dumps(
                {"agents": [
                    {"agent_name": "/root/audit", "agent_status": "running"}
                ]}
            ),
        )
        request["input"].append({
            "type": "agent_message",
            "id": "amsg_audit_final",
            "author": "/root/audit",
            "recipient": "/root",
            "content": [{
                "type": "input_text",
                "text": "Message Type: FINAL_ANSWER\nTask name: /root\n"
                "Sender: /root/audit\nPayload:\nAudit complete.",
            }],
        })
        return request

    async def test_codex_descendant_final_releases_active_snapshot_on_every_wire(self) -> None:
        for wire in ("native", "portable", "refusal"):
            with self.subTest(wire=wire):
                hooks, _ = load_hook_module()
                contract = hooks._codex_contract_module
                request = self._root_request_with_descendant_final()
                original = deepcopy(request)
                if wire == "portable":
                    request["api_base"] = "https://gateway.example/v1"
                    modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
                        request, call_type="aresponses"
                    )
                else:
                    if wire == "refusal":
                        error = RuntimeError("request field input must be a string")
                        error.status_code = 400
                        self.assertTrue(hooks._strip_unsupported_agent_messages(request, error))
                    self.assertIsNone(contract.with_descendant_cleanup_barrier(request))
                    modified = request

                self.assertIsNotNone(modified)
                assert modified is not None
                self.assertEqual(modified["tool_choice"], "auto")
                self.assertNotIn(
                    hooks._CODEX_DESCENDANT_CLEANUP_METADATA_KEY,
                    modified.get("litellm_metadata", {}),
                )
                self.assertEqual(modified["instructions"], original["instructions"])
                self.assertEqual(
                    [item for item in modified["input"] if item.get("role") == "developer"
                     and item.get("type") != "additional_tools"],
                    [item for item in original["input"] if item.get("role") == "developer"
                     and item.get("type") != "additional_tools"],
                )
                self.assertIsNone(hooks._codex_descendant_cleanup_runtime_state(modified))
                self.assertIsNone(contract.required_tool_call_choice(modified))
                if wire != "native":
                    self.assertEqual(modified["input"][-1]["type"], "message")
                    self.assertNotIn("author", modified["input"][-1])

    def test_codex_descendant_final_settles_a_later_lifecycle_call(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        for wire in ("native", "portable", "refusal"):
            for name, arguments, output in (
                ("spawn_agent", '{"task_name":"audit","message":"verify"}',
                 '{"task_name":"/root/audit"}'),
                ("followup_task", '{"target":"/root/audit","message":"verify"}', ""),
            ):
                for final_before_result in (False, True):
                    with self.subTest(wire=wire, name=name, final_before_result=final_before_result):
                        request = self._root_request_with_descendant_final()
                        completion = request["input"].pop()
                        self._append_collaboration_call(
                            request, call_id="call-verify", name=name,
                            arguments=arguments, output=output,
                        )
                        self.assertEqual(
                            hooks._codex_descendant_cleanup_runtime_state(request),
                            "snapshot_invalidated",
                        )
                        if final_before_result:
                            request["input"].insert(-1, completion)
                        else:
                            request["input"].append(completion)
                        if wire == "portable":
                            request["api_base"] = "https://gateway.example/v1"
                            request = hooks._responses_request_module._with_agent_message_items_as_messages(request)
                        elif wire == "refusal":
                            error = RuntimeError("request field input must be a string")
                            error.status_code = 400
                            self.assertTrue(hooks._strip_unsupported_agent_messages(request, error))

                        self.assertIsNone(hooks._codex_descendant_cleanup_runtime_state(request))
                        self.assertIsNone(contract.with_descendant_cleanup_barrier(request))
                        self.assertIsNone(contract.required_tool_call_choice(request))
                        self.assertEqual(request["tool_choice"], "auto")

    def test_codex_descendant_final_keeps_other_lifecycle_calls_unresolved(self) -> None:
        hooks, _ = load_hook_module()
        for target, output in (
            ("/root/other", '{"task_name":"/root/other"}'),
            ("/root/audit/child", '{"task_name":"/root/audit/child"}'),
            ("unknown", '{"error":"spawn failed"}'),
        ):
            with self.subTest(target=target):
                request = self._root_request_with_descendant_final()
                completion = request["input"].pop()
                self._append_collaboration_call(
                    request, call_id="call-other", name="spawn_agent",
                    arguments=json.dumps({"task_name": target, "message": "verify"}),
                    output=output,
                )
                request["input"].append(completion)
                self.assertEqual(
                    hooks._codex_descendant_cleanup_runtime_state(request),
                    "snapshot_invalidated",
                )

        request = self._root_request_with_descendant_final()
        completion = request["input"].pop()
        snapshot = request["input"][-1]
        snapshot["output"] = json.dumps({"agents": [
            {"agent_name": name, "agent_status": "running"}
            for name in ("/root/audit", "/root/other")
        ]})
        self._append_collaboration_call(
            request, call_id="call-audit", name="spawn_agent",
            arguments='{"task_name":"audit","message":"verify"}',
            output='{"task_name":"/root/audit"}',
        )
        request["input"].append(completion)
        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "active_descendants",
        )

    def test_codex_descendant_final_requires_the_native_completion_envelope(self) -> None:
        hooks, _ = load_hook_module()
        for changes in (
            {"type": "message", "role": "user"},
            {"author": "/root"},
            {"recipient": "/root/other"},
            {"content": "Message Type: MESSAGE\nPayload:\nStill working."},
        ):
            with self.subTest(changes=changes):
                request = self._root_request_with_descendant_final()
                request["input"][-1].update(changes)
                self.assertEqual(
                    hooks._codex_descendant_cleanup_runtime_state(request),
                    "active_descendants",
                )

    def test_codex_snapshot_after_descendant_final_reports_the_current_tree(self) -> None:
        hooks, _ = load_hook_module()
        for bridge in (False, True):
            for status, expected in (("completed", None), ("running", "active_descendants")):
                with self.subTest(bridge=bridge, status=status):
                    request = self._root_request_with_descendant_final()
                    if bridge:
                        request["api_base"] = "https://gateway.example/v1"
                        request = hooks._responses_request_module._with_agent_message_items_as_messages(request)
                    self._append_collaboration_call(
                        request,
                        call_id="call-list-fresh",
                        name="list_agents",
                        arguments="{}",
                        output=json.dumps({"agents": [{
                            "agent_name": "/root/audit", "agent_status": status,
                        }]}),
                    )
                    self.assertEqual(
                        hooks._codex_descendant_cleanup_runtime_state(request), expected
                    )

    def test_codex_goal_context_does_not_clear_descendant_snapshot(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-list-active",
            name="list_agents",
            arguments="{}",
            output=json.dumps(
                {"agents": [
                    {"agent_name": "/root/audit", "agent_status": "running"},
                ]}
            ),
        )
        request["input"].append({
            "type": "message",
            "role": "user",
            "content": [{
                "type": "input_text",
                "text": '<codex_internal_context source="goal">\n'
                        "Continue working toward the active thread goal.\n"
                        "</codex_internal_context>",
            }],
        })

        # The goal continuation is harness context, not a new user turn: the
        # active snapshot from before it still describes the tree.
        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "active_descendants",
        )
        modified = contract.with_descendant_cleanup_barrier(request)
        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["tool_choice"], "required")

    def test_codex_async_question_answer_preserves_descendant_observations(self) -> None:
        hooks, _ = load_hook_module()
        for wire in ("native", "portable"):
            for completed in (False, True):
                for answer_before_final in (False, True):
                    with self.subTest(wire=wire, completed=completed, answer_before_final=answer_before_final):
                        request = self._root_request_with_descendant_final()
                        final = request["input"].pop()
                        answer = {
                            "type": "message", "role": "user",
                            "content": [{"type": "input_text", "text":
                                '<send_user_message_question_reply>\n'
                                '[{"questionItemId":"question-1","question":"Continue?","answer":"Yes"}]\n'
                                '</send_user_message_question_reply>\n'}],
                        }
                        if answer_before_final:
                            request["input"].append(answer)
                        if completed:
                            request["input"].append(final)
                        if not answer_before_final:
                            request["input"].append(answer)
                        if wire == "portable":
                            request["api_base"] = "https://gateway.example/v1"
                            bridged = hooks._responses_request_module._with_agent_message_items_as_messages(request)
                            if bridged is not None:
                                request = bridged

                        self.assertEqual(
                            None if completed else "active_descendants",
                            hooks._codex_descendant_cleanup_runtime_state(request),
                        )
                        if completed:
                            self.assertIsNone(hooks._codex_contract_module.with_descendant_cleanup_barrier(request))
                        else:
                            modified = hooks._codex_contract_module.with_descendant_cleanup_barrier(request)
                            self.assertEqual("required", modified["tool_choice"])
                        request["input"].append({"role": "user", "content": "Start a new task."})
                        self.assertEqual("snapshot_missing", hooks._codex_descendant_cleanup_runtime_state(request))

    def test_codex_lifted_tool_result_image_does_not_clear_snapshot(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        for status, expected in (
            ("running", "active_descendants"),
            ("completed", None),
        ):
            with self.subTest(status=status):
                request = self._as_root_collaboration_request(
                    self._codex_collaboration_request()
                )
                self._append_collaboration_call(
                    request,
                    call_id="call-list-shot",
                    name="list_agents",
                    arguments="{}",
                    output=json.dumps(
                        {"agents": [
                            {"agent_name": "/root/audit", "agent_status": status},
                        ]}
                    ),
                )
                # What _with_responses_tool_output_images writes after a CUA
                # screenshot: a user-role carrier for the lifted image.
                request["input"].append({
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "Tool result call-list-shot, image 1.",
                        },
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64,AAAA",
                        },
                    ],
                })

                self.assertEqual(
                    hooks._codex_descendant_cleanup_runtime_state(request),
                    expected,
                )
                modified = contract.with_descendant_cleanup_barrier(request)
                if expected is None:
                    self.assertIsNone(modified)
                else:
                    self.assertIsNotNone(modified)
                    assert modified is not None
                    # The surviving snapshot asks for some call, never a named
                    # list_agents that could hijack an unrelated tool choice.
                    self.assertEqual(modified["tool_choice"], "required")

    def test_codex_image_context_rewritten_tool_image_keeps_snapshot(self) -> None:
        hooks, _ = load_hook_module()
        carriers = {
            "separate_zh_placeholder": [
                {"type": "input_text", "text": "Tool result call-shot, image 1."},
                {
                    "type": "input_text",
                    "text": (
                        "[图片 IMG-001 已省略｜未命名｜用户上传｜第 1 轮｜900×600]\n"
                        "需要重看时，在回复里写“需要 IMG-001”。"
                    ),
                },
            ],
            "joined_zh_placeholder": [
                {
                    "type": "input_text",
                    "text": (
                        "Tool result call-shot, image 1.\n"
                        "[图片 IMG-001 已省略｜未命名｜用户上传｜第 1 轮｜900×600]"
                    ),
                },
            ],
            "zh_included_label": [
                {"type": "input_text", "text": "Tool result call-shot, image 1."},
                {
                    "type": "input_text",
                    "text": (
                        "[图片 IMG-028（[Image #47]） 已提供｜未命名｜用户上传｜"
                        "第 47 轮｜1980×1320]"
                    ),
                },
                {
                    "type": "input_image",
                    "image_url": "data:image/png;base64,AAAA",
                },
            ],
            "joined_en_placeholder": [
                {
                    "type": "input_text",
                    "text": (
                        "Tool result call-shot, image 1.\n"
                        "[Image IMG-001 omitted | unnamed | tool | turn 1 | 900×600]"
                    ),
                },
            ],
        }
        for name, content in carriers.items():
            with self.subTest(carrier=name):
                request = self._as_root_collaboration_request(
                    self._codex_collaboration_request()
                )
                self._append_collaboration_call(
                    request,
                    call_id="call-list-shot",
                    name="list_agents",
                    arguments="{}",
                    output=json.dumps({
                        "agents": [
                            {"agent_name": "/root/audit", "agent_status": "running"},
                        ]
                    }),
                )
                request["input"].append({
                    "type": "message",
                    "role": "user",
                    "content": content,
                })

                self.assertEqual(
                    hooks._codex_descendant_cleanup_runtime_state(request),
                    "active_descendants",
                )

    def test_codex_real_user_message_still_starts_a_new_snapshot_segment(self) -> None:
        hooks, _ = load_hook_module()
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-list-active",
            name="list_agents",
            arguments="{}",
            output=json.dumps(
                {"agents": [
                    {"agent_name": "/root/audit", "agent_status": "running"},
                ]}
            ),
        )
        request["input"].append({
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Now fix the remaining issue."}],
        })

        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "snapshot_missing",
        )

        # An image-context placeholder without the lifted tool-result reference
        # can still be a real user attachment rather than a tool carrier.
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-list-real-image",
            name="list_agents",
            arguments="{}",
            output=json.dumps({
                "agents": [
                    {"agent_name": "/root/audit", "agent_status": "running"},
                ]
            }),
        )
        request["input"].append({
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "[图片 IMG-001 已省略｜未命名｜用户上传｜第 1 轮｜900×600]",
                },
                {
                    "type": "input_image",
                    "image_url": "data:image/png;base64,AAAA",
                },
            ],
        })
        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "snapshot_missing",
        )

    def test_codex_lifted_tool_result_image_keeps_lifecycle_loop_evidence(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._loop_request_with_descendant()
        snapshot = json.dumps(
            {
                "agents": [
                    {"agent_name": "/root", "agent_status": "running"},
                    {"agent_name": "/root/audit", "agent_status": "running"},
                ]
            },
            sort_keys=True,
        )
        for index in range(contract._CODEX_DESCENDANT_TOOL_LOOP_EXHAUSTED_THRESHOLD):
            self._append_collaboration_call(
                request,
                call_id=f"call-loop-list-{index}",
                name="list_agents",
                arguments='{"path_prefix":"/root"}',
                output=snapshot,
            )
        request["input"].append({
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "Tool result call-shot, image 1.",
                },
                {
                    "type": "input_image",
                    "image_url": "data:image/png;base64,AAAA",
                },
            ],
        })

        # The lifted screenshot carrier sits at the tail of the request; it
        # must not hide the repeated lifecycle calls behind it.
        self.assertTrue(contract.descendant_tool_loop_exhausted(request))

    def test_codex_snapshot_in_flight_cannot_revive_a_completed_descendant(self) -> None:
        hooks, _ = load_hook_module()
        for bridge in (False, True):
            with self.subTest(bridge=bridge):
                request = self._root_request_with_descendant_final()
                completion = request["input"].pop()
                self._append_collaboration_call(
                    request, call_id="call-list-in-flight", name="list_agents",
                    arguments="{}", output=json.dumps({"agents": [{
                        "agent_name": "/root/audit", "agent_status": "running",
                    }]}),
                )
                request["input"].insert(-1, completion)
                if bridge:
                    request["api_base"] = "https://gateway.example/v1"
                    request = hooks._responses_request_module._with_agent_message_items_as_messages(request)
                self.assertIsNone(hooks._codex_descendant_cleanup_runtime_state(request))

    def test_codex_descendant_final_only_completes_its_author(self) -> None:
        hooks, _ = load_hook_module()
        for bridge in (False, True):
            with self.subTest(bridge=bridge):
                request = self._root_request_with_descendant_final()
                snapshot = next(
                    item for item in request["input"]
                    if item.get("type") == "function_call_output"
                )
                snapshot["output"] = json.dumps({
                    "agents": [
                        {"agent_name": name, "agent_status": "running"}
                        for name in ("/root/audit", "/root/other", "/root/audit/child")
                    ]
                })
                if bridge:
                    request["api_base"] = "https://gateway.example/v1"
                    request = hooks._responses_request_module._with_agent_message_items_as_messages(request)
                self.assertEqual(
                    hooks._codex_descendant_cleanup_runtime_state(request),
                    "active_descendants",
                )

    def test_codex_followup_after_descendant_final_requires_a_new_snapshot(self) -> None:
        hooks, _ = load_hook_module()
        request = self._root_request_with_descendant_final()
        self._append_collaboration_call(
            request, call_id="call-followup", name="followup_task",
            arguments='{"target":"/root/audit","message":"check again"}', output="",
        )
        self.assertEqual(
            hooks._codex_descendant_cleanup_runtime_state(request),
            "snapshot_invalidated",
        )

    def test_codex_root_lifecycle_call_invalidates_clean_snapshot(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-list",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps(
                {"agents": [{"agent_name": "/root", "agent_status": "running"}]}
            ),
        )
        self._append_collaboration_call(
            request,
            call_id="call-followup",
            name="followup_task",
            arguments='{"target":"/root/audit","message":"finish"}',
            output="",
        )

        modified = contract.with_descendant_cleanup_barrier(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            modified["tool_choice"],
            {"type": "function", "name": "list_agents"},
        )
        self.assertEqual(
            modified["litellm_metadata"][hooks._CODEX_DESCENDANT_CLEANUP_METADATA_KEY]["state"],
            "snapshot_invalidated",
        )

    def test_codex_root_full_snapshot_after_followup_releases_barrier(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-followup",
            name="followup_task",
            arguments='{"target":"/root/audit","message":"finish"}',
            output="",
        )
        self._append_collaboration_call(
            request,
            call_id="call-list",
            name="list_agents",
            arguments='{"path_prefix":"/root"}',
            output=json.dumps(
                {
                    "agents": [
                        {"agent_name": "/root", "agent_status": "running"},
                        {
                            "agent_name": "/root/audit",
                            "agent_status": "completed",
                        },
                    ]
                }
            ),
        )

        self.assertIsNone(
            contract.with_descendant_cleanup_barrier(request)
        )
        self.assertEqual(request["tool_choice"], "auto")

    def test_codex_root_narrow_snapshot_does_not_release_barrier(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        self._append_collaboration_call(
            request,
            call_id="call-spawn",
            name="spawn_agent",
            arguments='{"task_name":"audit","message":"check"}',
            output='{"agent_name":"/root/audit"}',
        )
        self._append_collaboration_call(
            request,
            call_id="call-list",
            name="list_agents",
            arguments='{"path_prefix":"/root/audit"}',
            output=json.dumps(
                {
                    "agents": [
                        {
                            "agent_name": "/root/audit",
                            "agent_status": "completed",
                        }
                    ]
                }
            ),
        )

        modified = contract.with_descendant_cleanup_barrier(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            modified["tool_choice"],
            {"type": "function", "name": "list_agents"},
        )

    def test_codex_root_snapshot_called_before_parallel_followup_stays_invalid(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        request["input"].extend(
            [
                {
                    "type": "function_call",
                    "call_id": "call-list",
                    "name": "list_agents",
                    "namespace": "collaboration",
                    "arguments": '{"path_prefix":"/root"}',
                },
                {
                    "type": "function_call",
                    "call_id": "call-followup",
                    "name": "followup_task",
                    "namespace": "collaboration",
                    "arguments": '{"target":"/root/audit","message":"finish"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-list",
                    "output": json.dumps(
                        {
                            "agents": [
                                {"agent_name": "/root", "agent_status": "running"}
                            ]
                        }
                    ),
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-followup",
                    "output": "",
                },
            ]
        )

        modified = contract.with_descendant_cleanup_barrier(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            modified["tool_choice"],
            {"type": "function", "name": "list_agents"},
        )
        self.assertEqual(
            modified["litellm_metadata"][hooks._CODEX_DESCENDANT_CLEANUP_METADATA_KEY]["state"],
            "snapshot_invalidated",
        )

    def test_codex_root_snapshot_called_after_parallel_followup_stays_invalid(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        request["input"].extend(
            [
                {
                    "type": "function_call",
                    "call_id": "call-followup",
                    "name": "followup_task",
                    "namespace": "collaboration",
                    "arguments": '{"target":"/root/audit","message":"finish"}',
                },
                {
                    "type": "function_call",
                    "call_id": "call-list",
                    "name": "list_agents",
                    "namespace": "collaboration",
                    "arguments": '{"path_prefix":"/root"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-followup",
                    "output": "",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-list",
                    "output": json.dumps(
                        {
                            "agents": [
                                {"agent_name": "/root", "agent_status": "running"}
                            ]
                        }
                    ),
                },
            ]
        )

        modified = contract.with_descendant_cleanup_barrier(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            modified["tool_choice"],
            {"type": "function", "name": "list_agents"},
        )
        self.assertEqual(
            modified["litellm_metadata"][hooks._CODEX_DESCENDANT_CLEANUP_METADATA_KEY]["state"],
            "snapshot_invalidated",
        )

    def test_codex_root_progress_text_does_not_split_parallel_batch(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        request["input"].extend(
            [
                {
                    "type": "function_call",
                    "call_id": "call-followup",
                    "name": "followup_task",
                    "namespace": "collaboration",
                    "arguments": '{"target":"/root/audit","message":"finish"}',
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": "Checking descendants.",
                },
                {
                    "type": "function_call",
                    "call_id": "call-list",
                    "name": "list_agents",
                    "namespace": "collaboration",
                    "arguments": '{}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-followup",
                    "output": "",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-list",
                    "output": json.dumps(
                        {"agents": [{"agent_name": "/root", "agent_status": "running"}]}
                    ),
                },
            ]
        )

        modified = contract.with_descendant_cleanup_barrier(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            modified["litellm_metadata"][hooks._CODEX_DESCENDANT_CLEANUP_METADATA_KEY]["state"],
            "snapshot_invalidated",
        )

    def test_codex_root_later_same_turn_snapshot_releases_barrier(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        turn_metadata = {"turn_id": "turn-parallel"}
        request["input"].extend(
            [
                {
                    "type": "function_call",
                    "call_id": "call-followup",
                    "name": "followup_task",
                    "namespace": "collaboration",
                    "arguments": '{"target":"/root/audit","message":"finish"}',
                    "internal_chat_message_metadata_passthrough": turn_metadata,
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-followup",
                    "output": "",
                },
                {
                    "type": "function_call",
                    "call_id": "call-list",
                    "name": "list_agents",
                    "namespace": "collaboration",
                    "arguments": "{}",
                    "internal_chat_message_metadata_passthrough": turn_metadata,
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-list",
                    "output": json.dumps(
                        {"agents": [{"agent_name": "/root", "agent_status": "running"}]}
                    ),
                },
            ]
        )

        modified = contract.with_descendant_cleanup_barrier(request)

        self.assertIsNone(modified)
        self.assertEqual(request["tool_choice"], "auto")

    def test_codex_subagent_is_not_subject_to_root_completion_barrier(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._codex_collaboration_request()
        request["input"].insert(
            1,
            {
                "role": "developer",
                "content": "You are `/root/audit`, a subagent.",
            },
        )
        request["tool_choice"] = "auto"
        self._append_collaboration_call(
            request,
            call_id="call-list",
            name="list_agents",
            arguments="{}",
            output=json.dumps(
                {
                    "agents": [
                        {"agent_name": "/root", "agent_status": "running"},
                        {
                            "agent_name": "/root/audit",
                            "agent_status": "running",
                        },
                    ]
                }
            ),
        )

        self.assertIsNone(
            contract.with_descendant_cleanup_barrier(request)
        )
        self.assertEqual(request["tool_choice"], "auto")

    def test_codex_subagent_inheriting_root_history_is_not_root(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._as_root_collaboration_request(
            self._codex_collaboration_request()
        )
        request["input"].insert(
            2,
            {
                "role": "developer",
                "content": (
                    "You are an agent in a team of agents collaborating to "
                    "complete a task."
                ),
            },
        )

        self.assertFalse(hooks._codex_request_is_root_agent(request))
        self.assertIsNone(
            contract.with_descendant_cleanup_barrier(request)
        )
        self.assertEqual(request["tool_choice"], "auto")

    async def test_pre_call_preserves_stale_wait_output(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "stream": True,
            "model_info": {
                "supports_responses_web_search": False,
            },
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [
                        {"type": "custom", "name": "exec"},
                        {"type": "function", "name": "wait"},
                        {"type": "function", "name": "request_user_input"},
                    ],
                },
                {
                    "type": "function_call",
                    "call_id": "call-wait",
                    "name": "wait",
                    "arguments": '{"cell_id":"expired-cell"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-wait",
                    "output": "Script error: exec cell expired-cell not found",
                },
            ],
            "tools": [],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
        }

        hook = hooks.YoungRouterHook()
        modified = await hook.async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["input"][-1], original["input"][-1])
        self.assertEqual(
            [tool["name"] for tool in modified["tools"]],
            ["exec", "wait", "request_user_input"],
        )
        self.assertNotIn("additional_tools", json.dumps(modified["input"]))

    async def test_pre_call_flattens_text_only_wait_output_after_encrypted_history(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        encrypted_reasoning = {
            "type": "reasoning",
            "encrypted_content": "opaque-encrypted-reasoning",
        }
        prior_output = {
            "type": "function_call_output",
            "call_id": "call-prior",
            "output": [{"type": "input_text", "text": "signed prefix"}],
        }
        current_output = {
            "type": "function_call_output",
            "call_id": "call-wait",
            "output": [
                {"type": "input_text", "text": "Script completed\n"},
                {"type": "input_text", "text": "first draft ready\n"},
                {"type": "input_text", "text": "second draft ready\n"},
            ],
        }
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "stream": True,
            "model_info": {
                "supports_responses_web_search": False,
            },
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "input": [
                prior_output,
                encrypted_reasoning,
                {
                    "type": "function_call",
                    "call_id": "call-wait",
                    "name": "wait",
                    "arguments": '{"cell_id":"running-cell"}',
                },
                current_output,
            ],
            "tools": [{"type": "function", "name": "wait"}],
            "tool_choice": "auto",
        }

        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertIs(modified["input"][0], prior_output)
        self.assertEqual(modified["input"][0]["output"], prior_output["output"])
        self.assertIs(modified["input"][1], encrypted_reasoning)
        self.assertEqual(
            modified["input"][3]["output"],
            "Script completed\n\nfirst draft ready\n\nsecond draft ready\n",
        )
        self.assertEqual(current_output["output"][0]["type"], "input_text")

    def test_codex_function_output_patch_preserves_non_text_parts(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        original = {
            "call_type": "aresponses",
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "input": [
                {
                    "type": "function_call_output",
                    "call_id": "call-image",
                    "output": [
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64,abc",
                        }
                    ],
                }
            ],
        }

        self.assertIsNone(hooks._with_codex_function_call_output_text(original))

    async def test_pre_call_repairs_stream_placeholder_arguments_only_in_mutable_suffix(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        signed_call = {
            "type": "function_call",
            "call_id": "call-signed",
            "name": "exec_command",
            "arguments": '{}{"cmd":"printf signed"}',
        }
        encrypted_reasoning = {
            "type": "reasoning",
            "encrypted_content": "opaque-encrypted-reasoning",
        }
        mutable_call = {
            "type": "function_call",
            "call_id": "call-current",
            "name": "exec_command",
            "arguments": '{}{"cmd":"printf current"}',
        }
        invalid_call = {
            "type": "function_call",
            "call_id": "call-invalid",
            "name": "exec_command",
            "arguments": "{}not-json",
        }
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "input": [signed_call, encrypted_reasoning, mutable_call, invalid_call],
        }

        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertIs(modified["input"][0], signed_call)
        self.assertEqual(modified["input"][0]["arguments"], signed_call["arguments"])
        self.assertIs(modified["input"][1], encrypted_reasoning)
        self.assertEqual(modified["input"][2]["arguments"], '{"cmd":"printf current"}')
        self.assertEqual(modified["input"][3]["arguments"], "{}not-json")
        self.assertEqual(mutable_call["arguments"], '{}{"cmd":"printf current"}')

    async def test_pre_call_preserves_unavailable_request_user_input_history(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "stream": True,
            "model_info": {
                "supports_responses_web_search": False,
            },
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [
                        {"type": "custom", "name": "exec"},
                        {"type": "function", "name": "wait"},
                        {"type": "function", "name": "request_user_input"},
                    ],
                },
                {
                    "type": "function_call",
                    "call_id": "call-question",
                    "name": "request_user_input",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-question",
                    "output": "request_user_input is unavailable in Default mode",
                },
            ],
            "tools": [],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
        }

        modified = await hook.async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            [tool["name"] for tool in modified["tools"]],
            ["exec", "wait", "request_user_input"],
        )
        self.assertNotIn("additional_tools", json.dumps(modified["input"]))
        self.assertEqual(modified["input"][-1], original["input"][-1])
        self.assertEqual(modified["tool_choice"], "auto")
        self.assertFalse(modified["parallel_tool_calls"])
        self.assertEqual(
            [tool["name"] for tool in original["input"][0]["tools"]],
            ["exec", "wait", "request_user_input"],
        )

    async def test_pre_call_deployment_hook_adds_compat_provider_browser_headers(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "api_base": "https://headers.example/v1",
            "extra_headers": {"X-Trace": "keep-me"},
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        self.assertIsNotNone(modified)
        self.assertNotEqual(modified, original)
        assert modified is not None
        headers = modified["extra_headers"]
        self.assertEqual(headers["X-Trace"], "keep-me")
        self.assertIn("Mozilla/5.0", headers["User-Agent"])
        self.assertEqual(headers["Accept"], "application/json, text/plain, */*")
        self.assertIn("Accept-Language", headers)
        self.assertEqual(original["extra_headers"], {"X-Trace": "keep-me"})

    async def test_responses_session_headers_survive_an_ordinary_tool_turn(self) -> None:
        hooks, _ = load_hook_module()
        original = {
            "model": "test", "input": [{"role": "user", "content": "go"}],
            "prompt_cache_key": "body-key",
            "litellm_metadata": {"headers": {
                "session-id": "session-A", "X-Client-Request-Id": "request-B",
                "thread-id": "thread-C", "authorization": "private", "cookie": "private",
            }},
            "extra_headers": {"SESSION-ID": "old", "X-Trace": "keep"},
        }
        modified = await hooks.YoungRouterHook().async_pre_call_deployment_hook(
            original, call_type="aresponses",
        )
        headers = modified["extra_headers"]
        self.assertEqual(["session-A"], [v for k, v in headers.items() if k.lower() == "session-id"])
        self.assertEqual("session-A", headers["session_id"])
        self.assertEqual("request-B", headers["X-Client-Request-Id"])
        self.assertEqual("thread-C", headers["Thread-Id"])
        self.assertEqual("keep", headers["X-Trace"])
        self.assertEqual("body-key", modified["prompt_cache_key"])
        self.assertNotIn("private", headers.values())
        self.assertNotIn("X-Codex-Beta-Features", headers)
        self.assertEqual("old", original["extra_headers"]["SESSION-ID"])

    async def test_pre_call_deployment_hook_forwards_codex_user_agent(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "api_base": "https://headers.example/v1",
            "proxy_server_request": {
                "headers": {
                    "user-agent": "codex-local/1.2.3",
                },
            },
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["extra_headers"]["User-Agent"], "codex-local/1.2.3")

    async def test_pre_call_deployment_hook_replaces_our_own_proxy_user_agent(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "api_base": "https://example.com/v1",
            "extra_headers": {"X-Trace": "keep-me"},
            "litellm_params": {
                "proxy_server_request": {
                    "headers": {
                        "User-Agent": "Young%20Router/1 CFNetwork/3860.600.21 Darwin/25.5.0",
                    },
                },
            },
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["extra_headers"]["X-Trace"], "keep-me")
        self.assertEqual(
            modified["extra_headers"]["User-Agent"],
            hooks._FALLBACK_BROWSER_USER_AGENT,
        )
        self.assertNotIn("Accept", modified["extra_headers"])
        self.assertEqual(original["extra_headers"], {"X-Trace": "keep-me"})

    async def test_pre_call_deployment_hook_preserves_explicit_litellm_headers(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "api_base": "https://example.com/v1",
            "extra_headers": {
                "X-LiteLLM-Model-Name": "downstream-explicit",
                "User-Agent": "LiteLLM downstream-client/1",
            },
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        self.assertIsNone(modified)
        self.assertEqual(
            original["extra_headers"],
            {
                "X-LiteLLM-Model-Name": "downstream-explicit",
                "User-Agent": "LiteLLM downstream-client/1",
            },
        )

    async def test_pre_call_deployment_hook_codex_user_agent_overrides_old_extra_header(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "api_base": "https://headers.example/v1",
            "extra_headers": {"user-agent": "Mozilla/5.0 stale"},
            "proxy_server_request": {
                "headers": {
                    "User-Agent": "codex-local/9.9.9",
                },
            },
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["extra_headers"]["user-agent"], "codex-local/9.9.9")
        self.assertNotIn("User-Agent", modified["extra_headers"])

    async def test_pre_call_deployment_hook_preserves_existing_user_agent(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "metadata": {"api_base": "https://api.headers.example/v1"},
            "extra_headers": {"user-agent": "custom-client"},
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["extra_headers"]["user-agent"], "custom-client")
        self.assertNotIn("User-Agent", modified["extra_headers"])
        self.assertEqual(modified["extra_headers"]["Accept"], "application/json, text/plain, */*")
        self.assertNotIn("metadata", modified)
        self.assertEqual(modified["litellm_metadata"]["api_base"], "https://api.headers.example/v1")

    async def test_pre_call_deployment_hook_reads_compat_provider_api_base_from_litellm_params(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "litellm_params": {
                "api_base": "https://headers.example/v1",
                "proxy_server_request": {
                    "headers": {
                        "user-agent": "codex-local/4.5.6",
                    },
                },
            },
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["extra_headers"]["User-Agent"], "codex-local/4.5.6")
        self.assertEqual(modified["extra_headers"]["Accept"], "application/json, text/plain, */*")

    async def test_pre_call_deployment_hook_moves_metadata_internal_by_default(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "metadata": {"trace_id": "client-trace", "api_base": "https://example.com/v1"},
            "litellm_metadata": {"model_group": "default-chat"},
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertNotIn("metadata", modified)
        self.assertEqual(modified["litellm_metadata"]["trace_id"], "client-trace")
        self.assertEqual(modified["litellm_metadata"]["api_base"], "https://example.com/v1")
        self.assertEqual(modified["litellm_metadata"]["model_group"], "default-chat")
        self.assertEqual(original["litellm_metadata"], {"model_group": "default-chat"})

    async def test_pre_call_deployment_hook_preserves_responses_client_metadata_upstream(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        client_metadata = {
            "thread_id": "thread-test-0001",
            "x-codex-turn-metadata": '{"request_kind":"compaction"}',
        }
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": [
                {
                    "role": "user",
                    "content": "Create a compact handoff summary for resuming this Codex session.",
                }
            ],
            "client_metadata": client_metadata,
            "prompt_cache_key": "thread-test-0001",
            "extra_body": {"keep": True},
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type="aresponses")

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["extra_body"]["client_metadata"], client_metadata)
        self.assertTrue(modified["extra_body"]["keep"])
        self.assertEqual(
            modified["prompt_cache_key"],
            "thread-test-0001",
        )
        self.assertEqual(original["extra_body"], {"keep": True})
        self.assertEqual(original.get("client_metadata"), client_metadata)

    async def test_pre_call_deployment_hook_preserves_codex_compaction_headers_upstream(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        turn_metadata = (
            '{"session_id":"thread-test-0001",'
            '"thread_id":"thread-test-0001",'
            '"request_kind":"compaction"}'
        )
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": [
                {
                    "role": "user",
                    "content": "Create a compact handoff summary for resuming this Codex session.",
                }
            ],
            "stream": True,
            "client_metadata": {
                "session_id": "thread-test-0001",
                "thread_id": "thread-test-0001",
                "x-codex-turn-metadata": turn_metadata,
                "x-codex-window-id": "thread-test-0001:7",
            },
            "proxy_server_request": {
                "headers": {
                    "accept": "text/event-stream",
                    "originator": "Codex Desktop",
                    "session-id": "thread-test-0001",
                    "thread-id": "thread-test-0001",
                    "user-agent": "Codex Desktop/0.142.3",
                    "x-client-request-id": "thread-test-0001",
                    "x-codex-beta-features": "remote_compaction_v2",
                    "x-codex-turn-metadata": turn_metadata,
                    "x-codex-window-id": "thread-test-0001:7",
                    "x-openai-internal-codex-responses-lite": "true",
                }
            },
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type="aresponses")

        self.assertIsNotNone(modified)
        assert modified is not None
        headers = {key.lower(): value for key, value in modified["extra_headers"].items()}
        self.assertEqual(headers["accept"], "text/event-stream")
        self.assertEqual(headers["originator"], "Codex Desktop")
        self.assertEqual(headers["session-id"], "thread-test-0001")
        self.assertEqual(headers["thread-id"], "thread-test-0001")
        self.assertEqual(headers["user-agent"], "Codex Desktop/0.142.3")
        self.assertEqual(headers["x-client-request-id"], "thread-test-0001")
        self.assertEqual(headers["x-codex-beta-features"], "remote_compaction_v2")
        self.assertEqual(headers["x-codex-turn-metadata"], turn_metadata)
        self.assertEqual(headers["accept-encoding"], "identity")
        self.assertEqual(
            headers["x-openai-internal-codex-responses-lite"],
            "true",
        )
        self.assertEqual(
            headers["x-codex-window-id"],
            "thread-test-0001:7",
        )

    async def test_pre_call_deployment_hook_does_not_add_responses_client_metadata_to_chat_bridge(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "hi",
            "use_chat_completions_api": True,
            "client_metadata": {"thread_id": "thread"},
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type="aresponses")

        if modified is not None:
            self.assertNotIn("extra_body", modified)

    async def test_a_bridged_request_drops_the_responses_passthrough_container(self) -> None:
        """A container added for the Responses wire may not ride onto Chat.

        ``_with_responses_native_extra_body`` copies ``client_metadata`` into
        ``extra_body`` because that is the only container LiteLLM forwards to a
        Responses endpoint.  A preemptive Chat/Anthropic bridge then flips the
        same request to a wire that validates its payload, and LiteLLM puts
        that container into the provider body unchanged.  Observed live on an
        Anthropic route: the entry was rejected HTTP 400 ``extra_body: extra
        inputs are not permitted``, and because the bridge had already produced
        a terminal event the reader was shown "the router could not classify
        the stop" for a defect this proxy had built itself.
        """
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        responses_request = {
            "call_type": "aresponses",
            "model": "claude-opus-5-5",
            "input": [{"role": "user", "content": "hi"}],
            "client_metadata": {"thread_id": "thread-test-bridge"},
            "stream": True,
        }

        # Pass one: the native Responses request, where the passthrough is the
        # only way the route can see the client's own metadata.
        first = await hook.async_pre_call_deployment_hook(
            responses_request, call_type="aresponses"
        )
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(
            first["extra_body"]["client_metadata"]["thread_id"],
            "thread-test-bridge",
        )

        # Pass two: the same request after a preemptive bridge flipped its wire.
        bridge = dict(first)
        bridge["use_chat_completions_api"] = True
        bridge["litellm_metadata"] = {
            "responses_chat_bridge": True,
            "responses_chat_bridge_preemptive": True,
        }
        second = await hook.async_pre_call_deployment_hook(
            bridge, call_type="aresponses"
        )
        final = second or bridge
        self.assertTrue(final.get("use_chat_completions_api"))
        self.assertNotIn(
            "extra_body",
            final,
            "a Responses passthrough container reached the Chat wire",
        )
        # The client's own metadata is still on the request; only the
        # Responses-only container is gone.
        self.assertEqual(
            final["client_metadata"]["thread_id"], "thread-test-bridge"
        )

    async def test_a_bridge_keeps_a_provider_container_it_did_not_add(self) -> None:
        """Only this proxy's own passthrough keys are stripped from the bridge.

        A bridged request can also carry ``tools`` inside ``extra_body``
        (``_sync_bridge_extra_body_tools``) or another provider's namespace.
        Dropping the whole container would send a Chat request with no tools, so
        the rule is the key list, not the container.
        """
        hooks, _ = load_hook_module()
        passthrough = {
            "call_type": "aresponses",
            "model": "claude-opus-5-5",
            "input": [{"role": "user", "content": "hi"}],
            "use_chat_completions_api": True,
            "extra_body": {
                "client_metadata": {"thread_id": "thread-test-bridge"},
                "tools": [{"type": "function", "name": "keep"}],
            },
        }

        stripped = hooks._responses_request_module._with_responses_native_extra_body(
            passthrough
        )
        self.assertIsNotNone(stripped)
        assert stripped is not None
        self.assertEqual(
            stripped["extra_body"],
            {"tools": [{"type": "function", "name": "keep"}]},
        )

        # A request with nothing of ours in the container is left alone, so the
        # hook's ``None`` contract still means "changed nothing".
        self.assertIsNone(
            hooks._responses_request_module._with_responses_native_extra_body(
                {
                    "call_type": "aresponses",
                    "model": "claude-opus-5-5",
                    "input": "hi",
                    "use_chat_completions_api": True,
                    "extra_body": {"tools": []},
                }
            )
        )

    async def test_pre_call_deployment_hook_preserves_codex_compaction_history_byte_for_byte(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        previous_compaction = {
            "type": "compaction",
            "id": "compaction_previous",
            "encrypted_content": "opaque-encrypted-compaction",
        }
        encrypted_agent_message = {
            "type": "agent_message",
            "id": "agent_previous",
            "content": [{"type": "output_text", "text": "results consumed"}],
            "encrypted_content": "opaque-encrypted-agent-message",
        }
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "client_metadata": {
                "thread_id": "thread-preflight-compaction",
                "x-codex-turn-metadata": '{"request_kind":"compaction"}',
            },
            "input": [
                {
                    "type": "message",
                    "id": "msg_keep",
                    "role": "developer",
                    "content": "d" * 40_000,
                },
                {
                    "type": "custom_tool_call_output",
                    "id": "out_keep",
                    "call_id": "call_keep",
                    "output": "x" * 600_000,
                },
                previous_compaction,
                encrypted_agent_message,
                {"type": "compaction_trigger", "id": "trigger_keep"},
            ],
        }

        modified = await hook.async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["input"], original["input"])
        self.assertEqual(
            modified["input"][2]["encrypted_content"],
            "opaque-encrypted-compaction",
        )
        self.assertEqual(
            modified["input"][3]["encrypted_content"],
            "opaque-encrypted-agent-message",
        )
        self.assertEqual(modified["input"][1]["output"], "x" * 600_000)

    async def test_pre_call_preserves_realistic_structured_compaction_request_shape(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        image_url = "data:image/png;base64," + "A" * 180_000
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "stream": True,
            "client_metadata": {
                "session_id": "thread-structured-compaction",
                "thread_id": "thread-structured-compaction",
                "x-codex-turn-metadata": '{"request_kind":"compaction"}',
            },
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [
                        {
                            "type": "namespace",
                            "name": "functions",
                            "tools": [{"type": "function", "name": "exec"}],
                        }
                    ],
                },
                {
                    "type": "message",
                    "id": "msg_image",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Inspect this image."},
                        {"type": "input_image", "image_url": image_url, "detail": "high"},
                    ],
                },
                {
                    "type": "custom_tool_call",
                    "id": "call_item",
                    "call_id": "call_structured",
                    "name": "exec",
                    "input": '{"cmd":"inspect"}',
                    "status": "completed",
                },
                {
                    "type": "custom_tool_call_output",
                    "id": "output_item",
                    "call_id": "call_structured",
                    "output": [
                        {"type": "input_text", "text": "x" * 1_100_000},
                        {"type": "input_image", "image_url": image_url, "detail": "high"},
                    ],
                },
                {
                    "type": "reasoning",
                    "id": "reasoning_signed",
                    "summary": [],
                    "encrypted_content": "opaque-encrypted-reasoning",
                },
                {
                    "type": "compaction",
                    "id": "compaction_previous",
                    "encrypted_content": "opaque-encrypted-compaction",
                },
                {"type": "compaction_trigger"},
            ],
            "tools": [],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
        }
        original_input_json = json.dumps(
            original["input"],
            ensure_ascii=False,
            separators=(",", ":"),
        )

        modified = await hook.async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            json.dumps(
                modified["input"],
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            original_input_json,
        )
        self.assertEqual(modified["tools"], [])
        self.assertEqual(modified["tool_choice"], "auto")
        self.assertFalse(modified["parallel_tool_calls"])
        self.assertEqual(
            modified["input"][4]["encrypted_content"],
            "opaque-encrypted-reasoning",
        )
        self.assertEqual(
            modified["input"][5]["encrypted_content"],
            "opaque-encrypted-compaction",
        )
        self.assertEqual(modified["input"][1]["content"][1]["image_url"], image_url)
        self.assertEqual(modified["input"][3]["output"][1]["image_url"], image_url)

    async def test_pre_call_deployment_hook_keeps_ordinary_codex_turn_byte_for_byte(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "client_metadata": {
                "thread_id": "thread-test-0002",
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            "input": [
                {"type": "message", "role": "user", "content": "continue"},
                {
                    "type": "function_call_output",
                    "call_id": "call_a",
                    "output": "a" * 600_000,
                },
                {
                    "type": "agent_message",
                    "id": "agent_previous",
                    "encrypted_content": "opaque-encrypted-agent-message",
                },
            ],
        }

        modified = await hook.async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["input"], original["input"])

    async def test_pre_call_deployment_hook_restores_plaintext_agent_message_content(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        encrypted_value = "gAAAAABvalidopaqueagentmessage"
        plaintext_value = "补充一项对抗边界：同一轮并行工具调用不能提前放行。"
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": [
                {
                    "type": "agent_message",
                    "id": "agent_encrypted",
                    "content": [
                        {"type": "input_text", "text": "Sender: /root/audit"},
                        {
                            "type": "encrypted_content",
                            "encrypted_content": encrypted_value,
                        },
                    ],
                },
                {
                    "type": "agent_message",
                    "id": "agent_plaintext",
                    "content": [
                        {"type": "input_text", "text": "Sender: /root/audit"},
                        {
                            "type": "encrypted_content",
                            "encrypted_content": plaintext_value,
                        },
                    ],
                },
            ],
        }

        modified = await hook.async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            modified["input"][0]["content"][1],
            original["input"][0]["content"][1],
        )
        self.assertEqual(
            modified["input"][1]["content"][1],
            {"type": "input_text", "text": plaintext_value},
        )
        self.assertEqual(
            original["input"][1]["content"][1],
            {
                "type": "encrypted_content",
                "encrypted_content": plaintext_value,
            },
        )

    async def test_pre_call_deployment_hook_bridges_agent_message_for_non_openai_route(
        self,
    ) -> None:
        """A non-OpenAI route receives the portable hand-off message.

        The ``agent_message`` item is OpenAI Beta-specific.  hanbao answers it
        with ``request field input must be a string`` although the same route
        accepts ordinary message lists, so the pre-call hook sends the visible
        envelope and its plaintext task as a user message before dispatch.
        """

        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        plaintext_value = "Run a shell command to compute the digest."
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": [
                {
                    "type": "agent_message",
                    "id": "agent_plaintext",
                    "author": "/root",
                    "recipient": "/root/child",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "Message Type: NEW_TASK\nTask name: "
                            "/root/child\nSender: /root\nPayload:\n",
                        },
                        {
                            "type": "encrypted_content",
                            "encrypted_content": plaintext_value,
                        },
                    ],
                },
                {
                    "type": "agent_message",
                    "id": "agent_ciphertext",
                    "content": [
                        {
                            "type": "encrypted_content",
                            "encrypted_content": "gAAAAABopaque",
                        }
                    ],
                },
                {"type": "message", "role": "user", "content": "hello"},
            ],
            "litellm_params": {"api_base": "https://hanbao.party/v1"},
            "model_info": {"provider": "hanbao"},
        }

        modified = await hook.async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertNotIn("agent_message", json.dumps(modified["input"]))
        converted = modified["input"][0]
        self.assertEqual(converted["type"], "message")
        self.assertEqual(converted["role"], "user")
        self.assertEqual(converted["id"], "agent_plaintext")
        self.assertIn("Task name: /root/child", json.dumps(converted))
        self.assertIn(plaintext_value, json.dumps(converted))
        self.assertNotIn("gAAAAABopaque", json.dumps(modified))
        self.assertEqual(len(modified["input"]), 2)
        stats = modified["litellm_metadata"][
            hooks._AGENT_MESSAGE_ITEMS_BRIDGED_METADATA_KEY
        ]
        self.assertEqual(stats["converted"], 1)
        self.assertEqual(stats["dropped_empty"], 1)
        # The caller's history is not rewritten; only the outbound body is.
        self.assertEqual(original["input"][0]["type"], "agent_message")

    async def test_pre_call_deployment_hook_keeps_agent_message_for_openai_route(
        self,
    ) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        original = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": [
                {
                    "type": "agent_message",
                    "id": "agent_openai",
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
            ],
            "litellm_params": {"api_base": "https://api.openai.com/v1"},
            "model_info": {"provider": "openai"},
        }

        modified = await hook.async_pre_call_deployment_hook(
            original,
            call_type="aresponses",
        )

        body = modified if modified is not None else original
        self.assertEqual(body["input"][0]["type"], "agent_message")
        metadata = (
            body.get("litellm_metadata")
            or body.get("metadata")
            or {}
        )
        self.assertNotIn(
            hooks._AGENT_MESSAGE_ITEMS_BRIDGED_METADATA_KEY,
            metadata,
        )

    async def test_pre_call_deployment_hook_ignores_other_api_bases(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {"api_base": "https://example.com/v1"}

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        # An unrelated host keeps its request untouched apart from the one
        # User-Agent guarantee: nothing of ours identifies the router upstream.
        self.assertEqual(
            {"api_base": "https://example.com/v1", "extra_headers": {"User-Agent": hooks._FALLBACK_BROWSER_USER_AGENT}},
            modified,
        )

    async def test_pre_call_deployment_hook_uses_browser_header_retry_marker(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()
        original = {
            "api_base": "https://api.image.example/v1",
            "litellm_metadata": {
                hooks._BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY: True,
            },
            "extra_headers": {"User-Agent": "codex-local/1.2.3"},
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertIn("Mozilla/5.0", modified["extra_headers"]["User-Agent"])
        self.assertEqual(
            modified["extra_headers"]["Accept"],
            "application/json, text/plain, */*",
        )
        self.assertEqual(modified["extra_headers"]["Accept-Language"], "en-US,en;q=0.9")

    async def test_responses_api_does_not_prefer_browser_compatible_deployments(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        hook = hooks.YoungRouterHook()

        def aresponses():
            pass

        deployments = [
            {
                "litellm_params": {"api_base": "https://api.primary.example/v1"},
                "model_info": {"id": "primary_provider", "supports_responses_image_generation_tool": False},
            },
            {
                "litellm_params": {"api_base": "https://headers.example/v1"},
                "model_info": {"id": "compat_provider-normal", "supports_responses_image_generation_tool": False},
            },
            {
                "litellm_params": {"api_base": "https://api.backup.example/v1"},
                "model_info": {"id": "backup_provider", "supports_responses_image_generation_tool": True},
            },
        ]

        filtered = await hook.async_filter_deployments(
            "runtime-model-alias",
            deployments,
            messages=None,
            request_kwargs={"original_generic_function": aresponses},
        )

        self.assertEqual(filtered, deployments)

    async def test_generic_response_wrapper_marks_balance_error_without_403_for_failover(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module

        class UpstreamBalanceError(Exception):
            status_code = 400

        error = UpstreamBalanceError('{"code":"INSUFFICIENT_BALANCE"}')

        async def original_generic_function(**kwargs):
            raise error

        request_kwargs = {"original_generic_function": original_generic_function}
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)

        with self.assertRaises(UpstreamBalanceError):
            await request_kwargs["original_generic_function"](
                model="default-chat",
                litellm_metadata={"model_info": {"id": "empty-account"}},
            )

        self.assertEqual(error.failed_deployment_id, "empty-account")
        self.assertEqual(error.num_retries, 0)

    async def test_generic_response_wrapper_marks_temporary_500_for_failover(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module

        class UpstreamServerError(Exception):
            status_code = 500

        error = UpstreamServerError("temporary upstream outage")

        async def original_generic_function(**kwargs):
            raise error

        request_kwargs = {"original_generic_function": original_generic_function}
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)

        with self.assertRaises(UpstreamServerError):
            await request_kwargs["original_generic_function"](
                model="default-chat",
                model_info={"id": "temporary-failure"},
            )

        self.assertEqual(error.failed_deployment_id, "temporary-failure")
        self.assertEqual(request_kwargs["_excluded_deployment_ids"], ["temporary-failure"])
        self.assertEqual(error.num_retries, 0)

    async def test_generic_response_wrapper_advances_capacity_error_when_default_budget_is_zero(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module

        class UpstreamCapacityError(Exception):
            pass

        error = UpstreamCapacityError(
            "Selected model is at capacity. Please try a different model."
        )

        async def original_generic_function(**kwargs):
            raise error

        request_kwargs = {"original_generic_function": original_generic_function}
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)

        with self.assertRaises(UpstreamCapacityError):
            await request_kwargs["original_generic_function"](
                model="default-chat",
                model_info={"id": "capacity-full-deployment"},
        )

        self.assertEqual(error.failed_deployment_id, "capacity-full-deployment")
        self.assertEqual(
            request_kwargs["_excluded_deployment_ids"],
            ["capacity-full-deployment"],
        )
        self.assertEqual(error.excluded_deployment_ids, ["capacity-full-deployment"])
        self.assertFalse(hooks._should_retry_same_deployment_before_fallback(error))
        self.assertEqual(error.num_retries, 0)

    async def test_generic_response_wrapper_retries_responses_404_via_chat_bridge(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        calls = []

        class ResponsesNotFound(Exception):
            status_code = 404

        error = ResponsesNotFound('OpenAIException - {"detail":"Not Found"}')

        async def original_generic_function(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise error
            return {"output_text": "ok"}

        request_kwargs = {
            "original_generic_function": original_generic_function,
            "call_type": "aresponses",
            "model": "balanced-chat",
            "input": "hi",
        }
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)

        response = await request_kwargs["original_generic_function"](
            call_type="aresponses",
            model="balanced-chat",
            input="hi",
            model_info={"id": "chat-only-route"},
            litellm_metadata={"model_group": "balanced-chat"},
        )

        self.assertEqual(response, {"output_text": "ok"})
        self.assertEqual(len(calls), 2)
        self.assertNotIn("use_chat_completions_api", calls[0])
        self.assertTrue(calls[1]["use_chat_completions_api"])
        self.assertTrue(
            calls[1]["litellm_metadata"][hooks._RESPONSES_CHAT_BRIDGE_METADATA_KEY]
        )
        self.assertEqual(calls[1]["model_info"], {"id": "chat-only-route"})
        self.assertFalse(hasattr(error, "failed_deployment_id"))

    def test_replayed_reasoning_placeholders_are_removed_without_rewriting_user_text(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": "Keep literal [reasoning unavailable] in this request.",
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{
                        "type": "output_text",
                        "text": (
                            "[reasoning unavailable]The session is still "
                            "running.</thinking>"
                        ),
                    }],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{
                        "type": "output_text",
                        "text": (
                            "<analysis>scratch work</analysis>\n\n"
                            "<summary>Visible summary.</summary>"
                        ),
                    }],
                },
                {
                    "type": "reasoning",
                    "id": "rs_replayed",
                    "summary": [{
                        "type": "summary_text",
                        "text": (
                            "[reasoning unavailable]"
                            "[reasoning unavailable]Real thought.</thinking>"
                        ),
                    }],
                    "content": [{
                        "type": "reasoning_text",
                        "text": "[reasoning unavailable]Raw thought.",
                    }],
                },
                {
                    "type": "reasoning",
                    "id": "rs_only_placeholder",
                    "summary": [{
                        "type": "summary_text",
                        "text": "[reasoning unavailable]",
                    }],
                    "content": [{
                        "type": "reasoning_text",
                        "text": "[reasoning unavailable][reasoning unavailable]",
                    }],
                },
            ]
        }

        modified = hooks._with_replayed_reasoning_placeholders_removed(request)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(
            modified["input"][0]["content"],
            "Keep literal [reasoning unavailable] in this request.",
        )
        self.assertEqual(
            modified["input"][1]["content"][0]["text"],
            "The session is still running.",
        )
        self.assertEqual(
            modified["input"][2]["content"][0]["text"],
            "Visible summary.",
        )
        self.assertEqual(
            modified["input"][3]["summary"][0]["text"],
            "Real thought.",
        )
        self.assertEqual(
            modified["input"][3]["content"][0]["text"],
            "Raw thought.",
        )
        self.assertEqual(modified["input"][4]["summary"][0]["text"], "")
        self.assertEqual(modified["input"][4]["content"][0]["text"], "")
        # The client's local replay is untouched; only the outbound copy is cleaned.
        self.assertIn("[reasoning unavailable]", request["input"][1]["content"][0]["text"])

    def test_an_unsigned_reasoning_item_counts_by_identity(self) -> None:
        """Its summary text is billed as a message and sent by nobody.

        Codex replays prior thinking as an opaque id: the client never sends the
        summary words back, and the upstream that wrote them is the only party
        that can read them.  Counting them as chat content made LiteLLM charge
        1,004,863 tokens for a 400k prompt and refuse a turn the route could
        serve.
        """

        hooks, _ = load_hook_module()
        items = [
            {
                "type": "reasoning",
                "id": "rs_1",
                "summary": [{"type": "summary_text", "text": "x" * 40_000}],
                "content": None,
                "encrypted_content": None,
            }
        ]

        counted = hooks._without_replayed_reasoning_summary_text(items)

        self.assertEqual(counted[0]["id"], "rs_1")
        self.assertNotIn("summary", counted[0])
        # The request itself is untouched; only the value counted is stripped.
        self.assertEqual(items[0]["summary"][0]["text"], "x" * 40_000)

    def test_a_reasoning_item_with_visible_content_keeps_it(self) -> None:
        """Only summary-only thinking is free; text a client can send is not."""

        hooks, _ = load_hook_module()
        item = {
            "type": "reasoning",
            "id": "rs_3",
            "summary": [{"type": "summary_text", "text": "summary"}],
            "content": [{"type": "reasoning_text", "text": "visible"}],
        }

        counted = hooks._without_replayed_reasoning_summary_text([item])

        self.assertIs(counted[0], item)

    def test_a_signed_reasoning_item_keeps_its_bytes_but_not_its_prose(self) -> None:
        """The signature is the reasoning; the summary is only a rendering of it.

        A replayed item carrying ``encrypted_content`` also carries the summary
        text of the thinking it encodes.  The counter prices that prose as chat
        content, which no upstream ever receives as such, so a signed item was
        charged for text that is merely a human rendering of bytes it already
        has.  That is how a thread the client measured at 647k reached
        1,002,856 against a 1,000,000 window with only 0.3% of the overage
        real.  The signature itself is kept: it is what gets replayed.
        """

        hooks, _ = load_hook_module()
        item = {
            "type": "reasoning",
            "id": "rs_2",
            "summary": [{"type": "summary_text", "text": "kept"}],
            "encrypted_content": "gAAAAAB-signed-prefix",
        }

        counted = hooks._without_replayed_reasoning_summary_text([item])

        self.assertIn("encrypted_content", counted[0])
        self.assertNotIn("summary", counted[0])
        # The request itself is untouched.
        self.assertIn("summary", item)

    def test_every_other_input_item_is_counted_unchanged(self) -> None:
        hooks, _ = load_hook_module()
        items = [
            {"type": "message", "role": "user", "content": "hello"},
            {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "y" * 100,
            },
        ]

        counted = hooks._without_replayed_reasoning_summary_text(items)

        self.assertEqual(counted, items)
        self.assertIs(counted[0], items[0])

    def test_a_string_input_is_not_reinterpreted(self) -> None:
        hooks, _ = load_hook_module()

        self.assertEqual(
            hooks._without_replayed_reasoning_summary_text("hello"), "hello"
        )


class HookInternalRequestKeyTests(HookTestCase):
    """Routing bookkeeping must never reach a provider's payload validator.

    ``_young_router_upstream_url_surface`` and friends ride on a request so a
    retry can tell which deployment was already tried.  LiteLLM forwards
    request kwargs to a provider largely as-is, and the Anthropic adapter
    rejects unknown fields, so one of these keys in the payload fails the call
    outright: "_young_router_upstream_url_surface: extra inputs are not
    permitted".  That is the fallback path -- the one already recovering from a
    failure -- so it turned a recoverable miss into a 400.
    """

    def test_every_internal_key_is_stripped(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "model": "claude-opus-5-5",
            "input": [{"role": "user", "content": "hi"}],
            "_young_router_upstream_url_surface": "openai_chat",
            "_young_router_attempted_upstream_url_surfaces": ["openai_chat"],
            "_young_router_surface_target_deployment_id": "b6015391",
            "_target_order": 1.2,
            "_excluded_deployment_ids": ["b6015391"],
            "litellm_params": {"model": "anthropic/claude-opus-5-5"},
        }

        stripped = hooks._without_internal_request_keys(request)

        self.assertEqual(sorted(stripped), ["input", "model"])
        # The request the rest of the pipeline still holds is untouched.
        self.assertIn("_target_order", request)

    def test_the_routing_container_is_stripped_but_api_base_survives(self) -> None:
        """``litellm_params`` is a routing container, not a provider parameter.

        This proxy builds it to carry ``api_base``/``model`` while choosing a
        route, and copies whatever the provider needs onto the request itself.
        Leaving it on the payload failed every fallback to an Anthropic route
        with "litellm_params: extra inputs are not permitted" even after the
        surface keys were removed.
        """

        hooks, _ = load_hook_module()
        request = {
            "model": "claude-opus-5-5",
            "input": "hi",
            "api_base": "https://api.sisct2.xyz",
            "litellm_params": {"api_base": "https://api.sisct2.xyz"},
        }

        stripped = hooks._without_internal_request_keys(request)

        self.assertEqual(sorted(stripped), ["api_base", "input", "model"])

    def test_a_request_without_internal_keys_is_left_alone(self) -> None:
        hooks, _ = load_hook_module()

        self.assertIsNone(hooks._without_internal_request_keys({"model": "x"}))

    def test_a_client_field_that_merely_starts_with_an_underscore_survives(self) -> None:
        hooks, _ = load_hook_module()
        request = {"model": "x", "_custom_client_field": "keep"}

        self.assertIsNone(hooks._without_internal_request_keys(request))
