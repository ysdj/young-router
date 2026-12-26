from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from hook_test_utils import *

from young_router import runtime_store


class HookPatchTests(HookTestCase):
    def test_cooled_sole_deployment_remains_same_model_with_configured_fallback(self) -> None:
        hooks, _ = load_hook_module()
        deployment = {
            "litellm_params": {"model": "openai/failed-model"},
            "model_info": {"id": "failed-route"},
        }

        class Router:
            fallbacks = [{"default-chat": ["backup-chat"]}]

            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

        hooks._DEPLOYMENT_COOLDOWNS["id:failed-route"] = {
            "failures": 2,
            "cooldown_until": time.time() + 60,
        }

        self.assertIs(
            hooks._request_local_cooling_only_candidate_deployment(
                Router(),
                "default-chat",
                {},
                target_order=None,
            ),
            deployment,
        )
        self.assertIs(
            hooks._request_local_cooling_only_candidate_deployment(
                Router(),
                "default-chat",
                {"disable_fallbacks": True},
                target_order=None,
            ),
            deployment,
        )

    def test_a_group_whose_every_route_is_cooling_keeps_serving_a_fresh_request(self) -> None:
        """A configured group must never answer "no deployments available".

        Two routes in one model group (production shape: the same public model
        on two providers at different orders) each reach the cooldown threshold
        for unrelated upstream failures.  The pool is then empty at the moment
        a fresh request arrives, so LiteLLM reports no healthy deployments for
        a group that is configured and healthy enough to route.  The route
        whose cooldown ends first has waited longest and is handed back, so the
        request is attempted instead of being refused before it starts.
        """

        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        soon = {
            "litellm_params": {"order": 0, "model": "openai/x", "api_base": "https://a.example.test/v1"},
            "model_info": {"id": "route-soon", "provider": "provider-a"},
        }
        later = {
            "litellm_params": {"order": 0.11, "model": "openai/x", "api_base": "https://b.example.test/v1"},
            "model_info": {"id": "route-later", "provider": "provider-b"},
        }
        deployments = [soon, later]

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments

        for deployment in deployments:
            error = RuntimeError("temporary upstream failure")
            error.status_code = 503
            hooks._mark_exception_for_deployment_failover(
                error,
                {
                    "model": "public-model",
                    "litellm_params": deployment["litellm_params"],
                    "model_info": deployment["model_info"],
                },
            )
        # The second route was cooled later, so its cooldown ends later too.
        cooldown_keys = hooks._deployment_cooldown_keys_from_deployment(later)
        with hooks._DEPLOYMENT_COOLDOWN_LOCK:
            for cooldown_key in cooldown_keys:
                state = hooks._DEPLOYMENT_COOLDOWNS.get(cooldown_key)
                if isinstance(state, dict):
                    state["cooldown_until"] = float(state.get("cooldown_until") or 0.0) + 60

        available, cooled, cooldown_filtered = hooks._with_active_deployment_cooldowns(
            deployments,
            request_kwargs={},
        )
        self.assertEqual([], available)
        self.assertTrue(cooldown_filtered)
        self.assertEqual(2, len(cooled))

        selected = hooks._request_local_cooling_only_candidate_deployment(
            Router(),
            "public-model",
            {},
            target_order=None,
        )

        self.assertIsNotNone(selected)
        self.assertEqual("route-soon", selected["model_info"]["id"])

    def test_a_single_route_group_still_keeps_its_only_route_while_cooling(self) -> None:
        """The one-route case is the same promise, stated for the smallest pool."""

        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        deployment = {
            "litellm_params": {"order": 0, "model": "openai/only"},
            "model_info": {"id": "only-route", "provider": "provider-a"},
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

        error = RuntimeError("temporary upstream failure")
        error.status_code = 503
        hooks._mark_exception_for_deployment_failover(
            error,
            {
                "model": "public-model",
                "litellm_params": deployment["litellm_params"],
                "model_info": deployment["model_info"],
            },
        )

        self.assertIs(
            hooks._request_local_cooling_only_candidate_deployment(
                Router(),
                "public-model",
                {},
                target_order=None,
            ),
            deployment,
        )

    async def test_public_model_fallback_is_suppressed_to_preserve_model_identity(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_utils_module = types.ModuleType("litellm.router_utils")
        fallback_handlers_module = types.ModuleType(
            "litellm.router_utils.fallback_event_handlers"
        )

        async def run_async_fallback(*args, **kwargs):
            raise AssertionError("cross-model fallback must not be attempted")

        fallback_handlers_module.run_async_fallback = run_async_fallback
        seen = {}

        class Router:
            fallbacks = [{"default-chat": ["backup-chat"]}]

            async def async_function_with_fallbacks_common_utils(
                self,
                e,
                disable_fallbacks,
                fallbacks,
                context_window_fallbacks,
                content_policy_fallbacks,
                model_group,
                args,
                kwargs,
                include_fallback_errors=False,
            ):
                seen.update(
                    {
                        "fallbacks": fallbacks,
                        "context_window_fallbacks": context_window_fallbacks,
                        "content_policy_fallbacks": content_policy_fallbacks,
                    }
                )
                raise e

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        sys.modules["litellm.router_utils"] = router_utils_module
        sys.modules["litellm.router_utils.fallback_event_handlers"] = fallback_handlers_module
        hooks._install_order_peer_failover_patch()

        error = RuntimeError("synthetic model route failure")
        with self.assertRaises(RuntimeError) as raised:
            await Router().async_function_with_fallbacks_common_utils(
                error,
                False,
                Router.fallbacks,
                [{"default-chat": ["larger-context"]}],
                [{"default-chat": ["policy-backup"]}],
                "default-chat",
                (),
                {"model": "default-chat"},
            )
        self.assertIs(raised.exception, error)

        self.assertEqual(seen, {
            "fallbacks": [],
            "context_window_fallbacks": [],
            "content_policy_fallbacks": [],
        })

    def test_custom_response_headers_omit_values_starlette_cannot_encode(self) -> None:
        hooks, _ = load_hook_module()
        module_name = "litellm.proxy.common_request_processing"
        common_request_processing = types.ModuleType(module_name)

        class ProxyBaseLLMRequestProcessing:
            @staticmethod
            def get_custom_headers(**_kwargs):
                return {
                    "x-litellm-call-id": "synthetic-call",
                    "x-litellm-model-name": "synthetic-route-次",
                    "x-latin1-value": "caf\u00e9",
                }

        common_request_processing.ProxyBaseLLMRequestProcessing = (
            ProxyBaseLLMRequestProcessing
        )
        sys.modules[module_name] = common_request_processing
        self.addCleanup(sys.modules.pop, module_name, None)

        hooks._install_latin1_response_headers_patch()
        hooks._install_latin1_response_headers_patch()

        headers = ProxyBaseLLMRequestProcessing.get_custom_headers()

        self.assertEqual(
            headers,
            {
                "x-litellm-call-id": "synthetic-call",
                "x-latin1-value": "caf\u00e9",
            },
        )

    async def test_selected_deployment_marker_stream_is_a_real_async_iterator(self) -> None:
        from collections.abc import AsyncIterator

        hooks, _ = load_hook_module()

        async def source():
            yield "first"
            yield "second"

        wrapped = hooks._routing_module._SelectedDeploymentMarkerStream(
            source(),
            {"id": "route-a"},
        )

        self.assertIsInstance(wrapped, AsyncIterator)
        self.assertEqual([chunk async for chunk in wrapped], ["first", "second"])

    def test_selected_marker_does_not_wrap_local_terminal_streams(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "model": "default-chat",
            "call_type": "aresponses",
            "input": "hello",
            "stream": True,
        }
        error = RuntimeError("invalid request")
        error.status_code = 400
        failed = hooks._failed_responses_stream_response(request, error)
        recovery = hooks._route_recovery_stream_response(request, error)
        marker = {"model_info": {"id": "route-a"}}

        self.assertIs(
            hooks._wrap_response_with_selected_deployment_marker(failed, marker),
            failed,
        )
        self.assertIs(
            hooks._wrap_response_with_selected_deployment_marker(
                recovery,
                marker,
            ),
            recovery,
        )

    def test_restamping_a_streamed_event_keeps_its_json_frame(self) -> None:
        """A copied Responses event must stay the JSON frame the client reads.

        LiteLLM 1.106.0 stamps the requested model onto a dict chunk by
        rebuilding it (``{**chunk, "model": ...}``), which drops the event's
        own ``__str__``.  ``async_data_generator`` writes a delivered chunk as
        ``data: {chunk}``, so a flattened event reaches the client as a Python
        repr: no parseable SSE frame, and Codex reports the stream as closed
        before ``response.completed``.  The copy keeps the class, and a plain
        dict chunk still gets the plain stamp.
        """

        hooks, proxy_server = load_hook_module()

        def restamp_as_litellm_106(
            *,
            chunk,
            requested_model_from_client,
            request_data,
            model_mismatch_logged,
            **_kwargs,
        ):
            if not isinstance(chunk, dict):
                return chunk, model_mismatch_logged
            if chunk.get("model") == requested_model_from_client:
                return chunk, model_mismatch_logged
            return {**chunk, "model": requested_model_from_client}, model_mismatch_logged

        proxy_server._restamp_streaming_chunk_model = restamp_as_litellm_106
        hooks._install_stream_chunk_restamp_patch()
        installed = proxy_server._restamp_streaming_chunk_model

        event = hooks._JSONStreamEvent(
            {
                "type": "response.completed",
                "response": {"id": "resp-1", "status": "completed"},
            }
        )
        stamped, _logged = installed(
            chunk=event,
            requested_model_from_client="public-model",
            request_data={},
            model_mismatch_logged=False,
        )

        self.assertIsInstance(stamped, hooks._JSONStreamEvent)
        self.assertEqual(json.loads(str(stamped))["model"], "public-model")
        self.assertEqual(json.loads(str(stamped))["type"], "response.completed")

        plain = {"type": "response.output_item.added", "item": {"type": "message"}}
        plain_stamped, _ = installed(
            chunk=plain,
            requested_model_from_client="public-model",
            request_data={},
            model_mismatch_logged=False,
        )
        self.assertIs(type(plain_stamped), dict)
        self.assertEqual(plain_stamped["model"], "public-model")

    def test_stream_chunk_builder_reads_a_dict_function_call(self) -> None:
        """A relay's legacy ``function_call`` is a dict, not a typed object.

        LiteLLM's builder reads ``function_call.name`` and raises inside the
        logging pass after the answer started; the wrapper turns that into a
        500 and the turn is cut at whatever token the logger reached.
        """

        hooks, _ = load_hook_module()
        from litellm.litellm_core_utils import streaming_chunk_builder_utils

        chunks = [
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "function_call": {"name": "lookup", "arguments": '{"q":'},
                        },
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"function_call": {"arguments": '"x"}'}},
                        "finish_reason": "function_call",
                    }
                ],
            },
        ]

        hooks._install_stream_chunk_builder_dict_function_call_patch()
        processor = streaming_chunk_builder_utils.ChunkProcessor(
            chunks,
            [{"role": "user", "content": "hi"}],
        )
        function_call = processor.get_combined_function_call_content(chunks)

        self.assertEqual(function_call.name, "lookup")
        self.assertEqual(function_call.arguments, '{"q":"x"}')

    def test_anthropic_unversioned_messages_endpoint_skips_only_the_duplicate_suffix(self) -> None:
        hooks, _ = load_hook_module()
        litellm_module = sys.modules["litellm"]
        litellm_main = types.ModuleType("litellm.main")
        calls = []

        def get_secret_bool(name, *_args, **_kwargs):
            return False

        def complete(ctx):
            calls.append((ctx.api_base, litellm_main.get_secret_bool("LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX")))
            return ctx.api_base

        litellm_main.get_secret_bool = get_secret_bool
        litellm_main._complete_anthropic = complete
        litellm_module.main = litellm_main
        sys.modules["litellm.main"] = litellm_main

        hooks._install_anthropic_unversioned_endpoint_patch()

        litellm_main._complete_anthropic(
            types.SimpleNamespace(api_base="https://api.example.test/messages")
        )
        litellm_main._complete_anthropic(
            types.SimpleNamespace(api_base="https://api.example.test/v1/messages")
        )
        self.assertEqual(
            calls,
            [
                ("https://api.example.test/messages", True),
                ("https://api.example.test/v1/messages", False),
            ],
        )

    def test_selected_deployment_marker_applies_each_protocol_adapter(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["litellm_params"] = dict(deployment["litellm_params"])

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        deployment = {
            "litellm_params": {"model": "openai/vendor/model", "order": 1},
            "model_info": {
                "id": "three-protocol-route",
                "upstream_url_surface": "openai/responses",
            },
        }

        expected = {
            "openai/responses": ("openai/vendor/model", "openai", False),
            "anthropic": ("anthropic/vendor/model", "anthropic", True),
            "openai/chat": ("openai/vendor/model", "openai", True),
        }
        for surface, (model, provider, uses_chat) in expected.items():
            deployment["model_info"]["upstream_url_surface"] = surface
            kwargs = {
                "model": "default-chat",
            }
            Router()._update_kwargs_with_deployment(deployment, kwargs)
            self.assertEqual(kwargs["model"], model)
            self.assertEqual(kwargs["litellm_params"]["model"], model)
            self.assertEqual(kwargs["custom_llm_provider"], provider)
            self.assertEqual(kwargs.get("use_chat_completions_api") is True, uses_chat)

    def test_selected_deployment_records_the_wire_it_dispatched_on(self) -> None:
        """The selection trace names the wire, not the route's backup protocol.

        ``upstream_url_surface`` on a ``fallback`` route is the protocol it may
        switch to; a route answering /v1/responses natively keeps declaring
        ``openai/chat``.  Recording the declaration as the wire is what made the
        trace claim a live Responses request had gone out as a chat call, and
        made that step split from the route's own success record.
        """

        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["litellm_params"] = dict(deployment["litellm_params"])

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        deployment = {
            "litellm_params": {"model": "openai/vendor/model", "order": 1},
            "model_info": {
                "id": "fallback-route",
                "upstream_url_surface": "openai/chat",
                "upstream_protocol_mode": "fallback",
            },
        }
        kwargs = {"model": "public-chat", "input": "hello", "stream": True}

        with self.assertLogs("young_router.route_trace", level="WARNING") as captured:
            Router()._update_kwargs_with_deployment(deployment, kwargs)

        record = json.loads(captured.output[0].split("litellm_route_trace ", 1)[1])
        self.assertEqual("selected_deployment", record["event"])
        self.assertEqual("openai/responses", record["deployment"]["surface"])
        self.assertEqual("openai/chat", record["deployment"]["upstream_url_surface"])
        self.assertEqual("fallback", record["deployment"]["upstream_protocol_mode"])

    def test_images_surface_adapter_keeps_provider_values_but_strips_router_state(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "model": "public-image",
            "prompt": "draw a blue dot",
            "call_type": "aimage_generation",
            "litellm_params": {
                "model": "openai/gpt-image-2.5-flare",
                "api_base": "https://images.example.test/v1",
                "custom_llm_provider": "openai",
            },
            "_young_router_upstream_url_surface": "openai/responses",
            "_young_router_attempted_upstream_url_surfaces": ["openai/responses"],
            "_young_router_upstream_url_surface_deployment_id": "image-route",
            "_young_router_surface_target_deployment_id": "image-route",
            "use_chat_completions_api": True,
        }

        hooks._apply_surface_adapter_to_request(
            request,
            "openai/responses",
            "openai/gpt-image-2.5-flare",
            function_name="aimage_generation",
        )

        self.assertEqual(request["model"], "openai/gpt-image-2.5-flare")
        self.assertEqual(request["custom_llm_provider"], "openai")
        self.assertEqual(request["api_base"], "https://images.example.test/v1")
        for key in (
            "litellm_params",
            "use_chat_completions_api",
            "_young_router_upstream_url_surface",
            "_young_router_attempted_upstream_url_surfaces",
            "_young_router_upstream_url_surface_deployment_id",
            "_young_router_surface_target_deployment_id",
        ):
            self.assertNotIn(key, request)

    def test_image_selection_trace_does_not_claim_a_text_surface(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["litellm_params"] = dict(deployment["litellm_params"])

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        deployment = {
            "litellm_params": {
                "model": "openai/gpt-image-2.5-flare",
                "api_base": "https://images.example.test/v1",
                "order": 1,
            },
            "model_info": {
                "id": "image-route",
                "upstream_url_surface": "openai/responses",
            },
        }
        request = {
            "model": "public-image",
            "prompt": "draw",
            "call_type": "aimage_generation",
            "proxy_server_request": {
                "url": "http://127.0.0.1:4000/v1/images/generations",
                "method": "POST",
            },
        }

        with self.assertLogs("young_router.route_trace", level="WARNING") as captured:
            Router()._update_kwargs_with_deployment(
                deployment,
                request,
                function_name="aimage_generation",
            )

        record = json.loads(captured.output[0].split("litellm_route_trace ", 1)[1])
        self.assertNotIn("surface", record["deployment"])
        self.assertIsNone(record["deployment"]["upstream_url_surface"])
        self.assertEqual(
            record["request"]["interface"]["effective_upstream_surface"],
            "image_generation",
        )


    def test_selected_deployment_marker_forwards_upstream_keywords_it_does_not_read(self) -> None:
        """A keyword LiteLLM adds to deployment selection must reach it.

        LiteLLM 1.107 calls ``_update_kwargs_with_deployment(...,
        splits_stream_timeout=True)`` for the Responses handlers.  A wrapper
        pinned to the signature it was written against raised ``TypeError``
        there -- before any route was called -- so every ``/v1/responses``
        request on a Responses-capable route answered as a terminal route
        failure with no upstream attempt behind it.
        """

        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        forwarded: list[bool] = []

        class Router:
            def _update_kwargs_with_deployment(
                self,
                deployment,
                kwargs,
                function_name=None,
                splits_stream_timeout=False,
            ):
                forwarded.append(splits_stream_timeout)
                kwargs["litellm_params"] = dict(deployment["litellm_params"])

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        deployments = [
            {
                "litellm_params": {"model": "openai/vendor/model", "order": 1},
                "model_info": {
                    "id": "surface-route",
                    "upstream_url_surface": "openai/responses",
                },
            },
            {
                "litellm_params": {"model": "openai/vendor/model", "order": 1},
                "model_info": {"id": "direct-route"},
            },
        ]

        for deployment in deployments:
            with self.subTest(route=deployment["model_info"]["id"]):
                kwargs = {"model": "default-chat"}
                Router()._update_kwargs_with_deployment(
                    deployment,
                    kwargs,
                    splits_stream_timeout=True,
                )
                self.assertEqual(
                    kwargs["litellm_params"]["model"],
                    "openai/vendor/model",
                )

        # One call per branch: the surface adapter and the direct route.
        self.assertEqual(forwarded, [True, True])

    def test_selected_deployment_marker_normalizes_full_api_base_for_each_protocol(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["litellm_params"] = dict(deployment["litellm_params"])

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        deployment = {
            "litellm_params": {
                "model": "openai/vendor/model",
                "api_base": "https://api.example.test/v1/messages/",
                "order": 1,
            },
            "model_info": {
                "id": "endpoint-route",
                "upstream_url_surface": "openai/responses",
            },
        }

        expected_api_bases = {
            "openai/responses": "https://api.example.test/v1",
            "anthropic": "https://api.example.test/v1/messages",
            "openai/chat": "https://api.example.test/v1",
        }
        for surface, expected_api_base in expected_api_bases.items():
            with self.subTest(surface=surface):
                deployment["model_info"]["upstream_url_surface"] = surface
                kwargs = {
                    "model": "default-chat",
                }
                Router()._update_kwargs_with_deployment(deployment, kwargs)
                self.assertEqual(
                    kwargs["litellm_params"]["api_base"],
                    expected_api_base,
                )
                self.assertEqual(kwargs["api_base"], expected_api_base)
                self.assertEqual(kwargs["litellm_metadata"]["api_base"], expected_api_base)


    def test_selected_deployment_marker_does_not_create_clientside_credential_override(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "legacy-chat",
            "input": "Use web_search.",
        }
        deployment = {
            "model_name": "legacy-chat",
            "litellm_params": {
                "model": "openai/vendor-chat",
                "api_base": "https://chat-provider.example/v1",
                "api_key": "sk-test-route",
                "order": 1,
            },
            "model_info": {
                "id": "chat-route",
                "provider": "provider_chat",
                "api_key_name": "generic-chat",
            },
        }

        hooks._remember_selected_deployment_for_request(request_kwargs, deployment)

        self.assertNotIn("api_base", request_kwargs)
        self.assertNotIn("api_key", request_kwargs)
        self.assertEqual(request_kwargs["litellm_params"]["api_base"], "https://chat-provider.example/v1")
        self.assertNotIn("api_key", request_kwargs["litellm_params"])
        self.assertEqual(request_kwargs["litellm_metadata"]["api_base"], "https://chat-provider.example/v1")
        self.assertEqual(
            request_kwargs["litellm_metadata"]["deployment_model_name"],
            "legacy-chat",
        )
        self.assertEqual(request_kwargs["model_info"]["model_group"], "legacy-chat")

    def test_selected_deployment_marker_keeps_explicit_surface_after_callback_rewrite(self) -> None:
        hooks, _ = load_hook_module()
        deployment = {
            "litellm_params": {
                "model": "anthropic/kimi-k3",
                "api_base": "https://chat-provider.example/v1",
            },
            "model_info": {
                "id": "kimi-chat-route",
                "provider": "relay-provider",
                "upstream_url_surface": "anthropic",
            },
        }
        hooks._remember_selected_deployment(deployment, surface="anthropic")
        request_kwargs = {
            "call_type": "aresponses",
            "model": "kimi-k3",
            "input": "weather",
            "_young_router_upstream_url_surface": "openai/responses",
        }

        hooks._remember_selected_deployment_for_request(request_kwargs, deployment)

        self.assertEqual(
            request_kwargs["_young_router_upstream_url_surface"], "anthropic"
        )
        self.assertEqual(
            request_kwargs["model_info"]["upstream_url_surface"], "anthropic"
        )

    async def test_generic_helper_patch_wraps_bound_original_generic_function(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        seen = {}

        class Router:
            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                seen["wrapped"] = getattr(
                    original_generic_function,
                    hooks._GENERIC_HELPER_PATCH_ATTR,
                    False,
                )
                return await original_generic_function(model_info={"id": "picked-deployment"})

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        # A gateway that refuses these bytes by size is this route's own answer:
        # the request advances to a peer route and the refusal that ends the turn
        # is still the one the upstream wrote.
        error = RuntimeError("request body too large for this gateway")
        error.status_code = 413

        async def original_generic_function(**kwargs):
            raise error

        with self.assertRaises(Exception) as context:
            await Router()._ageneric_api_call_with_fallbacks_helper(
                "default-chat",
                original_generic_function,
            )

        terminal = context.exception
        self.assertIs(terminal, error)
        self.assertEqual(getattr(terminal, "status_code", None), 413)
        self.assertTrue(seen["wrapped"])
        self.assertEqual(error.failed_deployment_id, "picked-deployment")
        self.assertIsNone(getattr(error, "failed_deployment_order", None))
        self.assertEqual(error.num_retries, 0)

    async def test_generic_helper_returns_a_terminal_failed_stream_once(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        calls = []

        class FailedStream:
            _young_router_terminal_failed_stream = True

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        failed = FailedStream()

        class Router:
            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                calls.append(kwargs)
                return await original_generic_function(**kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**kwargs):
            return failed

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
        )

        self.assertIs(response, failed)
        self.assertEqual(len(calls), 1)

    async def test_a_non_streaming_messages_turn_is_answered_from_a_stream(self) -> None:
        """A whole-body turn is asked for as frames, then assembled.

        A relay edge closes a non-streaming request that stays silent for
        ~2 minutes while the same turn streamed is fine (live 2026-11-11).
        The route call is therefore made with ``stream: true``; the client
        still receives the whole message it asked for.
        """

        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        calls = []
        frames = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_bridged",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-fable-5-2",
                    "content": [],
                    "usage": {"input_tokens": 5},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "answered"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 2},
            },
            {"type": "message_stop"},
        ]

        class Frames:
            def __init__(self):
                self._chunks = [
                    "".join(
                        f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n"
                        for frame in frames
                    ).encode("utf-8")
                ]

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._chunks:
                    raise StopAsyncIteration
                return self._chunks.pop(0)

        class Router:
            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await original_generic_function(**kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        async def anthropic_messages(**kwargs):
            calls.append(kwargs)
            if kwargs.get("stream") is True:
                return Frames()
            return {"should_not": "be asked for a whole body"}

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "claude-fable-5-2",
            anthropic_messages,
            messages=[{"role": "user", "content": "hi"}],
            custom_llm_provider="anthropic",
            stream=False,
        )

        self.assertEqual(1, len(calls))
        self.assertIs(True, calls[0].get("stream"))
        self.assertIs(
            True,
            calls[0]["litellm_metadata"][
                hooks._anthropic_non_stream_module._INNER_CALL_METADATA_KEY
            ],
        )
        self.assertEqual("msg_bridged", response.get("id"))
        self.assertEqual("answered", response["content"][0]["text"])
        self.assertEqual("end_turn", response.get("stop_reason"))
        self.assertEqual(
            {"input_tokens": 5, "output_tokens": 2},
            response.get("usage"),
        )

    async def test_an_in_stream_error_frame_is_the_routes_refusal_after_bridging(self) -> None:
        """The assembled turn raises where the stream path raises, so routing sees it."""

        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Frames:
            def __init__(self):
                self._chunks = [
                    b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_x","type":"message","role":"assistant","content":[],"usage":{"input_tokens":1}}}\n\n'
                    b'event: error\ndata: {"type":"error","error":{"type":"upstream_error","message":"Upstream access forbidden, please contact administrator"}}\n\n'
                ]

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._chunks:
                    raise StopAsyncIteration
                return self._chunks.pop(0)

        class Router:
            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await original_generic_function(**kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        routing_module = hooks._routing_module
        original_mark = routing_module._mark_exception_for_deployment_failover
        marked = []

        def record(exc, request_kwargs):
            marked.append(exc)
            return original_mark(exc, request_kwargs)

        routing_module._mark_exception_for_deployment_failover = record
        self.addCleanup(
            setattr,
            routing_module,
            "_mark_exception_for_deployment_failover",
            original_mark,
        )

        async def anthropic_messages(**kwargs):
            hooks._remember_selected_deployment(
                {
                    "litellm_params": {"model": "anthropic/claude-fable-5-2"},
                    "model_info": {"id": "relay-a"},
                }
            )
            return Frames()

        with self.assertRaises(Exception) as context:
            await Router()._ageneric_api_call_with_fallbacks_helper(
                "claude-fable-5-2",
                anthropic_messages,
                messages=[{"role": "user", "content": "hi"}],
                custom_llm_provider="anthropic",
                stream=False,
            )

        self.assertEqual(1, len(marked))
        classified = marked[0]
        self.assertEqual(502, getattr(classified, "status_code", None))
        self.assertEqual(
            "relay-a", getattr(classified, "failed_deployment_id", None)
        )
        # The station's frame is about the channel it selected, not this
        # route's key: recoverable, and never counted as a cooldown (a park
        # here emptied the only pool entry of a single-route group).
        self.assertEqual(
            "recovery",
            hooks._recovery_policy_for_exception(classified),
        )
        self.assertFalse(
            hooks._should_count_deployment_failure_for_cooldown(classified)
        )
        self.assertTrue(hooks._is_priority_deployment_failover_error(classified))
        # With no sibling configured the helper answers a sanitized 503 instead
        # of turning the frame into a client error.
        self.assertEqual(503, getattr(context.exception, "status_code", None))

    async def test_a_non_streaming_client_disconnect_stops_the_turn(self) -> None:
        """The client's own timeout must not leave a ghost whole-body call.

        Claude Code retries a non-streaming fallback after ~a minute; the
        bridge kept reading the upstream for minutes and the progress row said
        发送中 while the client was already on its next attempt.  The endpoint
        hands the wrapper a Starlette Request, so the disconnect is observable
        and the inner stream can be cancelled.
        """

        hooks, _ = load_hook_module()
        module = types.ModuleType("litellm.proxy.common_request_processing")

        class ProxyBaseLLMRequestProcessing:
            def __init__(self):
                self.data = {
                    "model": "default-chat",
                    "stream": False,
                    "request_id": "disconnect-test",
                    "litellm_metadata": {},
                }

            async def base_process_llm_request(
                self, request, fastapi_response, *args, **kwargs
            ):
                await asyncio.sleep(30)
                return {"ok": True}

        module.ProxyBaseLLMRequestProcessing = ProxyBaseLLMRequestProcessing

        class Request:
            async def is_disconnected(self):
                await asyncio.sleep(0.01)
                return True

        with mock.patch.dict(
            sys.modules,
            {"litellm.proxy.common_request_processing": module},
        ):
            hooks._install_non_stream_client_disconnect_patch()
            started = time.monotonic()
            with self.assertRaises(Exception) as context:
                await ProxyBaseLLMRequestProcessing().base_process_llm_request(
                    Request(),
                    None,
                    route_type="anthropic_messages",
                )
            self.assertLess(time.monotonic() - started, 2.0)

        # The patch raises Starlette's disconnect signal; compare the class
        # name because the hook test harness may hold a reloaded copy.
        self.assertEqual(type(context.exception).__name__, "ClientDisconnect")

    async def test_a_restart_cut_turn_answers_a_retryable_stop(self) -> None:
        """A retirement must not reach the client as a bare 500.

        A rolling restart cancels every turn still waiting for its first byte,
        and that cancellation is a ``BaseException``: Starlette's middleware
        answered with a body-less ``500 Internal Server Error``, which reads as
        a router defect and gives the client nothing to act on (live
        2026-11-30 03:38:15).  The replacement worker is already listening, so
        the turn is answered with the sanitized route failure -- 503, the
        restarting sentence, and the resend instruction the streaming path
        already uses for the same cause.
        """

        hooks, _ = load_hook_module()
        module = types.ModuleType("litellm.proxy.common_request_processing")

        class ProxyBaseLLMRequestProcessing:
            def __init__(self):
                self.data = {"model": "gemini-4-neon", "stream": True}

            async def base_process_llm_request(
                self, request, fastapi_response, *args, **kwargs
            ):
                raise asyncio.CancelledError()

        module.ProxyBaseLLMRequestProcessing = ProxyBaseLLMRequestProcessing

        with mock.patch.dict(
            sys.modules,
            {"litellm.proxy.common_request_processing": module},
        ):
            hooks._install_local_restart_answer_patch()
            routing = sys.modules["young_router.proxy.routing"]
            with mock.patch.object(
                routing, "_is_local_shutdown_exception", return_value=True
            ):
                with self.assertRaises(Exception) as context:
                    await ProxyBaseLLMRequestProcessing().base_process_llm_request(
                        None,
                        None,
                        route_type="acompletion",
                    )

        self.assertEqual(503, getattr(context.exception, "status_code", None))
        self.assertIn("router was restarting", str(context.exception))
        self.assertIn("Send the message again", str(context.exception))

    async def test_a_client_cancellation_is_not_turned_into_a_restart_stop(self) -> None:
        """The reader leaving is cooperative, and stays a ``CancelledError``."""

        hooks, _ = load_hook_module()
        module = types.ModuleType("litellm.proxy.common_request_processing")

        class ProxyBaseLLMRequestProcessing:
            def __init__(self):
                self.data = {"model": "gemini-4-neon", "stream": True}

            async def base_process_llm_request(
                self, request, fastapi_response, *args, **kwargs
            ):
                raise asyncio.CancelledError()

        module.ProxyBaseLLMRequestProcessing = ProxyBaseLLMRequestProcessing

        with mock.patch.dict(
            sys.modules,
            {"litellm.proxy.common_request_processing": module},
        ):
            hooks._install_local_restart_answer_patch()
            routing = sys.modules["young_router.proxy.routing"]
            with mock.patch.object(
                routing, "_is_local_shutdown_exception", return_value=False
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await ProxyBaseLLMRequestProcessing().base_process_llm_request(
                        None,
                        None,
                        route_type="acompletion",
                    )

    async def test_a_cancelled_race_loser_is_not_logged_as_a_client_stop(self) -> None:
        """The router's own cancellation must name the race, not the reader.

        The dispatch handler closes the row a cancelled attempt left in flight,
        and it only knew "worker reload" and "reader left".  The head race
        cancels the losing primary itself the moment the sibling produces the
        head, so two turns the hedge answered were logged as turns a person
        stopped, and the cooldown their losses earned read as if pressing stop
        had parked the route (live 2026-12-11 05:43 on the gateway).  The race
        marks the task it cancels; a cancellation without that mark is still
        the reader's, and a worker retirement is still the restart's.
        """

        hooks, _ = load_hook_module()
        patches = sys.modules["young_router.proxy.patches"]
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        requests_log = Path(scratch.name) / "recent-requests.jsonl"
        self.set_log_env(requests_log)
        hook = hooks.YoungRouterHook()

        async def cancelled_turn(turn: str, marked: bool) -> None:
            request = {
                "model": "default-chat",
                "call_type": "acompletion",
                "messages": [{"role": "user", "content": "Continue."}],
                "stream": True,
                "model_info": {"id": f"route-{turn}", "order": 1},
                "litellm_params": {"model": "openai/gpt-x"},
                "litellm_call_id": turn,
            }
            box: dict = {}
            token = hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.set(box)
            try:
                hooks._remember_selected_deployment(request)
                hook._record_recent_request_started(request)
                marker = box.get("marker")
                self.assertIsInstance(marker, dict)
            finally:
                hooks._CURRENT_SELECTED_DEPLOYMENT_BOX.reset(token)

            async def attempt() -> None:
                if marked:
                    # What the head race sets on the task it cancels.
                    asyncio.current_task()._young_router_hedge_lost = True
                try:
                    await asyncio.Future()
                except asyncio.CancelledError as cancellation:
                    patches._close_cancelled_dispatch_attempt(
                        "acompletion", request, marker, None, cancellation
                    )
                    raise

            task = asyncio.create_task(attempt())
            await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        await cancelled_turn("race-loser", True)
        await cancelled_turn("reader-left", False)

        rows: dict[str, dict] = {}
        for line in runtime_store.read_records(requests_log, limit=50):
            row = json.loads(line)
            rows[row.get("request_id")] = row
        self.assertEqual("aborted", rows["race-loser"]["status"])
        self.assertEqual(
            "head_hedge_lost", rows["race-loser"]["aborted"]["reason"]
        )
        self.assertEqual("aborted", rows["reader-left"]["status"])
        self.assertEqual(
            "client_disconnect", rows["reader-left"]["aborted"]["reason"]
        )

    async def test_a_buffered_responses_answer_leaves_as_a_stream(self) -> None:
        """A streaming client may never receive a buffered Responses object.

        Observed on a web-search turn whose round ended on the client's own tool
        call: the bridge answered with the buffered Responses object, LiteLLM's
        post-call wrapper called ``__aiter__`` on it and raised ``'dict' object
        has no attribute '__aiter__'``.  The client saw a broken stream and
        re-sent the identical turn, so the thread looked stuck.  The route call
        must hand LiteLLM an async iterator whenever the client asked for one.
        """

        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await original_generic_function(**kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**_kwargs):
            return {
                "id": "resp_buffered_answer",
                "object": "response",
                "status": "completed",
                "output": [
                    {
                        "type": "function_call",
                        "name": "shell",
                        "call_id": "call_buffered",
                        "arguments": '{"cmd":"ls"}',
                    }
                ],
            }

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "logical-chat",
            original_generic_function,
            call_type="aresponses",
            input=[{"role": "user", "content": "hi"}],
            stream=True,
        )

        self.assertTrue(
            hooks._response_is_async_iterable(response),
            "a streaming request may only leave as an async iterator",
        )
        chunks = [chunk async for chunk in response]
        dumped = json.dumps(chunks, default=str)
        self.assertIn("call_buffered", dumped)
        self.assertIn("response.completed", dumped)

    async def test_generic_helper_retries_invalid_parameter_combination_on_configured_protocol(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        router_module = types.ModuleType("litellm.router")
        attempts = []
        deployment = {
            "litellm_params": {
                "model": "openai/vendor-model",
                "order": 0,
            },
            "model_info": {
                "id": "dual-protocol-route",
                "model_group": "default-chat",
                "order": 0,
                "upstream_url_surface": "openai/chat",
                "upstream_protocol_mode": "fallback",
            },
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            def _update_kwargs_with_deployment(
                self,
                selected_deployment,
                kwargs,
                function_name=None,
            ):
                kwargs["model_info"] = selected_deployment["model_info"].copy()
                kwargs["litellm_params"] = selected_deployment[
                    "litellm_params"
                ].copy()

            async def make_call(self, original_function, *args, **kwargs):
                self._update_kwargs_with_deployment(
                    deployment,
                    kwargs,
                    function_name="aresponses",
                )
                response = original_function(*args, **kwargs)
                if hasattr(response, "__await__"):
                    return await response
                return response

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await self.make_call(original_generic_function, **kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**kwargs):
            surface = hooks._request_current_upstream_surface(kwargs)
            attempts.append(surface)
            if surface == "openai/responses":
                error = RuntimeError(
                    'OpenAIException - {"error":{"code":"server_error",'
                    '"message":"请求参数组合无效"}}'
                )
                error.status_code = 400
                raise error
            return {"ok": True, "surface": surface}

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            call_type="aresponses",
            input="hello",
            stream=True,
        )

        self.assertEqual(
            response,
            {"ok": True, "surface": "openai/chat"},
        )
        self.assertEqual(attempts, ["openai/responses", "openai/chat"])
        self.assertFalse(hooks._DEPLOYMENT_COOLDOWNS)

    def test_a_streamed_messages_404_falls_back_to_the_route_declared_wire(self) -> None:
        """The Messages wire's 404 is the endpoint, not the route.

        MiniMax serves Chat at ``/v1/chat/completions`` and answers
        ``/v1/messages`` with a plain 404.  A client speaking Anthropic is tried
        on Messages first (fallback mode) and the error arrives while the
        client iterates the returned stream, after the generic helper has
        returned.  The failure must still name the surface so the same
        deployment -- not the next order tier -- is asked on its declared wire.
        """

        hooks, _ = load_hook_module()
        deployment = {
            "model_name": "minimax-m4",
            "litellm_params": {"model": "openai/MiniMax-M4", "order": 0},
            "model_info": {
                "id": "minimax-route",
                "model_group": "minimax-m4",
                "order": 0,
                "upstream_url_surface": "openai/chat",
                "upstream_protocol_mode": "fallback",
            },
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment] if model_name == "minimax-m4" else []

        class NotFoundError(Exception):
            status_code = 404

        request = {
            "model": "anthropic/minimax-m4",
            hooks._CURRENT_UPSTREAM_URL_SURFACE_KEY: "anthropic",
            "model_info": deployment["model_info"],
            "litellm_metadata": {
                "deployment_model_name": "minimax-m4",
                "model_info": deployment["model_info"],
            },
            "call_type": "anthropic_messages",
        }
        exception = NotFoundError("404 page not found")
        exception.failed_deployment_id = "minimax-route"
        exception.failed_deployment_surface = "anthropic"

        self.assertEqual(
            ("openai/chat", "minimax-route"),
            hooks._next_upstream_surface_for_failed_deployment(
                Router(),
                exception,
                request,
            ),
        )
        hooks._mark_exception_for_deployment_failover(exception, request)

        self.assertTrue(getattr(exception, "upstream_surface_unsupported", False))
        self.assertEqual(
            hooks._request_current_upstream_surface(request),
            "anthropic",
        )
        self.assertEqual(
            ("openai/chat", "minimax-route"),
            hooks._next_upstream_surface_for_failed_deployment(
                Router(),
                exception,
                request,
            ),
        )

    def test_an_endpoint_404_on_a_fixed_route_is_not_a_surface_fallback(self) -> None:
        hooks, _ = load_hook_module()

        class NotFoundError(Exception):
            status_code = 404

        request = {
            "model": "openai/vendor-model",
            hooks._CURRENT_UPSTREAM_URL_SURFACE_KEY: "anthropic",
            "model_info": {
                "id": "fixed-route",
                "model_group": "default-chat",
                "upstream_url_surface": "openai/chat",
                "upstream_protocol_mode": "fixed",
            },
        }
        exception = NotFoundError("404 page not found")
        exception.failed_deployment_id = "fixed-route"
        exception.failed_deployment_surface = "anthropic"

        hooks._mark_exception_for_deployment_failover(exception, request)

        self.assertFalse(getattr(exception, "upstream_surface_unsupported", False))

    async def test_generic_callback_reapplies_surface_endpoint_after_router_merge(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        deployment = {
            "model_name": "fixture-model",
            "litellm_params": {
                "model": "anthropic/fixture-model",
                # The user-configured base already includes /v1.  The
                # callback adapter must preserve that value for OpenAI wire
                # calls and add only /messages for Anthropic Messages.
                "api_base": "https://api.example.test/v1",
                "order": 1,
            },
            "model_info": {
                "id": "fixture-route",
                "upstream_url_surface": "anthropic",
                "upstream_protocol_mode": "fallback",
            },
        }
        seen = {}

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            def _update_kwargs_with_deployment(
                self,
                selected_deployment,
                kwargs,
                function_name=None,
            ):
                kwargs["model_info"] = selected_deployment["model_info"].copy()
                kwargs["litellm_params"] = selected_deployment[
                    "litellm_params"
                ].copy()

            async def make_call(self, original_function, *args, **kwargs):
                self._update_kwargs_with_deployment(
                    deployment,
                    kwargs,
                    function_name="_ageneric_api_call_with_fallbacks",
                )
                response = original_function(*args, **kwargs)
                if hasattr(response, "__await__"):
                    return await response
                return response

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await self.make_call(original_generic_function, **kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**kwargs):
            seen.update(
                {
                    "api_base": kwargs.get("api_base"),
                    "model": kwargs.get("model"),
                    "provider": kwargs.get("custom_llm_provider"),
                }
            )
            return {"ok": True}

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "fixture-model",
            original_generic_function,
            call_type="aresponses",
            input="hello",
        )

        self.assertEqual(response, {"ok": True})
        self.assertEqual(
            seen,
            {
                "api_base": "https://api.example.test/v1",
                "model": "openai/fixture-model",
                "provider": "openai",
            },
        )
        self.assertEqual(
            deployment["litellm_params"]["api_base"],
            "https://api.example.test/v1",
        )

    async def test_generic_helper_uses_tool_type_fallback_before_protocol_fallback(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        router_module = types.ModuleType("litellm.router")
        attempts = []
        deployment = {
            "litellm_params": {
                "model": "openai/vendor-model",
                "order": 0,
            },
            "model_info": {
                "id": "dual-protocol-route",
                "model_group": "default-chat",
                "order": 0,
                "upstream_url_surface": "openai/chat",
                "upstream_protocol_mode": "fallback",
            },
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            def _update_kwargs_with_deployment(
                self,
                selected_deployment,
                kwargs,
                function_name=None,
            ):
                kwargs["model_info"] = selected_deployment["model_info"].copy()
                kwargs["litellm_params"] = selected_deployment[
                    "litellm_params"
                ].copy()

            async def make_call(self, original_function, *args, **kwargs):
                self._update_kwargs_with_deployment(
                    deployment,
                    kwargs,
                    function_name="aresponses",
                )
                response = original_function(*args, **kwargs)
                if hasattr(response, "__await__"):
                    return await response
                return response

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await self.make_call(original_generic_function, **kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**kwargs):
            surface = hooks._request_current_upstream_surface(kwargs)
            tool_types = tuple(
                tool.get("type")
                for tool in kwargs.get("tools", [])
                if isinstance(tool, dict)
            )
            attempts.append((surface, kwargs.get("tool_choice"), tool_types))
            if surface == "openai/responses":
                if kwargs.get("tool_choice") != "auto":
                    error = RuntimeError(
                        "Forced tool choice is unsupported; use tool_choice=auto"
                    )
                else:
                    error = RuntimeError("请求参数组合无效")
                error.status_code = 400
                raise error
            return {"ok": True, "surface": surface}

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            call_type="aresponses",
            input="hello",
            stream=True,
            tools=[
                {
                    "type": "namespace",
                    "name": "fixture",
                    "tools": [
                        {
                            "type": "custom",
                            "name": "run",
                            "description": "Run the synthetic fixture.",
                        },
                        {
                            "type": "function",
                            "name": "inspect",
                            "description": "Inspect the synthetic fixture.",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    ],
                }
            ],
            tool_choice={"type": "function", "name": "inspect"},
        )

        self.assertEqual(response, {"ok": True, "surface": "openai/chat"})
        self.assertEqual(
            attempts,
            [
                (
                    "openai/responses",
                    {"type": "function", "name": "inspect"},
                    ("namespace",),
                ),
                ("openai/responses", "auto", ("namespace",)),
                ("openai/responses", "auto", ("function", "function")),
                (
                    "openai/chat",
                    "auto",
                    ("function", "function"),
                ),
            ],
        )
        self.assertFalse(hooks._DEPLOYMENT_COOLDOWNS)

    async def test_generic_helper_keeps_tool_type_fallback_on_native_protocol_when_it_succeeds(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        router_module = types.ModuleType("litellm.router")
        attempts = []
        deployment = {
            "litellm_params": {
                "model": "openai/vendor-model",
                "order": 0,
            },
            "model_info": {
                "id": "dual-protocol-route",
                "model_group": "default-chat",
                "order": 0,
                "upstream_url_surface": "openai/chat",
                "upstream_protocol_mode": "fallback",
            },
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            def _update_kwargs_with_deployment(
                self,
                selected_deployment,
                kwargs,
                function_name=None,
            ):
                kwargs["model_info"] = selected_deployment["model_info"].copy()
                kwargs["litellm_params"] = selected_deployment[
                    "litellm_params"
                ].copy()

            async def make_call(self, original_function, *args, **kwargs):
                self._update_kwargs_with_deployment(
                    deployment,
                    kwargs,
                    function_name="aresponses",
                )
                response = original_function(*args, **kwargs)
                if hasattr(response, "__await__"):
                    return await response
                return response

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await self.make_call(original_generic_function, **kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**kwargs):
            surface = hooks._request_current_upstream_surface(kwargs)
            tool_types = tuple(
                tool.get("type")
                for tool in kwargs.get("tools", [])
                if isinstance(tool, dict)
            )
            attempts.append((surface, kwargs.get("tool_choice"), tool_types))
            if tool_types == ("function",):
                return {"ok": True, "surface": surface}
            error = RuntimeError("请求参数组合无效")
            error.status_code = 400
            raise error

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            call_type="aresponses",
            input="hello",
            stream=True,
            tools=[
                {
                    "type": "namespace",
                    "name": "fixture",
                    "tools": [
                        {
                            "type": "function",
                            "name": "inspect",
                            "description": "Inspect the synthetic fixture.",
                            "parameters": {"type": "object", "properties": {}},
                        }
                    ],
                }
            ],
            tool_choice={"type": "function", "name": "inspect"},
        )

        self.assertEqual(response, {"ok": True, "surface": "openai/responses"})
        self.assertEqual(
            attempts,
            [
                (
                    "openai/responses",
                    {"type": "function", "name": "inspect"},
                    ("namespace",),
                ),
                ("openai/responses", "auto", ("namespace",)),
                ("openai/responses", "auto", ("function",)),
            ],
        )
        self.assertFalse(hooks._DEPLOYMENT_COOLDOWNS)

    async def test_failed_protocol_fallback_returns_terminal_failure_without_cooldown(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "2")
        router_module = types.ModuleType("litellm.router")
        attempts = []
        deployment = {
            "litellm_params": {
                "model": "openai/vendor-model",
                "order": 0,
            },
            "model_info": {
                "id": "dual-protocol-route",
                "model_group": "default-chat",
                "order": 0,
                "upstream_url_surface": "openai/chat",
                "upstream_protocol_mode": "fallback",
            },
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            def _update_kwargs_with_deployment(
                self,
                selected_deployment,
                kwargs,
                function_name=None,
            ):
                kwargs["model_info"] = selected_deployment["model_info"].copy()
                kwargs["litellm_params"] = selected_deployment[
                    "litellm_params"
                ].copy()

            async def make_call(self, original_function, *args, **kwargs):
                self._update_kwargs_with_deployment(
                    deployment,
                    kwargs,
                    function_name="aresponses",
                )
                response = original_function(*args, **kwargs)
                if hasattr(response, "__await__"):
                    return await response
                return response

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await self.make_call(original_generic_function, **kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**kwargs):
            surface = hooks._request_current_upstream_surface(kwargs)
            attempts.append(surface)
            error = RuntimeError(
                "请求参数组合无效"
                if surface == "openai/responses"
                else "fallback request rejected"
            )
            error.status_code = 400
            raise error

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            call_type="aresponses",
            input="hello",
            stream=True,
        )

        self.assertTrue(hooks._is_failed_responses_stream_response(response))
        self.assertEqual(attempts, ["openai/responses", "openai/chat"])
        # A deterministic request error records neither a deployment failure
        # nor a cooldown for the completed protocol pair.
        self.assertNotIn("id:dual-protocol-route", hooks._DEPLOYMENT_COOLDOWNS)
        self.assertFalse(hooks._is_route_recovery_poll_error(response.exception))

    async def test_generic_helper_preserves_historical_tool_item_ids(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await original_generic_function(**kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()
        original_input = [
            {
                "type": "custom_tool_call",
                "id": "fc_exec",
                "call_id": "call_exec",
                "name": "exec",
                "input": "pwd",
            },
            {
                "type": "custom_tool_call_output",
                "id": "ctco_exec",
                "call_id": "call_exec",
                "output": "done",
            },
            {
                "type": "function_call",
                "id": "item_function",
                "call_id": "call_function",
                "name": "wait",
                "arguments": "{}",
            },
            {
                "type": "function_call_output",
                "id": "item_function_output",
                "call_id": "call_function",
                "output": "done",
            },
        ]

        async def original_generic_function(**kwargs):
            return kwargs

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            call_type="aresponses",
            input=original_input,
        )

        self.assertIs(response["input"], original_input)
        self.assertEqual(response["input"][0]["id"], "fc_exec")
        self.assertEqual(response["input"][1]["id"], "ctco_exec")
        self.assertEqual(response["input"][2]["id"], "item_function")
        self.assertEqual(response["input"][3]["id"], "item_function_output")
        self.assertEqual(response["input"][2]["call_id"], "call_function")
        self.assertEqual(response["input"][3]["call_id"], "call_function")

    async def test_generic_helper_retries_image_unsupported_with_dsh_vision_router(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                kwargs = dict(kwargs)
                kwargs["model"] = "configured-upstream-model"
                return await original_generic_function(**kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        seen = {"attempts": []}

        async def dsh_vision_router_request_kwargs(request_kwargs):
            routed = dict(request_kwargs)
            routed["messages"] = [{"role": "user", "content": "vision text"}]
            routed["litellm_metadata"] = {"dsh_vision_router_attempted": True}
            return routed

        hooks.dsh_vision_router_request_kwargs = dsh_vision_router_request_kwargs

        async def original_generic_function(**kwargs):
            seen["attempts"].append(kwargs)
            if len(seen["attempts"]) == 1:
                error = RuntimeError("当前模型不支持该能力：visionno fallback model group found")
                error.status_code = 400
                raise error
            if "model" not in kwargs:
                raise TypeError("aresponses() missing 1 required positional argument: 'model'")
            return {"ok": True, "kwargs": kwargs}

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "read"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
                    ],
                }
            ],
        )

        self.assertEqual({"ok": True, "kwargs": seen["attempts"][1]}, response)
        self.assertEqual("configured-upstream-model", seen["attempts"][1]["model"])
        self.assertEqual("vision text", seen["attempts"][1]["messages"][0]["content"])

    async def test_generic_helper_patch_preserves_next_order_constraints_across_final_retry(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        attempts = []

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {
                            "id": "backup_provider-x-plus",
                            "route_key": "backup_provider / openai/default-chat / key=x-plus / order=2",
                        },
                    },
                    {
                        "litellm_params": {"order": 3},
                        "model_info": {
                            "id": "backup_provider-x-pro",
                            "route_key": "backup_provider / openai/default-chat / key=x-pro / order=3",
                        },
                    },
                ]

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                attempts.append(kwargs.copy())
                if len(attempts) == 1:
                    exc = RuntimeError("upstream 502 from order 2")
                    exc.status_code = 502
                    exc.failed_deployment_id = "backup_provider-x-plus"
                    exc.failed_deployment_order = 2
                    exc.failed_deployment_route_key = (
                        "backup_provider / openai/default-chat / key=x-plus / order=2"
                    )
                    raise exc
                return "ok"

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        result = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            lambda **kwargs: None,
            call_type="aresponses",
            input="compact",
            stream=True,
            model_info={
                "id": "backup_provider-x-plus",
                "order": 2,
                "route_key": "backup_provider / openai/default-chat / key=x-plus / order=2",
            },
        )

        self.assertEqual(result, "ok")
        self.assertEqual(len(attempts), 2)
        self.assertNotIn("_target_order", attempts[0])
        self.assertEqual(attempts[1]["_target_order"], 3)
        self.assertEqual(attempts[1]["_excluded_deployment_ids"], ["backup_provider-x-plus"])

    async def test_generic_helper_fails_over_compaction_body_capacity_error(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_attempts = []
        upstream_attempts = []
        deployments = [
            {
                "litellm_params": {"model": "openai/default-chat", "order": 1},
                "model_info": {
                    "id": "small-body-route",
                    "order": 1,
                    "route_key": "provider-a / openai/default-chat / key=small / order=1",
                },
            },
            {
                "litellm_params": {"model": "openai/default-chat", "order": 2},
                "model_info": {
                    "id": "large-body-route",
                    "order": 2,
                    "route_key": "provider-b / openai/default-chat / key=large / order=2",
                },
            },
        ]

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                router_attempts.append(copy.deepcopy(kwargs))
                excluded_ids = set(kwargs.get("_excluded_deployment_ids") or [])
                target_order = kwargs.get("_target_order")
                selected = next(
                    deployment
                    for deployment in deployments
                    if deployment["model_info"]["id"] not in excluded_ids
                    and (
                        target_order is None
                        or deployment["litellm_params"]["order"] == target_order
                    )
                )
                selected_kwargs = kwargs.copy()
                selected_kwargs["model_info"] = selected["model_info"].copy()
                return await original_generic_function(**selected_kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**kwargs):
            upstream_attempts.append(copy.deepcopy(kwargs))
            if kwargs["model_info"]["id"] == "small-body-route":
                error = RuntimeError(
                    "OpenAIException - invalid request: request body storage capacity exhausted"
                )
                error.status_code = 400
                raise error
            return "compaction-complete"

        result = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            call_type="aresponses",
            input=[
                {"type": "message", "role": "user", "content": "history"},
                {"type": "compaction_trigger", "id": "compact-now"},
            ],
            stream=True,
            client_metadata={
                "x-codex-turn-metadata": '{"request_kind":"compaction"}',
            },
        )

        self.assertEqual(result, "compaction-complete")
        self.assertEqual(
            [attempt["model_info"]["id"] for attempt in upstream_attempts],
            ["small-body-route", "large-body-route"],
        )
        self.assertEqual(len(router_attempts), 2)
        self.assertEqual(router_attempts[1]["_target_order"], 2)
        self.assertEqual(
            router_attempts[1]["_excluded_deployment_ids"],
            ["small-body-route"],
        )

    async def test_generic_helper_marks_real_compaction_capability_failure_before_route_decision(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._CODEX_COMPACTION_CAPABILITY_TTL_SECONDS_ENV, "600")
        self.addCleanup(hooks._CODEX_COMPACTION_CAPABILITIES.clear)
        router_module = types.ModuleType("litellm.router")
        router_attempts = []
        upstream_attempts = []
        deployments = [
            {
                "litellm_params": {
                    "model": "openai/default-chat",
                    "api_base": "https://relay-a.example/v1",
                    "order": 1,
                },
                "model_info": {
                    "id": "compaction-route-a",
                    "order": 1,
                    "route_key": "provider-a / openai/default-chat / key=a / order=1",
                },
            },
            {
                "litellm_params": {
                    "model": "openai/default-chat",
                    "api_base": "https://relay-b.example/v1",
                    "order": 2,
                },
                "model_info": {
                    "id": "compaction-route-b",
                    "order": 2,
                    "route_key": "provider-b / openai/default-chat / key=b / order=2",
                },
            },
        ]

        request = {
            "model": "default-chat",
            "api_base": "https://relay-a.example/v1",
            "model_info": deployments[0]["model_info"].copy(),
            "input": [
                {"type": "message", "role": "user", "content": "history"},
                {"type": "compaction_trigger", "id": "compact-now"},
            ],
            "stream": True,
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"compaction"}',
            },
        }
        cache_key = hooks._codex_compaction_capability_cache_key(request)
        now = time.time()
        with hooks._CODEX_COMPACTION_CAPABILITY_LOCK:
            hooks._CODEX_COMPACTION_CAPABILITIES[cache_key] = {
                "status": "supported",
                "deployment_id": "compaction-route-a",
                "route_key": deployments[0]["model_info"]["route_key"],
                "detected_at": now,
                "expires_at": now + 600,
            }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                router_attempts.append(copy.deepcopy(kwargs))
                excluded_ids = set(kwargs.get("_excluded_deployment_ids") or [])
                target_order = kwargs.get("_target_order")
                selected = next(
                    deployment
                    for deployment in deployments
                    if deployment["model_info"]["id"] not in excluded_ids
                    and (
                        target_order is None
                        or deployment["litellm_params"]["order"] == target_order
                    )
                )
                # Mirror LiteLLM's real helper: the selected deployment is
                # merged into the request before the callback runs, and the
                # helper stamps the selected id when the callback fails.
                kwargs["model_info"] = selected["model_info"].copy()
                kwargs["litellm_params"] = selected["litellm_params"].copy()
                kwargs["api_base"] = selected["litellm_params"]["api_base"]
                try:
                    return await original_generic_function(**kwargs)
                except Exception as exc:
                    exc.failed_deployment_id = selected["model_info"]["id"]
                    exc.failed_deployment_order = selected["model_info"]["order"]
                    exc.failed_deployment_route_key = selected["model_info"]["route_key"]
                    raise

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**kwargs):
            route_id = kwargs["model_info"]["id"]
            upstream_attempts.append(route_id)
            if route_id == "compaction-route-a":
                error = RuntimeError(
                    "OpenAIException - no tool output found for custom tool call call_exec"
                )
                error.status_code = 400
                error.body = {
                    "error": {
                        "type": "invalid_request_error",
                        "message": "no tool output found for custom tool call call_exec",
                    }
                }
                raise error
            return {"ok": True, "route": route_id}

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            **{key: value for key, value in request.items() if key != "model"},
        )

        self.assertEqual(response, {"ok": True, "route": "compaction-route-b"})
        self.assertEqual(upstream_attempts, ["compaction-route-a", "compaction-route-b"])
        self.assertEqual(len(router_attempts), 2)
        self.assertEqual(
            router_attempts[1]["_excluded_deployment_ids"],
            ["compaction-route-a"],
        )
        self.assertEqual(
            hooks._cached_codex_compaction_capability_status(request),
            "unsupported",
        )
        self.assertFalse(hooks._DEPLOYMENT_COOLDOWNS)

    async def test_generic_helper_returns_terminal_compaction_failure_without_route_recovery(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._CODEX_COMPACTION_CAPABILITY_TTL_SECONDS_ENV, "600")
        self.addCleanup(hooks._CODEX_COMPACTION_CAPABILITIES.clear)
        router_module = types.ModuleType("litellm.router")
        deployment = {
            "litellm_params": {
                "model": "openai/default-chat",
                "api_base": "https://relay-only.example/v1",
                "order": 1,
            },
            "model_info": {
                "id": "compaction-route-only",
                "order": 1,
                "route_key": "provider-only / openai/default-chat / key=only / order=1",
            },
        }
        request = {
            "model": "default-chat",
            "api_base": "https://relay-only.example/v1",
            "model_info": deployment["model_info"].copy(),
            "input": [
                {"type": "message", "role": "user", "content": "history"},
                {"type": "compaction_trigger", "id": "compact-now"},
            ],
            "stream": True,
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"compaction"}',
            },
        }
        cache_key = hooks._codex_compaction_capability_cache_key(request)
        now = time.time()
        with hooks._CODEX_COMPACTION_CAPABILITY_LOCK:
            hooks._CODEX_COMPACTION_CAPABILITIES[cache_key] = {
                "status": "supported",
                "deployment_id": "compaction-route-only",
                "route_key": deployment["model_info"]["route_key"],
                "detected_at": now,
                "expires_at": now + 600,
            }
        attempts = []

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                attempts.append(copy.deepcopy(kwargs))
                kwargs["model_info"] = deployment["model_info"].copy()
                kwargs["litellm_params"] = deployment["litellm_params"].copy()
                kwargs["api_base"] = deployment["litellm_params"]["api_base"]
                try:
                    return await original_generic_function(**kwargs)
                except Exception as exc:
                    exc.failed_deployment_id = deployment["model_info"]["id"]
                    exc.failed_deployment_order = deployment["model_info"]["order"]
                    exc.failed_deployment_route_key = deployment["model_info"]["route_key"]
                    raise

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**kwargs):
            error = RuntimeError(
                "OpenAIException - no tool output found for custom tool call call_exec"
            )
            error.status_code = 400
            error.body = {
                "error": {
                    "type": "invalid_request_error",
                    "message": "no tool output found for custom tool call call_exec",
                }
            }
            raise error

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            **{key: value for key, value in request.items() if key != "model"},
        )

        self.assertTrue(hooks._is_failed_responses_stream_response(response))
        self.assertEqual(len(attempts), 1)
        self.assertEqual(
            hooks._cached_codex_compaction_capability_status(request),
            "unsupported",
        )
        self.assertTrue(
            hooks._is_codex_compaction_capability_unsupported_error(response.exception)
        )
        self.assertFalse(hooks._is_route_recovery_poll_error(response.exception))
        self.assertFalse(hooks._should_return_route_recovery_stream(
            response.exception,
            request,
        ))
        self.assertFalse(hooks._DEPLOYMENT_COOLDOWNS)

    def test_responses_tool_search_bridge_patch_restores_custom_tool_calls(self) -> None:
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
                            "id": "call_patch",
                            "call_id": "call_patch",
                            "name": "apply_patch",
                            "arguments": '{"input":"*** Begin Patch"}',
                            "status": "completed",
                        }
                    ]
                )

        class LiteLLMCompletionStreamingIterator:
            def _queue_tool_call_delta_events(self):
                pass

            def _queue_final_tool_call_done_events(self):
                pass

        transform_module.LiteLLMCompletionResponsesConfig = LiteLLMCompletionResponsesConfig
        streaming_module.LiteLLMCompletionStreamingIterator = LiteLLMCompletionStreamingIterator
        modules = mock.patch.dict(sys.modules, {
            "litellm.responses": responses_module,
            "litellm.responses.litellm_completion_transformation": bridge_module,
            "litellm.responses.litellm_completion_transformation.transformation": transform_module,
            "litellm.responses.litellm_completion_transformation.streaming_iterator": streaming_module,
        })
        modules.start()
        self.addCleanup(modules.stop)

        hooks._install_responses_tool_search_bridge_patch()

        response = LiteLLMCompletionResponsesConfig.transform_chat_completion_response_to_responses_api_response(
            [],
            {
                "tools": [
                    {
                        "type": "function",
                        "name": "apply_patch",
                        "parameters": {"type": "object"},
                        hooks._RESPONSES_BRIDGE_CUSTOM_TOOL_KEY: True,
                    }
                ]
            },
            {},
        )
        dumped = [hooks._jsonable(item) for item in response.output]

        self.assertEqual(dumped[0]["type"], "custom_tool_call")
        self.assertEqual(dumped[0]["name"], "apply_patch")
        self.assertEqual(dumped[0]["input"], "*** Begin Patch")
        self.assertNotIn("arguments", dumped[0])

    async def test_legacy_chat_repairs_an_unknown_official_route_on_the_same_deployment(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        deployment = {
            "litellm_params": {"model": "deepseek/fixture"},
            "model_info": {"id": "official-route"},
        }
        calls = []

        class ProviderBadRequest(Exception):
            status_code = 400

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["model_info"] = deployment["model_info"].copy()

            async def make_call(self, original_function, *args, **kwargs):
                return await original_function(*args, **kwargs)

            async def _acompletion(self, **kwargs):
                calls.append(kwargs.copy())
                self._update_kwargs_with_deployment(deployment, kwargs)
                if len(calls) == 1:
                    error = ProviderBadRequest("thinking mode does not support tool_choice")
                    error.request = types.SimpleNamespace(
                        method="POST", url="https://api.deepseek.com/v1/chat/completions"
                    )
                    raise error
                return {"ok": True}

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        router = Router()

        result = await router.make_call(
            router._acompletion,
            model="fixture",
            messages=[{"role": "user", "content": "check"}],
            tool_choice="required",
            thinking={"type": "enabled"},
        )

        self.assertEqual({"ok": True}, result)
        self.assertEqual(2, len(calls))
        self.assertEqual("official-route", calls[1]["model"])
        self.assertEqual("auto", calls[1]["tool_choice"])
        self.assertEqual({"type": "enabled"}, calls[1]["thinking"])
        self.assertEqual(
            "official-route", hooks._request_surface_target_deployment_id(calls[1])
        )

    async def test_chat_gateway_retries_forced_choice_once_on_the_selected_deployment(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        deployment = {
            "litellm_params": {"model": "openai/fixture", "api_base": "https://relay.example/v1"},
            "model_info": {"id": "relay-route"},
        }
        calls = []

        class ProviderBadRequest(Exception):
            status_code = 400

        refusal = ProviderBadRequest(
            "Request field tool_choice cannot force a tool while thinking is enabled. "
            "Use auto or disable thinking."
        )
        refusal.request = types.SimpleNamespace(
            method="POST", url="https://relay.example/v1/chat/completions"
        )

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["model_info"] = deployment["model_info"].copy()

            async def make_call(self, original_function, *args, **kwargs):
                return await original_function(*args, **kwargs)

            async def _acompletion(self, **kwargs):
                calls.append(kwargs.copy())
                self._update_kwargs_with_deployment(deployment, kwargs)
                if kwargs["tool_choice"] != "auto" or retry_fails:
                    raise refusal
                return {"ok": True}

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()
        router = Router()
        tools = [{"type": "function", "function": {"name": "inspect", "parameters": {"type": "object"}}}]

        for choice in ("required", {"type": "function", "function": {"name": "inspect"}}):
            for retry_fails in (False, True):
                with self.subTest(choice=choice, retry_fails=retry_fails):
                    calls.clear()
                    request = dict(
                        model="fixture",
                        messages=[{"role": "user", "content": "inspect"}],
                        tools=tools, tool_choice=choice, reasoning_effort="high",
                        extra_body={"tool_choice": choice, "thinking": {"type": "enabled"}},
                    )
                    if retry_fails:
                        with self.assertRaises(ProviderBadRequest) as error:
                            await router.make_call(router._acompletion, **request)
                        self.assertIs(refusal, error.exception)
                    else:
                        self.assertEqual({"ok": True}, await router.make_call(router._acompletion, **request))
                    self.assertEqual([choice, "auto"], [call["tool_choice"] for call in calls])
                    self.assertEqual("relay-route", calls[1]["model"])
                    self.assertEqual("relay-route", hooks._request_surface_target_deployment_id(calls[1]))
                    self.assertIs(tools, calls[1]["tools"])
                    self.assertEqual("high", calls[1]["reasoning_effort"])
                    self.assertEqual({"thinking": {"type": "enabled"}}, calls[1]["extra_body"])

    async def test_selected_deployment_marker_patch_marks_failed_deployment_order(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["updated"] = True

            async def make_call(self, original_function, *args, **kwargs):
                response = original_function(*args, **kwargs)
                if hasattr(response, "__await__"):
                    return await response
                return response

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()

        router = Router()
        error = RuntimeError("rate limited")
        error.status_code = 429
        deployment = {
            "litellm_params": {"order": 1},
            "model_info": {"id": "order1-a"},
        }

        async def original_function(**kwargs):
            router._update_kwargs_with_deployment(deployment, kwargs)
            raise error

        with self.assertRaises(RuntimeError):
            await router.make_call(original_function, model="runtime-model-alias")

        self.assertEqual(error.failed_deployment_id, "order1-a")
        self.assertEqual(error.failed_deployment_order, 1)
        self.assertEqual(error.num_retries, 0)

    async def test_selected_deployment_marker_defaults_blank_order_to_one(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["updated"] = True

            async def make_call(self, original_function, *args, **kwargs):
                response = original_function(*args, **kwargs)
                if hasattr(response, "__await__"):
                    return await response
                return response

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()

        router = Router()
        error = RuntimeError("temporary upstream failure")
        error.status_code = 503
        deployment = {
            "litellm_params": {"order": ""},
            "model_info": {"id": "blank-order-a"},
        }

        async def original_function(**kwargs):
            router._update_kwargs_with_deployment(deployment, kwargs)
            raise error

        with self.assertRaises(RuntimeError):
            await router.make_call(original_function, model="runtime-model-alias")

        self.assertEqual(error.failed_deployment_id, "blank-order-a")
        self.assertEqual(error.failed_deployment_order, 1)
        self.assertEqual(error.num_retries, 0)

    async def test_selected_deployment_marker_defaults_missing_order_to_one(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["updated"] = True

            async def make_call(self, original_function, *args, **kwargs):
                response = original_function(*args, **kwargs)
                if hasattr(response, "__await__"):
                    return await response
                return response

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()

        router = Router()
        error = RuntimeError("temporary upstream failure")
        error.status_code = 503
        deployment = {
            "litellm_params": {},
            "model_info": {"id": "missing-order-a"},
        }

        async def original_function(**kwargs):
            router._update_kwargs_with_deployment(deployment, kwargs)
            raise error

        with self.assertRaises(RuntimeError):
            await router.make_call(original_function, model="runtime-model-alias")

        self.assertEqual(error.failed_deployment_id, "missing-order-a")
        self.assertEqual(error.failed_deployment_order, 1)
        self.assertEqual(error.num_retries, 0)

    async def test_selected_deployment_marker_preserves_litellm_params_order_after_original_update(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["model_info"] = deployment["model_info"].copy()
                kwargs["litellm_metadata"] = {
                    "model_info": deployment["model_info"].copy(),
                }

            async def make_call(self, original_function, *args, **kwargs):
                response = original_function(*args, **kwargs)
                if hasattr(response, "__await__"):
                    return await response
                return response

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()

        router = Router()
        error = RuntimeError("temporary upstream failure")
        error.status_code = 503
        deployment = {
            "litellm_params": {"model": "openai/gpt-image-2", "order": 2},
            "model_info": {
                "id": "image-order2",
                "route_key": "backup_provider / openai/gpt-image-2 / key=x-image / order=2",
            },
        }

        async def original_function(**kwargs):
            router._update_kwargs_with_deployment(deployment, kwargs)
            raise error

        with self.assertRaises(RuntimeError):
            await router.make_call(original_function, model="gpt-image-2")

        self.assertEqual(error.failed_deployment_id, "image-order2")
        self.assertEqual(error.failed_deployment_order, 2)
        self.assertEqual(error.num_retries, 0)

    async def test_make_call_replays_with_a_native_reasoning_shape(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._DEPLOYMENT_COOLDOWN_FILE_ENV,
                str(Path(directory) / "routing.json"),
            )
            router_module = types.ModuleType("litellm.router")

            deployment = {
                "litellm_params": {
                    "model": "openai/[次]gemini-3.8-flash",
                    "order": 0,
                },
                "model_info": {"id": "baa28073"},
            }

            class Router:
                def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                    kwargs["model_info"] = deployment["model_info"].copy()

                async def make_call(self, original_function, *args, **kwargs):
                    response = original_function(*args, **kwargs)
                    if hasattr(response, "__await__"):
                        return await response
                    return response

            router_module.Router = Router
            sys.modules["litellm.router"] = router_module
            hooks._install_selected_deployment_marker_patch()

            calls = []

            class ProviderBadRequest(Exception):
                status_code = 400

            def rejection() -> Exception:
                return ProviderBadRequest(
                    'OpenAIException - model "[次]gemini-3.8-flash" does not '
                    "have a known gemini thinking configuration"
                )

            async def original_function(**kwargs):
                calls.append(dict(kwargs))
                if "reasoning_effort" in kwargs:
                    raise rejection()
                return {"ok": True}

            router = Router()
            response = await router.make_call(
                original_function,
                model="gemini-3.8-flash",
                model_info={"id": "baa28073"},
                reasoning_effort="high",
                messages=[{"role": "user", "content": "hi"}],
            )

            self.assertEqual({"ok": True}, response)
            self.assertEqual(2, len(calls))
            self.assertEqual("high", calls[0]["reasoning_effort"])
            self.assertNotIn("reasoning_effort", calls[1])
            self.assertEqual(
                "high",
                calls[1]["extra_body"]["extra_body"]["google"]["thinking_config"][
                    "thinking_level"
                ],
            )
            state = hooks._reasoning_parameters_compat_cached(
                {"model_info": {"id": "baa28073"}}
            )
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual("google_thinking_level", state["mode"])

            # A non-Gemini route cannot use the native shape and keeps the
            # field-stripping replay.
            calls.clear()

            async def plain_original_function(**kwargs):
                calls.append(dict(kwargs))
                if "reasoning_effort" in kwargs:
                    raise ProviderBadRequest(
                        "invalid_request_error: model plain-model does not have a "
                        "known thinking configuration"
                    )
                return {"ok": True}

            response = await router.make_call(
                plain_original_function,
                model="plain-model",
                model_info={"id": "plain-route"},
                reasoning_effort="high",
            )

            self.assertEqual({"ok": True}, response)
            self.assertEqual(2, len(calls))
            self.assertNotIn("reasoning_effort", calls[1])
            self.assertNotIn("extra_body", calls[1])
            state = hooks._reasoning_parameters_compat_cached(
                {"model_info": {"id": "plain-route"}}
            )
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual("strip", state["mode"])

            # A gateway that also refuses the native shape falls back to the
            # strip replay, which is what the route then remembers.
            calls.clear()

            async def refusing_original_function(**kwargs):
                calls.append(dict(kwargs))
                if "reasoning_effort" in kwargs:
                    raise rejection()
                if "extra_body" in kwargs:
                    raise ProviderBadRequest(
                        'unsupported reasoning effort: "high"'
                    )
                return {"ok": True}

            response = await router.make_call(
                refusing_original_function,
                model="gemini-3.9-flash",
                model_info={"id": "fallback-route"},
                reasoning_effort="high",
            )

            self.assertEqual({"ok": True}, response)
            self.assertEqual(3, len(calls))
            self.assertNotIn("extra_body", calls[2])
            state = hooks._reasoning_parameters_compat_cached(
                {"model_info": {"id": "fallback-route"}}
            )
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual("strip", state["mode"])

            # Every replay failing surfaces the last error without looping.
            calls.clear()

            class Unrelated(Exception):
                status_code = 500

            async def failing_original_function(**kwargs):
                calls.append(dict(kwargs))
                if "reasoning_effort" in kwargs:
                    raise rejection()
                raise Unrelated("upstream exploded")

            with self.assertRaises(Unrelated):
                await router.make_call(
                    failing_original_function,
                    model="gemini-3.8-flash",
                    model_info={"id": "baa28073"},
                    reasoning_effort="high",
                )
            self.assertEqual(3, len(calls))

            # An ordinary request/format 400 on the same route is not a
            # reasoning-parameter problem and keeps the standard error path.
            calls.clear()

            class PlainBadRequest(Exception):
                status_code = 400

            async def rejecting_original_function(**kwargs):
                calls.append(dict(kwargs))
                raise PlainBadRequest("invalid_request_error: messages must not be empty")

            with self.assertRaises(PlainBadRequest):
                await router.make_call(
                    rejecting_original_function,
                    model="gemini-3.8-flash",
                    model_info={"id": "baa28073"},
                    reasoning_effort="high",
                )
            self.assertEqual(1, len(calls))

    async def test_dispatch_omits_a_context_sized_output_budget_on_its_first_call(self) -> None:
        """The first provider call does not forward a context-sized ceiling."""

        hooks, _ = load_hook_module()
        self.set_env(hooks._REASONING_PARAMETERS_COMPAT_TTL_SECONDS_ENV, "0")
        calls = []

        async def dispatch(**kwargs):
            calls.append(dict(kwargs))
            return {"ok": True}

        request = {
            "model": "openai/MiniMax-M4",
            "max_output_tokens": 666749,
            "model_info": {"id": "falcon-first-call"},
        }
        response = await hooks._call_deployment_with_reasoning_parameters_compat(
            dispatch,
            request,
        )

        self.assertEqual({"ok": True}, response)
        self.assertEqual(1, len(calls))
        self.assertNotIn("max_output_tokens", calls[0])

        calls.clear()
        explicit = {
            "model": "openai/MiniMax-M4",
            "max_output_tokens": 4096,
            "model_info": {"id": "configured-first-call"},
        }
        await hooks._call_deployment_with_reasoning_parameters_compat(
            dispatch,
            explicit,
        )
        self.assertEqual(4096, calls[0]["max_output_tokens"])

    async def test_make_call_hands_a_refused_thinking_replay_back_with_its_text(self) -> None:
        """A refused thinking replay is answered on the same route, once.

        Measured against api.deepseek.com: a replayed history that carries a
        tool call is refused with HTTP 400 ``the `reasoning_text` in the
        thinking mode must be passed back to the api`` unless every reasoning
        item still passes text back -- and a client keeps only the encrypted
        blob, so every such turn was refused on the group's fastest route and
        advanced to a sibling that answered the same history (a 3 s relay taking
        the place of a 160 ms route).  The refusal is about this body, so the
        same route is asked again with a placeholder for the thinking it lost,
        and the route that answers it is remembered.
        """

        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "routing.json"
            self.set_env(hooks._DEPLOYMENT_COOLDOWN_FILE_ENV, str(state_path))
            replay_module = hooks._reasoning_replay_module
            replay_module._REQUIREMENTS.clear()
            replay_module._REQUIREMENTS_LOADED_AT = 0.0

            router_module = types.ModuleType("litellm.router")

            class Router:
                def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                    kwargs["model_info"] = deployment["model_info"].copy()

                async def make_call(self, original_function, *args, **kwargs):
                    response = original_function(*args, **kwargs)
                    if hasattr(response, "__await__"):
                        return await response
                    return response

            router_module.Router = Router
            sys.modules["litellm.router"] = router_module
            hooks._install_selected_deployment_marker_patch()

            calls = []

            class ThinkingReplayRefused(Exception):
                status_code = 400

                def __init__(self) -> None:
                    super().__init__(
                        'litellm.BadRequestError: OpenAIException - {"error":{"message":'
                        '"The `reasoning_text` in the thinking mode must be passed '
                        'back to the API.","type":"invalid_request_error"}}'
                    )

            def refuses(items) -> bool:
                # The current endpoint treats empty or whitespace-only
                # ``reasoning_text`` as absent; a visible non-blank marker is
                # required.
                for item in items:
                    if not isinstance(item, dict) or item.get("type") != "reasoning":
                        continue
                    parts = item.get("content") or []
                    if not any(
                        isinstance(part, dict)
                        and isinstance(part.get("text"), str)
                        and part["text"].strip()
                        for part in parts
                    ):
                        return True
                return False

            encrypted = {
                "type": "reasoning",
                "id": "rs_1",
                "summary": [],
                "encrypted_content": "opaque-blob",
            }
            readable = {
                "type": "reasoning",
                "id": "rs_2",
                "summary": [],
                "content": [{"type": "reasoning_text", "text": "mine"}],
            }
            tool_call = {
                "type": "function_call",
                "call_id": "call_1",
                "name": "ls",
                "arguments": "{}",
            }
            tool_output = {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "a.txt",
            }
            replay = [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "ls"}],
                },
                encrypted,
                readable,
                tool_call,
                tool_output,
            ]

            async def original_function(**kwargs):
                calls.append(dict(kwargs))
                if refuses(kwargs["input"]):
                    raise ThinkingReplayRefused()
                return {"ok": True}

            router = Router()
            response = await router.make_call(
                original_function,
                model="deepseek-v4.1-flash",
                model_info={"id": "ce96bf46"},
                input=replay,
            )

            self.assertEqual({"ok": True}, response)
            self.assertEqual(2, len(calls))
            # The refused body is the client's own replay, untouched.
            self.assertIs(encrypted, calls[0]["input"][1])
            self.assertNotIn("content", calls[0]["input"][1])
            # The retry carries a readable placeholder on that one item: the
            # item that already had text, and every non-reasoning item, are the
            # objects the client sent.
            repaired_input = calls[1]["input"]
            self.assertEqual("opaque-blob", repaired_input[1]["encrypted_content"])
            self.assertEqual(
                [{"type": "reasoning_text", "text": replay_module.REASONING_TEXT_PLACEHOLDER}],
                repaired_input[1]["content"],
            )
            self.assertIs(readable, repaired_input[2])
            self.assertIs(tool_call, repaired_input[3])
            self.assertIs(tool_output, repaired_input[4])
            self.assertTrue(
                calls[1]["litellm_metadata"][replay_module.RETRY_METADATA_KEY]
            )

            # The route answered the repaired body, so the requirement is
            # remembered for the first attempt of the next turn -- including for
            # a worker that only ever sees the shared file.
            self.assertTrue(
                replay_module._recorded_replay_requirement(
                    {"model_info": {"id": "ce96bf46"}, "input": []}
                )
            )
            self.assertIn(
                "reasoning_text_replay", runtime_store.read_document(state_path)
            )
            replay_module._REQUIREMENTS.clear()
            replay_module._REQUIREMENTS_LOADED_AT = 0.0
            self.assertTrue(
                replay_module._recorded_replay_requirement(
                    {"model_info": {"id": "ce96bf46"}, "input": []}
                )
            )
            # A requirement belongs to the route *and its wire*: a fact learned
            # from a Responses replay never rewrites the Chat one.
            self.assertFalse(
                replay_module._recorded_replay_requirement(
                    {"model_info": {"id": "ce96bf46"}, "messages": []}
                )
            )
            pre_call = replay_module._with_recorded_replay_repair(
                {
                    "model": "deepseek-v4.1-flash",
                    "model_info": {"id": "ce96bf46"},
                    "input": [encrypted, tool_call],
                }
            )
            self.assertIsNotNone(pre_call)
            assert pre_call is not None
            self.assertEqual(
                [{"type": "reasoning_text", "text": replay_module.REASONING_TEXT_PLACEHOLDER}],
                pre_call["input"][0]["content"],
            )
            # ... and only for that route.
            self.assertIsNone(
                replay_module._with_recorded_replay_repair(
                    {
                        "model": "deepseek-v4.1-flash",
                        "model_info": {"id": "some-other-route"},
                        "input": [encrypted],
                    }
                )
            )

            # The thinking this router itself published as a ``summary`` is the
            # text to replay.  A native route's answer delivers thinking as
            # ``summary`` and strips the raw ``content`` part, so a client
            # replays a summary and no content -- measured on the real route:
            # refused, while the summary holds the model's actual words.
            # Moving that text onto ``content[].reasoning_text`` replays the
            # turn honestly instead of inserting a placeholder.
            calls.clear()
            summary_replay = [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "ls"}],
                },
                {
                    "type": "reasoning",
                    "id": "rs_summary",
                    "status": "completed",
                    "summary": [
                        {"type": "summary_text", "text": "I should run ls first."}
                    ],
                    "encrypted_content": "opaque-blob",
                },
                tool_call,
                tool_output,
            ]
            response = await router.make_call(
                original_function,
                model="deepseek-v4.1-flash",
                model_info={"id": "ce96bf46"},
                input=summary_replay,
            )
            self.assertEqual({"ok": True}, response)
            # The route has already answered a repaired replay above, so this
            # turn is repaired *before* it is sent and is never refused: what
            # matters is what left the proxy, not how many times it left.
            self.assertEqual(
                [{"type": "reasoning_text", "text": "I should run ls first."}],
                calls[-1]["input"][1]["content"],
            )
            self.assertEqual("opaque-blob", calls[-1]["input"][1]["encrypted_content"])
            self.assertEqual(
                [{"type": "summary_text", "text": "I should run ls first."}],
                calls[-1]["input"][1]["summary"],
            )

            # A route that refuses the repaired body too has answered about
            # something else, and the marker stops the same bytes being sent a
            # third time.
            calls.clear()

            async def always_refuses(**kwargs):
                calls.append(dict(kwargs))
                raise ThinkingReplayRefused()

            with self.assertRaises(ThinkingReplayRefused):
                await router.make_call(
                    always_refuses,
                    model="deepseek-v4.1-flash",
                    model_info={"id": "another-route"},
                    input=replay,
                )
            self.assertEqual(2, len(calls))

            # A turn the client kept no thinking for at all -- a history
            # restored from a summary, or a client that never stored the item --
            # is answered by inserting one.  Measured against the same upstream:
            # the history without it is refused, and the same history with the
            # placeholder inserted answers a full streamed turn (usage, thinking
            # frames, text).
            calls.clear()

            async def no_thinking_original_function(**kwargs):
                calls.append(dict(kwargs))
                kinds = [
                    item.get("type")
                    for item in kwargs.get("input") or []
                    if isinstance(item, dict)
                ]
                if "function_call" in kinds:
                    position = kinds.index("function_call")
                    if "reasoning" not in kinds[:position]:
                        raise ThinkingReplayRefused()
                return {"ok": True}

            bare_replay = [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "ls"}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                },
                {
                    "type": "function_call",
                    "call_id": "call_9",
                    "name": "ls",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_9",
                    "output": "a.txt",
                },
            ]
            response = await router.make_call(
                no_thinking_original_function,
                model="deepseek-v4.1-flash",
                model_info={"id": "bare-route"},
                input=bare_replay,
            )
            self.assertEqual({"ok": True}, response)
            self.assertEqual(2, len(calls))
            self.assertEqual(
                ["message", "message", "function_call", "function_call_output"],
                [
                    item.get("type") or item.get("role")
                    for item in calls[0]["input"]
                ],
            )
            # The item opens the turn, before the assistant message: with a
            # ``tools`` declaration the upstream refuses it beside the
            # ``function_call`` (measured on the real route).
            inserted = calls[1]["input"][1]
            self.assertEqual("reasoning", inserted["type"])
            self.assertEqual(
                replay_module.REASONING_TEXT_PLACEHOLDER,
                inserted["content"][0]["text"],
            )
            self.assertIn("call_9", inserted["id"])
            self.assertEqual("message", calls[1]["input"][2]["type"])
            self.assertEqual("function_call", calls[1]["input"][3]["type"])
            # Repairing the same body twice says the same thing: the id is
            # derived from the tool call, so one turn is never two.
            self.assertIsNone(
                replay_module.with_reasoning_text_replay(
                    {"input": calls[1]["input"]}
                )
            )

            # A replay can contain progress messages without a tool call or
            # a saved reasoning item. The official Responses wire refuses it
            # when tools are declared, and accepts one item opening the segment.
            calls.clear()
            progress_replay = [
                {"role": "user", "content": "start"},
                {"type": "message", "role": "assistant", "content": "checking"},
                {"type": "message", "role": "assistant", "content": "continuing"},
                {"role": "user", "content": "continue"},
                {"role": "assistant", "content": "checking again"},
            ]

            async def progress_original_function(**kwargs):
                calls.append(dict(kwargs))
                items = kwargs["input"]
                for index, item in enumerate(items):
                    if item.get("role") == "assistant" and index in (1, 4):
                        raise ThinkingReplayRefused()
                return {"ok": True}

            response = await router.make_call(
                progress_original_function,
                model="deepseek-v4.1-flash",
                model_info={"id": "progress-route"},
                api_base="https://api.deepseek.com/v1",
                input=progress_replay,
            )
            self.assertEqual({"ok": True}, response)
            self.assertEqual(2, len(calls))
            self.assertEqual(progress_replay, calls[0]["input"])
            repaired = calls[1]["input"]
            self.assertEqual(["reasoning", "reasoning"], [
                item["type"] for item in repaired if item.get("type") == "reasoning"
            ])
            self.assertNotEqual(repaired[1]["id"], repaired[5]["id"])
            self.assertIs(progress_replay[1], repaired[2])
            self.assertIs(progress_replay[4], repaired[6])
            self.assertIsNone(replay_module.with_reasoning_text_replay({"input": repaired}))

            # The Chat wire of the same route refuses the same absence under
            # its own spelling, and ``reasoning_content: ""`` answers there.
            calls.clear()

            async def chat_original_function(**kwargs):
                calls.append(dict(kwargs))
                for message in kwargs.get("messages") or []:
                    if (
                        isinstance(message, dict)
                        and message.get("role") == "assistant"
                        and "reasoning_content" not in message
                    ):
                        raise ThinkingReplayRefused()
                return {"ok": True}

            chat_replay = [
                {"role": "user", "content": "ls"},
                {"role": "assistant", "content": "checking"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "ls", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "a.txt"},
            ]
            response = await router.make_call(
                chat_original_function,
                model="deepseek-v4.1-flash",
                model_info={"id": "chat-route"},
                api_base="https://api.deepseek.com/v1",
                messages=chat_replay,
            )
            self.assertEqual({"ok": True}, response)
            self.assertEqual(2, len(calls))
            self.assertNotIn("reasoning_content", calls[0]["messages"][1])
            self.assertEqual("", calls[1]["messages"][1]["reasoning_content"])
            self.assertEqual("", calls[1]["messages"][2]["reasoning_content"])
            self.assertEqual("ls", calls[1]["messages"][0]["content"])

            # An ordinary 400 is not the thinking-replay contract and keeps its
            # own reading: no second request, no rewritten body.
            calls.clear()

            class PlainBadRequest(Exception):
                status_code = 400

            async def rejecting_original_function(**kwargs):
                calls.append(dict(kwargs))
                raise PlainBadRequest("invalid_request_error: unknown field 'foo'")

            with self.assertRaises(PlainBadRequest):
                await router.make_call(
                    rejecting_original_function,
                    model="deepseek-v4.1-flash",
                    model_info={"id": "ce96bf46"},
                    input=replay,
                )
            self.assertEqual(1, len(calls))

    async def test_public_image_generation_reuses_common_fallback_path(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_utils_module = types.ModuleType("litellm.router_utils")
        fallback_handlers_module = types.ModuleType(
            "litellm.router_utils.fallback_event_handlers"
        )
        seen = {"fallbacks": [], "original_common_called": False}

        async def run_async_fallback(*args, **kwargs):
            seen["fallbacks"].append(kwargs["fallback_model_group"])
            return "image-peer-response"

        fallback_handlers_module.run_async_fallback = run_async_fallback

        class Router:
            max_fallbacks = 8
            num_retries = 0

            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "x-pro"},
                    },
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "r-pro"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "x-image"},
                    },
                ]

            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["updated"] = True

            async def make_call(self, original_function, *args, **kwargs):
                response = original_function(*args, **kwargs)
                if hasattr(response, "__await__"):
                    return await response
                return response

            async def async_function_with_retries(self, *args, **kwargs):
                original_function = kwargs.pop("original_function")
                return await self.make_call(original_function, *args, **kwargs)

            async def async_function_with_fallbacks(self, *args, **kwargs):
                model_group = kwargs.get("model")
                try:
                    return await self.async_function_with_retries(*args, **kwargs)
                except Exception as exc:
                    return await self.async_function_with_fallbacks_common_utils(
                        exc,
                        False,
                        None,
                        None,
                        None,
                        model_group,
                        args,
                        kwargs,
                    )

            async def async_function_with_fallbacks_common_utils(
                self,
                e,
                disable_fallbacks,
                fallbacks,
                context_window_fallbacks,
                content_policy_fallbacks,
                model_group,
                args,
                kwargs,
            ):
                seen["original_common_called"] = True
                raise e

            async def aimage_generation(self, prompt, model, **kwargs):
                kwargs["model"] = model
                kwargs["prompt"] = prompt
                kwargs["original_function"] = self._aimage_generation
                kwargs["num_retries"] = kwargs.get("num_retries", self.num_retries)
                kwargs.setdefault("metadata", {}).update({"model_group": model})
                return await self.async_function_with_fallbacks(**kwargs)

            async def _aimage_generation(self, prompt, model, **kwargs):
                deployment = {
                    "model_name": model,
                    "litellm_params": {
                        "model": "openai/gpt-image-2",
                        "api_base": "https://headers.example/v1",
                        "order": 1,
                    },
                    "model_info": {
                        "id": "x-pro",
                        "provider": "compat_provider",
                        "api_key_name": "x-pro",
                    },
                }
                self._update_kwargs_with_deployment(deployment, kwargs)
                error = RuntimeError("No available compatible accounts")
                error.status_code = 503
                raise error

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        sys.modules["litellm.router_utils"] = router_utils_module
        sys.modules["litellm.router_utils.fallback_event_handlers"] = fallback_handlers_module
        hooks._install_selected_deployment_marker_patch()
        hooks._install_order_peer_failover_patch()

        response = await Router().aimage_generation("draw", "gpt-image-2")

        self.assertEqual(response, "image-peer-response")
        self.assertFalse(seen["original_common_called"])
        self.assertEqual(
            seen["fallbacks"],
            [
                [
                    {
                        "model": "gpt-image-2",
                        "_target_order": 1,
                        "_excluded_deployment_ids": ["x-pro"],
                        hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["r-pro"],
                    }
                ]
            ],
        )

    def test_selected_deployment_marker_patch_applies_browser_headers_after_original_update(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["litellm_metadata"] = {
                    "api_base": deployment["litellm_params"]["api_base"],
                    "model_info": deployment["model_info"].copy(),
                }
                kwargs["original_update_called"] = True

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module

        original_remember = hooks._remember_selected_deployment_for_request

        def noop_remember_selected_deployment_for_request(request_kwargs, deployment):
            return None

        hooks._remember_selected_deployment_for_request = (
            noop_remember_selected_deployment_for_request
        )
        self.addCleanup(
            setattr,
            hooks,
            "_remember_selected_deployment_for_request",
            original_remember,
        )

        hooks._install_selected_deployment_marker_patch()

        router = Router()
        deployment = {
            "litellm_params": {
                "api_base": "https://headers.example/v1",
                "model": "openai/gpt-image-2",
                "order": 1,
            },
            "model_info": {"id": "compat_provider-x-pro", "order": 1},
        }
        kwargs = {"extra_headers": {"X-Trace": "keep-me"}}

        router._update_kwargs_with_deployment(deployment, kwargs)

        self.assertTrue(kwargs["original_update_called"])
        self.assertEqual(kwargs["extra_headers"]["X-Trace"], "keep-me")
        self.assertIn("Mozilla/5.0", kwargs["extra_headers"]["User-Agent"])
        self.assertEqual(
            kwargs["extra_headers"]["Accept"], "application/json, text/plain, */*"
        )
        self.assertEqual(kwargs["litellm_metadata"]["api_base"], "https://headers.example/v1")

    def test_selected_deployment_marker_applies_browser_headers_from_retry_marker(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["litellm_metadata"] = {
                    "api_base": deployment["litellm_params"]["api_base"],
                    "model_info": deployment["model_info"].copy(),
                }

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()

        router = Router()
        deployment = {
            "litellm_params": {
                "api_base": "https://api.image.example/v1",
                "model": "openai/gpt-image-2",
                "order": 1,
            },
            "model_info": {
                "id": "image-provider-x-image",
            },
        }
        kwargs = {
            "call_type": "aimage_generation",
            "litellm_metadata": {
                hooks._BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY: True,
            },
            "extra_headers": {"User-Agent": "codex-local/1.2.3"},
        }

        router._update_kwargs_with_deployment(deployment, kwargs)

        self.assertIn("Mozilla/5.0", kwargs["extra_headers"]["User-Agent"])
        self.assertEqual(
            kwargs["extra_headers"]["Accept"], "application/json, text/plain, */*"
        )
        self.assertEqual(kwargs["extra_headers"]["Accept-Language"], "en-US,en;q=0.9")

    async def test_cloudflare_browser_signature_error_retries_with_browser_headers(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_utils_module = types.ModuleType("litellm.router_utils")
        fallback_handlers_module = types.ModuleType(
            "litellm.router_utils.fallback_event_handlers"
        )
        seen = {"fallback_kwargs": None, "original_called": False}

        async def run_async_fallback(*args, **kwargs):
            seen["fallback_kwargs"] = kwargs
            return "browser-retry-response"

        fallback_handlers_module.run_async_fallback = run_async_fallback

        class Router:
            max_fallbacks = 8

            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "browser-blocked-image"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "backup-x-image"},
                    },
                ]

            async def async_function_with_fallbacks_common_utils(
                self,
                e,
                disable_fallbacks,
                fallbacks,
                context_window_fallbacks,
                content_policy_fallbacks,
                model_group,
                args,
                kwargs,
            ):
                seen["original_called"] = True
                return "unexpected-original"

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        sys.modules["litellm.router_utils"] = router_utils_module
        sys.modules["litellm.router_utils.fallback_event_handlers"] = fallback_handlers_module
        hooks._install_order_peer_failover_patch()

        error = RuntimeError(
            "Cloudflare Error 1010: Access denied. The site owner has blocked access based on your browser's signature."
        )
        error.status_code = 403
        error.failed_deployment_id = "browser-blocked-image"
        error.failed_deployment_order = 1

        response = await Router().async_function_with_fallbacks_common_utils(
            error,
            False,
            None,
            None,
            None,
            "gpt-image-2",
            (),
            {
                "model": "gpt-image-2",
                "call_type": "aimage_generation",
                "metadata": {"model_group": "gpt-image-2"},
                "extra_headers": {"User-Agent": "codex-local/1.2.3"},
            },
        )

        self.assertEqual(response, "browser-retry-response")
        self.assertFalse(seen["original_called"])
        fallback_kwargs = seen["fallback_kwargs"]
        self.assertIsNotNone(fallback_kwargs)
        assert fallback_kwargs is not None
        self.assertIn("Mozilla/5.0", fallback_kwargs["extra_headers"]["User-Agent"])
        self.assertEqual(
            fallback_kwargs["fallback_model_group"],
            [{"model": "gpt-image-2", "_target_order": 1}],
        )
        self.assertNotIn("_excluded_deployment_ids", fallback_kwargs)

    async def test_make_call_does_not_mark_cloudflare_browser_signature_before_header_retry(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _update_kwargs_with_deployment(self, deployment, kwargs, function_name=None):
                kwargs["model_info"] = deployment["model_info"].copy()

            async def make_call(self, original_function, *args, **kwargs):
                deployment = {
                    "model_info": {"id": "browser-blocked-image", "order": 1},
                }
                self._update_kwargs_with_deployment(deployment, kwargs)
                return await original_function(**kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_selected_deployment_marker_patch()

        error = RuntimeError(
            "Cloudflare Error 1010: Access denied. The site owner has blocked access based on your browser's signature."
        )
        error.status_code = 403

        async def original_function(**kwargs):
            raise error

        with self.assertRaises(RuntimeError):
            await Router().make_call(original_function)

        self.assertIsNone(getattr(error, "failed_deployment_id", None))
        self.assertFalse(hasattr(error, "excluded_deployment_ids"))

    async def test_generic_helper_retries_cloudflare_browser_signature_with_headers(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        attempts = []

        class Router:
            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                kwargs["model"] = model
                return await original_generic_function(**kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        async def original_generic_function(**kwargs):
            attempts.append(kwargs.copy())
            if len(attempts) == 1:
                error = RuntimeError(
                    "Cloudflare Error 1010: Access denied. The site owner has blocked access based on your browser's signature."
                )
                error.status_code = 403
                raise error
            return {"ok": True}

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "gpt-image-2",
            original_generic_function,
            call_type="aimage_generation",
            extra_headers={"User-Agent": "codex-local/1.2.3"},
        )

        self.assertEqual(response, {"ok": True})
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["extra_headers"], {"User-Agent": "codex-local/1.2.3"})
        self.assertIn("Mozilla/5.0", attempts[1]["extra_headers"]["User-Agent"])
        self.assertEqual(
            attempts[1]["extra_headers"]["Accept"],
            "application/json, text/plain, */*",
        )
        self.assertTrue(
            attempts[1]["litellm_metadata"][
                hooks._BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY
            ]
        )

    def test_browser_compatible_headers_replace_non_browser_user_agent(self) -> None:
        hooks, _ = load_hook_module()
        updated = hooks._with_browser_compatible_headers(
            {
                "litellm_metadata": {"api_base": "https://headers.example/v1"},
                "extra_headers": {"User-Agent": "Python-urllib/3.9"},
            }
        )

        self.assertIsNotNone(updated)
        self.assertIn("Mozilla/5.0", updated["extra_headers"]["User-Agent"])
        self.assertEqual(
            updated["extra_headers"]["Accept"], "application/json, text/plain, */*"
        )

    def test_selected_deployment_marker_overrides_target_order_for_failure_marking(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "model": "default-chat",
            "_target_order": 2,
            "model_info": {
                "id": "backup_provider-x-plus",
                "order": 2,
                "route_key": "backup_provider / openai/default-chat / key=x-plus / order=2",
            },
        }
        selected_deployment = {
            "litellm_params": {"order": 3, "model": "openai/default-chat"},
            "model_info": {
                "id": "compat_provider-x-pro",
                "route_key": "compat_provider / openai/default-chat / key=x-pro / order=3",
            },
        }

        hooks._remember_selected_deployment_for_request(
            request_kwargs,
            selected_deployment,
        )
        error = RuntimeError("upstream 502")
        error.status_code = 502
        hooks._mark_exception_for_deployment_failover(error, request_kwargs)

        self.assertEqual(error.failed_deployment_id, "compat_provider-x-pro")
        self.assertEqual(error.failed_deployment_order, 3)
        self.assertEqual(
            error.failed_deployment_route_key,
            "compat_provider / openai/default-chat / key=x-pro / order=3",
        )

    def test_existing_failure_identity_wins_over_stale_selected_marker(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "model": "default-chat",
            "model_info": {
                "id": "route-a",
                "order": 0,
                "route_key": "provider-a / openai/default-chat / key=a / order=0",
            },
        }
        # This is the stale marker LiteLLM can leave on the request copy after
        # it has already selected the next route.
        hooks._remember_selected_deployment_for_request(
            request_kwargs,
            {
                "litellm_params": {"order": 0, "model": "openai/default-chat"},
                "model_info": {
                    "id": "route-a",
                    "route_key": "provider-a / openai/default-chat / key=a / order=0",
                },
            },
        )
        error = RuntimeError("upstream 503")
        error.status_code = 503
        error.failed_deployment_id = "route-b"
        error.failed_deployment_route_key = (
            "provider-b / openai/default-chat / key=b / order=1"
        )
        hooks._mark_same_deployment_retry_exhausted(error)

        hooks._mark_exception_for_deployment_failover(error, request_kwargs)

        self.assertEqual(error.failed_deployment_id, "route-b")
        self.assertEqual(error.failed_deployment_order, 1)
        self.assertEqual(
            error.failed_deployment_route_key,
            "provider-b / openai/default-chat / key=b / order=1",
        )
        self.assertEqual(request_kwargs["model_info"]["id"], "route-a")
        self.assertEqual(request_kwargs["_excluded_deployment_ids"], ["route-b"])

    def test_existing_failure_identity_advances_to_the_next_route_order(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "model": "runtime-model-alias",
            "model_info": {"id": "route-a", "order": 0},
        }
        hooks._remember_selected_deployment_for_request(
            request_kwargs,
            {
                "litellm_params": {"order": 0},
                "model_info": {"id": "route-a"},
            },
        )
        error = RuntimeError("upstream 503")
        error.status_code = 503
        error.failed_deployment_id = "route-b"
        error.failed_deployment_route_key = "provider-b / model / order=1"

        hooks._mark_exception_for_deployment_failover(error, request_kwargs)

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {"litellm_params": {"order": 0}, "model_info": {"id": "route-a"}},
                    {"litellm_params": {"order": 1}, "model_info": {"id": "route-b"}},
                    {"litellm_params": {"order": 2}, "model_info": {"id": "route-c"}},
                ]

        entry = hooks._ordered_deployment_fallback_entry(
            Router(), error, request_kwargs
        )

        self.assertEqual(entry["_target_order"], 2)
        self.assertEqual(entry["_excluded_deployment_ids"], ["route-b"])
        self.assertEqual(
            entry[hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY], ["route-c"]
        )

    async def test_same_order_peer_fallback_entry_excludes_failed_deployment(self) -> None:
        hooks, _ = load_hook_module()

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                self.seen_model_name = model_name
                self.seen_team_id = team_id
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "order1-a"},
                    },
                    {
                        "litellm_params": {},
                        "model_info": {"id": "order1-b"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "order2-c"},
                    },
                ]

        router = Router()
        error = RuntimeError("upstream 503")
        error.status_code = 503
        error.failed_deployment_id = "order1-a"
        error.failed_deployment_order = 1

        entry = hooks._ordered_deployment_fallback_entry(
            router,
            error,
            {
                "model": "runtime-model-alias",
                "metadata": {"user_api_key_team_id": "team-a"},
            },
        )

        self.assertEqual(
            entry,
            {
                "model": "runtime-model-alias",
                "_target_order": 1,
                "_excluded_deployment_ids": ["order1-a"],
                hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["order1-b"],
            },
        )
        self.assertEqual(router.seen_model_name, "runtime-model-alias")

    async def test_constrained_no_healthy_error_recovers_verified_same_order_peer(self) -> None:
        hooks, _ = load_hook_module()

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "primary-a"},
                    },
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "peer-b"},
                    },
                ]

        error = RuntimeError(
            "You passed in model=default-chat. There are no healthy deployments for this model."
        )
        error.status_code = 400
        error.failed_deployment_order = 1

        entry = hooks._ordered_deployment_fallback_entry(
            Router(),
            error,
            {
                "model": "default-chat",
                "_target_order": 1,
                "_excluded_deployment_ids": ["primary-a"],
            },
        )

        self.assertEqual(
            entry,
            {
                "model": "default-chat",
                "_target_order": 1,
                "_excluded_deployment_ids": ["primary-a"],
                hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["peer-b"],
            },
        )

    async def test_rate_limit_advances_to_same_order_peer_after_same_route_budget(self) -> None:
        hooks, _ = load_hook_module()

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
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

        error = RuntimeError("rate limit exceeded; retry after 10 seconds")
        error.status_code = 429
        error.failed_deployment_id = "order1-a"
        error.failed_deployment_order = 1

        entry = hooks._ordered_deployment_fallback_entry(
            Router(),
            error,
            {"model": "runtime-model-alias"},
        )

        self.assertEqual(
            entry,
            {
                "model": "runtime-model-alias",
                "_target_order": 1,
                "_excluded_deployment_ids": ["order1-a"],
                hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["order1-b"],
            },
        )

    async def test_routing_constraint_patch_filters_excluded_deployments_for_sync_route(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {"model_info": {"id": "order1-a"}},
                    {"model_info": {"id": "order1-b"}},
                    {"model_info": {"id": "order2-c"}},
                ]

            def get_available_deployment(self, model, request_kwargs=None):
                return self._get_all_deployments(model)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_routing_constraint_patch()

        deployments = Router().get_available_deployment(
            "runtime-model-alias",
            request_kwargs={"_excluded_deployment_ids": ["order1-a"]},
        )

        self.assertEqual(
            [deployment["model_info"]["id"] for deployment in deployments],
            ["order1-b", "order2-c"],
        )

    async def test_sync_selection_uses_verified_same_order_peer_after_litellm_health_rejection(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        deployments = [
            {
                "litellm_params": {"order": 1, "model": "openai/primary"},
                "model_info": {"id": "primary-a"},
            },
            {
                "litellm_params": {"order": 1, "model": "openai/peer"},
                "model_info": {"id": "peer-b"},
            },
        ]

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return list(deployments)

            def get_available_deployment(self, model, request_kwargs=None):
                error = RuntimeError(
                    "You passed in model=default-chat. There are no healthy deployments for this model."
                )
                error.status_code = 400
                raise error

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_routing_constraint_patch()
        request_kwargs = {
            "model": "default-chat",
            "_target_order": 1,
            "_excluded_deployment_ids": ["primary-a"],
            hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["peer-b"],
        }

        selected = Router().get_available_deployment(
            "default-chat",
            request_kwargs=request_kwargs,
        )

        self.assertEqual(selected["model_info"]["id"], "peer-b")
        self.assertNotIn(hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY, request_kwargs)

    async def test_async_selection_uses_verified_same_order_peer_after_litellm_health_rejection(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        deployments = [
            {
                "litellm_params": {"order": 1, "model": "openai/primary"},
                "model_info": {"id": "primary-a"},
            },
            {
                "litellm_params": {"order": 1, "model": "openai/peer"},
                "model_info": {"id": "peer-b"},
            },
        ]

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return list(deployments)

            async def async_get_available_deployment(self, model, request_kwargs):
                error = RuntimeError(
                    "You passed in model=default-chat. There are no healthy deployments for this model."
                )
                error.status_code = 400
                raise error

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_routing_constraint_patch()
        request_kwargs = {
            "model": "default-chat",
            "_target_order": 1,
            "_excluded_deployment_ids": ["primary-a"],
            hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["peer-b"],
        }

        selected = await Router().async_get_available_deployment(
            "default-chat",
            request_kwargs,
        )

        self.assertEqual(selected["model_info"]["id"], "peer-b")
        self.assertNotIn(hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY, request_kwargs)

    def test_sync_selection_uses_unique_cooling_candidate_for_fresh_request(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        router_module = types.ModuleType("litellm.router")
        deployment = {
            "litellm_params": {"order": 1, "model": "openai/only"},
            "model_info": {"id": "only-route"},
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            def get_available_deployment(self, model, request_kwargs=None):
                error = RuntimeError(
                    "You passed in model=default-chat. There are no healthy deployments for this model."
                )
                error.status_code = 400
                raise error

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_routing_constraint_patch()
        cooldown_error = RuntimeError("upstream route failure")
        cooldown_error.status_code = 503
        hooks._mark_exception_for_deployment_failover(
            cooldown_error,
            {
                "model": "default-chat",
                "litellm_params": deployment["litellm_params"],
                "model_info": deployment["model_info"],
            },
        )

        selected = Router().get_available_deployment(
            "default-chat",
            request_kwargs={"model": "default-chat"},
        )

        self.assertEqual(selected["model_info"]["id"], "only-route")

    async def test_async_selection_uses_unique_cooling_candidate_for_fresh_request(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        router_module = types.ModuleType("litellm.router")
        deployment = {
            "litellm_params": {"order": 1, "model": "openai/only"},
            "model_info": {"id": "only-route"},
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            async def async_get_available_deployment(self, model, request_kwargs):
                error = RuntimeError(
                    "You passed in model=default-chat. There are no healthy deployments for this model."
                )
                error.status_code = 400
                raise error

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_routing_constraint_patch()
        cooldown_error = RuntimeError("upstream route failure")
        cooldown_error.status_code = 503
        hooks._mark_exception_for_deployment_failover(
            cooldown_error,
            {
                "model": "default-chat",
                "litellm_params": deployment["litellm_params"],
                "model_info": deployment["model_info"],
            },
        )

        selected = await Router().async_get_available_deployment(
            "default-chat",
            {"model": "default-chat"},
        )

        self.assertEqual(selected["model_info"]["id"], "only-route")

    async def test_async_selection_of_an_all_cooling_group_serves_the_router_a_route(self) -> None:
        """The patched selector is what LiteLLM actually calls, so pin it here.

        LiteLLM raises "no healthy deployments" for a group whose every route
        is cooling, and that exception is what the request log records as the
        routing state.  The patch is the one place that can answer it, so the
        selector is exercised through ``async_get_available_deployment`` for a
        fresh request and must return a route from the cooling pool instead of
        letting the router raise.
        """

        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        router_module = types.ModuleType("litellm.router")
        deployments = [
            {
                "litellm_params": {"order": 0, "model": "openai/x"},
                "model_info": {"id": "route-a", "provider": "provider-a"},
            },
            {
                "litellm_params": {"order": 0.11, "model": "openai/x"},
                "model_info": {"id": "route-b", "provider": "provider-b"},
            },
        ]

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments

            async def async_get_available_deployment(self, model, request_kwargs):
                error = RuntimeError(
                    "You passed in model=default-chat. There are no healthy deployments for this model"
                )
                error.status_code = 400
                raise error

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_routing_constraint_patch()
        for deployment in deployments:
            cooldown_error = RuntimeError("upstream route failure")
            cooldown_error.status_code = 503
            hooks._mark_exception_for_deployment_failover(
                cooldown_error,
                {
                    "model": "default-chat",
                    "litellm_params": deployment["litellm_params"],
                    "model_info": deployment["model_info"],
                },
            )

        selected = await Router().async_get_available_deployment(
            "default-chat",
            {"model": "default-chat"},
        )

        self.assertIn(selected["model_info"]["id"], {"route-a", "route-b"})

    async def test_async_selection_serves_the_only_cooling_route_to_a_recovery_poll(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        router_module = types.ModuleType("litellm.router")
        deployment = {
            "litellm_params": {"order": 1, "model": "openai/only"},
            "model_info": {"id": "only-route"},
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            async def async_get_available_deployment(self, model, request_kwargs):
                error = RuntimeError("no healthy deployments")
                error.status_code = 400
                raise error

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_routing_constraint_patch()
        cooldown_error = RuntimeError("upstream route failure")
        cooldown_error.status_code = 503
        hooks._mark_exception_for_deployment_failover(
            cooldown_error,
            {
                "model": "default-chat",
                "litellm_params": deployment["litellm_params"],
                "model_info": deployment["model_info"],
            },
        )

        # The only route is all the recovery poll can ever be given; refusing
        # it holds the client for the timer and then asks the same route.
        selected = await Router().async_get_available_deployment(
            "default-chat",
            {
                "model": "default-chat",
                "litellm_metadata": {
                    hooks._ROUTE_RECOVERY_POLL_METADATA_KEY: True,
                },
            },
        )
        self.assertEqual("only-route", selected["model_info"]["id"])

    def test_selection_serves_the_only_cooling_route_to_a_fallback_attempt(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        router_module = types.ModuleType("litellm.router")
        deployment = {
            "litellm_params": {"order": 1, "model": "openai/only"},
            "model_info": {"id": "only-route"},
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            def get_available_deployment(self, model, request_kwargs=None):
                error = RuntimeError(
                    "You passed in model=default-chat. There are no healthy deployments for this model."
                )
                error.status_code = 400
                raise error

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_routing_constraint_patch()
        cooldown_error = RuntimeError("upstream route failure")
        cooldown_error.status_code = 503
        hooks._mark_exception_for_deployment_failover(
            cooldown_error,
            {
                "model": "default-chat",
                "litellm_params": deployment["litellm_params"],
                "model_info": deployment["model_info"],
            },
        )

        # A client fallback is a fresh request; the only route is what it has.
        selected = Router().get_available_deployment(
            "default-chat",
            request_kwargs={
                "model": "default-chat",
                "_excluded_deployment_ids": ["another-route"],
            },
        )
        self.assertEqual("only-route", selected["model_info"]["id"])

    async def test_verified_peer_selection_serves_the_peer_when_it_is_the_only_route(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        router_module = types.ModuleType("litellm.router")
        peer = {
            "litellm_params": {"order": 1, "model": "openai/peer"},
            "model_info": {"id": "peer-b"},
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [peer]

            async def async_get_available_deployment(self, model, request_kwargs):
                error = RuntimeError("no healthy deployments")
                error.status_code = 400
                raise error

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_routing_constraint_patch()
        cooldown_error = RuntimeError("upstream peer failure")
        cooldown_error.status_code = 503
        hooks._mark_exception_for_deployment_failover(
            cooldown_error,
            {
                "model": "default-chat",
                "model_info": {"id": "peer-b", "order": 1},
            },
        )

        # The verified peer is cooling, but it is still the group's only route:
        # the cooldown must not turn a verified fallback into a refusal.
        selected = await Router().async_get_available_deployment(
            "default-chat",
            {
                "model": "default-chat",
                "_target_order": 1,
                hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["peer-b"],
            },
        )
        self.assertEqual("peer-b", selected["model_info"]["id"])

    async def test_routing_constraint_patch_cools_down_the_deployment(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        router_module = types.ModuleType("litellm.router")
        deployment = {
            "litellm_params": {"model": "openai/default-chat"},
            "model_info": {
                "id": "dual-route",
                "upstream_url_surface": "openai/responses",
            },
        }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [deployment]

            def get_available_deployment(self, model, request_kwargs=None):
                return self._get_all_deployments(model)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_routing_constraint_patch()

        error = RuntimeError("temporary responses failure")
        error.status_code = 503
        hooks._mark_exception_for_deployment_failover(
            error,
            {
                "call_type": "aresponses",
                "model": "default-chat",
                "_young_router_upstream_url_surface": "openai/responses",
                "model_info": {
                    "id": "dual-route",
                    "upstream_url_surface": "openai/responses",
                },
            },
        )

        responses = Router().get_available_deployment(
            "default-chat",
            request_kwargs={
                "model": "default-chat",
                "_young_router_upstream_url_surface": "openai/responses",
            },
        )
        chat = Router().get_available_deployment(
            "default-chat",
            request_kwargs={
                "model": "default-chat",
                "_young_router_upstream_url_surface": "openai/chat",
            },
        )

        self.assertEqual(responses, [])
        self.assertEqual(chat, [])
        self.assertIn("id:dual-route", hooks._DEPLOYMENT_COOLDOWNS)
        self.assertFalse(any("|surface:" in key for key in hooks._DEPLOYMENT_COOLDOWNS))

    async def test_order_peer_failover_patch_runs_same_order_before_larger_order(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_utils_module = types.ModuleType("litellm.router_utils")
        fallback_handlers_module = types.ModuleType(
            "litellm.router_utils.fallback_event_handlers"
        )
        seen = {"fallbacks": [], "original_called": False, "kwargs": None}

        async def run_async_fallback(*args, **kwargs):
            seen["fallbacks"].append(kwargs["fallback_model_group"])
            return "peer-response"

        fallback_handlers_module.run_async_fallback = run_async_fallback

        class Router:
            max_fallbacks = 8

            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "order1-a"},
                    },
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "order1-b"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "order2-c"},
                    },
                ]

            async def async_function_with_fallbacks_common_utils(
                self,
                e,
                disable_fallbacks,
                fallbacks,
                context_window_fallbacks,
                content_policy_fallbacks,
                model_group,
                args,
                kwargs,
            ):
                seen["original_called"] = True
                seen["kwargs"] = kwargs.copy()
                return "larger-order-response"

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        sys.modules["litellm.router_utils"] = router_utils_module
        sys.modules["litellm.router_utils.fallback_event_handlers"] = fallback_handlers_module
        hooks._install_order_peer_failover_patch()

        error = RuntimeError("upstream 503")
        error.status_code = 503
        error.failed_deployment_id = "order1-a"
        error.failed_deployment_order = 1

        response = await Router().async_function_with_fallbacks_common_utils(
            error,
            False,
            None,
            None,
            None,
            "runtime-model-alias",
            (),
            {"model": "runtime-model-alias", "original_function": object()},
        )

        self.assertEqual(response, "peer-response")
        self.assertFalse(seen["original_called"])
        self.assertEqual(
            seen["fallbacks"],
            [
                [
                    {
                        "model": "runtime-model-alias",
                        "_target_order": 1,
                        "_excluded_deployment_ids": ["order1-a"],
                        hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["order1-b"],
                    }
                ]
            ],
        )

    async def test_order_peer_failover_exhausted_network_error_enters_recovery_stream(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_utils_module = types.ModuleType("litellm.router_utils")
        fallback_handlers_module = types.ModuleType(
            "litellm.router_utils.fallback_event_handlers"
        )

        async def run_async_fallback(*args, **kwargs):
            raise AssertionError("an exhausted offline route must use recovery")

        fallback_handlers_module.run_async_fallback = run_async_fallback

        class Router:
            max_fallbacks = 8

            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "offline-route", "order": 1},
                    }
                ]

            async def async_function_with_fallbacks_common_utils(
                self,
                e,
                disable_fallbacks,
                fallbacks,
                context_window_fallbacks,
                content_policy_fallbacks,
                model_group,
                args,
                kwargs,
            ):
                raise AssertionError("ordered failover must not expose the original error")

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        sys.modules["litellm.router_utils"] = router_utils_module
        sys.modules["litellm.router_utils.fallback_event_handlers"] = fallback_handlers_module
        hooks._install_order_peer_failover_patch()

        error = ConnectionError("connection closed.")
        error.failed_deployment_id = "offline-route"
        error.failed_deployment_order = 1
        error.excluded_deployment_ids = ["offline-route"]
        response = await Router().async_function_with_fallbacks_common_utils(
            error,
            False,
            None,
            None,
            None,
            "default-chat",
            (),
            {
                "model": "default-chat",
                "call_type": "aresponses",
                "input": [{"role": "user", "content": "Continue."}],
                "stream": True,
                "model_info": {"id": "offline-route", "order": 1},
                "_excluded_deployment_ids": ["offline-route"],
            },
        )

        self.assertTrue(hooks._is_route_recovery_stream_response(response))
        self.assertIs(response.exception, error)

    async def test_order_peer_failover_patch_accepts_and_forwards_fallback_errors_flag(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_utils_module = types.ModuleType("litellm.router_utils")
        fallback_handlers_module = types.ModuleType(
            "litellm.router_utils.fallback_event_handlers"
        )
        seen = {}

        async def run_async_fallback(*args, **kwargs):
            seen["include_fallback_errors"] = kwargs.get("include_fallback_errors")
            return "peer-response"

        fallback_handlers_module.run_async_fallback = run_async_fallback

        class Router:
            max_fallbacks = 8

            def _get_all_deployments(self, model_name, team_id=None):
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

            async def async_function_with_fallbacks_common_utils(
                self,
                e,
                disable_fallbacks,
                fallbacks,
                context_window_fallbacks,
                content_policy_fallbacks,
                model_group,
                args,
                kwargs,
                include_fallback_errors=False,
            ):
                return "original-response"

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        sys.modules["litellm.router_utils"] = router_utils_module
        sys.modules["litellm.router_utils.fallback_event_handlers"] = fallback_handlers_module
        hooks._install_order_peer_failover_patch()

        error = RuntimeError("upstream 503")
        error.status_code = 503
        error.failed_deployment_id = "order1-a"
        error.failed_deployment_order = 1

        response = await Router().async_function_with_fallbacks_common_utils(
            error,
            False,
            None,
            None,
            None,
            "runtime-model-alias",
            (),
            {"model": "runtime-model-alias", "original_function": object()},
            include_fallback_errors=True,
        )

        self.assertEqual(response, "peer-response")
        self.assertTrue(seen["include_fallback_errors"])

    async def test_order_peer_failover_patch_marks_plain_selected_deployment_error(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_utils_module = types.ModuleType("litellm.router_utils")
        fallback_handlers_module = types.ModuleType(
            "litellm.router_utils.fallback_event_handlers"
        )
        seen = {"fallbacks": [], "original_called": False}

        async def run_async_fallback(*args, **kwargs):
            seen["fallbacks"].append(kwargs["fallback_model_group"])
            return "peer-response"

        fallback_handlers_module.run_async_fallback = run_async_fallback

        class Router:
            max_fallbacks = 8

            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {
                            "id": "backup_provider-x-plus",
                            "route_key": "backup_provider / openai/default-chat / key=x-plus / order=2",
                        },
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {
                            "id": "compat_provider-r-plus",
                            "route_key": "compat_provider / openai/default-chat / key=r-plus / order=2",
                        },
                    },
                    {
                        "litellm_params": {"order": 3},
                        "model_info": {
                            "id": "backup_provider-x-pro",
                            "route_key": "backup_provider / openai/default-chat / key=x-pro / order=3",
                        },
                    },
                ]

            async def async_function_with_fallbacks_common_utils(
                self,
                e,
                disable_fallbacks,
                fallbacks,
                context_window_fallbacks,
                content_policy_fallbacks,
                model_group,
                args,
                kwargs,
            ):
                seen["original_called"] = True
                return "larger-order-response"

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        sys.modules["litellm.router_utils"] = router_utils_module
        sys.modules["litellm.router_utils.fallback_event_handlers"] = fallback_handlers_module
        hooks._install_order_peer_failover_patch()

        error = RuntimeError("APIError: upstream 500")
        error.status_code = 500

        response = await Router().async_function_with_fallbacks_common_utils(
            error,
            False,
            None,
            None,
            None,
            "default-chat",
            (),
            {
                "model": "default-chat",
                "call_type": "aresponses",
                "original_function": object(),
                "model_info": {
                    "id": "backup_provider-x-plus",
                    "order": 2,
                    "route_key": "backup_provider / openai/default-chat / key=x-plus / order=2",
                },
            },
        )

        self.assertEqual(response, "peer-response")
        self.assertFalse(seen["original_called"])
        self.assertEqual(error.failed_deployment_id, "backup_provider-x-plus")
        self.assertEqual(error.failed_deployment_order, 2)
        self.assertEqual(
            seen["fallbacks"],
            [
                [
                    {
                        "model": "default-chat",
                        "_target_order": 2,
                        "_excluded_deployment_ids": ["backup_provider-x-plus"],
                        hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: [
                            "compat_provider-r-plus"
                        ],
                    }
                ]
            ],
        )

    async def test_order_peer_failover_patch_wraps_to_lower_order_after_highest_order_failure(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_utils_module = types.ModuleType("litellm.router_utils")
        fallback_handlers_module = types.ModuleType(
            "litellm.router_utils.fallback_event_handlers"
        )
        seen = {"fallbacks": [], "original_called": False}

        async def run_async_fallback(*args, **kwargs):
            seen["fallbacks"].append(kwargs["fallback_model_group"])
            return "wrapped-response"

        fallback_handlers_module.run_async_fallback = run_async_fallback

        class Router:
            max_fallbacks = 8

            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "order1-a"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "order2-a"},
                    },
                ]

            async def async_function_with_fallbacks_common_utils(
                self,
                e,
                disable_fallbacks,
                fallbacks,
                context_window_fallbacks,
                content_policy_fallbacks,
                model_group,
                args,
                kwargs,
            ):
                seen["original_called"] = True
                return "unexpected-original"

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        sys.modules["litellm.router_utils"] = router_utils_module
        sys.modules["litellm.router_utils.fallback_event_handlers"] = fallback_handlers_module
        hooks._install_order_peer_failover_patch()

        error = RuntimeError("ServiceUnavailableError: upstream 500")
        error.status_code = 500
        error.failed_deployment_id = "order2-a"
        error.failed_deployment_order = 2

        response = await Router().async_function_with_fallbacks_common_utils(
            error,
            False,
            None,
            None,
            None,
            "runtime-model-alias",
            (),
            {"model": "runtime-model-alias", "original_function": object()},
        )

        self.assertEqual(response, "wrapped-response")
        self.assertFalse(seen["original_called"])
        self.assertEqual(
            seen["fallbacks"],
            [
                [
                    {
                        "model": "runtime-model-alias",
                        "_target_order": 1,
                        "_excluded_deployment_ids": ["order2-a"],
                        hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["order1-a"],
                    }
                ]
            ],
        )

    async def test_ordered_deployment_fallback_entry_wraps_to_lowest_order(self) -> None:
        hooks, _ = load_hook_module()

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "order1-a"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "order2-a"},
                    },
                    {
                        "litellm_params": {"order": 3},
                        "model_info": {"id": "order3-a"},
                    },
                ]

        error = RuntimeError("ServiceUnavailableError: upstream 503")
        error.status_code = 503
        error.failed_deployment_id = "order3-a"
        error.failed_deployment_order = 3

        entry = hooks._ordered_deployment_fallback_entry(
            Router(),
            error,
            {"model": "runtime-model-alias"},
        )

        self.assertEqual(
            entry,
            {
                "model": "runtime-model-alias",
                "_target_order": 1,
                "_excluded_deployment_ids": ["order3-a"],
                hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["order1-a"],
            },
        )

    async def test_image_generation_reuses_common_same_order_peer_fallback(self) -> None:
        hooks, _ = load_hook_module()

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "backup_provider-x-pro"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "backup_provider-x-image"},
                    },
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "compat_provider-r-pro"},
                    },
                ]

        error = RuntimeError("ServiceUnavailableError: upstream 503")
        error.status_code = 503
        error.failed_deployment_id = "backup_provider-x-pro"
        error.failed_deployment_order = 1
        entry = hooks._ordered_deployment_fallback_entry(
            Router(),
            error,
            {
                "model": "gpt-image-2",
                "call_type": "aimage_generation",
                "metadata": {"model_group": "gpt-image-2"},
            },
        )

        self.assertEqual(
            entry,
            {
                "model": "gpt-image-2",
                "_target_order": 1,
                "_excluded_deployment_ids": ["backup_provider-x-pro"],
                hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: [
                    "compat_provider-r-pro"
                ],
            },
        )

    async def test_image_generation_reuses_common_next_order_fallback(self) -> None:
        hooks, _ = load_hook_module()

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "backup_provider-x-pro"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "backup_provider-x-image"},
                    },
                ]

        error = RuntimeError("ServiceUnavailableError: upstream 503")
        error.status_code = 503
        error.failed_deployment_id = "backup_provider-x-pro"
        error.failed_deployment_order = 1
        entry = hooks._ordered_deployment_fallback_entry(
            Router(),
            error,
            {
                "model": "gpt-image-2",
                "call_type": "aimage_generation",
                "metadata": {"model_group": "gpt-image-2"},
            },
        )

        self.assertEqual(
            entry,
            {
                "model": "gpt-image-2",
                "_target_order": 2,
                "_excluded_deployment_ids": ["backup_provider-x-pro"],
                hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: [
                    "backup_provider-x-image"
                ],
            },
        )

    async def test_image_generation_order_two_failure_continues_to_higher_order_before_wrap(self) -> None:
        hooks, _ = load_hook_module()

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "backup_provider-x-pro"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "backup_provider-x-image"},
                    },
                    {
                        "litellm_params": {"order": 3},
                        "model_info": {"id": "last-resort"},
                    },
                ]

        error = RuntimeError("ServiceUnavailableError: upstream 503")
        error.status_code = 503
        error.failed_deployment_id = "backup_provider-x-image"
        error.failed_deployment_order = 2
        entry = hooks._ordered_deployment_fallback_entry(
            Router(),
            error,
            {
                "model": "gpt-image-2",
                "call_type": "aimage_generation",
                "metadata": {"model_group": "gpt-image-2"},
            },
        )

        self.assertEqual(
            entry,
            {
                "model": "gpt-image-2",
                "_target_order": 3,
                "_excluded_deployment_ids": ["backup_provider-x-image"],
                hooks._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY: ["last-resort"],
            },
        )

    async def test_image_generation_fallback_exhaustion_sanitizes_balance_error(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_utils_module = types.ModuleType("litellm.router_utils")
        fallback_handlers_module = types.ModuleType(
            "litellm.router_utils.fallback_event_handlers"
        )
        seen = {"fallback_called": False, "original_common_called": False}

        async def run_async_fallback(*args, **kwargs):
            seen["fallback_called"] = True
            return "unexpected-fallback"

        fallback_handlers_module.run_async_fallback = run_async_fallback

        class Router:
            max_fallbacks = 8

            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "primary-x-image"},
                    },
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "peer-x-image"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "last-x-image"},
                    },
                ]

            async def async_function_with_fallbacks_common_utils(
                self,
                e,
                disable_fallbacks,
                fallbacks,
                context_window_fallbacks,
                content_policy_fallbacks,
                model_group,
                args,
                kwargs,
            ):
                seen["original_common_called"] = True
                return "unexpected-original-common"

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        sys.modules["litellm.router_utils"] = router_utils_module
        sys.modules["litellm.router_utils.fallback_event_handlers"] = fallback_handlers_module
        hooks._install_order_peer_failover_patch()

        error = RuntimeError("insufficient account balance")
        error.status_code = 403
        error.failed_deployment_id = "last-x-image"
        error.failed_deployment_order = 2
        error.excluded_deployment_ids = ["primary-x-image", "peer-x-image"]

        with self.assertRaises(Exception) as context:
            await Router().async_function_with_fallbacks_common_utils(
                error,
                False,
                None,
                None,
                None,
                "gpt-image-2",
                (),
                {
                    "model": "gpt-image-2",
                    "call_type": "aimage_generation",
                    "metadata": {"model_group": "gpt-image-2"},
                    "_target_order": 2,
                    "_excluded_deployment_ids": [
                        "primary-x-image",
                        "peer-x-image",
                        "last-x-image",
                    ],
                },
            )

        sanitized = context.exception
        self.assertIs(sanitized.__cause__, error)
        self.assertEqual(getattr(sanitized, "status_code", None), 503)
        self.assertIn("after LiteLLM fallback retries", str(sanitized))
        self.assertIn("upstream auth or balance error", str(sanitized))
        self.assertFalse(seen["fallback_called"])
        self.assertFalse(seen["original_common_called"])

    async def test_image_generation_policy_error_uses_common_terminal_suppression(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        router_utils_module = types.ModuleType("litellm.router_utils")
        fallback_handlers_module = types.ModuleType(
            "litellm.router_utils.fallback_event_handlers"
        )
        seen = {"fallback_called": False, "original_common_called": False}

        async def run_async_fallback(*args, **kwargs):
            seen["fallback_called"] = True
            return "unexpected-fallback"

        fallback_handlers_module.run_async_fallback = run_async_fallback

        class Router:
            max_fallbacks = 8

            async def async_function_with_fallbacks_common_utils(
                self,
                e,
                disable_fallbacks,
                fallbacks,
                context_window_fallbacks,
                content_policy_fallbacks,
                model_group,
                args,
                kwargs,
            ):
                seen["original_common_called"] = True
                return "unexpected-original-common"

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        sys.modules["litellm.router_utils"] = router_utils_module
        sys.modules["litellm.router_utils.fallback_event_handlers"] = fallback_handlers_module
        hooks._install_order_peer_failover_patch()

        error = RuntimeError("invalid_request_error: prompt violates content policy")
        error.status_code = 400

        with self.assertRaises(RuntimeError) as context:
            await Router().async_function_with_fallbacks_common_utils(
                error,
                False,
                None,
                None,
                None,
                "gpt-image-2",
                (),
                {
                    "model": "gpt-image-2",
                    "call_type": "aimage_generation",
                    "metadata": {"model_group": "gpt-image-2"},
                },
            )

        self.assertIs(context.exception, error)
        self.assertFalse(seen["fallback_called"])
        self.assertFalse(seen["original_common_called"])
        self.assertIsNone(getattr(context.exception, "failed_deployment_id", None))
        self.assertIsNone(getattr(context.exception, "failed_deployment_order", None))
        self.assertFalse(hooks._is_priority_deployment_failover_error(context.exception))
        self.assertFalse(hooks._should_sanitize_final_upstream_route_error(context.exception))
        self.assertIsNone(
            hooks._ordered_deployment_fallback_entry(
                Router(),
                context.exception,
                {
                    "model": "gpt-image-2",
                    "call_type": "aimage_generation",
                    "metadata": {"model_group": "gpt-image-2"},
                },
            )
        )

    def test_uvicorn_websocket_frame_limit_patch_replaces_default_only(self) -> None:
        hooks, _ = load_hook_module()
        uvicorn = importlib.import_module("uvicorn")
        installed_init = uvicorn.Config.__init__
        original_init = getattr(
            installed_init,
            "_original_config_init",
            installed_init,
        )
        self.addCleanup(setattr, uvicorn.Config, "__init__", installed_init)

        # Reinstall over a pristine __init__ so assertions observe this call.
        uvicorn.Config.__init__ = original_init
        hooks._install_websocket_frame_limit_patch()
        patched_init = uvicorn.Config.__init__
        self.assertIsNot(patched_init, original_init)
        self.assertTrue(
            getattr(patched_init, hooks._WEBSOCKET_FRAME_LIMIT_PATCH_ATTR, False)
        )
        default_ws_max_size = getattr(patched_init, "_default_ws_max_size")

        # Omitted and default-passed values are raised to the configured limit.
        self.assertEqual(
            uvicorn.Config(app="probe:app").ws_max_size,
            hooks._websocket_max_frame_bytes(),
        )
        self.assertEqual(
            uvicorn.Config(app="probe:app", ws_max_size=default_ws_max_size).ws_max_size,
            hooks._websocket_max_frame_bytes(),
        )
        # An explicit operator value still wins.
        self.assertEqual(uvicorn.Config(app="probe:app", ws_max_size=999).ws_max_size, 999)

        # The env override tunes the raised default.
        self.set_env(hooks._WEBSOCKET_MAX_FRAME_BYTES_ENV, "1048576")
        self.assertEqual(hooks._websocket_max_frame_bytes(), 1048576)
        self.assertEqual(uvicorn.Config(app="probe:app").ws_max_size, 1048576)
        self.assertEqual(uvicorn.Config(app="probe:app", ws_max_size=999).ws_max_size, 999)

        # Installing twice keeps a single wrapper.
        hooks._install_websocket_frame_limit_patch()
        self.assertIs(uvicorn.Config.__init__, patched_init)

    def test_managed_responses_websocket_bridge_emits_keepalives_during_silent_waits(self) -> None:
        hooks, _ = load_hook_module()

        fake_responses = types.ModuleType("litellm.responses")
        fake_streaming_iterator = types.ModuleType("litellm.responses.streaming_iterator")

        class RecordingWebSocket:
            def __init__(self) -> None:
                self.sent: list[str] = []

            async def send_text(self, text: str) -> None:
                self.sent.append(text)

        class FakeManagedHandler:
            def __init__(self, websocket: Any, model: str, logging_obj: Any = None) -> None:
                self.websocket = websocket
                self.model = model

            @staticmethod
            def _serialize_chunk(chunk: Any) -> str:
                return json.dumps(chunk)

            async def _stream_and_forward(self, model: str, call_kwargs: dict) -> Any:
                raise AssertionError("patched forward must not reach the original")

        fake_streaming_iterator.ManagedResponsesWebSocketHandler = FakeManagedHandler
        sys.modules["litellm.responses"] = fake_responses
        sys.modules["litellm.responses.streaming_iterator"] = fake_streaming_iterator
        self.addCleanup(sys.modules.pop, "litellm.responses", None)
        self.addCleanup(sys.modules.pop, "litellm.responses.streaming_iterator", None)

        hooks._install_managed_responses_websocket_keepalive_patch()
        self.assertTrue(
            getattr(
                FakeManagedHandler._stream_and_forward,
                hooks._MANAGED_WS_KEEPALIVE_PATCH_ATTR,
                False,
            )
        )
        self.set_env(hooks._STREAM_KEEPALIVE_INTERVAL_SECONDS_ENV, "0.01")

        async def slow_upstream_stream():
            await asyncio.sleep(0.06)
            yield {"type": "response.created", "response": {"id": "resp_ws"}}
            await asyncio.sleep(0.06)
            yield {
                "type": "response.completed",
                "response": {"id": "resp_ws", "status": "completed"},
            }

        litellm_stub = sys.modules["litellm"]

        async def fake_aresponses(**kwargs):
            return slow_upstream_stream()

        self.assertNotEqual(getattr(litellm_stub, "aresponses", None), fake_aresponses)
        litellm_stub.aresponses = fake_aresponses
        self.addCleanup(
            lambda: delattr(litellm_stub, "aresponses")
            if getattr(litellm_stub, "aresponses", None) is fake_aresponses
            else None
        )

        socket = RecordingWebSocket()
        handler = FakeManagedHandler(websocket=socket, model="default-chat")
        completed = asyncio.run(
            handler._stream_and_forward(
                "default-chat",
                {"input": [{"role": "user", "content": "hi"}]},
            )
        )

        keepalives = [frame for frame in socket.sent if '"response.metadata"' in frame]
        self.assertGreaterEqual(len(keepalives), 2)
        for frame in keepalives:
            payload = json.loads(frame)
            self.assertEqual("response.metadata", payload["type"])
            self.assertEqual("keepalive", payload["metadata"]["phase"])
        self.assertTrue(any('"response.created"' in frame for frame in socket.sent))
        self.assertTrue(any('"response.completed"' in frame for frame in socket.sent))
        self.assertIsNotNone(completed)
        self.assertEqual("resp_ws", completed["response"]["id"])

        # A zero interval disables the heartbeat and keeps plain forwarding.
        self.set_env(hooks._STREAM_KEEPALIVE_INTERVAL_SECONDS_ENV, "0")
        socket.sent.clear()
        asyncio.run(
            handler._stream_and_forward(
                "default-chat",
                {"input": [{"role": "user", "content": "hi"}]},
            )
        )
        self.assertEqual([f for f in socket.sent if '"response.metadata"' in f], [])
        self.assertEqual(len(socket.sent), 2)

    def test_pre_call_token_count_reads_replayed_reasoning_as_the_upstream_does(
        self,
    ) -> None:
        """A local estimate may not refuse a body the upstream accepts.

        ``enable_pre_call_checks`` refuses the request before a route is tried
        when its own count exceeds ``max_input_tokens``.  Its Responses path
        prices a ``reasoning`` item's ``summary`` text as message content, and
        that text is exactly what neither the client replays nor the upstream
        receives: one measured thread was charged 1,004,863 tokens against a
        1,000,000 window for a body whose own answer usage was 400,824.

        The wrapper must change only the value counted: the request the route
        receives keeps every item it arrived with.
        """

        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        seen: list[object] = []

        class Router:
            def _count_pre_call_check_tokens(self, messages, input, request_kwargs=None):
                seen.append(input)
                return 7

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_pre_call_token_count_patch()

        request_input = [
            {
                "type": "reasoning",
                "id": "rs_1",
                "summary": [{"type": "summary_text", "text": "x" * 40_000}],
                "encrypted_content": None,
            },
            {"type": "message", "role": "user", "content": "continue"},
        ]
        request = {"input": request_input}

        count = Router()._count_pre_call_check_tokens(
            messages=None,
            input=request["input"],
            request_kwargs=request,
        )

        self.assertEqual(count, 7)
        counted = seen[0]
        self.assertEqual(counted[0]["id"], "rs_1")
        self.assertNotIn("summary", counted[0])
        self.assertEqual(counted[1], request_input[1])
        # The request the route will see is untouched.
        self.assertIn("summary", request["input"][0])
        self.assertEqual(
            request["input"][0]["summary"][0]["text"], "x" * 40_000
        )

    def test_router_model_info_uses_registry_window_when_route_has_no_cap(self) -> None:
        """A cost-map fallback must not reject a route whose registry says 1M."""

        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _core_get_router_model_info(
                self, deployment, received_model_name, id=None
            ):
                return {"max_input_tokens": 200_000, "mode": "chat"}

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        registry = mock.Mock()
        registry.record_for.return_value = types.SimpleNamespace(
            context_window=1_000_000
        )
        with mock.patch.object(
            hooks._reasoning_module,
            "_reasoning_registry",
            return_value=registry,
        ):
            hooks._install_router_model_info_context_patch()

        widened = Router()._core_get_router_model_info(
            {"model_info": {}}, "claude-opus-5-6"
        )
        self.assertEqual(1_000_000, widened["max_input_tokens"])

        capped = Router()._core_get_router_model_info(
            {"model_info": {"max_input_tokens": 500_000}},
            "claude-opus-5-6",
        )
        self.assertEqual(200_000, capped["max_input_tokens"])

    def test_pre_call_token_count_leaves_a_chat_shaped_request_alone(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        seen: list[object] = []

        class Router:
            def _count_pre_call_check_tokens(self, messages, input, request_kwargs=None):
                seen.append((messages, input))
                return 3

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_pre_call_token_count_patch()

        messages = [{"role": "user", "content": "hello"}]
        Router()._count_pre_call_check_tokens(
            messages=messages,
            input=None,
            request_kwargs={},
        )

        self.assertEqual(seen, [(messages, None)])

    def test_pre_call_token_count_forwards_keywords_the_router_added(self) -> None:
        """A keyword LiteLLM adds to this call must reach the count, not fail it.

        LiteLLM 1.109 grew ``tokenizer_model`` on
        ``Router._count_pre_call_check_tokens``.  A wrapper with a fixed
        signature raised ``TypeError: ... unexpected keyword argument
        'tokenizer_model'`` on every Responses request; the caller logs that as
        ``failed to count tokens`` and skips the whole context-window
        pre-check, so an oversized replay was refused by the route instead of
        being measured here.  One measured runtime logged that error 36 times.
        """

        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        seen: list[dict[str, object]] = []

        class Router:
            def _count_pre_call_check_tokens(
                self, messages, input, request_kwargs=None, tokenizer_model=""
            ):
                seen.append(
                    {
                        "messages": messages,
                        "input": input,
                        "request_kwargs": request_kwargs,
                        "tokenizer_model": tokenizer_model,
                    }
                )
                return 11

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_pre_call_token_count_patch()

        request_input = [
            {
                "type": "reasoning",
                "id": "rs_2",
                "summary": [{"type": "summary_text", "text": "y" * 40_000}],
            },
            {"type": "message", "role": "user", "content": "continue"},
        ]

        count = Router()._count_pre_call_check_tokens(
            messages=None,
            input=request_input,
            request_kwargs={"model": "deepseek-v4.1-flash"},
            tokenizer_model="deepseek-v4.1-flash",
        )

        self.assertEqual(count, 11)
        # The router's own keyword reached the count it wraps.
        self.assertEqual(seen[0]["tokenizer_model"], "deepseek-v4.1-flash")
        self.assertEqual(seen[0]["request_kwargs"], {"model": "deepseek-v4.1-flash"})
        # And the summary strip still applies on the way through.
        self.assertNotIn("summary", seen[0]["input"][0])


class ChatBridgeReasoningReplayTests(HookTestCase):
    """A bridging replay must satisfy a thinking upstream's field contract.

    A DeepSeek thinking upstream refuses the whole request with HTTP 400 ``the
    `reasoning_content` in the thinking mode must be passed back to the API``
    when an assistant message carrying ``tool_calls`` has no
    ``reasoning_content`` field at all — the field being empty answers, being
    absent does not.  On the Responses surface the client's own ``reasoning``
    item supplies it; across the chat bridge LiteLLM drops that item when its
    only payload is ``encrypted_content`` (the shape Codex sends), so the same
    history was answered on one wire and refused on the other.
    """

    def test_a_tool_call_replay_gains_the_field_a_thinking_route_requires(self) -> None:
        hooks, _ = load_hook_module()
        hooks._install_responses_chat_bridge_reasoning_replay_patch()
        from litellm.responses.litellm_completion_transformation.transformation import (
            LiteLLMCompletionResponsesConfig,
        )

        request = {
            "model": "deepseek-flash",
            "input": [
                {"role": "user", "content": "run echo hi"},
                # Codex replays its thinking as an opaque blob with no text.
                {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque", "summary": []},
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "shell",
                    "arguments": "{\"cmd\":\"echo hi\"}",
                },
                {"type": "function_call_output", "call_id": "call_1", "output": "hi"},
            ],
            "tools": [
                {
                    "type": "function",
                    "name": "shell",
                    "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
                }
            ],
            "max_output_tokens": 64,
        }

        with self.assertLogs("young_router.route_trace", level="WARNING") as captured:
            built = LiteLLMCompletionResponsesConfig.transform_responses_api_request_to_chat_completion_request(
                model="deepseek-flash",
                input=request["input"],
                responses_api_request=request,
                stream=False,
                custom_llm_provider="openai",
                kwargs={},
            )

        assistant = [m for m in built["messages"] if m.get("role") == "assistant"]
        self.assertEqual(1, len(assistant))
        self.assertTrue(assistant[0].get("tool_calls"))
        # Empty is the whole repair: it invents no thinking, and it is what the
        # upstream accepts.
        self.assertEqual("", assistant[0].get("reasoning_content"))
        # Nothing else about the replay moves.
        self.assertIsNone(assistant[0].get("content"))

        record = json.loads(captured.output[0].split("litellm_route_trace ", 1)[1])
        self.assertEqual("responses_chat_bridge_reasoning_replay_repaired", record["event"])
        self.assertEqual(["call_1"], record["repaired_tool_call_ids"])

    def test_a_reasoning_only_assistant_message_keeps_a_standable_content(self) -> None:
        """A summary-only reasoning item is not sent as ``content: null``.

        LiteLLM moves a reasoning item's summary into ``reasoning_content`` and
        leaves its assistant message with ``content: None``.  DeepSeek refuses
        that message outright -- ``Invalid assistant message: content or
        tool_calls must be set`` -- before reading any of the history, so one
        thinking step in a replay cost the whole turn: measured live
        2026-11-04/05, 318 refusals of this exact shape on the group's first
        route, each one after a full replay upload.  The empty string is the
        shape the validator accepts and the one measured to answer.
        """

        hooks, _ = load_hook_module()
        hooks._install_responses_chat_bridge_reasoning_replay_patch()
        from litellm.responses.litellm_completion_transformation.transformation import (
            LiteLLMCompletionResponsesConfig,
        )

        request = {
            "model": "deepseek-flash",
            "input": [
                {"role": "user", "content": "step 1"},
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "summary": [{"type": "summary_text", "text": "thinking"}],
                    "encrypted_content": "opaque",
                },
                {"role": "user", "content": "step 2"},
            ],
            "max_output_tokens": 64,
        }

        built = LiteLLMCompletionResponsesConfig.transform_responses_api_request_to_chat_completion_request(
            model="deepseek-flash",
            input=request["input"],
            responses_api_request=request,
            stream=False,
            custom_llm_provider="openai",
            kwargs={},
        )

        assistant = [m for m in built["messages"] if m.get("role") == "assistant"]
        self.assertEqual(1, len(assistant))
        # The summary still rides where the upstream reads thinking from; the
        # content is the same absence, stated in the accepted shape.
        self.assertEqual("thinking", assistant[0].get("reasoning_content"))
        self.assertEqual("", assistant[0].get("content"))

    def test_a_replay_that_already_carries_the_field_is_left_alone(self) -> None:
        hooks, _ = load_hook_module()
        hooks._install_responses_chat_bridge_reasoning_replay_patch()
        from litellm.responses.litellm_completion_transformation.transformation import (
            LiteLLMCompletionResponsesConfig,
        )

        request = {
            "model": "deepseek-flash",
            "input": [
                {"role": "user", "content": "run echo hi"},
                # Plaintext reasoning reaches the assistant message by itself.
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "summary": [{"type": "summary_text", "text": "I should run echo hi"}],
                },
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "shell",
                    "arguments": "{\"cmd\":\"echo hi\"}",
                },
                {"type": "function_call_output", "call_id": "call_1", "output": "hi"},
            ],
            "tools": [
                {
                    "type": "function",
                    "name": "shell",
                    "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
                }
            ],
            "max_output_tokens": 64,
        }

        with self.assertNoLogs("young_router.route_trace", level="WARNING"):
            built = LiteLLMCompletionResponsesConfig.transform_responses_api_request_to_chat_completion_request(
                model="deepseek-flash",
                input=request["input"],
                responses_api_request=request,
                stream=False,
                custom_llm_provider="openai",
                kwargs={},
            )

        assistant = [m for m in built["messages"] if m.get("role") == "assistant"]
        self.assertEqual("I should run echo hi", assistant[0].get("reasoning_content"))

    def test_a_plain_turn_gains_no_field(self) -> None:
        """Only a tool-call message carries the contract; a text turn does not."""

        hooks, _ = load_hook_module()
        hooks._install_responses_chat_bridge_reasoning_replay_patch()
        from litellm.responses.litellm_completion_transformation.transformation import (
            LiteLLMCompletionResponsesConfig,
        )

        request = {
            "model": "deepseek-flash",
            "input": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
                {"role": "user", "content": "again"},
            ],
            "max_output_tokens": 64,
        }

        with self.assertNoLogs("young_router.route_trace", level="WARNING"):
            built = LiteLLMCompletionResponsesConfig.transform_responses_api_request_to_chat_completion_request(
                model="deepseek-flash",
                input=request["input"],
                responses_api_request=request,
                stream=False,
                custom_llm_provider="openai",
                kwargs={},
            )

        for message in built["messages"]:
            self.assertNotIn("reasoning_content", message)


class ChatgptAccountCredentialPatchTests(unittest.TestCase):
    """One ChatGPT account per deployment, without a second gateway."""

    def test_a_route_reference_resolves_that_accounts_own_auth_file(self) -> None:
        import young_router.proxy.patches as patches_module

        with tempfile.TemporaryDirectory() as root:
            for ref, token in (("provider-auth-a", "token-a"), ("provider-auth-b", "token-b")):
                directory = Path(root) / "chatgpt" / ref
                directory.mkdir(parents=True)
                (directory / "auth.json").write_text(
                    json.dumps({"access_token": token, "expires_at": 4102444800}),
                    encoding="utf-8",
                )

            with mock.patch.dict("os.environ", {"YOUNG_ROUTER_PROVIDER_AUTH_ROOT": root}):
                first = patches_module._chatgpt_account_authenticator("young-router-auth:provider-auth-a")
                second = patches_module._chatgpt_account_authenticator("young-router-auth:provider-auth-b")
                self.assertIsNotNone(first)
                self.assertIsNotNone(second)
                self.assertEqual("token-a", first.get_access_token())
                self.assertEqual("token-b", second.get_access_token())
                self.assertNotEqual(first.auth_file, second.auth_file)

                # A plain key is not an account reference, and a reference whose
                # account is not on disk is not silently bound to another
                # account's credential: the adapter keeps its own behaviour.
                self.assertIsNone(patches_module._chatgpt_account_authenticator("sk-plain-key"))
                self.assertIsNone(patches_module._chatgpt_account_authenticator("young-router-auth:missing"))
                self.assertIsNone(patches_module._chatgpt_account_authenticator("young-router-auth:../escape"))

    def test_the_patch_is_installed_on_the_one_entry_point(self) -> None:
        import young_router.proxy.patches as patches_module

        source = (Path(__file__).resolve().parents[1] / "young_router/proxy/patches.py").read_text(encoding="utf-8")
        install_all = source.split("def install_all() -> None:", 1)[1]
        self.assertIn("_install_chatgpt_account_credential_patch()", install_all)
        self.assertTrue(callable(patches_module._chatgpt_account_authenticator))

if __name__ == "__main__":
    unittest.main()

    async def test_the_chat_hop_gets_the_same_dispatch_budget(self) -> None:
        """``acompletion`` does not pass through the generic helper.

        Its chain is ``async_function_with_fallbacks`` → ``async_function_with_retries``
        → ``make_call`` → ``_acompletion``, so the dispatch budget installed on
        ``_ageneric_api_call_with_fallbacks_helper`` never saw it.  Measured
        2026-11-15 against an upstream that accepts the connection and then says
        nothing: the Responses hop was cut at the budget and the chat hop hung
        for the whole 45 s the probe allowed.  The chat wire is not a side path
        -- it is what the Responses→Chat bridge sends, and what a plain
        ``/v1/chat/completions`` client of this gateway sends.
        """

        hooks, _ = load_hook_module()
        self.set_env(hooks._STREAM_START_TIMEOUT_SECONDS_ENV, "0.2")
        self.addCleanup(self.set_env, hooks._STREAM_START_TIMEOUT_SECONDS_ENV, None)
        router_module = types.ModuleType("litellm.router")
        seen: list[bool] = []

        class Router:
            async def make_call(self, original_function, *args, **kwargs):
                seen.append(kwargs.get("stream") is True)
                if kwargs.get("stream") is True:
                    await hooks.asyncio.sleep(30)
                return "whole-body-answer"

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_chat_dispatch_budget_patch()

        with self.assertRaises(TimeoutError) as raised:
            await Router().make_call(
                object(),
                stream=True,
                model="default-chat",
                input="hi",
            )
        self.assertEqual(
            "stream_start_timeout",
            getattr(raised.exception, "body", {}).get("reason"),
        )

        # A whole-body call is not bounded: its helper returns only once the
        # answer is complete, and a dispatch budget there would cut long answers.
        self.assertEqual(
            "whole-body-answer",
            await Router().make_call(object(), stream=False, model="default-chat"),
        )
        self.assertEqual([True, False], seen)

    def test_the_chat_dispatch_budget_patch_installs_once(self) -> None:
        hooks, _ = load_hook_module()
        router_module = types.ModuleType("litellm.router")

        class Router:
            async def make_call(self, original_function, *args, **kwargs):
                return "answer"

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module

        hooks._install_chat_dispatch_budget_patch()
        installed = Router.make_call
        hooks._install_chat_dispatch_budget_patch()

        self.assertIs(installed, Router.make_call)
        self.assertTrue(
            getattr(Router.make_call, hooks._CHAT_DISPATCH_BUDGET_PATCH_ATTR)
        )


class RustRouterAbsenceTests(unittest.TestCase):
    """A litellm build without the Rust router must not stop the gateway.

    The gateway pins litellm 1.106.4, which ships ``rust_bridge`` but no
    ``router_rust``/``router_python_host``.  On 2026-11-20 22:19 CST an
    unconditional ``from litellm.router_rust.core import RustCore`` raised at
    import time and the whole app refused to start: 220 "Application startup
    failed. Exiting." lines, port 4401 dead, every in-flight Codex turn frozen.
    """

    def test_the_rust_patches_stand_down_when_the_subsystem_is_absent(self) -> None:
        import importlib.util

        from young_router.proxy import patches

        real_find_spec = importlib.util.find_spec

        def find_spec(name, *args, **kwargs):
            if name in {"litellm.router_rust", "litellm.router_python_host"}:
                return None
            return real_find_spec(name, *args, **kwargs)

        with mock.patch.object(importlib.util, "find_spec", find_spec):
            self.assertFalse(patches._rust_router_subsystem())
            # Neither installer may raise: install_all calls both unconditionally.
            patches._install_relay_balance_selection_patch()
            patches._install_rust_dispatch_patch()

    def test_the_guard_reports_presence_on_a_build_that_has_it(self) -> None:
        import importlib.util

        from young_router.proxy import patches

        has_module = importlib.util.find_spec("litellm.router_rust") is not None
        self.assertEqual(has_module, patches._rust_router_subsystem())


class PatchIsolationTests(unittest.TestCase):
    """No single patch may keep the gateway from starting.

    Live 2026-11-20: ``install_all`` imported ``litellm.router_rust`` through one
    installer, the exception escaped, and the app logged "Application startup
    failed. Exiting." 220 times.  A capability that cannot be patched is a
    degraded feature; refusing to serve is not.
    """

    def test_one_broken_installer_does_not_stop_the_others(self) -> None:
        from young_router.proxy import patches

        installed: list = []
        failures = patches._PATCH_INSTALL_FAILURES
        failures.clear()
        self.addCleanup(failures.clear)

        def broken() -> None:
            raise ModuleNotFoundError("No module named 'litellm.router_rust'")

        def fine() -> None:
            installed.append("ok")

        patches._install_one("broken_patch", broken)
        patches._install_one("fine_patch", fine)

        self.assertEqual(["ok"], installed)
        self.assertIn("broken_patch", failures)
        self.assertIn("router_rust", failures["broken_patch"])
        self.assertNotIn("fine_patch", failures)

    def test_install_all_survives_a_patch_that_cannot_load(self) -> None:
        from young_router.proxy import patches

        failures = patches._PATCH_INSTALL_FAILURES
        failures.clear()
        self.addCleanup(failures.clear)

        def broken() -> None:
            raise ModuleNotFoundError("No module named 'litellm.router_rust'")

        with mock.patch.object(
            patches, "_install_latin1_response_headers_patch", broken
        ):
            # The whole point: this returns instead of raising.
            patches.install_all()

        self.assertIn("_install_latin1_response_headers_patch", failures)
        self.assertIn("router_rust", failures["_install_latin1_response_headers_patch"])
