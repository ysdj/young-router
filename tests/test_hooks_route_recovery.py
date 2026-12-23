from __future__ import annotations

from unittest import mock

import copy

from hook_test_utils import *

from young_router import runtime_store


class HookRouteRecoveryTests(HookTestCase):
    def test_chat_replay_stays_in_the_selected_public_model_group(self) -> None:
        load_hook_module()
        routing = sys.modules["young_router.proxy.routing"]
        streaming = sys.modules["young_router.proxy.streaming"]
        request = {
            "model": "public-chat",
            "messages": [{"role": "user", "content": "Continue the answer."}],
            "stream": True,
        }
        deployment = {
            "model_name": "public-chat",
            "litellm_params": {"model": "openai/shared-upstream", "order": 0},
            "model_info": {"id": "primary"},
        }
        routing._apply_selected_deployment_marker_to_request(
            request, routing._selected_deployment_request_marker(deployment)
        )

        payload = streaming._build_streaming_error_fallback_payload(
            request, method_name="acompletion", allow_repeated_attempt=True
        )

        self.assertEqual(payload["model"], "public-chat")

    async def test_chat_fallback_preserves_all_choices_and_trailing_usage(self) -> None:
        hooks, _ = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        recovery = sys.modules["young_router.proxy.streaming_recovery"]
        request = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
            "n": 2,
            "stream_options": {"include_usage": True},
            "proxy_server_request": {"path": "/v1/chat/completions"},
        }
        payload = streaming._build_streaming_error_fallback_payload(
            request, method_name="acompletion", allow_repeated_attempt=True
        )
        self.assertEqual(payload["n"], 2)

        async def upstream():
            yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            yield {"choices": [{"index": 1, "delta": {}, "finish_reason": "stop"}]}
            yield {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}

        chunks = [chunk async for chunk in recovery._yield_native_stream_after_terminal(upstream(), payload)]
        self.assertEqual(len(chunks), 3)
        self.assertEqual(chunks[-1]["usage"]["completion_tokens"], 2)

    async def test_responses_fallback_credits_only_completed_terminals(self) -> None:
        hooks, _ = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        routing = sys.modules["young_router.proxy.routing"]
        request = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "hello",
            "stream": True,
        }

        async def upstream():
            yield {"type": "response.created"}

        async def fallback(*_args, **_kwargs):
            return upstream(), request.copy()

        for terminal in ("response.failed", "response.completed"):
            async def guarded(*_args, **_kwargs):
                yield {"type": terminal, "response": {"id": "response"}}

            with (
                mock.patch.object(streaming, "_streaming_error_fallback_response", fallback),
                mock.patch.object(streaming, "_yield_guarded_original_stream", guarded),
                mock.patch.object(streaming, "_request_with_selected_deployment", return_value=request),
                mock.patch.object(routing, "_record_deployment_success_for_cooldown") as record,
            ):
                chunks = [
                    chunk async for chunk in streaming._stream_streaming_error_fallback_round(
                        request.copy(), RuntimeError("upstream failed")
                    )
                ]
            self.assertEqual(chunks[-1]["type"], terminal)
            self.assertEqual(record.call_count, int(terminal == "response.completed"))

    async def test_a_fallback_round_leaves_the_failed_verdict_for_its_callback(
        self,
    ) -> None:
        """The retry must not erase the verdict the failed attempt still owns.

        The round starts a new attempt in the same turn.  Consuming the terminal
        verdict here made the failed attempt's own success callback -- the
        transport closes normally because the proxy replaced the body with this
        fallback -- log a delivered answer and clear the cooldown 60 ms later
        (live 2026-12-10 03:21, gemini-4-neon on the order-0 relay).
        """

        hooks, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        hooks._TERMINAL_FAILURE_REQUESTS.clear()
        self.addCleanup(hooks._TERMINAL_FAILURE_REQUESTS.clear)
        failure = RuntimeError("upstream failed")
        failure.failed_deployment_id = "failed-route"
        request = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "hello",
            "stream": True,
            "litellm_params": {"litellm_call_id": "call-fallback-verdict"},
        }
        hooks._mark_terminal_failure_for_request(request, failure)

        async def upstream():
            yield {
                "type": "response.completed",
                "response": {"id": "response", "status": "completed"},
            }

        async def fallback(*_args, **_kwargs):
            return upstream(), request.copy()

        async def guarded(*_args, **_kwargs):
            yield {
                "type": "response.completed",
                "response": {"id": "response", "status": "completed"},
            }

        with (
            mock.patch.object(streaming, "_streaming_error_fallback_response", fallback),
            mock.patch.object(streaming, "_yield_guarded_original_stream", guarded),
            mock.patch.object(
                streaming,
                "_request_with_selected_deployment",
                return_value=request,
            ),
        ):
            chunks = [
                chunk
                async for chunk in streaming._stream_streaming_error_fallback_round(
                    request.copy(), failure
                )
            ]

        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertIs(failure, hooks._peek_terminal_failure_for_request(request))

    async def test_messages_recovery_is_recognized_as_a_stream_by_litellm(self) -> None:
        from collections.abc import AsyncIterator

        hooks, _ = load_hook_module()
        from young_router.proxy import streaming

        request = {"model": "default-chat", "messages": [], "stream": True}

        async def recovered(*_args):
            yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

        response = hooks._route_recovery_stream_response(
            request, TimeoutError("first event timed out")
        )
        # LiteLLM's Messages endpoint uses AsyncIterator, not AsyncIterable.
        # Otherwise FastAPI tries to JSON-encode the request/socket in this object.
        self.assertIsInstance(response, AsyncIterator)
        with mock.patch.object(streaming, "_stream_route_recovery_poll", recovered):
            self.assertEqual(
                [b'event: message_stop\ndata: {"type":"message_stop"}\n\n'],
                [chunk async for chunk in response],
            )

    def test_a_repeated_stream_cut_is_charged_to_its_route(self) -> None:
        """A route that keeps cutting streams is parked after the threshold.

        Live 2026-11-18: one route cut turn after turn -- ``ReadError:
        connection closed``, then ``closed the responses stream before any
        terminal event`` -- and every one of those failures was declined with
        ``policy:recovery``, so the next request picked it first again.  One
        cut still parks nothing: the ordinary threshold decides.

        The 5xx answer needs no rule of its own here: it already carries the
        server policy, so two of them park the route exactly as before.
        """

        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "2")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        deployment = {
            "litellm_params": {"model": "openai/x-cheap"},
            "model_info": {"id": "x-cheap"},
        }
        request_kwargs = {
            "model": "default-chat",
            "litellm_params": dict(deployment["litellm_params"]),
            "model_info": dict(deployment["model_info"]),
        }
        server_error = type("InternalServerError", (Exception,), {})(
            "OpenAIException - The service is temporarily unavailable"
        )
        server_error.status_code = 500
        self.assertTrue(
            hooks._should_count_deployment_failure_for_cooldown(server_error)
        )

        def cut_stream() -> Exception:
            exception = type("APIConnectionError", (Exception,), {})(
                "openai closed the responses stream before any terminal event "
                "(response.completed, response.incomplete or response.failed)"
            )
            exception.status_code = 500
            return exception

        first = cut_stream()
        self.assertTrue(hooks._is_repeatable_transient_route_failure(first))
        self.assertTrue(
            hooks._should_count_deployment_failure_for_cooldown(first)
        )
        hooks._mark_exception_for_deployment_failover(first, request_kwargs)
        available, cooled, _filtered = hooks._with_active_deployment_cooldowns(
            [deployment],
            request_kwargs={},
        )
        self.assertEqual([deployment], available)
        self.assertEqual([], cooled)

        hooks._mark_exception_for_deployment_failover(cut_stream(), request_kwargs)
        available, cooled, filtered = hooks._with_active_deployment_cooldowns(
            [deployment],
            request_kwargs={},
        )
        self.assertEqual([], available)
        self.assertTrue(filtered)
        self.assertEqual(1, len(cooled))

    def test_a_station_channel_refusal_still_recovers_without_cooling(self) -> None:
        """The 2026-11-12 reading is untouched: this is not the route's failure.

        A station picks a channel per attempt, so the same route can answer the
        next request; parking it emptied a single-route group and answered every
        retry locally with "no deployments available".
        """

        hooks, _proxy_server = load_hook_module()
        exception = type("BadRequestError", (Exception,), {})(
            "Upstream access forbidden, please contact administrator"
        )
        exception.status_code = 400

        self.assertFalse(hooks._is_repeatable_transient_route_failure(exception))
        self.assertFalse(
            hooks._should_count_deployment_failure_for_cooldown(exception)
        )

    def test_a_server_refusal_hidden_in_a_connection_error_cools_the_route(self) -> None:
        """A refused route is cooled down; a body that was cut keeps recovering.

        LiteLLM turns some server answers into ``APIConnectionError``, whose
        class name reads as an outage.  The server still answered, and it will
        answer the same way to every replay, so the route is unusable until
        someone changes the account or region.  Cooling it down is what stops
        the next request from reaching it.

        The connectivity side of this split is not "did it raise a connection
        error" but "did a byte ever arrive": a host that was never reached is
        parked too (a sibling can serve the same bytes and the silence is not
        informative), while a body this proxy had already been handed keeps the
        network policy, because another attempt may resume it.
        """

        hooks, _proxy_server = load_hook_module()
        refusal = "openaiException - 403: {\"type\":\"freetiererror\",\"message\":\"free tier\"}"
        wrapped = type("APIConnectionError", (Exception,), {})(refusal)
        unreachable = type("APIConnectionError", (Exception,), {})(
            "connection refused"
        )
        cut_body = type("APIConnectionError", (Exception,), {})(
            "Server disconnected"
        )
        direct = RuntimeError("forbidden")
        direct.status_code = 403

        self.assertEqual(
            hooks._recovery_policy_for_exception(wrapped),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )
        self.assertEqual(
            hooks._recovery_policy_for_exception(direct),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )
        self.assertEqual(
            hooks._recovery_policy_for_exception(unreachable),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )
        self.assertTrue(hooks._is_upstream_unreachable_error(unreachable))
        self.assertFalse(hooks._is_upstream_unreachable_error(cut_body))
        self.assertEqual(
            hooks._recovery_policy_for_exception(cut_body),
            hooks._RECOVERY_POLICY_RECOVERY,
        )

    def test_stream_route_recovery_eligibility_is_protocol_neutral(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        retryable = RuntimeError("temporary upstream failure")
        retryable.status_code = 503
        terminal = RuntimeError("invalid request")
        terminal.status_code = 400
        requests = {
            "responses": {
                "model": "default-chat",
                "input": [{"role": "user", "content": "Continue."}],
                "stream": True,
                "proxy_server_request": {"path": "/v1/responses"},
            },
            "chat_completions": {
                "model": "default-chat",
                "messages": [{"role": "user", "content": "Continue."}],
                "stream": True,
                "proxy_server_request": {"path": "/v1/chat/completions"},
            },
            "anthropic_messages": {
                "model": "default-chat",
                "messages": [{"role": "user", "content": "Continue."}],
                "max_tokens": 64,
                "stream": True,
                "proxy_server_request": {"path": "/v1/messages"},
            },
        }
        expected_methods = {
            "responses": "aresponses",
            "chat_completions": "acompletion",
            "anthropic_messages": "anthropic_messages",
        }

        for protocol, request_data in requests.items():
            with self.subTest(protocol=protocol):
                self.assertTrue(
                    hooks._request_supports_streaming_error_fallback(request_data)
                )
                self.assertEqual(
                    hooks._streaming_error_fallback_method_name(request_data),
                    expected_methods[protocol],
                )
                self.assertTrue(
                    hooks._should_return_route_recovery_stream(
                        retryable,
                        request_data,
                    )
                )
                self.assertFalse(
                    hooks._should_return_route_recovery_stream(
                        terminal,
                        request_data,
                    )
                )

    def test_top_level_responses_error_preserves_invalid_request_and_stops_polling(self) -> None:
        hooks, _proxy_server = load_hook_module()
        terminal = {
            "type": "error",
            "code": "invalid_request_error",
            "message": "Invalid compaction input item id.",
        }

        exc = hooks._responses_incomplete_stream_exception(
            "stream ended before response.completed",
            buffer=[
                {"type": "response.created", "response": {"id": "resp-invalid"}},
                terminal,
            ],
            request_data={"model": "default-chat", "stream": True},
        )

        self.assertEqual(exc.status_code, 400)
        self.assertEqual(
            exc.body["terminal_event"]["error_code"],
            "invalid_request_error",
        )
        self.assertIn("Invalid compaction input item id", str(exc))
        self.assertFalse(hooks._is_route_recovery_poll_error(exc))

    def test_thinking_signature_invalid_stops_route_recovery(self) -> None:
        hooks, _proxy_server = load_hook_module()
        terminal = {
            "type": "error",
            "code": "thinking_signature_invalid",
            "message": "Encrypted function output content could not be decrypted or decoded.",
        }

        exc = hooks._responses_incomplete_stream_exception(
            "stream ended before response.completed",
            buffer=[
                {"type": "response.created", "response": {"id": "resp-invalid"}},
                terminal,
            ],
            request_data={"model": "default-chat", "stream": True},
        )

        self.assertEqual(exc.status_code, 400)
        self.assertEqual(
            exc.body["terminal_event"]["error_code"],
            "thinking_signature_invalid",
        )
        self.assertIn("could not be decrypted or decoded", str(exc))
        self.assertFalse(hooks._is_route_recovery_poll_error(exc))

    def test_responses_route_recovery_keepalives_are_json_events(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "call_type": "aresponses",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        for phase in ("network", "poll", "interval", "cooldown"):
            with self.subTest(phase=phase):
                keepalive = hooks._route_recovery_sse_keepalive(
                    1,
                    request_data=request_data,
                    phase=phase,
                )
                self.assertIsInstance(keepalive, dict)
                self.assertEqual(keepalive["type"], "response.metadata")
                self.assertEqual(keepalive["metadata"]["phase"], phase)
                self.assertEqual(json.loads(json.dumps(keepalive)), keepalive)
                self.assertTrue(hooks._is_route_recovery_sse_keepalive(keepalive))

    def test_non_responses_route_recovery_keepalive_remains_native_sse_comment(self) -> None:
        hooks, _proxy_server = load_hook_module()
        keepalive = hooks._route_recovery_sse_keepalive(
            1,
            request_data={
                "messages": [{"role": "user", "content": "Continue."}],
                "stream": True,
            },
            phase="network",
        )

        self.assertEqual(
            keepalive,
            b": young_router route_recovery phase=network attempt=1\n\n",
        )

        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        state_module = sys.modules["young_router.proxy.state"]
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "route-recovery-state.json"
            self.set_env("YOUNG_ROUTER_ROUTE_RECOVERY_STATE_FILE", str(state_path))
            request_data = {
                "model": "default-chat",
                "stream": True,
                "metadata": {"request_id": "recovery-heartbeat"},
            }
            error = RuntimeError("upstream rate limit exceeded")
            error.status_code = 429
            record = streaming_module._route_recovery_state_record(
                request_data,
                error,
                status="polling",
                attempt=1,
                max_poll_seconds=60,
                poll_interval_seconds=5,
            )
            self.assertEqual(record["diagnostic"]["kind"], "rate_limit")
            self.assertIn("attempt_timeout_seconds", record)
            state_module._upsert_route_recovery_state(record)

            key = record["key"]
            def age_heartbeat(payload: dict) -> None:
                payload["recoveries"][key]["heartbeat_at"] = "2000-01-01T00:00:00Z"

            runtime_store.update_document(state_path, age_heartbeat)

            keepalive = hooks._route_recovery_sse_keepalive(
                1,
                request_data=request_data,
                phase="attempt",
            )
            self.assertEqual(
                keepalive,
                ": young_router route_recovery phase=attempt attempt=1\n\n",
            )
            self.assertIsInstance(keepalive, str)
            touched = runtime_store.read_document(state_path)
            self.assertNotEqual(
                touched["recoveries"][key]["heartbeat_at"],
                "2000-01-01T00:00:00Z",
            )

    async def test_route_recovery_poll_payload_propagates_no_deployments_without_nested_stream(self) -> None:
        hooks, _proxy_server = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        calls = []

        class NoDeploymentsError(Exception):
            status_code = 503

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

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            raise NoDeploymentsError("No deployments available for selected model")

        helper_kwargs = {
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "litellm_metadata": {
                hooks._STREAM_ERROR_FALLBACK_METADATA_KEY: True,
                hooks._ROUTE_RECOVERY_POLL_METADATA_KEY: True,
            },
            "model_info": {
                "id": "last-route",
                "order": 3,
                "route_key": "compat_provider / openai/default-chat / key=x-pro",
            },
            "_target_order": 3,
            "_excluded_deployment_ids": ["cheap", "last-route"],
        }

        with self.assertRaises(NoDeploymentsError):
            await Router()._ageneric_api_call_with_fallbacks_helper(
                "default-chat",
                original_generic_function,
                **helper_kwargs,
            )

        self.assertEqual(len(calls), 1)
        self.assertTrue(hooks._is_route_recovery_poll_payload(calls[0]))
        self.assertFalse(
            hooks._should_return_route_recovery_stream(
                NoDeploymentsError("No deployments available for selected model"),
                calls[0],
                Router(),
            )
        )

    def test_route_recovery_polls_on_upstream_rate_limit(self) -> None:
        hooks, _proxy_server = load_hook_module()
        exc = RuntimeError("upstream returned too many requests; rate limit exceeded")
        exc.status_code = 429
        request_data = {
            "model": "balanced-chat",
            "input": [{"role": "user", "content": "hi5.4"}],
            "stream": True,
        }

        self.assertTrue(hooks._is_route_recovery_poll_error(exc))
        self.assertTrue(hooks._should_return_route_recovery_stream(exc, request_data))

    def test_a_logged_out_adapter_is_parked_instead_of_ending_the_turn(self) -> None:
        """The adapter reports its own upstream 401 as an HTTP 400.

        Read as the request's verdict that ends the turn; it is the route's
        credential, so the route is parked and a sibling can answer.
        """

        hooks, _proxy_server = load_hook_module()

        class SessionRejectedError(Exception):
            status_code = 400

        exc = SessionRejectedError(
            "litellm.BadRequestError: OpenAIException - workbuddy 上游失败："
            '请求被上游拒绝（http 401）。<html><body><center><h1>401 Authorization '
            "Required</h1></center></body></html>。"
        )

        self.assertTrue(hooks._is_upstream_session_rejected_error(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )

    def test_a_parameter_refusal_stays_the_requests_own_verdict(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class ParameterError(Exception):
            status_code = 400

        exc = ParameterError(
            "该请求被上游按参数拒绝：与网络、账号、额度都无关，换账号也不会改变结果"
        )

        self.assertFalse(hooks._is_upstream_session_rejected_error(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_ERROR,
        )

    def test_route_recovery_polls_on_upstream_insufficient_user_quota(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class BalanceError(Exception):
            status_code = 403

        exc = BalanceError(
            'upstream rejected the request: {"code":"insufficient_user_quota"}'
        )
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )
        self.assertTrue(hooks._is_route_recovery_poll_error(exc))
        self.assertTrue(hooks._should_return_route_recovery_stream(exc, request_data))
        self.assertFalse(hooks._should_return_failed_responses_stream(exc, request_data))

    async def test_generic_helper_returns_recovery_stream_for_insufficient_user_quota(
        self,
    ) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SAME_DEPLOYMENT_RETRIES_ENV, "0")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "60")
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

        class BalanceError(Exception):
            status_code = 403

        async def original_generic_function(**kwargs):
            raise BalanceError(
                'upstream rejected the request: {"code":"insufficient_user_quota"}'
            )

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            input=[{"role": "user", "content": "Continue."}],
            stream=True,
            model_info={"id": "only-route", "order": 1},
        )

        self.assertTrue(hooks._is_route_recovery_stream_response(response))
        self.assertFalse(hooks._is_failed_responses_stream_response(response))

    async def test_generic_helper_recovers_after_upstream_account_pool_exhaustion(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SAME_DEPLOYMENT_RETRIES_ENV, "0")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "60")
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

        class AccountPoolError(Exception):
            status_code = 403

        async def original_generic_function(**kwargs):
            raise AccountPoolError("all available accounts exhausted")

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            input=[{"role": "user", "content": "Continue."}],
            stream=True,
            model_info={"id": "only-route", "order": 1},
        )

        self.assertTrue(hooks._is_route_recovery_stream_response(response))
        self.assertFalse(hooks._is_failed_responses_stream_response(response))

    async def test_generic_helper_advances_past_a_route_refusing_its_own_account(
        self,
    ) -> None:
        """The turn moves to a healthy peer instead of ending on the refusal.

        Reproduces the observed shape: the deployment selected first answers
        HTTP 400 `账号存在异常行为，已被限制使用` ("abnormal account behavior,
        use restricted").  Classified as the request's own verdict, that answer
        ended the turn while a sibling deployment of the same group answered
        the same bytes, and every client retry selected the dead route first
        again.  As a route-level refusal it excludes that deployment and
        advances to the peer in the same request.
        """

        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SAME_DEPLOYMENT_RETRIES_ENV, "0")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "60")
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.set_env(
            hooks._DEPLOYMENT_COOLDOWN_FILE_ENV,
            str(Path(temp_dir.name) / "deployment-cooldowns.json"),
        )
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")

        deployments = [
            {
                "litellm_params": {"order": 0},
                "model_info": {
                    "id": "restricted-primary",
                    "route_key": "model=logical-chat / provider=primary / upstream=openai/primary-chat / order=0",
                },
            },
            {
                "litellm_params": {"order": 1},
                "model_info": {
                    "id": "healthy-peer",
                    "route_key": "model=logical-chat / provider=peer / upstream=openai/peer-chat / order=1",
                },
            },
        ]

        router_module = types.ModuleType("litellm.router")

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "logical-chat" else []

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

        class AccountRestrictedError(Exception):
            status_code = 400

        calls = []

        async def healthy_peer_stream():
            yield {"type": "response.output_text.delta", "delta": "healthy peer"}
            yield {"type": "response.completed", "response": {"id": "resp-healthy-peer"}}

        async def original_generic_function(**kwargs):
            calls.append(
                {
                    "target_order": kwargs.get("_target_order"),
                    "excluded": kwargs.get("_excluded_deployment_ids"),
                    "api_key": kwargs.get("api_key"),
                    "api_base": kwargs.get("api_base"),
                }
            )
            if kwargs.get("_target_order") == 1:
                return healthy_peer_stream()
            raise AccountRestrictedError(
                "litellm.BadRequestError: OpenAIException - workbuddy upstream "
                "client: 账号存在异常行为，已被限制使用 {'message': 'workbuddy "
                "upstream client: 账号存在异常行为，已被限制使用', 'type': "
                "'client', 'code': 'client'}"
            )

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "logical-chat",
            original_generic_function,
            input=[{"role": "user", "content": "Continue."}],
            stream=True,
            # The failed deployment's request-scoped credential, the way LiteLLM
            # leaves it on the kwargs a fallback receives.
            api_key="local-worker-token",
            model_info={
                "id": "restricted-primary",
                "order": 0,
                "route_key": "model=logical-chat / provider=primary / upstream=openai/primary-chat / order=0",
            },
        )

        self.assertFalse(hooks._is_failed_responses_stream_response(response))
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0]["target_order"])
        self.assertEqual(calls[1]["target_order"], 1)
        self.assertEqual(calls[1]["excluded"], ["restricted-primary"])
        # The peer authenticates with its own configured key: the failed route's
        # request-scoped api_key must not travel to it.  Observed live as three
        # unrelated stations answering 401 to the local worker's token while
        # their own keys were valid.
        self.assertEqual(calls[0]["api_key"], "local-worker-token")
        self.assertIsNone(calls[1]["api_key"])
        chunks = [chunk async for chunk in response]
        self.assertIn(
            {"type": "response.output_text.delta", "delta": "healthy peer"},
            chunks,
        )
        self.assertEqual(chunks[-1]["response"]["id"], "resp-healthy-peer")

    def test_a_fallback_hop_drops_the_failed_route_credential(self) -> None:
        """Only the next deployment's own params may authenticate it.

        LiteLLM pins a top-level ``api_key`` on every deployment it selects
        afterwards, so a fallback that still carries the failed route's value
        authenticates the next station with the previous one's key.  Observed
        live: the local worker's token reached three unrelated stations, each
        answered 401, and the turn ended on "upstream auth or balance" while
        every configured key was valid.  The surface api_base is not a
        credential and stays with the handoff.
        """

        hooks, _proxy_server = load_hook_module()
        carried = {
            "api_key": "local-worker-token",
            "api_base": "http://127.0.0.1:50041/workbuddy/v1",
            "input": [{"role": "user", "content": "Continue."}],
            "model": "logical-chat",
        }

        released = hooks._next_deployment_kwargs(carried)

        self.assertNotIn("api_key", released)
        self.assertEqual(released["api_base"], carried["api_base"])
        self.assertEqual(released["input"], carried["input"])
        self.assertEqual(released["model"], carried["model"])
        # The caller's dict is not mutated; the failed attempt may still need it.
        self.assertEqual(carried["api_key"], "local-worker-token")

    async def test_generic_helper_advances_past_a_route_refusing_the_tool_history(
        self,
    ) -> None:
        """A route's own history check must not end the turn for its peers.

        The first deployment answers HTTP 400 `工具记录不完整，请新建任务`
        ("tool records incomplete, create a new task") because the replayed
        conversation was cut between a tool call and its output.  That verdict
        belongs to this route's tolerance of the replay, so the request moves to
        the peer instead of ending on the first refusal.
        """

        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SAME_DEPLOYMENT_RETRIES_ENV, "0")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "60")
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.set_env(
            hooks._DEPLOYMENT_COOLDOWN_FILE_ENV,
            str(Path(temp_dir.name) / "deployment-cooldowns.json"),
        )
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")

        deployments = [
            {
                "litellm_params": {"order": 0},
                "model_info": {
                    "id": "strict-primary",
                    "route_key": "model=logical-chat / provider=strict / upstream=openai/strict-chat / order=0",
                },
            },
            {
                "litellm_params": {"order": 1},
                "model_info": {
                    "id": "tolerant-peer",
                    "route_key": "model=logical-chat / provider=peer / upstream=openai/peer-chat / order=1",
                },
            },
        ]

        router_module = types.ModuleType("litellm.router")

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "logical-chat" else []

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

        class StrictHistoryError(Exception):
            status_code = 400

        calls = []
        refusals = []

        async def tolerant_peer_stream():
            yield {"type": "response.output_text.delta", "delta": "peer answered"}
            yield {"type": "response.completed", "response": {"id": "resp-peer-history"}}

        async def original_generic_function(**kwargs):
            calls.append(kwargs.get("_target_order"))
            if kwargs.get("_target_order") == 1:
                return tolerant_peer_stream()
            error = StrictHistoryError(
                "litellm.BadRequestError: OpenAIException - workbuddy upstream "
                "client (http 400): 工具记录不完整，请新建任务 {'message': "
                "'workbuddy upstream client (http 400): 工具记录不完整，请新建任务'}"
            )
            refusals.append(error)
            raise error

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "logical-chat",
            original_generic_function,
            input=[{"role": "user", "content": "Continue."}],
            stream=True,
            model_info={
                "id": "strict-primary",
                "order": 0,
                "route_key": "model=logical-chat / provider=strict / upstream=openai/strict-chat / order=0",
            },
        )

        self.assertFalse(hooks._is_failed_responses_stream_response(response))
        self.assertEqual(calls, [None, 1])
        self.assertEqual(len(refusals), 1)
        self.assertFalse(hooks._is_tool_history_terminal(refusals[0]))
        self.assertEqual(
            hooks._recovery_policy_for_exception(refusals[0]),
            hooks._RECOVERY_POLICY_RECOVERY,
        )
        chunks = [chunk async for chunk in response]
        self.assertIn(
            {"type": "response.output_text.delta", "delta": "peer answered"},
            chunks,
        )
        self.assertEqual(chunks[-1]["response"]["id"], "resp-peer-history")
        # The route is not parked: it refused this replay, it is not broken.
        self.assertEqual(
            hooks._recovery_policy_for_exception(
                StrictHistoryError("工具记录不完整，请新建任务")
            ),
            "recovery",
        )

    async def test_exhausted_tool_history_refusals_end_without_a_recovery_poll(
        self,
    ) -> None:
        """The last route's missing tool output is a terminal request error.

        The Responses adapter's exact 400 says ``no tool output found for tool
        call``. A peer may still accept that history, but once both routes refuse
        it a recovery poll can only resend the identical, incomplete history.
        """

        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SAME_DEPLOYMENT_RETRIES_ENV, "0")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "3600")
        deployments = [
            {
                "litellm_params": {"order": 0},
                "model_info": {"id": "strict-primary", "route_key": "model=logical-chat / order=0"},
            },
            {
                "litellm_params": {"order": 1},
                "model_info": {"id": "strict-peer", "route_key": "model=logical-chat / order=1"},
            },
        ]
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "logical-chat" else []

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

        class MissingToolOutput(Exception):
            status_code = 400

        calls = []

        async def refuse_on_every_route(**kwargs):
            order = kwargs.get("_target_order", 0)
            deployment_id = "strict-peer" if order == 1 else "strict-primary"
            calls.append(deployment_id)
            error = MissingToolOutput(
                "Responses adapter: no tool output found for tool call "
                "call_00_bbdqd6jlswtugdkeprg5808"
            )
            error.failed_deployment_id = deployment_id
            error.failed_deployment_order = order
            raise error

        request = {
            "call_type": "aresponses",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "strict-primary", "order": 0},
        }
        with mock.patch.object(
            hooks._streaming_module,
            "_stream_route_recovery_poll",
            side_effect=AssertionError("terminal tool-history errors must not poll"),
        ):
            response = await Router()._ageneric_api_call_with_fallbacks_helper(
                "logical-chat",
                refuse_on_every_route,
                **request,
            )
            self.assertTrue(hooks._is_failed_responses_stream_response(response))
            self.assertFalse(hooks._is_route_recovery_stream_response(response))
            chunks = [chunk async for chunk in response]

        self.assertEqual(calls, ["strict-primary", "strict-peer"])
        self.assertEqual(chunks[-1]["type"], "response.failed")
        error = chunks[-1]["response"]["error"]
        self.assertEqual(error["code"], "invalid_prompt")
        self.assertIn("tool records", error["message"])
        self.assertIn("new task", error["message"])
        self.assertFalse(hooks._is_route_recovery_poll_error(response.exception))
        self.assertEqual(
            hooks._recovery_policy_for_exception(response.exception),
            hooks._RECOVERY_POLICY_ERROR,
        )

    async def test_single_route_tool_history_refusal_is_terminal(self) -> None:
        """A one-route group must not replay an incomplete history for an hour."""

        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SAME_DEPLOYMENT_RETRIES_ENV, "0")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "3600")
        deployments = [
            {
                "litellm_params": {"order": 0},
                "model_info": {"id": "only-route", "route_key": "model=logical-chat / order=0"},
            }
        ]
        router_module = types.ModuleType("litellm.router")

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "logical-chat" else []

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

        class MissingToolOutput(Exception):
            status_code = 400

        calls = []

        async def refuse(**kwargs):
            calls.append(1)
            error = MissingToolOutput(
                "no tool output found for tool call call_00_bbdqd6jlswtugdkeprg5808"
            )
            error.failed_deployment_id = "only-route"
            error.failed_deployment_order = 0
            raise error

        with mock.patch.object(
            hooks._streaming_module,
            "_stream_route_recovery_poll",
            side_effect=AssertionError("single-route tool-history errors must not poll"),
        ):
            response = await Router()._ageneric_api_call_with_fallbacks_helper(
                "logical-chat",
                refuse,
                call_type="aresponses",
                input=[{"role": "user", "content": "Continue."}],
                stream=True,
                model_info={"id": "only-route", "order": 0},
            )
            self.assertTrue(hooks._is_failed_responses_stream_response(response))
            self.assertFalse(hooks._is_route_recovery_stream_response(response))
            chunks = [chunk async for chunk in response]

        self.assertEqual(calls, [1])
        self.assertEqual(chunks[-1]["type"], "response.failed")
        self.assertEqual(chunks[-1]["response"]["error"]["code"], "invalid_prompt")

    def test_every_wire_spelling_of_an_unpaired_history_is_recognized(self) -> None:
        """The pairing invariant is stated differently by each surface.

        A thread cut between a tool call and its output is refused by the
        Messages wire as ``orphaned tool_result in conversation history``, by
        the Responses wire as ``No tool call found for function call output``,
        and by a station's own validator as ``工具记录不完整``.  Only the last one
        was recognised, so the other two ended the turn on an unclassified stop
        whose sentence invited the same broken history to be sent again.
        """

        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            status_code = 400

        for message in (
            "litellm.BadRequestError: AnthropicException - API Error: 400 "
            "orphaned tool_result in conversation history. Run /rewind to "
            "recover the conversation.",
            "litellm.BadRequestError: OpenAIException - 400 No tool call found "
            "for function call output with call_id call_abc.",
            "no tool output found for tool call call_00_bbdqd6jlswtugdkeprg5808",
            "messages.2.content.3: unexpected `tool_use_id` found in "
            "`tool_result` blocks: toolu_01Mhh3CD3BeVEU2mUPenc1X3.",
            "工具记录不完整，请新建任务",
        ):
            with self.subTest(message=message):
                error = BadRequestError(message)
                self.assertTrue(hooks._is_upstream_tool_history_rejected_error(error))
                # A route's own tolerance of the replay is not a broken route:
                # a sibling of the same group may accept the same history.
                self.assertEqual(hooks._recovery_policy_for_exception(error), "recovery")

    def test_route_recovery_does_not_poll_on_context_size_error(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class ContextTooLarge(Exception):
            status_code = 400

        exc = ContextTooLarge(
            "This model's maximum context length is 262144 tokens. "
            "However, your prompt contains 262145 input tokens."
        )
        exc.failed_deployment_id = "order1-a"
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        self.assertTrue(hooks._is_context_size_error(exc))
        self.assertFalse(hooks._is_priority_deployment_failover_error(exc))
        self.assertFalse(hooks._is_route_recovery_poll_error(exc))
        self.assertFalse(hooks._should_return_route_recovery_stream(exc, request_data))

    def test_cn_length_refusal_is_recognized_and_earns_the_truncation_retry(self) -> None:
        """The CN endpoint states this refusal without any English marker.

        Every marker the recognizer carried was English, so this sentence fell
        through to the bare 400 rule.  That made the turn end as an
        unclassified client error (traced as ``other``) and, worse, denied it
        the same-deployment ``truncation: auto`` retry every English spelling
        of this refusal already earns — which is the retry that exists to make
        an over-large turn fit.  A 4.7M-character turn on a CN route failed
        four times this way while another route served the identical turn.
        """

        hooks, _proxy_server = load_hook_module()

        class CnLengthRefusal(Exception):
            status_code = 400

        exc = CnLengthRefusal(
            "litellm.BadRequestError: OpenAIException - workbuddy upstream "
            "client (http 400): 对话内容超出模型长度上限，请精简对话或减少附件后重试。"
        )
        exc.failed_deployment_id = "order1-a"
        request_data = {
            "call_type": "aresponses",
            "input": [{"type": "message", "role": "user", "content": "Continue."}],
            "stream": True,
        }

        self.assertTrue(hooks._is_context_size_error(exc))
        self.assertEqual(
            hooks._trace_exception(exc)["reason"],
            "context-size-refused",
        )
        # The refusal must still not fail a route over: the retry happens on
        # the same deployment, and a failover here would exclude it first.
        self.assertFalse(hooks._is_priority_deployment_failover_error(exc))
        retry = hooks._responses_context_truncation_fallback_kwargs(
            exc,
            request_data,
        )
        self.assertIsNotNone(retry)
        assert retry is not None
        self.assertEqual(retry["truncation"], "auto")

    def test_failed_responses_terminal_preserves_context_error_and_stops_polling(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }
        terminal = {
            "type": "response.failed",
            "response": {
                "id": "resp-context",
                "status": "failed",
                "error": {
                    "type": "invalid_request_error",
                    "code": "context_length_exceeded",
                    "message": (
                        "This model's maximum context length is 140000 tokens, "
                        "but the input contains 140100 tokens."
                    ),
                },
            },
        }

        exc = hooks._route_recovery_terminal_chunk_exception(
            terminal,
            request_data,
            {},
            buffer=[
                {"type": "response.created", "response": {"id": "resp-context"}},
                terminal,
            ],
        )

        self.assertIsNotNone(exc)
        assert exc is not None
        self.assertTrue(hooks._is_context_size_error(exc))
        self.assertEqual(exc.status_code, 400)
        self.assertEqual(
            exc.body["terminal_event"]["error_code"],
            "context_length_exceeded",
        )
        self.assertIn("maximum context length", exc.body["terminal_event"]["error_message"])
        self.assertFalse(hooks._is_route_recovery_poll_error(exc))

    def test_route_recovery_does_not_poll_on_upstream_model_not_found(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class ModelNotFoundError(Exception):
            status_code = 404

        exc = ModelNotFoundError(
            'OpenAIException - {"error":{"message":"Model \\"responses/example-chat\\" '
            'is not supported by any configured account in this group",'
            '"type":"model_not_found"}}'
        )
        exc.failed_deployment_id = "example-route"
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "example-route", "order": 1},
        }

        self.assertTrue(hooks._is_upstream_model_not_found_error(exc))
        self.assertFalse(hooks._is_route_recovery_poll_error(exc))
        self.assertFalse(hooks._should_return_route_recovery_stream(exc, request_data))

    def test_model_unavailable_is_cooled_down_not_request_incompatible(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            status_code = 400

        exc = BadRequestError(
            'OpenAIException - {"error":{"message":"The requested model is '
            'currently unavailable. Please choose another model.",'
            '"type":"invalid_request_error"}}'
        )
        exc.failed_deployment_id = "wawapii-route"

        self.assertTrue(hooks._is_upstream_model_unavailable_error(exc))
        self.assertFalse(hooks._is_deployment_compatible_bad_request_error(exc))
        self.assertTrue(hooks._is_priority_deployment_failover_error(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )
        self.assertTrue(hooks._should_count_deployment_failure_for_cooldown(exc))
        self.assertEqual(
            hooks._trace_exception(exc)["reason"],
            "upstream-model-unavailable",
        )

    async def test_route_recovery_stops_when_attempt_hits_upstream_model_not_found(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class ServiceUnavailableError(Exception):
            status_code = 503

        class ModelNotFoundError(Exception):
            status_code = 404

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                exc = ModelNotFoundError(
                    'OpenAIException - {"error":{"message":"Model \\"responses/example-chat\\" '
                    'is not supported by any configured account in this group",'
                    '"type":"model_not_found"}}'
                )
                exc.failed_deployment_id = "example-route"
                exc.upstream_surface_unsupported = True
                raise exc

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "example-route", "order": 1},
        }
        first_exception = ServiceUnavailableError("upstream temporarily unavailable")

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual(len(calls), 1)
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_route_recovery_stops_when_attempt_never_returns_a_first_event(self) -> None:
        """A silent route ends the poll instead of spending the window waiting.

        A first-event timeout that buffered nothing means the upstream was sent
        the request and answered with zero bytes.  Polling replays identical
        bytes against the same silent deployment, so every further attempt
        spends another full start budget and reproduces the same silence.  The
        poll stops and reports the failure terminal instead.
        """

        hooks, proxy_server = load_hook_module()
        calls = []

        class SilentStreamTimeout(Exception):
            status_code = 504

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                exc = SilentStreamTimeout("stream_start_timeout")
                exc.body = {
                    "reason": "stream_start_timeout",
                    "buffered_chunks": 0,
                    "saw_chunk": False,
                }
                exc.failed_deployment_id = "silent-route"
                raise exc

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "hi"}],
            "stream": True,
            "model_info": {"id": "silent-route", "order": 1},
        }
        first_exception = SilentStreamTimeout("stream_start_timeout")
        first_exception.body = {
            "reason": "stream_start_timeout",
            "buffered_chunks": 0,
            "saw_chunk": False,
        }

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual(len(calls), 1)
        assert_upstream_route_failed_terminal(self, chunks)

    def test_reasoning_text_refusal_ends_the_poll(self) -> None:
        """The poll replays identical history, so a 400 cannot recover.

        A DeepSeek route refused the request with HTTP 400 because the
        replayed thinking history had no ``reasoning_text``.  The main request
        may try a sibling, but the recovery poll keeps sending the same bytes
        to the same route; it must surface the refusal instead of holding the
        client open for the whole recovery window.
        """

        hooks, _proxy_server = load_hook_module()
        refusal = RuntimeError(
            "litellm.BadRequestError: OpenAIException - {\"error\":{\"message\":"
            "\"the `reasoning_text` in the thinking mode must be passed back "
            "to the api.\"}}"
        )
        refusal.status_code = 400

        self.assertFalse(hooks._route_recovery_poll_keep_going(refusal))

    async def test_reasoning_text_refusal_retries_a_sibling(self) -> None:
        """A route that refuses this history is excluded, not polled forever.

        The fallback round can turn the upstream 400 into an empty stream, so
        the exception handler never sees it.  The remedy is not to return the
        400 to a client that will retry the same history: exclude that route
        and let the next attempt select a sibling that can answer it.
        """

        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_POLICY_REQUEST_ERROR_ENV, None)
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        attempts = []

        async def sibling_attempt(request_data, exception, **kwargs):
            attempts.append(request_data.get("_excluded_deployment_ids"))
            if len(attempts) == 1:
                if False:
                    yield None
                return
            yield {
                "type": "response.output_text.delta",
                "item_id": "msg_recovered",
                "output_index": 0,
                "content_index": 0,
                "delta": "recovered on a sibling",
            }

        request_data = {
            "model": "balanced-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "route-recovery-empty-refusal"},
            "model_info": {"id": "79f0dc70", "order": 1},
        }
        refusal = RuntimeError(
            "litellm.BadRequestError: OpenAIException - {\"error\":{\"message\":"
            "\"the `reasoning_text` in the thinking mode must be passed back "
            "to the api.\"}}"
        )
        refusal.status_code = 400
        refusal.failed_deployment_id = "79f0dc70"

        with mock.patch.object(
            hooks._streaming_module,
            "_stream_route_recovery_poll_attempt",
            sibling_attempt,
        ), mock.patch.object(
            hooks._streaming_module,
            "_stream_native_route_recovery_poll_attempt",
            sibling_attempt,
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    refusal,
                )
            ]

        self.assertEqual(len(attempts), 2)
        self.assertIn("79f0dc70", attempts[0] or [])
        self.assertIn("79f0dc70", attempts[1] or [])
        self.assertTrue(
            any(
                isinstance(chunk, dict)
                and chunk.get("delta") == "recovered on a sibling"
                for chunk in chunks
            )
        )

    async def test_single_route_body_refusal_ends_the_poll_after_one_attempt(self) -> None:
        """One route and a verdict about the body: polling is a four-hour silence.

        The group has a single configured deployment, so the poll's reopen
        selects that same deployment again and replays the same bytes.  A
        refusal about the body (the thinking replay without its thinking, a
        tool history that no longer pairs up) answers identically every time,
        and the client sits behind a keepalive until the recovery window runs
        out -- four hours by default.  Measured live: a single-route group
        replayed the refused body every five seconds and never ended the turn.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "30")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        attempts = []

        class Refused(Exception):
            status_code = 400

        refusal = Refused(
            'litellm.BadRequestError: OpenAIException - {"error":{"message":'
            '"the `reasoning_text` in the thinking mode must be passed back to '
            'the api."}}'
        )
        refusal.failed_deployment_id = "only-route"

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [{"model_info": {"id": "only-route", "order": 0}}]

        proxy_server.llm_router = Router()

        async def refusing_attempt(request_data, exception, **kwargs):
            attempts.append(
                sorted(
                    hooks._responses_request_module._request_excluded_deployment_ids(
                        request_data
                    )
                )
            )
            raise Refused(
                'litellm.BadRequestError: OpenAIException - {"error":{"message":'
                '"the `reasoning_text` in the thinking mode must be passed back '
                'to the api."}}'
            )
            # Keep this an async generator: the poll iterates the attempt, and
            # a plain coroutine is not iterable.
            if False:
                yield None

        request_data = {
            "model": "single-route-chat",
            "input": [
                {"role": "assistant", "content": "ok"},
                {"type": "function_call", "call_id": "c1", "name": "ls", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": "a.txt"},
            ],
            "stream": True,
            "metadata": {"request_id": "single-route-body-refusal"},
            "model_info": {"id": "only-route", "order": 0},
        }

        with mock.patch.object(
            hooks._streaming_module,
            "_stream_route_recovery_poll_attempt",
            refusing_attempt,
        ), mock.patch.object(
            hooks._streaming_module,
            "_stream_native_route_recovery_poll_attempt",
            refusing_attempt,
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    refusal,
                )
            ]

        self.assertEqual(len(attempts), 1)
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_single_route_concurrency_cap_keeps_polling_for_a_slot(
        self,
    ) -> None:
        """A route at its cap judged nothing about the body.

        Measured live: one route serving 16 requests refused a 17th with
        "already serving 16 request(s)", and the single-route rule took that
        as a verdict on the bytes and ended the turn in 46 ms.  The two are
        not the same: no upstream read this history, so the same body is
        served as soon as a slot frees, and the poll is how the turn waits
        for it.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "30")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        attempts = []

        class AtCapacity(Exception):
            status_code = 503

        capacity = AtCapacity(
            "litellm.RateLimitError: model concurrency limit reached: "
            "id:only-route is already serving 16 request(s) at the cap"
        )
        capacity.failed_deployment_id = "only-route"

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [{"model_info": {"id": "only-route", "order": 0}}]

        proxy_server.llm_router = Router()
        served = []

        async def capped_attempt(request_data, exception, **kwargs):
            attempts.append(1)
            if len(attempts) < 3:
                raise AtCapacity(str(capacity))
            served.append(1)
            yield {
                "type": "response.completed",
                "response": {"id": "r", "status": "completed", "output": []},
            }

        request_data = {
            "model": "single-route-chat",
            "input": [
                {"role": "assistant", "content": "ok"},
                {"type": "function_call", "call_id": "c1", "name": "ls", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": "a.txt"},
            ],
            "stream": True,
            "metadata": {"request_id": "single-route-concurrency-cap"},
            "model_info": {"id": "only-route", "order": 0},
        }

        with mock.patch.object(
            hooks._streaming_module,
            "_stream_route_recovery_poll_attempt",
            capped_attempt,
        ), mock.patch.object(
            hooks._streaming_module,
            "_stream_native_route_recovery_poll_attempt",
            capped_attempt,
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    capacity,
                )
            ]

        # The turn waited through two capped attempts and was then served --
        # it was not ended on the first cap.
        self.assertEqual(served, [1])
        self.assertGreaterEqual(len(attempts), 3)
        self.assertEqual(chunks[-1].get("type"), "response.completed")

    async def test_single_route_at_its_cap_is_not_put_on_the_empty_pool_budget(
        self,
    ) -> None:
        """A busy route's pool answer is "busy", not "nothing can serve this".

        The shape measured live: the turn opens on this proxy's own cap
        rejection, and the rounds after it carry the fallback round's wrapper
        -- "no deployments available ... try again in 5 seconds".  Reading only
        that latest exception put the route on the router-cooldown budget (two
        waits, then the opening refusal), so a turn the route would have served
        a moment later was ended instead.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "30")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        attempts: list[int] = []
        served: list[int] = []

        class AtCapacity(Exception):
            status_code = 503

        capacity = AtCapacity(
            "litellm.RateLimitError: model concurrency limit reached: "
            "id:only-route is already serving 16 request(s) at the cap"
        )
        capacity.failed_deployment_id = "only-route"
        setattr(capacity, hooks._MODEL_CONCURRENCY_REJECTION_ATTR, True)
        self.assertTrue(hooks._is_model_concurrency_rejection_error(capacity))

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [{"model_info": {"id": "only-route", "order": 0}}]

        proxy_server.llm_router = Router()

        async def busy_then_served(request_data, exception, **kwargs):
            attempts.append(1)
            if len(attempts) <= 4:
                raise RuntimeError(
                    "litellm.RouterRateLimitError: No deployments available for selected "
                    "model, Try again in 5 seconds. Passed model=single-route-chat"
                )
            served.append(1)
            yield {
                "type": "response.completed",
                "response": {"id": "r", "status": "completed", "output": []},
            }

        waits: list[float] = []

        async def no_router_wait(delay, *args, **kwargs):
            waits.append(float(delay))

        request_data = {
            "model": "single-route-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "single-route-busy-pool"},
            "model_info": {"id": "only-route", "order": 0},
        }

        with mock.patch.object(
            hooks._streaming_module, "_stream_route_recovery_poll_attempt", busy_then_served
        ), mock.patch.object(
            hooks._streaming_module, "_stream_native_route_recovery_poll_attempt", busy_then_served
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(request_data, capacity)
            ]

        self.assertEqual(served, [1], "a busy route was abandoned instead of waited for")
        self.assertEqual(chunks[-1].get("type"), "response.completed")

    async def test_a_responses_attempt_that_is_answering_is_not_ended_by_a_quiet_gap(
        self,
    ) -> None:
        """Once a frame has arrived, a pause between frames is not a failed attempt.

        The attempt wakes at the keepalive interval so the client keeps hearing
        from it.  Before the first frame that wake-up checks the attempt's start
        budget; after it, the Responses attempt re-raised the bare timeout --
        so an answer whose model thought for longer than the interval between
        two frames was dropped mid-delivery.  The native attempt already sends a
        keepalive there and keeps reading; only the stream's own idle watchdog
        may end an answer that has started.
        """

        hooks, _ = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "30")
        original = hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS
        hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS = 0.01
        self.addCleanup(setattr, hooks, "_ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS", original)
        release = asyncio.Event()

        async def answering_round(*_args, **_kwargs):
            yield {"type": "response.output_text.delta", "delta": "started"}
            await release.wait()
            yield {"type": "response.completed", "response": {"id": "resp-1"}}

        hooks._stream_streaming_error_fallback_round = answering_round
        request = {
            "model": "default-chat",
            "stream": True,
            "input": [{"role": "user", "content": "Continue."}],
        }
        stream = hooks._stream_route_recovery_poll_attempt(
            request, RuntimeError("upstream temporarily unavailable"), attempt=1
        )
        first = await anext(stream)
        self.assertEqual("response.output_text.delta", first.get("type"))
        quiet = await asyncio.wait_for(anext(stream), timeout=2.0)
        self.assertTrue(hooks._is_route_recovery_sse_keepalive(quiet))
        release.set()
        rest = [chunk async for chunk in stream]
        self.assertEqual(
            "response.completed",
            [chunk for chunk in rest if not hooks._is_route_recovery_sse_keepalive(chunk)][-1].get("type"),
        )

    async def test_single_route_cooldown_refusal_keeps_polling_for_its_own_recovery(
        self,
    ) -> None:
        """A route that is only unavailable is waited out, not abandoned.

        The other half of the single-route rule: a refusal about the route's
        *availability* answers nothing about these bytes, so the cooldown that
        parked it expires and the same route serves.  Ending the turn there
        would turn a provider blip into a user-visible failure on exactly the
        deployments that have nowhere else to go.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "30")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        attempts = []

        class Unavailable(Exception):
            status_code = 503

        refusal = Unavailable("upstream temporarily unavailable")
        refusal.failed_deployment_id = "only-route"

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [{"model_info": {"id": "only-route", "order": 0}}]

        proxy_server.llm_router = Router()

        async def unavailable_attempt(request_data, exception, **kwargs):
            attempts.append(1)
            if len(attempts) >= 2:
                yield {
                    "type": "response.output_text.delta",
                    "item_id": "msg_recovered",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": "recovered on the only route",
                }
                return
            raise Unavailable("upstream temporarily unavailable")

        request_data = {
            "model": "single-route-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "single-route-unavailable"},
            "model_info": {"id": "only-route", "order": 0},
        }

        with mock.patch.object(
            hooks._streaming_module,
            "_stream_route_recovery_poll_attempt",
            unavailable_attempt,
        ), mock.patch.object(
            hooks._streaming_module,
            "_stream_native_route_recovery_poll_attempt",
            unavailable_attempt,
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    refusal,
                )
            ]

        self.assertGreaterEqual(len(attempts), 2)
        self.assertTrue(
            any(
                isinstance(chunk, dict)
                and chunk.get("delta") == "recovered on the only route"
                for chunk in chunks
            )
        )

    def test_thinking_refusal_keeps_the_recovery_stream_despite_an_ordered_entry(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_POLICY_REQUEST_ERROR_ENV, None)
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "10")
        refusal = RuntimeError(
            "litellm.BadRequestError: OpenAIException - {\"error\":{\"message\":"
            "\"the `reasoning_text` in the thinking mode must be passed back "
            "to the api.\"}}"
        )
        refusal.status_code = 400
        request_kwargs = {
            "model": "balanced-chat",
            "stream": True,
            "input": [{"role": "user", "content": "continue"}],
            "metadata": {"request_id": "ordered-entry-thinking"},
        }
        with mock.patch.object(
            hooks._responses_execution_module,
            "_ordered_deployment_fallback_entry",
            return_value={"id": "next"},
        ):
            self.assertTrue(
                hooks._should_return_route_recovery_stream(
                    refusal,
                    request_kwargs,
                    object(),
                )
            )

    def test_first_event_timeout_keeps_polling_a_delivered_then_idle_stream(self) -> None:
        """Only a zero-byte wait is terminal; a delivered stream is not.

        The start-timeout rule bounds a route that answered nothing.  A
        stream-idle timeout did deliver bytes, so the route served this
        request and a later attempt may legitimately resume it.
        """

        hooks, _proxy_server = load_hook_module()
        silent = RuntimeError("stream_start_timeout")
        silent.body = {
            "reason": "stream_start_timeout",
            "buffered_chunks": 0,
            "saw_chunk": False,
        }
        delivered = RuntimeError("stream_idle_timeout")
        delivered.body = {
            "reason": "stream_idle_timeout",
            "buffered_chunks": 4,
            "saw_chunk": True,
        }

        self.assertFalse(hooks._route_recovery_poll_keep_going(silent))
        self.assertTrue(hooks._route_recovery_poll_keep_going(delivered))

    async def test_route_recovery_poll_propagates_context_size_error_without_retrying(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class ContextTooLarge(Exception):
            status_code = 400

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                exc = ContextTooLarge(
                    "Request too large: input tokens exceed the model context window."
                )
                exc.failed_deployment_id = "order1-a"
                raise exc

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }
        first_exception = RuntimeError("No deployments available for selected model")

        with self.assertRaises(ContextTooLarge):
            chunks = []
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            ):
                chunks.append(chunk)

        self.assertEqual(len(calls), 1)

    def test_a_sanitized_final_failure_with_a_healthy_next_order_returns_the_failed_stream(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {"litellm_params": {"order": 1}, "model_info": {"id": "chatroute"}},
                    {"litellm_params": {"order": 2}, "model_info": {"id": "gpt54"}},
                ]

        exc = RuntimeError(
            "Temporary upstream route failure for balanced-chat "
            "(temporary upstream server error) after LiteLLM fallback retries. "
            "Retry later or choose another model route."
        )
        exc.status_code = 503
        exc.failed_deployment_id = "chatroute"
        exc.failed_deployment_order = 1
        setattr(exc, hooks._SANITIZED_UPSTREAM_ROUTE_FAILURE_ATTR, True)
        setattr(
            exc,
            hooks._SANITIZED_UPSTREAM_ROUTE_FAILURE_POLICY_ATTR,
            "recovery_cooldown",
        )
        request_data = {
            "model": "balanced-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        self.assertTrue(hooks._is_route_recovery_poll_error(exc))
        # A recovery-class final wrapper retains its policy, but a healthy
        # next order is still selected before opening the long recovery poll.
        self.assertFalse(
            hooks._should_return_route_recovery_stream(exc, request_data, FakeRouter())
        )
        self.assertTrue(hooks._should_return_failed_responses_stream(exc, request_data))

    async def test_route_recovery_poll_resumes_stream(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered"}
            yield {"type": "response.completed", "response": {"id": "resp-recovered"}}

        class RouterRateLimitError(Exception):
            pass

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "route-recovery-test"},
            "model_info": {"id": "order1-a", "order": 1},
        }
        first_exception = RouterRateLimitError("No deployments available for selected model")

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertIn({"type": "response.output_text.delta", "delta": "recovered"}, chunks)
        self.assertIn({"type": "response.completed", "response": {"id": "resp-recovered"}}, chunks)
        self.assertFalse(any(isinstance(chunk, str) for chunk in chunks))

    async def test_single_route_refusal_ends_the_poll_instead_of_holding_the_client(self) -> None:
        """A group with one deployment cannot fail over to anything.

        Live 2026-11-03: ``glm-5.3-flash`` held one reachable deployment and
        that relay answered 503 ``no available channels``. The fallback excluded
        it, and the poll reopened the same one-route pool every ~17 s for its
        four-hour window: the client rendered a spinner and read keepalives
        only, and nothing inside the window could ever select another route.
        The turn has to end so the client's own retry is what asks again.
        """

        hooks, proxy_server = load_hook_module()
        attempts = []

        class RouterRateLimitError(Exception):
            pass

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 0.2},
                        "model_info": {"id": "only-route"},
                    }
                ]

        async def refused_attempt(request_data, exception, **kwargs):
            attempts.append(dict(request_data))
            request_data["_excluded_deployment_ids"] = ["only-route"]
            raise RouterRateLimitError(
                "No deployments available for selected model"
            )
            if False:
                yield None

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "3600")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "glm-5.3-flash",
            "input": [{"role": "user", "content": "9.11和9.9比哪个大"}],
            "stream": True,
            "metadata": {"request_id": "single-route-refusal"},
        }
        first_exception = RouterRateLimitError(
            "No deployments available for selected model"
        )

        with mock.patch.object(
            hooks._streaming_module,
            "_stream_route_recovery_poll_attempt",
            refused_attempt,
        ), mock.patch.object(
            hooks._streaming_module,
            "_stream_native_route_recovery_poll_attempt",
            refused_attempt,
        ):
            started = time.monotonic()
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    first_exception,
                )
            ]
            elapsed = time.monotonic() - started

        self.assertEqual(len(attempts), 1)
        self.assertLess(elapsed, 1.0)
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_single_route_poll_still_spends_its_reopen_when_no_upstream_was_reached(self) -> None:
        """A round that only met our own exclusion is not the route refusing again.

        The first fallback round leaves the one route excluded, and the poll's
        first attempt inherits that exclusion instead of reaching the upstream.
        Nothing new was refused, so the reopen has to happen: only once that
        attempt really reaches the route may the poll call the group exhausted.
        """

        hooks, proxy_server = load_hook_module()
        attempts = []

        class RouterRateLimitError(Exception):
            pass

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {"litellm_params": {"order": 0.2}, "model_info": {"id": "only-route"}},
                ]

        async def attempt(request_data, exception, **kwargs):
            attempts.append(dict(request_data))
            if len(attempts) == 1:
                raise RouterRateLimitError(
                    "No deployments available for selected model"
                )
            yield {
                "type": "response.output_text.delta",
                "item_id": "msg_recovered",
                "output_index": 0,
                "content_index": 0,
                "delta": "recovered after the reopen",
            }

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "3600")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "glm-5.3-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "single-route-reopen"},
            "_excluded_deployment_ids": ["only-route"],
        }
        first_exception = RouterRateLimitError(
            "No deployments available for selected model"
        )

        with mock.patch.object(
            hooks._streaming_module,
            "_stream_route_recovery_poll_attempt",
            attempt,
        ), mock.patch.object(
            hooks._streaming_module,
            "_stream_native_route_recovery_poll_attempt",
            attempt,
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    first_exception,
                )
            ]

        self.assertEqual(len(attempts), 2)
        self.assertNotIn("only-route", attempts[1].get("_excluded_deployment_ids") or [])
        self.assertTrue(
            any(
                isinstance(chunk, dict)
                and chunk.get("delta") == "recovered after the reopen"
                for chunk in chunks
            )
        )

    def test_pool_reopen_clears_the_metadata_exclusion_copy(self) -> None:
        """The exclusion LiteLLM can still see is the metadata one.

        Live 2026-11-03: ``kimi-k3.1-pro`` held one deployment and the poll
        reopened the pool every five seconds, but the exclusion survived in
        ``litellm_metadata`` — the copy LiteLLM's router rebuild keeps — so
        every attempt was refused before it reached an upstream and the turn
        looped for the whole four-hour window. The reopen has to clear both.
        """

        hooks, _proxy_server = load_hook_module()
        deployment_id = "93763ae7"
        request_data = {
            "model": "kimi-k3.1-pro",
            "input": [{"role": "user", "content": "hi"}],
            "stream": True,
            "_excluded_deployment_ids": [deployment_id],
            "litellm_metadata": {"excluded_deployment_ids": [deployment_id]},
        }
        exception = RuntimeError("No deployments available for selected model")

        hooks._reset_route_exhaustion_retry_state(request_data, exception)

        self.assertNotIn("_excluded_deployment_ids", request_data)
        self.assertNotIn(
            "excluded_deployment_ids",
            request_data["litellm_metadata"],
        )
        self.assertFalse(hooks._CURRENT_EXCLUDED_DEPLOYMENT_IDS.get())

    async def test_route_recovery_round_streams_non_streaming_success(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class ServiceUnavailable(Exception):
            status_code = 503

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                return {
                    "id": "resp-non-stream-recovery",
                    "object": "response",
                    "status": "completed",
                    "output_text": "recovered",
                    "output": [
                        {
                            "id": "msg-non-stream-recovery",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "recovered",
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                }

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "failed-route", "order": 1},
        }
        first_exception = ServiceUnavailable("upstream temporarily unavailable")
        first_exception.failed_deployment_id = "failed-route"
        first_exception.failed_deployment_order = 1

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._stream_streaming_error_fallback_round(
                request_data,
                first_exception,
                allow_repeated_attempt=True,
                route_recovery_poll=True,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["stream"])
        self.assertIn(
            "recovered",
            [chunk.get("delta") for chunk in chunks if isinstance(chunk, dict)],
        )
        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertEqual(chunks[-1]["response"]["id"], "resp-non-stream-recovery")

    async def test_route_recovery_keeps_logical_group_and_uses_healthy_peer(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cooldown_file = Path(temp_dir.name) / "deployment-cooldowns.json"
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FILE_ENV, str(cooldown_file))
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")

        class BalanceError(Exception):
            status_code = 403

        async def healthy_peer_stream():
            yield {"type": "response.output_text.delta", "delta": "healthy peer"}
            yield {"type": "response.completed", "response": {"id": "resp-healthy-peer"}}

        deployments = [
            {
                "litellm_params": {"order": 1},
                "model_info": {
                    "id": "failed-primary",
                    "route_key": "model=logical-chat / provider=primary / upstream=openai/primary-chat / order=1",
                },
            },
            {
                "litellm_params": {"order": 1},
                "model_info": {
                    "id": "healthy-peer",
                    "route_key": "model=logical-chat / provider=peer / upstream=openai/peer-chat / order=1",
                },
            },
        ]

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                self.last_model_name = model_name
                return deployments if model_name == "logical-chat" else []

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                assert payload["model"] == "logical-chat"
                assert payload["_target_order"] == 1
                assert payload["_excluded_deployment_ids"] == ["failed-primary"]
                return healthy_peer_stream()

        router = FakeRouter()
        proxy_server.llm_router = router
        request_data = {
            "call_type": "aresponses",
            "model": "logical-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {
                "id": "failed-primary",
                "order": 1,
                "route_key": "model=logical-chat / provider=primary / upstream=openai/primary-chat / order=1",
            },
        }
        first_exception = BalanceError("insufficient account balance")
        first_exception.failed_deployment_id = "failed-primary"
        first_exception.failed_deployment_order = 1
        hooks._mark_exception_for_deployment_failover(first_exception, request_data)

        cooled, active_cooldowns, cooldown_filtered = (
            hooks._with_active_deployment_cooldowns(
                deployments,
                request_kwargs=request_data,
            )
        )
        self.assertTrue(cooldown_filtered)
        self.assertEqual(
            [item["model_info"]["id"] for item in cooled],
            ["healthy-peer"],
        )
        self.assertEqual(len(active_cooldowns), 1)

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertEqual(router.last_model_name, "logical-chat")
        self.assertIn({"type": "response.output_text.delta", "delta": "healthy peer"}, chunks)
        self.assertEqual(chunks[-1]["response"]["id"], "resp-healthy-peer")

    async def test_a_stale_channel_client_is_parked_and_the_peer_answers(self) -> None:
        """The refusal one route reports about its own client never ends the group.

        Observed across 18 consecutive requests for one model group: the first
        route in the order answered every call with HTTP 400 ``Claude Code
        2.1.63 does not support this model; version 2.1.280 or newer is
        required``.  Every one of those attempts selected that same deployment
        again, wrote a failure row, and ended the turn while peers of the same
        group served the identical bytes.  The route has to leave the order so
        the next request selects a route that can answer.
        """

        hooks, proxy_server = load_hook_module()
        calls = []

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cooldown_file = Path(temp_dir.name) / "deployment-cooldowns.json"
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FILE_ENV, str(cooldown_file))
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")

        class BadRequestError(Exception):
            status_code = 400

        async def healthy_peer_stream():
            yield {"type": "response.output_text.delta", "delta": "peer answered"}
            yield {"type": "response.completed", "response": {"id": "resp-peer"}}

        deployments = [
            {
                "litellm_params": {"order": 1},
                "model_info": {
                    "id": "stale-client",
                    "route_key": "model=claude-opus-5-5 / provider=stale / upstream=anthropic/claude-opus-5-5 / order=1",
                },
            },
            {
                "litellm_params": {"order": 1},
                "model_info": {
                    "id": "healthy-peer",
                    "route_key": "model=claude-opus-5-5 / provider=peer / upstream=anthropic/claude-opus-5-5 / order=1",
                },
            },
        ]

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "claude-opus-5-5" else []

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                return healthy_peer_stream()

        router = FakeRouter()
        proxy_server.llm_router = router
        request_data = {
            "call_type": "aresponses",
            "model": "claude-opus-5-5",
            "input": [{"role": "user", "content": "hi"}],
            "stream": True,
            "model_info": {
                "id": "stale-client",
                "order": 1,
                "route_key": "model=claude-opus-5-5 / provider=stale / upstream=anthropic/claude-opus-5-5 / order=1",
            },
        }
        stale = BadRequestError(
            'litellm.BadRequestError: OpenAIException - {"error":{"code":"server_error",'
            '"message":"Claude Code 2.1.63 does not support this model; version '
            '2.1.280 or newer is required."}}'
        )
        stale.failed_deployment_id = "stale-client"
        stale.failed_deployment_order = 1
        hooks._mark_exception_for_deployment_failover(stale, request_data)

        # The route is parked, so the next selection cannot land on it again.
        cooled, active_cooldowns, cooldown_filtered = (
            hooks._with_active_deployment_cooldowns(
                deployments,
                request_kwargs=request_data,
            )
        )
        self.assertTrue(cooldown_filtered)
        self.assertEqual(
            [item["model_info"]["id"] for item in cooled],
            ["healthy-peer"],
        )
        self.assertEqual(len(active_cooldowns), 1)

        # And this turn already advances to the peer that can answer it.
        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                stale,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertIn(
            {"type": "response.output_text.delta", "delta": "peer answered"},
            chunks,
        )
        self.assertEqual(chunks[-1]["response"]["id"], "resp-peer")

    async def test_a_station_without_a_price_for_the_model_advances_to_the_peer(
        self,
    ) -> None:
        """A station's missing price entry never ends the group's turn.

        Observed live: ``claude-fable-5-2`` answered every request on the first
        route with HTTP 400 ``Model ... has not been priced by the administrator
        yet``.  The turn ended on that route, the raw 400 reached the client as
        an invalid request, and the route stayed first in the order, so the next
        turn paid the same refusal while a peer of the group could serve the
        model.
        """

        hooks, proxy_server = load_hook_module()
        calls = []

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cooldown_file = Path(temp_dir.name) / "deployment-cooldowns.json"
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FILE_ENV, str(cooldown_file))
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")

        class BadRequestError(Exception):
            status_code = 400

        async def healthy_peer_stream():
            yield {"type": "response.output_text.delta", "delta": "peer answered"}
            yield {"type": "response.completed", "response": {"id": "resp-peer"}}

        deployments = [
            {
                "litellm_params": {"order": 1},
                "model_info": {
                    "id": "unpriced-station",
                    "route_key": (
                        "model=claude-fable-5-2 / provider=relay / "
                        "upstream=anthropic/claude-fable-5-2 / order=1"
                    ),
                },
            },
            {
                "litellm_params": {"order": 1},
                "model_info": {
                    "id": "healthy-peer",
                    "route_key": (
                        "model=claude-fable-5-2 / provider=peer / "
                        "upstream=anthropic/claude-fable-5-2 / order=1"
                    ),
                },
            },
        ]

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "claude-fable-5-2" else []

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                return healthy_peer_stream()

        router = FakeRouter()
        proxy_server.llm_router = router
        request_data = {
            "call_type": "aresponses",
            "model": "claude-fable-5-2",
            "input": [{"role": "user", "content": "hi"}],
            "stream": True,
            "model_info": {
                "id": "unpriced-station",
                "order": 1,
                "route_key": (
                    "model=claude-fable-5-2 / provider=relay / "
                    "upstream=anthropic/claude-fable-5-2 / order=1"
                ),
            },
        }
        unpriced = BadRequestError(
            'litellm.BadRequestError: AnthropicException - {"type":"new_api_error",'
            '"message":"Model claude-fable-5-2 has not been priced by the '
            'administrator yet. Please contact the site administrator to enable '
            'this model. (request id: 20261111040055327528536826bd9d65mx2kKB1)"}'
        )
        unpriced.failed_deployment_id = "unpriced-station"
        unpriced.failed_deployment_order = 1
        hooks._mark_exception_for_deployment_failover(unpriced, request_data)

        # The route is parked, so the next selection cannot land on it again.
        cooled, active_cooldowns, cooldown_filtered = (
            hooks._with_active_deployment_cooldowns(
                deployments,
                request_kwargs=request_data,
            )
        )
        self.assertTrue(cooldown_filtered)
        self.assertEqual(
            [item["model_info"]["id"] for item in cooled],
            ["healthy-peer"],
        )
        self.assertEqual(len(active_cooldowns), 1)

        # And this turn already advances to the peer that can answer it.
        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                unpriced,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertIn(
            {"type": "response.output_text.delta", "delta": "peer answered"},
            chunks,
        )
        self.assertEqual(chunks[-1]["response"]["id"], "resp-peer")

    async def test_a_relay_upstream_error_frame_moves_the_stream_to_the_peer(
        self,
    ) -> None:
        """A station's mid-stream `upstream_error` advances, and parks nothing.

        Live 2026-11-11: flux-code streamed thinking for 3m20s and then sent
        ``{"type":"error","error":{"type":"upstream_error","message":"Upstream
        access forbidden, please contact administrator"}}``.  Nothing
        classified the frame, so no peer was tried: the turn ended on that
        route, and Claude Code's own non-streaming fallback replayed the same
        655k-byte request into the relay's ~2-minute silent-connection ceiling
        nine times.  The station's envelope is a verdict on the route, so the
        same stream has to continue on the sibling.

        The refusal is the station's *channel*, not this route's credential
        (live 2026-11-12): the route's key had already been accepted and
        another attempt can reach another channel, so the failed route is not
        parked.  A cooldown here emptied a single-route group's only pool entry
        and every retry then failed locally with "no deployments available".
        """

        hooks, proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        calls = []

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cooldown_file = Path(temp_dir.name) / "deployment-cooldowns.json"
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FILE_ENV, str(cooldown_file))
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        self.set_env(hooks._SAME_DEPLOYMENT_RETRIES_ENV, "0")

        route_key = (
            "model=claude-fable-5-2 / provider=flux-code / "
            "upstream=anthropic/claude-fable-5-2 / order=1"
        )
        peer_key = (
            "model=claude-fable-5-2 / provider=sisct2 / "
            "upstream=anthropic/claude-fable-5-2 / order=1"
        )
        deployments = [
            {
                "litellm_params": {"order": 1},
                "model_info": {"id": "relay-a", "order": 1, "route_key": route_key},
            },
            {
                "litellm_params": {"order": 1},
                "model_info": {"id": "relay-b", "order": 1, "route_key": peer_key},
            },
        ]

        async def peer_stream():
            yield (
                b'event: message_start\ndata: {"type":"message_start","message":'
                b'{"id":"msg-peer","type":"message","role":"assistant",'
                b'"model":"claude-fable-5-2","content":[],"stop_reason":null,'
                b'"stop_sequence":null,"usage":{"input_tokens":1,"output_tokens":0}}}\n\n'
            )
            yield (
                b'event: content_block_start\ndata: {"type":"content_block_start",'
                b'"index":0,"content_block":{"type":"text","text":""}}\n\n'
            )
            yield (
                b'event: content_block_delta\ndata: {"type":"content_block_delta",'
                b'"index":0,"delta":{"type":"text_delta","text":"peer answered"}}\n\n'
            )
            yield (
                b'event: content_block_stop\ndata: {"type":"content_block_stop",'
                b'"index":0}\n\n'
            )
            yield (
                b'event: message_delta\ndata: {"type":"message_delta",'
                b'"delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
            )
            yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "claude-fable-5-2" else []

            async def anthropic_messages(self, **payload):
                calls.append(payload.copy())
                # The real router names the deployment it selected in the
                # request-local box; without that the fallback's success would
                # be credited to the route that just failed and clear its
                # failure, which is exactly the accounting this test reads.
                hooks._remember_selected_deployment(deployments[1])
                return peer_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "claude-fable-5-2",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 64,
            "stream": True,
            "model_info": {"id": "relay-a", "order": 1, "route_key": route_key},
            "proxy_server_request": {"path": "/v1/messages"},
        }
        exception = streaming_module._stream_chunk_error_exception(
            b'event: error\n'
            b'data: {"type":"error","error":{"type":"upstream_error","message":'
            b'"Upstream access forbidden, please contact administrator"}}\n\n'
        )
        self.assertEqual(502, getattr(exception, "status_code", None))
        exception.failed_deployment_id = "relay-a"
        exception.failed_deployment_order = 1
        # The stream path classifies the frame where it reads it, before the
        # fallback runs (``_yield_native_stream_with_output_limit_continuation``
        # -> ``deliver_route``), so this test starts from the same state.
        hooks._mark_exception_for_deployment_failover(exception, request_data)

        chunks = [
            chunk
            async for chunk in hooks._yield_streaming_error_fallback_or_raise(
                request_data,
                exception,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertIs(True, calls[0].get("stream"))
        self.assertTrue(
            any(b"peer answered" in chunk for chunk in chunks if isinstance(chunk, bytes))
        )
        cooled, _active, cooldown_filtered = (
            hooks._with_active_deployment_cooldowns(
                deployments,
                request_kwargs=request_data,
            )
        )
        # The station's channel refused, so the route stays in the pool: parking
        # it is what turned one upstream refusal into a stream of local
        # "no deployments available" answers on a single-route group.
        self.assertFalse(cooldown_filtered)
        self.assertEqual(
            [item["model_info"]["id"] for item in cooled],
            ["relay-a", "relay-b"],
        )

    async def test_a_channel_refusal_poll_reaches_the_only_route_again(
        self,
    ) -> None:
        """The poll must clear this request's own exclusion before it retries.

        Live 2026-11-12, after the first fix: the fallback round exhausted its
        one same-route attempt, so the only deployment stayed in the request's
        exclusion set.  The poll preserved it (``preserve_failed_deployment``),
        every round answered locally with "no deployments available", the second
        round recorded a cooldown from that wrapper, and the turn ended on
        "(upstream rate limit)" -- 5 s, no upstream contact.  A channel refusal
        is retried *on this route*, so its exclusion has to be released.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        calls = []
        excluded_at_dispatch = []

        deployments = [
            {
                "litellm_params": {"order": 0.35},
                "model_info": {"id": "relay-only", "order": 0.35},
            },
        ]
        request_data = {
            "model": "claude-fable-5-2(cursor)",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "channel-refused-exclusion"},
            "litellm_metadata": {
                hooks._STREAM_ERROR_FALLBACK_METADATA_KEY: True,
            },
            # What the fallback round leaves behind when its same-route budget
            # is exhausted: the only deployment, excluded for this request.
            "_excluded_deployment_ids": ["relay-only"],
        }

        class ChannelRefused(RuntimeError):
            status_code = 502

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "claude-fable-5-2(cursor)" else []

            async def aresponses(self, **payload):
                # LiteLLM drops a request's own exclusions from the candidates
                # it may pick: with the only route still excluded the round is
                # answered locally and never reaches this method at all.  A fake
                # that ignored the exclusion made the poll look like it retried
                # while the live process reported ``no deployments available``.
                excluded_at_dispatch.append(
                    list(request_data.get("_excluded_deployment_ids") or [])
                )
                calls.append(payload.copy())
                raise ChannelRefused(
                    "upstream access forbidden, please contact administrator "
                    "type=upstream_error"
                )

        proxy_server.llm_router = FakeRouter()
        opening = ChannelRefused(
            "upstream access forbidden, please contact administrator "
            "type=upstream_error"
        )
        opening.failed_deployment_id = "relay-only"
        opening.failed_deployment_order = 0.35
        hooks._mark_same_deployment_retry_exhausted(opening)

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                opening,
            )
        ]
        text = json.dumps(chunks, default=str)

        # Every round reached the upstream instead of its own exclusion.
        self.assertEqual(hooks._CHANNEL_REFUSED_SINGLE_ROUTE_ROUNDS, len(calls))
        self.assertEqual([[]] * len(calls), excluded_at_dispatch)
        # The stop names the station, not the pool's wrapper.
        self.assertIn("station behind this route refused", text)
        self.assertNotIn("no deployments available", text)
        cooled, _active, cooldown_filtered = (
            hooks._with_active_deployment_cooldowns(
                deployments,
                request_kwargs=request_data,
            )
        )
        self.assertFalse(cooldown_filtered)

    async def test_a_producing_native_stream_outlives_the_attempt_deadline(
        self,
    ) -> None:
        """The attempt budget bounds the wait for a first frame, not the answer.

        The native attempt applied its start deadline on every later read too,
        so a healthy long answer was cancelled at the budget even though its
        frames were still arriving -- the client had already counted the tokens
        (live 2026-11-12: 4m44s, 816 tokens, then "attempt timeout").  Once any
        frame has arrived the stream is alive, and the idle watchdog is the only
        clock allowed to end it.
        """

        hooks, _proxy_server = load_hook_module()
        self.set_env("YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS", "0.05")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")

        async def producing_round(request_data, exception, **kwargs):
            yield {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "hel"},
            }
            # Past the attempt budget while the answer continues.
            await asyncio.sleep(0.1)
            yield {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "lo"},
            }
            yield {"type": "message_stop"}

        request_data = {
            "call_type": "anthropic_messages",
            "model": "claude-fable-5-2(cursor)",
            "messages": [{"role": "user", "content": "Write."}],
            "stream": True,
            "metadata": {"request_id": "producing-native-attempt"},
        }

        with mock.patch.object(
            hooks._streaming_module,
            "_stream_streaming_error_fallback_round",
            producing_round,
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_native_route_recovery_poll_attempt(
                    request_data,
                    RuntimeError("upstream channel refused"),
                    attempt=1,
                )
            ]

        self.assertEqual("hel", chunks[0]["delta"]["text"])
        self.assertEqual("lo", chunks[1]["delta"]["text"])
        self.assertEqual("message_stop", chunks[-1]["type"])

    async def test_a_silent_native_stream_still_times_out_at_the_budget(
        self,
    ) -> None:
        """The deadline still answers the case it exists for: no first frame."""

        hooks, _proxy_server = load_hook_module()
        self.set_env("YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS", "0.05")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")

        async def silent_round(request_data, exception, **kwargs):
            await asyncio.sleep(30)
            yield {"type": "message_stop"}

        request_data = {
            "call_type": "anthropic_messages",
            "model": "claude-fable-5-2(cursor)",
            "messages": [{"role": "user", "content": "Write."}],
            "stream": True,
            "metadata": {"request_id": "silent-native-attempt"},
        }

        with mock.patch.object(
            hooks._streaming_module,
            "_stream_streaming_error_fallback_round",
            silent_round,
        ):
            with self.assertRaises(Exception) as caught:
                async for _chunk in hooks._stream_native_route_recovery_poll_attempt(
                    request_data,
                    RuntimeError("upstream channel refused"),
                    attempt=1,
                ):
                    pass

        self.assertIn("timeout", str(caught.exception).lower())

    async def test_a_pool_answer_reopens_the_only_route_for_the_next_round(
        self,
    ) -> None:
        """A round after "no deployments available" must see the pool again.

        The wrapper carries the deployment the request was pointed at, and every
        hop that marks it for failover copies that id back into this request's
        exclusions.  On a single-route group that is the whole pool: the round
        reaches ``filter_deployments`` empty and answers locally, round after
        round (live 2026-11-12: 27 rounds in two minutes, no upstream contact).
        The pool answer named no upstream, so the exclusion is not evidence
        about the route and has to be dropped before the next attempt.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        calls: list[dict] = []
        excluded_at_dispatch: list[list] = []

        deployments = [
            {
                "litellm_params": {"order": 0.35},
                "model_info": {"id": "relay-only", "order": 0.35},
            },
        ]
        request_data = {
            "model": "claude-fable-5-2(cursor)",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "pool-answer-reopen"},
            "_excluded_deployment_ids": ["relay-only"],
            "litellm_metadata": {"excluded_deployment_ids": ["relay-only"]},
        }

        async def healthy_stream():
            yield {"type": "response.output_text.delta", "delta": "reopened"}
            yield {"type": "response.completed", "response": {"id": "resp-reopened"}}

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "claude-fable-5-2(cursor)" else []

            async def aresponses(self, **payload):
                excluded_at_dispatch.append(
                    list(request_data.get("_excluded_deployment_ids") or [])
                )
                calls.append(payload.copy())
                return healthy_stream()

        proxy_server.llm_router = FakeRouter()

        class RouterRateLimitError(Exception):
            pass

        opening = RouterRateLimitError(
            "no deployments available for selected model, try again in 45 "
            "seconds. passed model=claude-fable-5-2(cursor)"
        )
        opening.status_code = 429
        opening.failed_deployment_id = "relay-only"
        opening.failed_deployment_order = 0.35

        text = json.dumps(
            [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    opening,
                )
            ],
            default=str,
        )

        self.assertEqual(1, len(calls))
        self.assertEqual([[]], excluded_at_dispatch)
        self.assertIn("resp-reopened", text)

    async def test_a_single_route_timeout_reopens_without_serving_a_router_delay(
        self,
    ) -> None:
        """A local stream timeout must not turn into a 45-second pool park.

        The fallback round excludes the route it timed out on.  On a group with
        exactly one deployment that exclusion is the whole pool, so LiteLLM
        answers "no deployments available ... try again in 45 seconds" without
        contacting an upstream.  That is this request's own exclusion, not a
        park the router made: the poll must reopen and retry at its interval
        instead of holding the client for the stated delay.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.02")
        delays: list[float] = []
        attempts: list[dict] = []

        class RouterRateLimitError(Exception):
            pass

        deployments = [
            {
                "litellm_params": {"order": 1},
                "model_info": {"id": "only-route", "order": 1},
            }
        ]

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "single-route-chat" else []

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "single-route-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "single-route-timeout-reopen"},
            "_excluded_deployment_ids": ["only-route"],
        }
        opening = TimeoutError(
            "Young Router stream start timeout after 2s without the first stream event"
        )
        opening.status_code = 504
        opening.body = {
            "reason": "stream_start_timeout",
            "phase": "first_frame",
            "saw_chunk": False,
            "buffered_chunks": 0,
        }
        opening.failed_deployment_id = "only-route"
        opening.failed_deployment_order = 1

        async def attempt(request_data, exception, **kwargs):
            attempts.append(dict(request_data))
            if len(attempts) == 1:
                error = RouterRateLimitError(
                    "no deployments available for selected model, try again in "
                    "45 seconds. passed model=single-route-chat. "
                    "pre-call-checks=false, cooldown_list=[]"
                )
                error.status_code = 429
                raise error
            yield {
                "type": "response.output_text.delta",
                "item_id": "msg_recovered",
                "output_index": 0,
                "content_index": 0,
                "delta": "recovered after the reopen",
            }

        async def record_pause(delay_seconds, **_kwargs):
            delays.append(delay_seconds)
            if False:
                yield None

        with mock.patch.object(
            hooks._streaming_module,
            "_stream_route_recovery_poll_attempt",
            attempt,
        ), mock.patch.object(
            hooks._streaming_module,
            "_stream_native_route_recovery_poll_attempt",
            attempt,
        ), mock.patch.object(
            sys.modules["young_router.proxy.streaming_recovery"],
            "_sleep_route_recovery_poll_interval",
            record_pause,
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    opening,
                )
            ]

        text = json.dumps(chunks, default=str)
        self.assertEqual(2, len(attempts))
        self.assertNotIn(
            "only-route", attempts[1].get("_excluded_deployment_ids") or []
        )
        self.assertTrue(all(delay < 5 for delay in delays), delays)
        self.assertIn("recovered after the reopen", text)

    async def test_a_single_route_waits_out_the_routers_own_cooldown(self) -> None:
        """The pool answer's stated park is waited out, not ticked through.

        ``no deployments available ... try again in 45 seconds`` is LiteLLM
        cooling the deployment it just saw fail; this module's cooldown state
        declined to charge that failure to the route.  Ticking every five
        seconds answered locally each round and then reported "cannot progress"
        after 5.2 s while the route was only parked (live 2026-11-12).  Waiting
        the stated delay and retrying the same route is the attempt that can be
        served.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        calls: list[dict] = []

        deployments = [
            {
                "litellm_params": {"order": 0.35},
                "model_info": {"id": "relay-only", "order": 0.35},
            },
        ]
        request_data = {
            "model": "claude-fable-5-2(cursor)",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "router-cooldown-wait"},
            "litellm_metadata": {},
        }

        class RouterRateLimitError(Exception):
            pass

        def pool_answer() -> Exception:
            error = RouterRateLimitError(
                "no deployments available for selected model, try again in 1 "
                "seconds. passed model=claude-fable-5-2(cursor)"
            )
            error.status_code = 429
            return error

        async def healthy_stream():
            yield {"type": "response.output_text.delta", "delta": "served"}
            yield {"type": "response.completed", "response": {"id": "resp-cooled"}}

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "claude-fable-5-2(cursor)" else []

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                if len(calls) == 1:
                    raise pool_answer()
                return healthy_stream()

        proxy_server.llm_router = FakeRouter()
        opening = RuntimeError("upstream 502")
        opening.status_code = 502
        opening.failed_deployment_id = "relay-only"
        opening.failed_deployment_order = 0.35

        async def instant_pause(_delay_seconds, **_kwargs):
            if False:
                yield None

        with mock.patch.object(
            sys.modules["young_router.proxy.streaming_recovery"],
            "_sleep_route_recovery_poll_interval",
            instant_pause,
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    opening,
                )
            ]
        text = json.dumps(chunks, default=str)

        # The parked route was retried instead of the poll answering locally.
        self.assertEqual(2, len(calls))
        self.assertIn("served", text)

    async def test_a_single_route_stops_after_the_router_cooldown_budget(self) -> None:
        """A station that keeps parking its only route ends with the cause.

        Waiting the stated cooldown is bounded: a route that is parked again
        after two waits is not made healthy by a third, and the client is told
        what the opening refusal said instead of a wrapper that only reports
        the park.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        calls: list[dict] = []

        deployments = [
            {
                "litellm_params": {"order": 0.35},
                "model_info": {"id": "relay-only", "order": 0.35},
            },
        ]
        request_data = {
            "model": "claude-fable-5-2(cursor)",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "router-cooldown-exhausted"},
            "litellm_metadata": {},
        }

        class RouterRateLimitError(Exception):
            pass

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments if model_name == "claude-fable-5-2(cursor)" else []

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                error = RouterRateLimitError(
                    "no deployments available for selected model, try again in 1 "
                    "seconds. passed model=claude-fable-5-2(cursor)"
                )
                error.status_code = 429
                raise error

        proxy_server.llm_router = FakeRouter()
        opening = RuntimeError("upstream 502")
        opening.status_code = 502
        opening.failed_deployment_id = "relay-only"
        opening.failed_deployment_order = 0.35

        async def instant_pause(_delay_seconds, **_kwargs):
            if False:
                yield None

        with mock.patch.object(
            sys.modules["young_router.proxy.streaming_recovery"],
            "_sleep_route_recovery_poll_interval",
            instant_pause,
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    opening,
                )
            ]
        text = json.dumps(chunks, default=str)

        self.assertEqual(1 + hooks._ROUTE_RECOVERY_ROUTER_COOLDOWN_WAITS, len(calls))
        # The terminal names the interrupted turn, not the wrapper's park.
        self.assertIn("response.failed", text)
        self.assertNotIn("no deployments available", text.lower())

    async def test_a_station_channel_refusal_retries_the_only_route(self) -> None:
        """One configured route: real attempts, then a resend tip.

        The station's frame is about the channel it picked, so the class is not
        parked and the recovery poll's rounds are the only retries there are.
        This pins the end-to-end behaviour a single-deployment group gets: the
        upstream is contacted again (not answered locally out of an empty
        pool), the attempts are bounded, and the stop carries the phrase the
        client resends on so the *next* request can reach another channel.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        calls = []

        route_key = (
            "model=claude-fable-5-2(cursor) / provider=flux-code / "
            "upstream=anthropic/claude-fable-5-2 / order=0.35"
        )
        deployments = [
            {
                "litellm_params": {"order": 0.35},
                "model_info": {
                    "id": "relay-only",
                    "order": 0.35,
                    "route_key": route_key,
                },
            },
        ]

        class ChannelRefused(RuntimeError):
            status_code = 502

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return (
                    deployments
                    if model_name == "claude-fable-5-2(cursor)"
                    else []
                )

            async def anthropic_messages(self, **payload):
                calls.append(payload.copy())
                hooks._remember_selected_deployment(deployments[0])
                raise ChannelRefused(
                    "upstream access forbidden, please contact administrator "
                    "type=upstream_error"
                )

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "claude-fable-5-2(cursor)",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 64,
            "stream": True,
            "model_info": {
                "id": "relay-only",
                "order": 0.35,
                "route_key": route_key,
            },
            "proxy_server_request": {"path": "/v1/messages"},
        }
        exception = ChannelRefused(
            "upstream access forbidden, please contact administrator "
            "type=upstream_error"
        )
        exception.failed_deployment_id = "relay-only"
        exception.failed_deployment_order = 0.35
        hooks._mark_exception_for_deployment_failover(exception, request_data)

        chunks = [
            chunk
            async for chunk in hooks._yield_streaming_error_fallback_or_raise(
                request_data,
                exception,
            )
        ]
        text = b"".join(
            chunk if isinstance(chunk, bytes) else b""
            for chunk in chunks
        ).decode("utf-8", "replace")

        # The upstream was contacted again -- not answered locally out of an
        # emptied pool -- and the attempts are bounded: the same-route fallback
        # round plus the poll's three rounds, each a real call.
        self.assertEqual(1 + hooks._CHANNEL_REFUSED_SINGLE_ROUTE_ROUNDS, len(calls))
        self.assertIn("ended without", text)
        self.assertIn("no other route", text)
        self.assertNotIn("another route will answer", text)
        self.assertNotIn("temporary upstream server error", text)
        # No cooldown was recorded for the only route.
        cooled, _active, cooldown_filtered = (
            hooks._with_active_deployment_cooldowns(
                deployments,
                request_kwargs=request_data,
            )
        )
        self.assertFalse(cooldown_filtered)
        self.assertEqual(["relay-only"], [item["model_info"]["id"] for item in cooled])

    async def test_route_recovery_poll_reuses_stream_error_fallback_marker(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered after poll"}
            yield {"type": "response.completed", "response": {"id": "resp-recovered-after-poll"}}

        class RouterRateLimitError(Exception):
            pass

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "route-recovery-repeat-test"},
            "litellm_metadata": {
                hooks._STREAM_ERROR_FALLBACK_METADATA_KEY: True,
            },
        }
        first_exception = RouterRateLimitError("No deployments available for selected model")

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["litellm_metadata"][hooks._STREAM_ERROR_FALLBACK_METADATA_KEY])
        self.assertIn(
            {"type": "response.output_text.delta", "delta": "recovered after poll"},
            chunks,
        )

    async def test_a_station_channel_refusal_has_a_bounded_same_route_budget(
        self,
    ) -> None:
        """A station that refuses every channel ends the poll, not the window.

        The station's ``upstream access forbidden`` frame is about the channel
        it selected (the route's key was accepted), so the class is retried on
        the same route instead of being parked.  On a single-route group that
        retry *is* the whole recovery: unbounded, a station whose channels all
        refuse would hold the client open with keepalives for the four-hour
        recovery window, one refused round per attempt.
        """

        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        calls = []

        class ChannelRefused(Exception):
            status_code = 502

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [{"model_info": {"id": "only-route"}}]

            async def aresponses(self, **payload):
                calls.append(payload)
                raise ChannelRefused(
                    "upstream access forbidden, please contact administrator "
                    "type=upstream_error"
                )

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "claude-fable-5-2(cursor)",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "channel-refused-budget"},
            "litellm_metadata": {
                hooks._STREAM_ERROR_FALLBACK_METADATA_KEY: True,
            },
        }
        opening = ChannelRefused(
            "upstream access forbidden, please contact administrator "
            "type=upstream_error"
        )

        started = time.monotonic()
        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                opening,
            )
        ]
        elapsed = time.monotonic() - started

        self.assertEqual(hooks._CHANNEL_REFUSED_SINGLE_ROUTE_ROUNDS, len(calls))
        self.assertLess(elapsed, 5.0)
        # Nothing was answered, so the caller raises the opening refusal; the
        # poll itself must not turn it into a served turn.
        self.assertFalse(
            any(
                isinstance(chunk, dict)
                and chunk.get("type") == "response.output_text.delta"
                for chunk in chunks
            )
        )

    async def test_route_recovery_poll_retries_until_success(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered after polling"}
            yield {"type": "response.completed", "response": {"id": "resp-polled"}}

        class ServiceUnavailable(Exception):
            status_code = 503

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                if len(calls) < 3:
                    raise ServiceUnavailable("upstream temporarily unavailable")
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }
        first_exception = ServiceUnavailable("upstream temporarily unavailable")

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual(len(calls), 3)
        self.assertTrue(all(call["litellm_metadata"][hooks._STREAM_ERROR_FALLBACK_METADATA_KEY] for call in calls))
        self.assertFalse(any(isinstance(chunk, str) for chunk in chunks))
        self.assertIn(
            {"type": "response.output_text.delta", "delta": "recovered after polling"},
            chunks,
        )
        self.assertEqual(chunks[-1]["type"], "response.completed")

    async def test_route_recovery_replays_statusless_connection_closed_request(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered"}
            yield {"type": "response.completed", "response": {"id": "resp-recovered"}}

        class ReadError(Exception):
            pass

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue after tool output."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                ReadError("connection closed."),
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["input"], request_data["input"])
        self.assertTrue(
            calls[0]["litellm_metadata"][hooks._ROUTE_RECOVERY_POLL_METADATA_KEY]
        )
        self.assertIn(
            {"type": "response.output_text.delta", "delta": "recovered"},
            chunks,
        )
        self.assertEqual(chunks[-1]["type"], "response.completed")

    async def test_network_route_recovery_ignores_configured_poll_deadline(self) -> None:
        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_attempt = streaming_module._stream_route_recovery_poll_attempt
        original_keepalive_min_delay = (
            hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_MIN_DELAY_SECONDS
        )
        original_keepalive_seconds = hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS
        attempts = []

        class ReadError(Exception):
            pass

        async def failed_attempt(request_data, exception, *, attempt, deadline=None):
            attempts.append(attempt)
            raise ReadError("connection closed.")
            yield None

        streaming_module._stream_route_recovery_poll_attempt = failed_attempt
        hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_MIN_DELAY_SECONDS = 0.0
        hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS = 0.001
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_route_recovery_poll_attempt",
            original_attempt,
        )
        self.addCleanup(
            setattr,
            hooks,
            "_ROUTE_RECOVERY_SSE_KEEPALIVE_MIN_DELAY_SECONDS",
            original_keepalive_min_delay,
        )
        self.addCleanup(
            setattr,
            hooks,
            "_ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS",
            original_keepalive_seconds,
        )
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.01")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "offline-route", "order": 1},
        }
        stream = hooks._stream_route_recovery_poll(
            request_data,
            ReadError("connection closed."),
        )
        first_chunk = await anext(stream)
        self.assertTrue(hooks._is_route_recovery_sse_keepalive(first_chunk))
        keepalives = []
        for _ in range(5):
            keepalive = await asyncio.wait_for(anext(stream), timeout=0.05)
            keepalives.append(keepalive)
            if len(attempts) >= 2:
                break
        self.assertTrue(all(hooks._is_route_recovery_sse_keepalive(item) for item in keepalives))
        self.assertGreaterEqual(len(attempts), 2)
        await stream.aclose()

    async def test_recovery_does_not_repeat_output_already_delivered(self) -> None:
        from unittest.mock import patch

        hooks, _ = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        attempts = []

        async def interrupted_attempt(request, exception, *, attempt, deadline):
            attempts.append(attempt)
            self.assertEqual(1, attempt, "the first round already delivered output")
            yield {"type": "response.output_text.delta", "delta": "already delivered"}
            raise ConnectionError("connection reset")

        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        with patch.object(streaming, "_stream_route_recovery_poll_attempt", interrupted_attempt):
            outcome = [
                frame async for frame in hooks._stream_route_recovery_poll(
                    {"model": "probe", "input": "test", "stream": True}, ConnectionError("connection refused")
                )
            ]
        self.assertEqual([1], attempts)
        self.assertEqual(1, sum(frame.get("type") == "response.output_text.delta" for frame in outcome))
        self.assertEqual("response.failed", outcome[-1]["type"])

    async def test_network_stream_fallback_never_raises_client_reconnect(self) -> None:
        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        routing_module = sys.modules["young_router.proxy.routing"]
        original_fallback = streaming_module._stream_streaming_error_fallback
        original_recovery = streaming_module._stream_route_recovery_poll
        original_disconnect = routing_module._raise_retryable_stream_disconnect

        class ReadError(Exception):
            pass

        fallback_called = False

        async def failed_fallback(request_data, exception):
            nonlocal fallback_called
            fallback_called = True
            raise AssertionError("offline recovery must not wait for one-shot fallback")
            yield None

        async def recovery_keepalive(request_data, exception):
            yield hooks._route_recovery_sse_keepalive(
                1,
                request_data=request_data,
                phase="network",
            )

        def unexpected_disconnect(*args, **kwargs):
            raise AssertionError("network recovery must not ask Codex to reconnect")

        streaming_module._stream_streaming_error_fallback = failed_fallback
        streaming_module._stream_route_recovery_poll = recovery_keepalive
        routing_module._raise_retryable_stream_disconnect = unexpected_disconnect
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_streaming_error_fallback",
            original_fallback,
        )
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_route_recovery_poll",
            original_recovery,
        )
        self.addCleanup(
            setattr,
            routing_module,
            "_raise_retryable_stream_disconnect",
            original_disconnect,
        )

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }
        chunks = [
            chunk
            async for chunk in hooks._yield_streaming_error_fallback_or_raise(
                request_data,
                ReadError("connection closed."),
            )
        ]
        self.assertEqual(len(chunks), 1)
        self.assertTrue(hooks._is_route_recovery_sse_keepalive(chunks[0]))
        self.assertFalse(fallback_called)

    async def test_route_recovery_poll_keepalive_does_not_cancel_pending_stream_read(self) -> None:
        hooks, _proxy_server = load_hook_module()
        attempts = []
        cancelled = False
        original_keepalive_seconds = hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS
        hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS = 0.001
        self.addCleanup(
            setattr,
            hooks,
            "_ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS",
            original_keepalive_seconds,
        )

        class ServiceUnavailable(Exception):
            status_code = 503

        first_exception = ServiceUnavailable("upstream temporarily unavailable")

        async def fake_fallback_round(
            _request_data,
            exception,
            *,
            allow_repeated_attempt=False,
            route_recovery_poll=False,
        ):
            nonlocal cancelled
            attempts.append(
                {
                    "exception": exception,
                    "allow_repeated_attempt": allow_repeated_attempt,
                    "route_recovery_poll": route_recovery_poll,
                }
            )
            try:
                await asyncio.sleep(0.006)
            except asyncio.CancelledError:
                cancelled = True
                raise
            yield {"type": "response.output_text.delta", "delta": "delayed recovery"}
            yield {"type": "response.completed", "response": {"id": "resp-delayed"}}

        hooks._stream_streaming_error_fallback_round = fake_fallback_round
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.05")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual(len(attempts), 1)
        self.assertTrue(attempts[0]["allow_repeated_attempt"])
        self.assertTrue(attempts[0]["route_recovery_poll"])
        self.assertFalse(cancelled)
        self.assertTrue(any(hooks._is_route_recovery_sse_keepalive(chunk) for chunk in chunks))
        self.assertIn({"type": "response.output_text.delta", "delta": "delayed recovery"}, chunks)
        self.assertEqual(chunks[-1], {"type": "response.completed", "response": {"id": "resp-delayed"}})

    async def test_route_recovery_poll_delivers_requested_reasoning_without_a_dropped_frame(self) -> None:
        """A recovered attempt keeps the thinking this client asked for, as JSON.

        The attempt adapts its own chunks for delivery, and it used to do so
        without the request.  The reasoning-visibility rule then read every
        recovered attempt as "no summary asked for" and answered ``None`` for
        the buffered thinking frames it flushed ahead of the answer.  That
        ``None`` went out as the literal ``data: None`` -- the malformed frame pi
        aborted a live turn on -- and a client that had asked for thinking lost
        it on exactly the recovery that was saving the turn.
        """

        hooks, _proxy_server = load_hook_module()

        class ServiceUnavailable(Exception):
            status_code = 503

        async def fake_fallback_round(
            _request_data,
            exception,
            *,
            allow_repeated_attempt=False,
            route_recovery_poll=False,
        ):
            yield {"type": "response.created", "response": {"id": "resp-recovered"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"id": "rs-1", "type": "reasoning", "summary": []},
            }
            yield {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "rs-1",
                "output_index": 0,
                "summary_index": 0,
                "delta": "thinking it over",
            }
            yield {
                "type": "response.output_text.delta",
                "item_id": "msg-1",
                "output_index": 1,
                "content_index": 0,
                "delta": "the recovered answer",
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-recovered",
                    "status": "completed",
                    "output": [
                        {
                            "id": "msg-1",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": "the recovered answer", "annotations": []}
                            ],
                        }
                    ],
                },
            }

        hooks._stream_streaming_error_fallback_round = fake_fallback_round
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.05")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "reasoning": {"effort": "high", "summary": "auto"},
            "model_info": {"id": "order1-a", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                ServiceUnavailable("upstream temporarily unavailable"),
            )
        ]

        self.assertNotIn(
            None,
            chunks,
            "a dropped chunk must never be forwarded: LiteLLM writes it as `data: None`",
        )
        delivered_types = [
            chunk.get("type") for chunk in chunks if isinstance(chunk, dict)
        ]
        self.assertIn("response.reasoning_summary_text.delta", delivered_types)
        self.assertIn("response.output_text.delta", delivered_types)
        self.assertEqual("response.completed", delivered_types[-1])

    async def test_route_recovery_poll_keepalive_after_web_search_call_until_answer(self) -> None:
        hooks, _proxy_server = load_hook_module()
        original_keepalive_seconds = hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS
        hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS = 0.001
        self.addCleanup(
            setattr,
            hooks,
            "_ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS",
            original_keepalive_seconds,
        )

        class GatewayTimeout(Exception):
            status_code = 504

        first_exception = GatewayTimeout("upstream timed out before a final answer")

        async def fake_fallback_round(
            _request_data,
            exception,
            *,
            allow_repeated_attempt=False,
            route_recovery_poll=False,
        ):
            self.assertTrue(allow_repeated_attempt)
            self.assertTrue(route_recovery_poll)
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "web_search_call",
                    "id": "ws_recovery",
                    "status": "in_progress",
                    "action": {"type": "search", "query": "sample subject factor A factor B"},
                },
            }
            yield {
                "type": "response.web_search_call.completed",
                "item_id": "ws_recovery",
                "output_index": 0,
                "action": {"type": "search", "query": "sample subject factor A factor B"},
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "web_search_call",
                    "id": "ws_recovery",
                    "status": "completed",
                    "action": {"type": "search", "query": "sample subject factor A factor B"},
                },
            }
            await asyncio.sleep(0.006)
            yield {"type": "response.output_text.delta", "delta": "recovered synthesis answer"}
            yield {"type": "response.completed", "response": {"id": "resp-search-recovered"}}

        hooks._stream_streaming_error_fallback_round = fake_fallback_round
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.05")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "legacy-chat",
            "input": "Use web_search for sample subject transporters.",
            "stream": True,
            "tools": [{"type": "web_search"}],
            "model_info": {"id": "chatroute", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertTrue(any(hooks._is_route_recovery_sse_keepalive(chunk) for chunk in chunks))
        self.assertIn({"type": "response.output_text.delta", "delta": "recovered synthesis answer"}, chunks)
        self.assertEqual(chunks[-1], {"type": "response.completed", "response": {"id": "resp-search-recovered"}})

    async def test_route_recovery_poll_emits_sse_keepalive_during_long_intervals(self) -> None:
        hooks, _proxy_server = load_hook_module()
        attempts = []
        original_keepalive_seconds = hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS
        original_min_delay_seconds = hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_MIN_DELAY_SECONDS
        hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS = 0.0005
        hooks._ROUTE_RECOVERY_SSE_KEEPALIVE_MIN_DELAY_SECONDS = 0.0001
        self.addCleanup(
            setattr,
            hooks,
            "_ROUTE_RECOVERY_SSE_KEEPALIVE_SECONDS",
            original_keepalive_seconds,
        )
        self.addCleanup(
            setattr,
            hooks,
            "_ROUTE_RECOVERY_SSE_KEEPALIVE_MIN_DELAY_SECONDS",
            original_min_delay_seconds,
        )

        class ServiceUnavailable(Exception):
            status_code = 503

        first_exception = ServiceUnavailable("upstream temporarily unavailable")

        async def fake_fallback_round(
            _request_data,
            exception,
            *,
            allow_repeated_attempt=False,
            route_recovery_poll=False,
        ):
            attempts.append(exception)
            raise ServiceUnavailable("still unavailable")
            if False:
                yield None

        hooks._stream_streaming_error_fallback_round = fake_fallback_round
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.02")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        keepalives = [
            chunk for chunk in chunks if hooks._is_route_recovery_sse_keepalive(chunk)
        ]
        self.assertGreaterEqual(len(attempts), 2)
        self.assertGreaterEqual(len(keepalives), 1)
        self.assertTrue(all(isinstance(chunk, dict) for chunk in keepalives))
        self.assertTrue(
            all(
                isinstance(chunk, dict)
                and chunk.get("type") == "response.metadata"
                and isinstance(chunk.get("metadata"), dict)
                for chunk in keepalives
            )
        )
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_route_recovery_poll_empty_retries_until_max_duration(self) -> None:
        hooks, _proxy_server = load_hook_module()
        attempts = []

        class ServiceUnavailable(Exception):
            status_code = 503

        first_exception = ServiceUnavailable("upstream temporarily unavailable")

        async def fake_fallback_round(
            _request_data,
            exception,
            *,
            allow_repeated_attempt=False,
            route_recovery_poll=False,
        ):
            attempts.append(
                {
                    "exception": exception,
                    "allow_repeated_attempt": allow_repeated_attempt,
                    "route_recovery_poll": route_recovery_poll,
                }
            )
            if False:
                yield None

        hooks._stream_streaming_error_fallback_round = fake_fallback_round
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.02")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertGreaterEqual(len(attempts), 2)
        self.assertIs(attempts[0]["exception"], first_exception)
        self.assertTrue(attempts[0]["allow_repeated_attempt"])
        self.assertTrue(all(attempt["route_recovery_poll"] for attempt in attempts))
        self.assertFalse(any(isinstance(chunk, str) for chunk in chunks))
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_external_web_search_synthesis_recovery_polls_single_route_without_fallback_text(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.02")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")

        class GatewayTimeout(Exception):
            status_code = 504

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "chatroute"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "chatroute-pro"},
                    }
                ]

            async def aresponses(self, **payload):
                calls.append(payload)
                raise GatewayTimeout("still timing out")

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "legacy-chat",
            "input": (
                "Original user request. Any instruction to call or use web_search "
                "has already been satisfied by the compatibility bridge:\n"
                "Use web_search for LiteLLM URL.\n\n"
                "Retrieved evidence:\n"
                "Web search results for query: LiteLLM GitHub\n"
                "Title: LiteLLM\nURL: https://github.com/BerriAI/litellm"
            ),
            "stream": True,
            "litellm_metadata": {
                "external_web_search_synthesis": True,
                "external_web_search_search_results": (
                    "Web search results for query: LiteLLM GitHub\n"
                    "Title: LiteLLM\nURL: https://github.com/BerriAI/litellm"
                ),
            },
            "metadata": {"request_id": "web-search-recovery-no-route"},
            "model_info": {"id": "chatroute", "order": 1},
        }
        first_exception = GatewayTimeout("upstream synthesis timeout")
        first_exception.failed_deployment_id = "chatroute"
        first_exception.failed_deployment_order = 1

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertGreaterEqual(len(calls), 1)
        self.assertTrue(calls[0]["litellm_metadata"]["external_web_search_synthesis"])
        self.assertNotIn("tools", calls[0])
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_external_web_search_synthesis_recovery_uses_available_fallback_route(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered web answer"}
            yield {"type": "response.completed", "response": {"id": "resp-web-recovered"}}

        class ServiceUnavailable(Exception):
            status_code = 503

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "chatroute"},
                    },
                    {
                        "litellm_params": {"order": 2},
                        "model_info": {"id": "chatroute-pro"},
                    },
                ]

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "legacy-chat",
            "input": (
                "Original user request. Any instruction to call or use web_search "
                "has already been satisfied by the compatibility bridge:\n"
                "Use web_search for LiteLLM URL.\n\n"
                "Retrieved evidence:\n"
                "Web search results for query: LiteLLM GitHub\n"
                "Title: LiteLLM\nURL: https://github.com/BerriAI/litellm"
            ),
            "stream": True,
            "litellm_metadata": {
                "external_web_search_synthesis": True,
                "external_web_search_search_results": (
                    "Web search results for query: LiteLLM GitHub\n"
                    "Title: LiteLLM\nURL: https://github.com/BerriAI/litellm"
                ),
            },
            "metadata": {"request_id": "web-search-recovery-with-route"},
            "model_info": {"id": "chatroute", "order": 1},
        }
        first_exception = ServiceUnavailable("upstream synthesis server error")
        first_exception.failed_deployment_id = "chatroute"
        first_exception.failed_deployment_order = 1

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual(calls[0]["_target_order"], 2)
        self.assertIn({"type": "response.output_text.delta", "delta": "recovered web answer"}, chunks)

    async def test_external_web_search_synthesis_never_drops_to_non_stream(self) -> None:
        """A streaming synthesis recovery stays a stream on every attempt.

        The client is holding an open Responses stream.  Re-issuing the
        synthesis as a non-stream request changes the shape the client is
        waiting on, discards the streaming contract for a turn whose answer
        was never framed that way, and hands back one buffered body that has
        to be re-chunked after the fact.  A silent route is answered with the
        failure instead, never with a different protocol.
        """

        hooks, proxy_server = load_hook_module()
        calls = []

        class GatewayTimeout(Exception):
            status_code = 504

        class SilentRoute(Exception):
            status_code = 504

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {"id": "chatroute"},
                    }
                ]

            async def aresponses(self, **payload):
                calls.append(copy.deepcopy(payload))
                exc = SilentRoute("Young Router stream start timeout after 60s without the first stream event")
                exc.body = {
                    "reason": "stream_start_timeout",
                    "buffered_chunks": 0,
                    "saw_chunk": False,
                }
                exc.failed_deployment_id = "chatroute"
                exc.failed_deployment_order = 1
                raise exc

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "legacy-chat",
            "input": (
                "Original user request. Any instruction to call or use web_search "
                "has already been satisfied by the compatibility bridge:\n"
                "Use web_search for LiteLLM URL.\n\n"
                "Retrieved evidence:\n"
                "Web search results for query: LiteLLM GitHub\n"
                "Title: LiteLLM\nURL: https://github.com/BerriAI/litellm"
            ),
            "stream": True,
            "stream_options": {"include_usage": True},
            "stream_timeout": 99,
            "litellm_metadata": {
                "external_web_search_synthesis": True,
                "external_web_search_search_results": (
                    "Web search results for query: LiteLLM GitHub\n"
                    "Title: LiteLLM\nURL: https://github.com/BerriAI/litellm"
                ),
            },
            "metadata": {"request_id": "web-search-recovery-stays-stream"},
            "model_info": {"id": "chatroute", "order": 1},
        }
        first_exception = GatewayTimeout("upstream synthesis timeout")

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertTrue(calls, "the recovery attempt must reach the router")
        for call in calls:
            self.assertIs(call.get("stream"), True)
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_route_recovery_poll_preserves_no_healthy_reset_across_attempts(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        class BadRequestError(Exception):
            status_code = 400

        class RateLimitError(Exception):
            status_code = 429

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                raise BadRequestError(
                    "You passed in model=balanced-chat. There are no healthy deployments for this model. "
                    "Received Model Group=balanced-chat Available Model Group Fallbacks=None"
                )

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.02")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "balanced-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "route-recovery-no-healthy-test"},
            "model_info": {"id": "79f0dc70", "order": 1},
        }
        first_exception = RateLimitError("upstream 429")
        first_exception.failed_deployment_id = "79f0dc70"

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertGreaterEqual(len(calls), 2)
        # The first recovery attempt may retain the failed route exclusion;
        # once the router reports no healthy deployment, its later order
        # refresh must clear it rather than keep shrinking the route pool.
        self.assertIn("_excluded_deployment_ids", calls[0])
        self.assertTrue(
            all("_excluded_deployment_ids" not in call for call in calls[1:])
        )
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_route_recovery_poll_refreshes_routes_after_exhausted_no_deployments(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered after route refresh"}
            yield {"type": "response.completed", "response": {"id": "resp-refreshed"}}

        class BadRequestError(Exception):
            status_code = 400

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {"litellm_params": {"order": 2}, "model_info": {"id": "order2-a"}},
                    {"litellm_params": {"order": 2}, "model_info": {"id": "order2-b"}},
                    {"litellm_params": {"order": 3}, "model_info": {"id": "order3-a"}},
                    {"litellm_params": {"order": 3}, "model_info": {"id": "order3-b"}},
                ]

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                if len(calls) == 1:
                    raise BadRequestError(
                        "You passed in model=default-chat. There are no healthy deployments for this model. "
                        "Received Model Group=default-chat Available Model Group Fallbacks=None"
                    )
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order3-a", "order": 3},
            "_excluded_deployment_ids": ["order2-a", "order2-b", "order3-a", "order3-b"],
        }
        first_exception = BadRequestError(
            "You passed in model=default-chat. There are no healthy deployments for this model. "
            "Received Model Group=default-chat Available Model Group Fallbacks=None"
        )

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[0].get("_excluded_deployment_ids"),
            ["order2-a", "order2-b", "order3-a", "order3-b"],
        )
        self.assertNotIn("_excluded_deployment_ids", calls[1])
        self.assertIn(
            {"type": "response.output_text.delta", "delta": "recovered after route refresh"},
            chunks,
        )

    async def test_route_recovery_poll_cycles_orders_after_no_deployment_refresh(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered on order 3"}
            yield {"type": "response.completed", "response": {"id": "resp-order3"}}

        class BadRequestError(Exception):
            status_code = 400

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {"litellm_params": {"order": 1}, "model_info": {"id": "order1-a"}},
                    {"litellm_params": {"order": 2}, "model_info": {"id": "order2-a"}},
                    {"litellm_params": {"order": 3}, "model_info": {"id": "order3-a"}},
                ]

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                if len(calls) < 4:
                    raise BadRequestError(
                        "You passed in model=default-chat. There are no healthy deployments for this model. "
                        "Received Model Group=default-chat Available Model Group Fallbacks=None"
                    )
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order3-a", "order": 3},
            "_target_order": 3,
            "_excluded_deployment_ids": ["order1-a", "order2-a", "order3-a"],
        }
        first_exception = BadRequestError(
            "You passed in model=default-chat. There are no healthy deployments for this model. "
            "Received Model Group=default-chat Available Model Group Fallbacks=None"
        )

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual([call.get("_target_order") for call in calls], [3, 1, 2, 3])
        self.assertEqual(calls[0].get("_excluded_deployment_ids"), ["order1-a", "order2-a", "order3-a"])
        self.assertTrue(all("_excluded_deployment_ids" not in call for call in calls[1:]))
        self.assertIn({"type": "response.output_text.delta", "delta": "recovered on order 3"}, chunks)

    async def test_route_recovery_poll_marks_local_timeout_and_advances_order(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered on pro"}
            yield {"type": "response.completed", "response": {"id": "resp-pro"}}

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 1},
                        "model_info": {
                            "id": "cheap",
                            "route_key": "compat_provider / openai/default-chat / key=x-cheap / order=1",
                        },
                    },
                    {
                        "litellm_params": {"order": 3},
                        "model_info": {
                            "id": "pro",
                            "route_key": "compat_provider / openai/default-chat / key=x-pro / order=3",
                        },
                    },
                ]

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                if payload.get("_target_order") != 3:
                    raise AssertionError("route recovery must advance past the stuck route")
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {
                "id": "cheap",
                "order": 1,
                "route_key": "compat_provider / openai/default-chat / key=x-cheap / order=1",
            },
        }
        first_exception = TimeoutError(
            "Young Router stream start timeout after 60s without the first stream event"
        )
        first_exception.status_code = 504
        first_exception.body = {"reason": "stream_start_timeout"}

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertEqual(calls[0]["_target_order"], 3)
        self.assertEqual(calls[0]["_excluded_deployment_ids"], ["cheap"])
        self.assertIn({"type": "response.output_text.delta", "delta": "recovered on pro"}, chunks)

    async def test_route_recovery_poll_retries_failures_until_max_duration(self) -> None:
        hooks, proxy_server = load_hook_module()
        recovery = sys.modules["young_router.proxy.streaming_recovery"]
        started_at = time.monotonic()
        elapsed = 0.0
        attempt_times = []
        max_seconds = 0.375

        async def advance_clock(delay_seconds, **_kwargs):
            nonlocal elapsed
            # A busy event loop can spend the entire budget before retrying.
            # Advance only this poll's clock, leaving asyncio's clock intact.
            self.assertGreater(delay_seconds, 0)
            elapsed += delay_seconds
            self.assertLessEqual(elapsed, max_seconds)
            for event in ():
                yield event

        class ServiceUnavailable(Exception):
            status_code = 503

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                attempt_times.append(elapsed)
                raise ServiceUnavailable("No deployments available for selected model")

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, str(max_seconds))
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.25")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }
        first_exception = ServiceUnavailable("upstream temporarily unavailable")

        with (
            mock.patch.object(recovery, "time", types.SimpleNamespace(
                monotonic=lambda: started_at + elapsed, time=time.time,
            )),
            mock.patch.object(recovery, "_sleep_route_recovery_poll_interval", advance_clock),
        ):
            chunks = [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    first_exception,
                )
            ]

        self.assertEqual(attempt_times, [0.0, 0.25])
        self.assertEqual(elapsed, max_seconds)
        self.assertFalse(any(isinstance(chunk, str) for chunk in chunks))
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_route_recovery_poll_uses_first_event_timeout_for_stream_start(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.012")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")

        class ServiceUnavailable(Exception):
            status_code = 503

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                await asyncio.sleep(60)

        proxy_server.llm_router = FakeRouter()
        self.set_env(hooks._REQUEST_TIMEOUT_SECONDS_ENV, "60")
        self.set_env(hooks._STREAM_START_TIMEOUT_SECONDS_ENV, "0.01")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }
        first_exception = ServiceUnavailable("upstream temporarily unavailable")

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertGreaterEqual(len(calls), 1)
        # The poll's own start-timeout verdict is the cause the client reads.
        # It used to arrive as ``upstream_route_failure`` + "could not classify
        # the stop" because the terminal builder gated the timeout branch on
        # already-visible output, and the client's retry classifier matches none
        # of that sentence -- so a silent route ended the turn for good.
        failed_event = assert_upstream_route_failed_terminal(self, chunks)
        error = failed_event["response"]["error"]
        self.assertEqual("upstream_stream_start_timeout", error["code"])
        self.assertIn("ended without", error["message"])

    async def test_route_recovery_poll_uses_first_event_timeout_for_delayed_recovery(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.04")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        self.set_env(hooks._REQUEST_TIMEOUT_SECONDS_ENV, "60")
        self.set_env(hooks._STREAM_START_TIMEOUT_SECONDS_ENV, "0.03")

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered despite fallback timeout"}
            yield {"type": "response.completed", "response": {"id": "resp-recovered"}}

        class ServiceUnavailable(Exception):
            status_code = 503

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                await asyncio.sleep(0.02)
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }
        first_exception = ServiceUnavailable("upstream temporarily unavailable")

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]

        self.assertGreaterEqual(len(calls), 1)
        self.assertIn(
            {"type": "response.output_text.delta", "delta": "recovered despite fallback timeout"},
            chunks,
        )
        completed_events = [
            chunk
            for chunk in chunks
            if isinstance(chunk, dict) and chunk.get("type") == "response.completed"
        ]
        self.assertEqual(len(completed_events), 1)
        self.assertEqual(completed_events[0]["response"]["id"], "resp-recovered")

    async def test_route_recovery_poll_uses_request_metadata_timeout_overrides(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "60")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        self.set_env(hooks._REQUEST_TIMEOUT_SECONDS_ENV, "60")

        class ServiceUnavailable(Exception):
            status_code = 503

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                await asyncio.sleep(60)

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "legacy-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "chatroute", "order": 1},
            "litellm_metadata": {
                "route_recovery_attempt_timeout_seconds": 0.003,
                "route_recovery_max_seconds": 0.009,
            },
        }
        first_exception = ServiceUnavailable("upstream temporarily unavailable")

        started = time.monotonic()
        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                first_exception,
            )
        ]
        elapsed = time.monotonic() - started

        self.assertGreaterEqual(len(calls), 1)
        self.assertLessEqual(len(calls), 4)
        self.assertLess(elapsed, 0.25)
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_route_recovery_stream_response_uses_poll(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "router recovered"}
            yield {"type": "response.completed", "response": {"id": "resp-router-recovered"}}

        class RouterRateLimitError(Exception):
            pass

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "metadata": {"request_id": "router-route-recovery-test"},
            "model_info": {"id": "order1-a", "order": 1},
        }
        first_exception = RouterRateLimitError("No deployments available for selected model")

        response = hooks._route_recovery_stream_response(request_data, first_exception)
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=response,
                request_data=request_data,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertIn({"type": "response.output_text.delta", "delta": "router recovered"}, chunks)
        self.assertIn({"type": "response.completed", "response": {"id": "resp-router-recovered"}}, chunks)

    async def test_chat_completions_stream_enters_route_recovery_without_responses_events(
        self,
    ) -> None:
        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._SAME_DEPLOYMENT_RETRIES_ENV, "0")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        router_module = types.ModuleType("litellm.router")
        calls = []

        async def recovered_stream():
            yield {
                "id": "chatcmpl-recovered",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "default-chat",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": "Recovered."},
                        "finish_reason": None,
                    }
                ],
            }
            yield {
                "id": "chatcmpl-recovered",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "default-chat",
                "choices": [
                    {"index": 0, "delta": {}, "finish_reason": "stop"}
                ],
            }

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def acompletion(self, **payload):
                calls.append(payload)
                return recovered_stream()

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await original_generic_function(**kwargs)

        class ServiceUnavailableError(Exception):
            status_code = 503

        async def original_generic_function(**kwargs):
            raise ServiceUnavailableError("upstream temporarily unavailable")

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()
        router = Router()
        proxy_server.llm_router = router
        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
            "model_info": {"id": "first-route", "order": 1},
        }

        response = await router._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            **{key: value for key, value in request_data.items() if key != "model"},
        )
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=response,
                request_data=request_data,
            )
        ]

        self.assertTrue(hooks._is_route_recovery_stream_response(response))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["messages"], request_data["messages"])
        self.assertTrue(calls[0]["stream"])
        self.assertTrue(calls[0]["litellm_metadata"][hooks._ROUTE_RECOVERY_POLL_METADATA_KEY])
        self.assertEqual(chunks[0]["object"], "chat.completion.chunk")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")
        self.assertFalse(
            any(
                isinstance(chunk, dict) and chunk.get("type") == "response.metadata"
                for chunk in chunks
            )
        )
        keepalive = hooks._route_recovery_sse_keepalive(
            1,
            request_data=request_data,
            phase="cooldown",
        )
        self.assertEqual(
            keepalive,
            b": young_router route_recovery phase=cooldown attempt=1\n\n",
        )

    async def test_chat_route_recovery_exhaustion_emits_native_error_chunk(self) -> None:
        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.01")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        calls = []

        class ServiceUnavailableError(Exception):
            status_code = 503

        class NoDeploymentsError(Exception):
            status_code = 503

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"model": "openai/default-chat"},
                        "model_info": {"id": "chat-route"},
                    }
                ]

            async def acompletion(self, **payload):
                calls.append(payload)
                raise NoDeploymentsError(
                    "No deployments available for selected model"
                )

        proxy_server.llm_router = Router()
        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
            "model_info": {"id": "chat-route"},
        }
        first_exception = ServiceUnavailableError("temporary upstream failure")

        response = hooks._route_recovery_stream_response(request_data, first_exception)
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=response,
                request_data=request_data,
            )
        ]

        self.assertGreaterEqual(len(calls), 1)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(
            chunks[0]["error"]["code"],
            "upstream_route_failure",
        )
        self.assertEqual(chunks[0]["error"]["type"], "server_error")

    async def test_anthropic_messages_stream_enters_route_recovery_with_native_sse(
        self,
    ) -> None:
        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._SAME_DEPLOYMENT_RETRIES_ENV, "0")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        router_module = types.ModuleType("litellm.router")
        calls = []
        expected_chunks = [
            (
                b'event: message_start\n'
                b'data: {"type":"message_start","message":{"id":"msg-recovered"}}\n\n'
            ),
            (
                b'event: content_block_delta\n'
                b'data: {"type":"content_block_delta","delta":'
                b'{"type":"text_delta","text":"Recovered."}}\n\n'
            ),
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]

        async def recovered_stream():
            for chunk in expected_chunks:
                yield chunk

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def anthropic_messages(self, **payload):
                calls.append(payload)
                return recovered_stream()

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                return await original_generic_function(**kwargs)

        class ServiceUnavailableError(Exception):
            status_code = 503

        async def original_generic_function(**kwargs):
            raise ServiceUnavailableError("upstream temporarily unavailable")

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()
        router = Router()
        proxy_server.llm_router = router
        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "system": "Answer concisely.",
            "max_tokens": 64,
            "stream": True,
            "proxy_server_request": {"path": "/v1/messages"},
            "model_info": {"id": "first-route", "order": 1},
        }

        response = await router._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            **{key: value for key, value in request_data.items() if key != "model"},
        )
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=response,
                request_data=request_data,
            )
        ]

        self.assertTrue(hooks._is_route_recovery_stream_response(response))
        self.assertEqual(len(calls), 1)
        # ``call_type`` is the router's own binding, never a dispatch kwarg:
        # LiteLLM builds each router method with ``call_type=`` already set and
        # the generic dispatch re-passes it by keyword, so sending our copy
        # raised ``_dispatch_generic_call_type() got multiple values for keyword
        # argument 'call_type'`` before any upstream call and turned the
        # failover that answers a truncated Anthropic stream into a TypeError.
        self.assertNotIn("call_type", calls[0])
        self.assertEqual(calls[0]["messages"], request_data["messages"])
        self.assertEqual(calls[0]["system"], request_data["system"])
        self.assertEqual(calls[0]["max_tokens"], request_data["max_tokens"])
        self.assertNotIn("max_completion_tokens", calls[0])
        self.assertTrue(calls[0]["stream"])
        self.assertTrue(
            calls[0]["litellm_metadata"][hooks._ROUTE_RECOVERY_POLL_METADATA_KEY]
        )
        self.assertEqual(chunks, expected_chunks)
        self.assertEqual(
            hooks._route_recovery_sse_keepalive(
                1,
                request_data=request_data,
                phase="cooldown",
            ),
            b": young_router route_recovery phase=cooldown attempt=1\n\n",
        )

    async def test_chat_completions_route_recovery_waits_for_shared_cooldown(self) -> None:
        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "0.04")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.15")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.005")
        with tempfile.TemporaryDirectory() as temp_dir:
            self.set_env(
                hooks._ROUTE_RECOVERY_STATE_FILE_ENV,
                str(Path(temp_dir) / "route-recovery-state.json"),
            )
            deployments = [
                {
                    "litellm_params": {"model": "openai/default-chat"},
                    "model_info": {"id": "chat-route"},
                }
            ]

            class Router:
                def _get_all_deployments(self, model_name, team_id=None):
                    return deployments if model_name == "default-chat" else []

            proxy_server.llm_router = Router()
            failure_request = {
                "model": "default-chat",
                "messages": [{"role": "user", "content": "Continue."}],
                "stream": True,
                "model_info": {"id": "chat-route"},
            }
            failure = RuntimeError("temporary upstream failure")
            failure.status_code = 503
            hooks._mark_exception_for_deployment_failover(failure, failure_request)
            self.assertTrue(
                hooks._route_recovery_poll_cooldown_wait(
                    failure_request,
                    ignore_constraints=True,
                )
            )

            calls = []

            async def recovered_stream():
                yield {
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "after cooldown"},
                            "finish_reason": "stop",
                        }
                    ],
                }

            async def acompletion(**payload):
                calls.append(payload)
                return recovered_stream()

            proxy_server.llm_router.acompletion = acompletion
            failure_request["proxy_server_request"] = {
                "path": "/v1/chat/completions"
            }
            failure_request["_route_recovery_ignore_local_constraints"] = True
            chunks = []
            stream = hooks._stream_route_recovery_poll(failure_request, failure)
            first_chunk = await anext(stream)
            self.assertEqual(
                first_chunk,
                b": young_router route_recovery phase=cooldown attempt=0\n\n",
            )
            self.assertEqual(calls, [])
            chunks.extend([first_chunk])
            chunks.extend([chunk async for chunk in stream])

            self.assertEqual(len(calls), 1)
            self.assertEqual(
                chunks[-1]["choices"][0]["finish_reason"],
                "stop",
            )
            self.assertFalse(hooks._DEPLOYMENT_COOLDOWNS)

    async def test_route_recovery_poll_normalizes_completed_usage_for_codex(self) -> None:
        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_attempt = streaming_module._stream_route_recovery_poll_attempt

        class GatewayTimeout(Exception):
            status_code = 504

        async def fake_attempt(request_data, exception, *, attempt, deadline=None):
            yield {"type": "response.output_text.delta", "delta": "recovered"}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-recovered-usage",
                    "object": "response",
                    "status": "completed",
                    "output": [],
                    "usage": {
                        "prompt_tokens": 11,
                        "completion_tokens": 5,
                        "total_tokens": 16,
                    },
                },
            }

        streaming_module._stream_route_recovery_poll_attempt = fake_attempt
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_route_recovery_poll_attempt",
            original_attempt,
        )
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._stream_route_recovery_poll(
                {
                    "model": "legacy-chat",
                    "input": "Continue.",
                    "stream": True,
                    "model_info": {"id": "chatroute", "order": 1},
                },
                GatewayTimeout("upstream timed out"),
            )
        ]

        usage = chunks[-1]["response"]["usage"]
        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertEqual(
            usage,
            {
                "input_tokens": 11,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "output_tokens": 5,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 16,
            },
        )

    def test_request_body_size_rejection_is_terminal_for_the_same_body(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class APIError(Exception):
            status_code = 413

        exc = APIError("Request body is too large")
        exc.failed_deployment_id = "order1-a"
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        self.assertTrue(hooks._is_request_body_size_rejection_error(exc))
        # Another gateway may accept a larger body, so the peer/next-hop
        # fallback still runs before the request is declared unservable.
        self.assertTrue(hooks._is_priority_deployment_failover_error(exc))
        # The identical bytes never fit this route, so it is a request error:
        # no same-route retry, no deployment cooldown, no recovery poll.
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_ERROR,
        )
        self.assertFalse(hooks._is_route_recovery_poll_error(exc))
        self.assertFalse(hooks._should_return_route_recovery_stream(exc, request_data))
        self.assertFalse(hooks._should_count_deployment_failure_for_cooldown(exc))

    def test_the_client_error_names_the_body_limit_not_a_route_outage(self) -> None:
        """Every route refused the bytes, so the client must not retry them.

        The synthesized terminal event used to answer ``server_error`` /
        ``upstream_route_failure`` for this case, which reads as a route outage
        and invites an identical replay.  The body limit is the request's own
        property, so the terminal event states it.
        """

        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            status_code = 400

        exc = BadRequestError(
            "litellm.badrequesterror: openaiexception - workbuddy upstream client "
            "(http 400): 内容过长，请精简或新建任务"
        )
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "x" * 4_000_000}],
            "stream": True,
            "model_info": {"id": "c52c205f", "order": 0},
        }

        hooks._mark_exception_for_deployment_failover(exc, request_data)
        self.assertTrue(hooks._request_body_size_rejected(request_data))

        event = json.loads(
            json.dumps(
                hooks._synthesized_failed_response_event(request_data, exc)
            )
        )
        error = event["response"]["error"]
        self.assertEqual(error["type"], "invalid_request_error")
        self.assertEqual(error["code"], "invalid_prompt")
        self.assertNotIn("route failed", error["message"])
        self.assertIn("too large", error["message"])

    def test_upstream_size_refusal_in_its_own_words_is_a_request_error(self) -> None:
        """A gateway that refuses an over-large body with HTTP 400 states a limit.

        WorkBuddy answers an over-large Chat Completions body with HTTP 400 and
        the sentence "内容过长，请精简或新建任务".  The bytes are refused, not the
        route: treating this as a transient upstream error made the router cool
        the deployment for 300 s and hold the client in the recovery poll for a
        request whose body had already been rejected.
        """

        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            status_code = 400

        exc = BadRequestError(
            "litellm.badrequesterror: openaiexception - workbuddy upstream client "
            "(http 400): 内容过长，请精简或新建任务"
        )
        exc.failed_deployment_id = "order1-a"
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "x" * 4_000_000}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        self.assertTrue(hooks._is_request_body_size_rejection_error(exc))
        # Another gateway with a larger body limit may still accept the bytes.
        self.assertTrue(hooks._is_priority_deployment_failover_error(exc))
        # The same bytes never fit later, so there is no cooldown and no poll.
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_ERROR,
        )
        self.assertFalse(hooks._is_route_recovery_poll_error(exc))
        self.assertFalse(hooks._should_return_route_recovery_stream(exc, request_data))
        self.assertFalse(hooks._should_count_deployment_failure_for_cooldown(exc))

    def test_english_size_refusal_is_a_request_error(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            status_code = 400

        for message in (
            "This request body is too large for this endpoint",
            "request entity too large",
            "payload too large",
        ):
            with self.subTest(message=message):
                self.assertTrue(
                    hooks._is_request_body_size_rejection_error(
                        BadRequestError(message)
                    )
                )

    def test_a_token_limit_stays_a_context_error_not_a_body_limit(self) -> None:
        """A context-window refusal names tokens, so it keeps its own treatment.

        The two limits need opposite handling: a context refusal is retried with
        truncation and never failed over, while a body refusal advances to a
        gateway that accepts the bytes.  Reading one as the other would either
        send shrinking retries at a body limit that cannot move, or fail over a
        conversation that only this route can serve.
        """

        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            status_code = 400

        for message in (
            "This model's maximum context length is 262144 tokens. However, your "
            "prompt contains 262145 input tokens.",
            "prompt is too long: 1400000 tokens > 1000000 maximum",
        ):
            with self.subTest(message=message):
                exc = BadRequestError(message)
                self.assertTrue(hooks._is_context_size_error(exc))
                self.assertFalse(hooks._is_request_body_size_rejection_error(exc))

    def test_a_gateway_capacity_failure_keeps_its_route_failover(self) -> None:
        """A gateway's own storage-capacity failure is not this request's limit."""

        hooks, _proxy_server = load_hook_module()

        class APIError(Exception):
            status_code = 413

        exc = APIError("request body storage capacity exhausted")
        self.assertFalse(hooks._is_request_body_size_rejection_error(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )

    def test_an_unrelated_bad_request_keeps_the_ordinary_route_treatment(self) -> None:
        """Only a stated size limit changes the classification."""

        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            status_code = 400

        exc = BadRequestError("invalid_request_error: unknown parameter 'foo'")
        self.assertFalse(hooks._is_request_body_size_rejection_error(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_ERROR,
        )

    def test_request_body_size_rejection_is_remembered_and_skips_later_polling(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class APIError(Exception):
            status_code = 413

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }
        self.assertFalse(hooks._request_body_size_rejected(request_data))

        hooks._remember_request_body_size_rejection(
            APIError("Request body is too large"),
            request_data,
        )
        self.assertTrue(hooks._request_body_size_rejected(request_data))

        # Every route was tried: the router now reports the cooled-down pool,
        # which is normally a pollable condition. A size rejection already
        # proved the body cannot be served, so the client is not held open.
        no_routes = RuntimeError(
            "You passed in model=default-chat. There are no healthy deployments "
            "for this model"
        )
        no_routes.status_code = 400
        self.assertTrue(hooks._is_no_deployments_available_error(no_routes))
        self.assertFalse(
            hooks._should_return_route_recovery_stream(no_routes, request_data)
        )

        sanitized = hooks._sanitized_upstream_route_exception(
            None,
            no_routes,
            request_data,
        )
        self.assertEqual(sanitized.status_code, 413)
        self.assertIn("too large", str(sanitized))
        self.assertNotIn("Retry later", str(sanitized))

    def test_structured_compaction_body_capacity_rejection_keeps_route_failover(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class APIError(Exception):
            status_code = 413

        exc = APIError("request body storage capacity exhausted")
        request_data = {
            "model": "default-chat",
            "input": [
                {"type": "compaction_trigger"},
                {"type": "message", "role": "user", "content": "Continue."},
            ],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 1},
        }

        # A gateway-local capacity failure is not this request's size limit:
        # another candidate route may still accept the signed body.
        self.assertFalse(hooks._is_request_body_size_rejection_error(exc))
        self.assertTrue(
            hooks._is_request_scoped_priority_deployment_failover_error(
                exc,
                request_data,
            )
        )
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )

    async def test_route_recovery_poll_refuses_a_size_rejected_request(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class GatewayTimeout(Exception):
            status_code = 504

        request_data = {
            "model": "legacy-chat",
            "input": "Continue.",
            "stream": True,
            "model_info": {"id": "chatroute", "order": 1},
            "litellm_metadata": {
                hooks._REQUEST_BODY_SIZE_REJECTED_METADATA_KEY: True,
            },
        }

        self.assertEqual(
            [
                chunk
                async for chunk in hooks._stream_route_recovery_poll(
                    request_data,
                    GatewayTimeout("upstream timed out"),
                )
            ],
            [],
        )

    def test_a_local_shutdown_is_not_upstream_evidence(self) -> None:
        """A stream this worker truncated while exiting must not blame a route.

        ``uvicorn.Server.shutdown`` closes every accepted connection first and
        waits for the in-flight requests afterwards, so a turn that was still
        streaming when the app was replaced always loses its response body.
        The resulting exception reads exactly like a network fault -- LiteLLM
        wraps the transport error and the nested cause is an ``httpx`` read
        error -- and reading it as upstream evidence quarantined a healthy
        deployment and held the client in the recovery poll for a failure the
        user's own restart caused.
        """

        hooks, _proxy_server = load_hook_module()

        class MidStreamFallbackError(Exception):
            status_code = 500

        transport_error = OSError("peer closed connection")
        exc = MidStreamFallbackError(
            "litellm.midstreamfallbackerror: litellm.apiconnectionerror: "
            "apiconnectionerror: openaiexception - response payload is not "
            "completed: <transferencodingerror: 400, message='not enough data "
            "to satisfy transfer length header.'>"
        )
        exc.__cause__ = transport_error
        exc.failed_deployment_id = "c52c205f"
        exc.failed_deployment_order = 0
        request_data = {
            "model": "deepseek-v4.1-flash",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "c52c205f", "order": 0},
        }

        # Without the shutdown marker this is the ordinary connectivity case,
        # which is why the classification has to distinguish the two.
        self.assertTrue(hooks._is_network_recovery_exception(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_RECOVERY,
        )

        hooks._mark_exception_as_local_shutdown(exc)

        # Every consequence of reading this as an upstream failure is gone.
        self.assertFalse(hooks._is_network_recovery_exception(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_ERROR,
        )
        self.assertFalse(hooks._is_route_recovery_poll_error(exc))
        self.assertFalse(hooks._should_return_route_recovery_stream(exc, request_data))
        self.assertFalse(hooks._should_count_deployment_failure_for_cooldown(exc))
        self.assertEqual(
            hooks._trace_exception(exc)["reason"], "local-proxy-shutdown"
        )
        self.assertEqual(
            hooks._recovery_diagnostic(exc)["kind"], "local_shutdown"
        )

        hooks._mark_exception_for_deployment_failover(exc, request_data)
        # The route stays healthy: the next request must be free to use it.
        self.assertEqual(request_data.get("_excluded_deployment_ids"), None)
        self.assertNotIn("c52c205f", hooks._CURRENT_EXCLUDED_DEPLOYMENT_IDS.get() or set())

        # A local worker teardown with no usable partial answer must still
        # state its outcome.  A clean body close is a finished turn to a
        # Responses reader, which is how a restart ended a main thread while
        # its subagents kept running; the retryable restart stop keeps the turn
        # alive instead.
        terminal = jsonable_stream_chunk(
            hooks._synthesized_failed_response_event(request_data, exc)
        )
        self.assertEqual(terminal.get("type"), "response.failed")
        restart_error = (terminal.get("response") or {}).get("error") or {}
        self.assertEqual(restart_error.get("code"), "router_restarting")
        self.assertIn("terminated", restart_error.get("message", ""))

    async def test_a_restart_teardown_never_reaches_failover_or_recovery(self) -> None:
        """The turn this worker truncated states the restart, not a route failure.

        ``uvicorn`` closes accepted connections before it waits for the in-flight
        requests, so a turn that is still streaming when the app is replaced
        always loses its response body, and the exception that comes back reads
        exactly like an upstream fault.  Tested at the entry point the streaming
        pipeline actually calls: the classification must come first, because a
        failover or a recovery poll reached from here quarantines a healthy
        deployment.  The stop still has to be stated: a body that closes without
        a terminal is read as a finished turn, so the client would end the
        conversation instead of resending it onto the replacement.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_fallback = streaming_module._stream_streaming_error_fallback
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_streaming_error_fallback",
            original_fallback,
        )
        fallback_attempts: list[Exception] = []

        async def failed_fallback(_request_data, exception):
            fallback_attempts.append(exception)
            raise AssertionError("a restart teardown must not reach failover")
            yield None

        streaming_module._stream_streaming_error_fallback = failed_fallback

        class MidStreamFallbackError(Exception):
            status_code = 500

        exc = MidStreamFallbackError(
            "litellm.midstreamfallbackerror: apiconnectionerror: response payload "
            "is not completed: <transferencodingerror: 400>"
        )
        exc.__cause__ = OSError("peer closed connection")
        exc.failed_deployment_id = "c52c205f"
        exc.failed_deployment_order = 0
        hooks._mark_exception_as_local_shutdown(exc)

        responses_request = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "model_info": {"id": "c52c205f", "order": 0},
        }
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_streaming_error_fallback_or_raise(
                responses_request,
                exc,
            )
        ]
        # A local worker replacement must still state its outcome.  A clean
        # body close is a finished turn to a Responses reader, so the turn has
        # to be told to resend instead of ending with the subagents still
        # running.
        self.assertEqual(
            [chunk.get("type") for chunk in chunks],
            ["response.failed"],
        )
        restart_error = (chunks[0].get("response") or {}).get("error") or {}
        self.assertEqual(restart_error.get("code"), "router_restarting")
        self.assertIn("terminated", restart_error.get("message", ""))
        self.assertEqual(fallback_attempts, [])

        # A Chat Completions turn states the same restart on its own wire.
        chat_request = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
        }
        chat_chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_streaming_error_fallback_or_raise(
                chat_request,
                exc,
            )
        ]
        self.assertEqual(len(chat_chunks), 1)
        chat_error = chat_chunks[0].get("error") or {}
        self.assertEqual(chat_error.get("code"), "router_restarting")
        self.assertIn("terminated", chat_error.get("message", ""))
        self.assertEqual(fallback_attempts, [])

    async def test_a_restart_during_recovery_poll_states_the_restart(self) -> None:
        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_attempt = streaming_module._stream_route_recovery_poll_attempt
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_route_recovery_poll_attempt",
            original_attempt,
        )

        class MidStreamFallbackError(Exception):
            status_code = 500

        exception = MidStreamFallbackError("worker replaced during recovery poll")
        hooks._mark_exception_as_local_shutdown(exception)

        async def failed_attempt(
            _request_data,
            _exception,
            *,
            attempt,
            deadline=None,
        ):
            raise exception
            yield None

        streaming_module._stream_route_recovery_poll_attempt = failed_attempt
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "route-a", "order": 0},
        }

        initial_failure = RuntimeError("temporary upstream failure")
        initial_failure.status_code = 503
        self.assertTrue(hooks._is_route_recovery_poll_error(initial_failure))
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._stream_route_recovery_poll(
                request_data,
                initial_failure,
            )
        ]

        self.assertEqual(
            [chunk.get("type") for chunk in chunks],
            ["response.failed"],
        )
        restart_error = (chunks[0].get("response") or {}).get("error") or {}
        self.assertEqual(restart_error.get("code"), "router_restarting")
        self.assertIn("terminated", restart_error.get("message", ""))

    def test_a_live_worker_still_reports_a_real_upstream_failure(self) -> None:
        """The shutdown marker never widens into ordinary request failures."""

        hooks, _proxy_server = load_hook_module()

        class APIConnectionError(Exception):
            status_code = 500

        exc = APIConnectionError("cannot connect to host upstream.example.test")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "order1-a", "order": 0},
        }

        self.assertFalse(hooks._is_local_shutdown_exception(exc))
        self.assertTrue(hooks._is_network_recovery_exception(exc))
        # Nothing ever reached this host, so the route is parked: a sibling can
        # serve the same bytes, and the next request must not pay the same
        # silence again.  (The network policy's ``recovery`` answers the other
        # connectivity shape -- a body that was already flowing.)
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )
        self.assertTrue(hooks._is_upstream_unreachable_error(exc))
        self.assertEqual(hooks._trace_exception(exc)["reason"], "upstream-network-connectivity")

        dropped = APIConnectionError("Server disconnected")
        self.assertTrue(hooks._is_network_recovery_exception(dropped))
        self.assertFalse(hooks._is_upstream_unreachable_error(dropped))
        self.assertEqual(
            hooks._recovery_policy_for_exception(dropped),
            hooks._RECOVERY_POLICY_RECOVERY,
        )

    def test_a_body_the_upstream_cut_mid_stream_parks_the_route(self) -> None:
        """A half-written body is the route's own fault, not an unclassified stop.

        This is the exact exception text a real turn ended on: LiteLLM maps
        ``aiohttp.ClientPayloadError`` onto ``httpx.ReadError``, so an upstream
        that closes a response while it is still writing reaches this module as
        a read error carrying the truncated-body sentence and no status code.
        Every connectivity marker misses that text, so the failure used to land
        in ``other`` with the ``error`` policy: the route was never cooled down,
        the trace named no cause, and the next request selected the same
        upstream that had just cut a turn mid-answer.
        """

        hooks, _proxy_server = load_hook_module()

        class ReadError(Exception):
            pass

        exc = ReadError(
            "response payload is not completed: <transferencodingerror: 400, "
            "message='not enough data to satisfy transfer length header.'>"
        )
        exc.failed_deployment_id = "c52c205f"
        exc.failed_deployment_order = 0

        self.assertTrue(hooks._is_upstream_truncated_stream_error(exc))
        self.assertTrue(hooks._is_route_cut_stream_error(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )
        self.assertEqual(
            hooks._trace_exception(exc)["reason"], "upstream-truncated-stream"
        )
        self.assertEqual(
            hooks._recovery_diagnostic(exc)["kind"], "truncated_stream"
        )
        # A route that cut a turn is parked on the first occurrence: the client
        # already reconnected, so waiting for a second cut buys nothing.
        self.assertTrue(hooks._should_count_deployment_failure_for_cooldown(exc))

    def test_a_transport_cut_across_hosts_is_one_outage_not_many_failures(self) -> None:
        """A local transport outage must not park the route the user is using.

        Live 2026-12-10 00:16 (+08): sisct2 cut two Responses bodies at :01 and
        :06, youyangai cut three at :11-:14 and tken lost one at :39 -- four
        providers in 38 s, while youyangai had answered a fresh turn at :04.
        Each cut had been charged to its route, so the youyangai deepseek route
        was parked for 300 s off three failures that were one local outage.

        The first route to report the cut is already parked when the second host
        proves the correlation.  It is the same outage, not a second verdict,
        so its cooldown is withdrawn; later hosts never accrue a failure.
        """

        hooks, _proxy_server = load_hook_module()
        routing = sys.modules["young_router.proxy.routing"]
        self.set_env(routing._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(routing._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        self.set_env(routing._DEPLOYMENT_COOLDOWN_ORDINARY_ENABLED_ENV, "1")
        routing._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(routing._DEPLOYMENT_COOLDOWNS.clear)

        with tempfile.TemporaryDirectory() as temp_dir:
            cooldown_file = Path(temp_dir) / "deployment-cooldowns.json"
            self.set_env(hooks._DEPLOYMENT_COOLDOWN_FILE_ENV, str(cooldown_file))

            def cut(host: str, deployment_id: str) -> Exception:
                exception = type("ReadError", (Exception,), {})(
                    "response payload is not completed: <transferencodingerror: 400, "
                    "message='not enough data to satisfy transfer length header.'>"
                )
                exception.failed_deployment_id = deployment_id
                exception.failed_deployment_order = 0
                exception.failed_deployment_route_key = (
                    f"model=deepseek-v4.1-flash / provider={host} / "
                    f"upstream=openai/deepseek-v4.1-flash / host={host} / order=0"
                )
                return exception

            def request(host: str, deployment_id: str) -> dict:
                return {
                    "model": "deepseek-v4.1-flash",
                    "litellm_params": {
                        "model": "openai/deepseek-v4.1-flash",
                        "api_base": f"https://{host}/v1",
                    },
                    "model_info": {
                        "id": deployment_id,
                        "model_name": "deepseek-v4.1-flash",
                        "provider": host,
                    },
                }

            with mock.patch.object(routing._trace_module, "_route_trace") as trace:
                routing._record_deployment_failure_for_cooldown(
                    cut("api.sisct2.xyz", "sisct2-a"),
                    request("api.sisct2.xyz", "sisct2-a"),
                )
                first = routing._DEPLOYMENT_COOLDOWNS["id:sisct2-a"]
                self.assertGreater(
                    float(first.get("cooldown_until") or 0.0), time.time()
                )

                routing._record_deployment_failure_for_cooldown(
                    cut("new.youyangai.top", "youyangai-ds"),
                    request("new.youyangai.top", "youyangai-ds"),
                )
                routing._record_deployment_failure_for_cooldown(
                    cut("tken.fun", "tken-sol"),
                    request("tken.fun", "tken-sol"),
                )

            self.assertEqual(
                0.0,
                float(
                    routing._DEPLOYMENT_COOLDOWNS["id:sisct2-a"][
                        "cooldown_until"
                    ]
                ),
            )
            first_state = routing._DEPLOYMENT_COOLDOWNS["id:sisct2-a"]
            self.assertTrue(first_state.get("correlated_transport_cut"))
            self.assertEqual("new.youyangai.top", first_state.get("correlated_with"))
            for key in ("youyangai-ds", "tken-sol"):
                state = routing._DEPLOYMENT_COOLDOWNS[f"id:{key}"]
                self.assertEqual(0, state["failures"])
                self.assertEqual(0.0, float(state["cooldown_until"]))
                self.assertTrue(state.get("correlated_transport_cut"))
                self.assertEqual(1, len(state["stream_cut_strikes"]))
            self.assertEqual(
                "api.sisct2.xyz",
                routing._DEPLOYMENT_COOLDOWNS["id:youyangai-ds"].get(
                    "correlated_with"
                ),
            )

            cleared = [
                call
                for call in trace.call_args_list
                if call.args and call.args[0] == "deployment_cooldown_cleared"
            ]
            self.assertEqual(1, len(cleared))
            self.assertEqual(
                "correlated_transport_cut", cleared[0].kwargs.get("reason")
            )
            declined = [
                call
                for call in trace.call_args_list
                if call.args and call.args[0] == "deployment_cooldown_declined"
            ]
            self.assertEqual(2, len(declined))
            self.assertTrue(
                str(declined[-1].kwargs.get("reason") or "").startswith(
                    "correlated_transport_cut:"
                )
            )

    def test_two_routes_on_one_host_still_park_independently(self) -> None:
        """Correlation needs two hosts, not two cut bodies.

        A station that cuts every stream it serves is still the station's own
        problem: two of its routes failing together is not evidence that this
        machine's path is down, and leaving both in rotation would keep serving
        a station that cannot finish a turn.
        """

        hooks, _proxy_server = load_hook_module()
        routing = sys.modules["young_router.proxy.routing"]
        self.set_env(routing._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(routing._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        self.set_env(routing._DEPLOYMENT_COOLDOWN_ORDINARY_ENABLED_ENV, "1")
        routing._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(routing._DEPLOYMENT_COOLDOWNS.clear)

        with tempfile.TemporaryDirectory() as temp_dir:
            self.set_env(
                hooks._DEPLOYMENT_COOLDOWN_FILE_ENV,
                str(Path(temp_dir) / "deployment-cooldowns.json"),
            )

            def cut(deployment_id: str) -> Exception:
                exception = type("ReadError", (Exception,), {})(
                    "response payload is not completed: <transferencodingerror: 400, "
                    "message='not enough data to satisfy transfer length header.'>"
                )
                exception.failed_deployment_id = deployment_id
                exception.failed_deployment_order = 0
                return exception

            def request(deployment_id: str) -> dict:
                return {
                    "model": "gpt-6.2-sol",
                    "litellm_params": {
                        "model": "openai/gpt-6.2-sol",
                        "api_base": "https://api.sisct2.xyz/v1",
                    },
                    "model_info": {
                        "id": deployment_id,
                        "model_name": "gpt-6.2-sol",
                        "provider": "sisct2",
                    },
                }

            for deployment_id in ("sisct2-a", "sisct2-b"):
                routing._record_deployment_failure_for_cooldown(
                    cut(deployment_id), request(deployment_id)
                )

            for deployment_id in ("sisct2-a", "sisct2-b"):
                state = routing._DEPLOYMENT_COOLDOWNS[f"id:{deployment_id}"]
                self.assertGreater(
                    float(state.get("cooldown_until") or 0.0), time.time()
                )
                self.assertFalse(state.get("correlated_transport_cut"))

    def test_a_stale_correlation_marker_is_forgotten(self) -> None:
        """The cross-host memory must not grow into a permanent route entry."""

        hooks, _proxy_server = load_hook_module()
        routing = sys.modules["young_router.proxy.routing"]
        now = time.time()
        marker = {
            "failures": 0,
            "cooldown_until": 0.0,
            "correlated_transport_cut": True,
            "correlated_with": "relay-b.example",
        }
        fresh = dict(
            marker,
            stream_cut_strikes=[now - 1.0],
        )
        stale = dict(
            marker,
            stream_cut_strikes=[
                now - routing._TRANSPORT_CUT_CORRELATION_WINDOW_SECONDS - 1.0
            ],
        )

        self.assertIsNotNone(
            routing._clean_deployment_cooldown_state(fresh, now=now)
        )
        self.assertIsNone(
            routing._clean_deployment_cooldown_state(stale, now=now)
        )

    def test_a_truncated_body_with_a_connectivity_cause_keeps_recovering(self) -> None:
        """A cut body this machine caused by losing the link is not route evidence.

        ``test_a_local_shutdown_is_not_upstream_evidence`` pins the local-teardown
        case.  This pins the other half of the same ambiguity: the body is
        truncated *and* the chain names a connectivity cause, which is an outage
        to wait out rather than a route to quarantine.  The distinction is why
        the truncated-body reading is asked second.
        """

        hooks, _proxy_server = load_hook_module()

        class MidStreamFallbackError(Exception):
            status_code = 500

        exc = MidStreamFallbackError(
            "litellm.midstreamfallbackerror: litellm.apiconnectionerror: "
            "response payload is not completed: <transferencodingerror: 400, "
            "message='not enough data to satisfy transfer length header.'>"
        )
        exc.__cause__ = OSError("peer closed connection")

        self.assertTrue(hooks._is_upstream_truncated_stream_error(exc))
        self.assertFalse(hooks._is_route_cut_stream_error(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_RECOVERY,
        )

    def test_a_plain_disconnect_is_still_a_network_outage(self) -> None:
        """The truncated-body reading never widens into every read error.

        ``ReadError`` is also what an ordinary dropped connection produces, and
        that is an outage to wait out rather than a route to quarantine.  What
        decides is the text: a chain that names connectivity is an outage, and a
        body that stopped mid-framing is route evidence.  A read error with no
        text at all is neither -- see the test below.
        """

        hooks, _proxy_server = load_hook_module()

        class ReadError(Exception):
            pass

        exc = ReadError("connection closed.")

        self.assertFalse(hooks._is_upstream_truncated_stream_error(exc))
        self.assertFalse(hooks._is_route_cut_stream_error(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_RECOVERY,
        )
        self.assertEqual(
            hooks._trace_exception(exc)["reason"], "upstream-network-connectivity"
        )

    def test_a_read_that_failed_with_no_text_parks_the_route(self) -> None:
        """A bare read failure is a route's transport fault, not the request's.

        ``httpx.ReadError`` carries an empty message whenever the transport gave
        no detail, and the class name was the only evidence there was.  Both
        readings this module had missed it: the connectivity markers need text,
        and the truncated-body markers need a sentence, so the stop fell to the
        ``error`` default -- which is the branch for a deterministic refusal.
        The client was told a route it had just been cut on had judged its
        bytes, and ended the turn, because that sentence names no cause Pi
        retries.  It is not an outage to wait out either: that policy polls with
        no deadline, so a route that cuts every long answer would hold the
        client's stream open for as long as it kept failing.
        """

        hooks, _proxy_server = load_hook_module()

        class ReadError(Exception):
            pass

        exc = ReadError("")
        exc.failed_deployment_id = "c52c205f"
        exc.failed_deployment_order = 0

        self.assertTrue(hooks._is_upstream_body_read_failure(exc))
        self.assertFalse(hooks._is_upstream_truncated_stream_error(exc))
        self.assertFalse(hooks._is_network_recovery_exception(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )
        # A trace that said ``other`` could not be told apart from a request
        # this router had never classified.
        self.assertEqual(
            hooks._trace_exception(exc)["reason"], "upstream-body-read-failed"
        )

    def test_a_response_body_decoding_failure_parks_the_route(self) -> None:
        """A bad encoded body is an upstream read failure eligible for failover.

        HTTPX reports this as ``DecodingError`` with the user-visible message
        ``error decoding response body``.  It is raised after headers arrive,
        so treating it as a request error ends the Codex turn without trying a
        sibling deployment.
        """

        hooks, _proxy_server = load_hook_module()

        import httpx

        exc = httpx.DecodingError("error decoding response body")
        exc.failed_deployment_id = "c52c205f"
        exc.failed_deployment_order = 0

        self.assertTrue(hooks._is_upstream_body_read_failure(exc))
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )
        self.assertEqual(
            hooks._trace_exception(exc)["reason"], "upstream-body-read-failed"
        )

    def test_an_unrelated_earlier_error_does_not_make_a_stop_look_truncated(self) -> None:
        """``__context__`` is whatever was in flight, never this failure's cause.

        A stream-incomplete exception raised while an earlier transport error is
        still being handled carries that error in ``__context__``.  Following it
        would relabel a clean stream-incomplete stop as a truncated body and cool
        the route down for the wrong reason.
        """

        hooks, _proxy_server = load_hook_module()

        class ReadError(Exception):
            pass

        inner = ReadError(
            "response payload is not completed: <transferencodingerror: 400>"
        )
        exc = RuntimeError(
            "Responses stream incomplete: stream ended before response.completed"
        )
        exc.stream_incomplete = True  # type: ignore[attr-defined]
        exc.__context__ = inner

        self.assertFalse(hooks._is_upstream_truncated_stream_error(exc))
        self.assertEqual(
            hooks._trace_exception(exc)["reason"], "upstream-stream-incomplete"
        )

    def test_a_route_that_cannot_decrypt_the_signed_history_is_named(self) -> None:
        """The station's envelope is a route answer about the replayed history.

        ``encrypted_content`` is readable only by the organization that minted
        it, so this 400 says nothing about the request's bytes: the sibling
        whose account produced them serves the same history.  Landing in
        ``other``/``error`` ended the turn on the first route and reported it as
        a stop the router could not classify (live 2026-11-18).
        """

        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            status_code = 400

        exc = BadRequestError(
            "litellm.BadRequestError: OpenAIException - "
            '{"error":{"message":"Encrypted function output content could '
            'not be decrypted or decoded.","type":"upstream_error",'
            '"param":"","code":null}}'
        )
        exc.failed_deployment_id = "10199ae0"
        request = {
            "model": "default-chat",
            "input": [
                {
                    "type": "agent_message",
                    "content": [
                        {
                            "type": "encrypted_content",
                            "encrypted_content": "gAAAA-signed",
                        }
                    ],
                }
            ],
            "stream": True,
        }

        self.assertTrue(hooks._is_encrypted_replay_refused_error(exc))
        self.assertFalse(hooks._is_request_body_size_rejection_error(exc))
        self.assertEqual(
            hooks._trace_exception(exc)["reason"], "encrypted-replay-refused"
        )
        self.assertEqual(
            hooks._recovery_policy_for_exception(exc),
            hooks._RECOVERY_POLICY_ERROR,
        )
        self.assertEqual(
            hooks._recovery_diagnostic(exc)["kind"], "encrypted_replay_refused"
        )
        # The turn advances through the siblings inside the attempt; the policy
        # stays ``error`` so the poll does not replay the same ciphertext for
        # the whole recovery window once every candidate has refused it.
        self.assertTrue(hooks._is_priority_deployment_failover_error(exc))
        self.assertTrue(
            hooks._is_request_scoped_priority_deployment_failover_error(
                exc,
                request,
            )
        )
        self.assertTrue(
            hooks._is_streaming_error_fallback_eligible(exc, request)
        )

    def test_the_explanation_openai_appends_is_the_same_refusal(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class BadRequestError(Exception):
            status_code = 400

        exc = BadRequestError(
            "OpenAIException - Encrypted function output content could not be "
            "decrypted or decoded. This error occurs when load balancing "
            "Responses API across deployments with different API keys. "
            "Encrypted content is tied to the organization that created it "
            "and cannot be decrypted by other organizations."
        )

        self.assertTrue(hooks._is_encrypted_replay_refused_error(exc))
        self.assertEqual(
            hooks._trace_exception(exc)["reason"], "encrypted-replay-refused"
        )

    def test_a_body_read_failure_is_what_a_fallback_round_can_act_on(self) -> None:
        """A cut body has to name its route, or no round can move past it.

        The stream wrapper resets the selected-route marker while it unwinds, so
        the read error that started the 2026-11-18 recovery poll carried a null
        ``failed_deployment_id``.  Every round then selected the same deployment
        and replayed identical bytes behind keepalives.  The class has to be
        failover-eligible as well: the fallback round refuses to dispatch for an
        exception no predicate owns.
        """

        hooks, _proxy_server = load_hook_module()

        class ReadError(Exception):
            pass

        exc = ReadError(
            "response payload is not completed: <transferencodingerror: 400, "
            "message='not enough data to satisfy transfer length header.'>"
        )
        exc.failed_deployment_id = "c52c205f"
        request = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        self.assertTrue(hooks._is_route_cut_stream_error(exc))
        self.assertTrue(hooks._is_priority_deployment_failover_error(exc))
        self.assertTrue(
            hooks._is_streaming_error_fallback_eligible(exc, request)
        )

    async def test_a_cut_body_names_the_route_before_the_failover_decides(self) -> None:
        """A body read failure never passes through LiteLLM's callbacks.

        The wrapper that consumes the stream resets the selected-route marker
        as it unwinds, so the exception reaches this module with no
        ``failed_deployment_id``.  This path is the one place that still holds
        the marker; without naming the route here the fallback excludes nothing
        and every recovery round re-selects the upstream that cut the turn.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_fallback = streaming_module._stream_streaming_error_fallback
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_streaming_error_fallback",
            original_fallback,
        )
        seen: list[tuple] = []

        async def stop_after_inspecting(_request_data, exception):
            seen.append((exception.failed_deployment_id,))
            raise AssertionError("stop the generator here")
            yield None

        streaming_module._stream_streaming_error_fallback = stop_after_inspecting

        class ReadError(Exception):
            pass

        exc = ReadError(
            "response payload is not completed: <transferencodingerror: 400, "
            "message='not enough data to satisfy transfer length header.'>"
        )
        hooks._remember_selected_deployment(
            {
                "model_info": {"id": "c52c205f", "order": 0.1},
                "litellm_params": {
                    "api_base": "https://route.test/v1",
                    "model": "vendor-chat",
                },
            }
        )
        request = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }

        # The generator turns the fallback's failure into a terminal event for
        # this stream, so it consumes the AssertionError instead of raising it.
        # What matters is what the fallback was handed.
        async for _chunk in hooks._yield_streaming_error_fallback_or_raise(
            request,
            exc,
        ):
            pass

        self.assertEqual(seen[0][0], "c52c205f")
        self.assertEqual(
            hooks._trace_exception(exc)["reason"], "upstream-truncated-stream"
        )


class RouteRecoverySeedTests(HookTestCase):
    """A recovery window needs a round that can actually run.

    Every round replays the seed exception through the same fallback that just
    declined it.  When the seed is not dispatchable the round ends in
    milliseconds without contacting an upstream, and the loop below it waits out
    the whole recovery budget emitting keepalives -- the client sees a turn that
    never answers.
    """

    async def test_a_seed_no_round_can_dispatch_ends_the_turn(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SLOW_FAILURE_RECOVERY_SECONDS_ENV, "60")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "600")

        exception = RuntimeError("invalid request")
        exception.status_code = 400
        token = hooks._CURRENT_ATTEMPT_STARTED_AT.set(
            hooks.time.monotonic() - 61
        )
        self.addCleanup(hooks._CURRENT_ATTEMPT_STARTED_AT.reset, token)
        request = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }

        self.assertEqual(
            hooks._recovery_policy_for_exception(exception),
            hooks._RECOVERY_POLICY_COOLDOWN,
        )
        self.assertFalse(
            hooks._is_streaming_error_fallback_eligible(exception, request)
        )

        chunks = []
        with self.assertRaises(RuntimeError):
            async for chunk in hooks._stream_route_recovery_poll(
                request,
                exception,
            ):
                chunks.append(chunk)
        self.assertEqual(chunks, [])

    def test_a_recovery_stream_is_not_handed_out_for_an_inert_seed(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SLOW_FAILURE_RECOVERY_SECONDS_ENV, "60")

        exception = RuntimeError("invalid request")
        exception.status_code = 400
        token = hooks._CURRENT_ATTEMPT_STARTED_AT.set(
            hooks.time.monotonic() - 61
        )
        self.addCleanup(hooks._CURRENT_ATTEMPT_STARTED_AT.reset, token)
        request = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }

        self.assertTrue(hooks._is_route_recovery_poll_error(exception))
        self.assertFalse(
            hooks._should_return_route_recovery_stream(exception, request)
        )

    async def test_a_cut_body_seed_opens_a_window_that_can_dispatch(self) -> None:
        """The guard must not close the window for a seed a round can replay."""

        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "600")
        attempts: list[int] = []
        original_native_attempt = (
            streaming_module._stream_native_route_recovery_poll_attempt
        )
        original_attempt = streaming_module._stream_route_recovery_poll_attempt
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_native_route_recovery_poll_attempt",
            original_native_attempt,
        )
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_route_recovery_poll_attempt",
            original_attempt,
        )

        async def answering_attempt(
            _request_data,
            _exception,
            *,
            attempt,
            deadline=None,
        ):
            attempts.append(attempt)
            yield {"type": "response.completed", "response": {"id": "resp-recovered"}}

        streaming_module._stream_native_route_recovery_poll_attempt = (
            answering_attempt
        )
        streaming_module._stream_route_recovery_poll_attempt = answering_attempt

        class ReadError(Exception):
            pass

        exception = ReadError(
            "response payload is not completed: <transferencodingerror: 400>"
        )
        exception.failed_deployment_id = "c52c205f"
        request = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(
                request,
                exception,
            )
        ]

        self.assertTrue(attempts)
        self.assertEqual(chunks[-1]["type"], "response.completed")


class RouteRecoveryKeepaliveWaitTests(HookTestCase):
    """A finished wait must be consumed, never re-awaited.

    Every recovery wait in this pipeline is written as
    ``while True: try: await wait_for(shield(task), timeout=T)
    except asyncio.TimeoutError: <keepalive>; continue``.  ``asyncio.TimeoutError``
    is ``TimeoutError`` on the supported runtimes, and the recovery reads raise
    exactly that class on their own per-io timeout.  A task that has already
    failed that way therefore keeps raising the very exception the loop reads as
    "still silent", so an unguarded loop re-awaits a settled task without ever
    suspending and pins a core until the client goes away.

    That is idle energy the battery panel attributes to this app, and it is
    invisible to every behavioural assertion: the stream still produces its
    keepalives, it just burns the machine to do it.  These tests pin the
    contract that keeps the wait loop from collapsing into a spin.
    """

    async def test_a_settled_task_is_never_re_awaited_across_the_pipeline(self) -> None:
        """No recovery wait may loop on a task that is already done."""

        hooks, _proxy_server = load_hook_module()
        import inspect
        import re

        offenders: list[str] = []
        for name in (
            "_stream_route_recovery_poll_attempt",
            "_stream_native_route_recovery_poll_attempt",
        ):
            owner = hooks._owners.get(name)
            if owner is None:
                self.fail(f"{name}: no guarded recovery wait found")
            source = inspect.getsource(getattr(owner, name))
            matched = False
            for match in re.finditer(r"asyncio\.wait_for\(\s*asyncio\.shield\((\w+)\)", source):
                task_name = match.group(1)
                # The handler that follows this wait must test the same task.
                window = source[match.end() : match.end() + 2000]
                self.assertIn(
                    f"{task_name}.done()",
                    window,
                    f"{name}: the wait around {task_name} must resolve a settled task",
                )
                offenders.append(task_name)
                matched = True
            self.assertTrue(matched, f"{name}: no guarded recovery wait found")

        self.assertTrue(offenders, "expected the recovery keepalive waits to be present")


class HookNativeRouteRecoveryExhaustionTests(HookTestCase):
    """An exhausted native recovery poll must name what the client waited on.

    A Chat Completions or Anthropic client whose routes all failed used to be
    answered with one hardcoded ``upstream_route_failure`` line, so a stalled
    route, a relay channel outage, and a worker replacement were all reported
    as the same unexplained stop at the text that had already streamed.
    """

    async def test_exhausted_native_poll_names_the_idle_timeout(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.05")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.01")
        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
        }

        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_round = streaming_module._stream_native_route_recovery_poll_attempt
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_native_route_recovery_poll_attempt",
            original_round,
        )
        poll_attempts: list[int] = []

        async def exhausted_round(_request_data, _exception, *, attempt, **_kwargs):
            poll_attempts.append(attempt)
            exception = RuntimeError(
                "Young Router stream idle timeout after 120s without a new chunk"
            )
            exception.status_code = 504
            exception.body = {
                "reason": "stream_idle_timeout",
                "idle_seconds": 120.0,
                "saw_chunk": True,
            }
            raise exception
            yield None

        streaming_module._stream_native_route_recovery_poll_attempt = exhausted_round
        failure = RuntimeError("Young Router stream idle timeout after 120s without a new chunk")
        failure.status_code = 504
        failure.body = {
            "reason": "stream_idle_timeout",
            "idle_seconds": 120.0,
            "saw_chunk": True,
        }

        chunks = [
            chunk
            async for chunk in hooks._stream_route_recovery_poll(request_data, failure)
        ]

        error_chunks = [
            chunk
            for chunk in chunks
            if isinstance(chunk, dict) and isinstance(chunk.get("error"), dict)
        ]
        self.assertTrue(error_chunks, chunks)
        self.assertEqual(
            error_chunks[-1]["error"]["code"],
            "upstream_stream_idle_timeout",
        )
        self.assertNotEqual(
            error_chunks[-1]["error"]["code"],
            "upstream_route_failure",
        )
        self.assertIn("stopped sending", error_chunks[-1]["error"]["message"])
        self.assertTrue(poll_attempts)

    def test_local_gateway_key_rejection_is_never_a_route_recovery_case(self) -> None:
        """This proxy's own auth refusal must not look like an upstream outage.

        A caller with a stale key reaches no route at all: LiteLLM looks that
        key up as a virtual key, needs the database for the lookup, and answers
        ``ProxyException(type="no_db_connection")``.  Classified by its HTTP
        code alone it read as an unclassified upstream failure, so the request
        log named an upstream that was never called and the recovery poll would
        have kept the client waiting on a key only the caller can replace.
        """

        hooks, _proxy_server = load_hook_module()

        class ProxyException(Exception):
            def __init__(self, message: str, type: str, code: int) -> None:
                super().__init__(message)
                self.type = type
                self.code = str(code)

        rejection = ProxyException("No connected db.", "no_db_connection", 400)

        self.assertTrue(hooks._is_local_gateway_auth_rejection_error(rejection))
        self.assertFalse(hooks._is_route_recovery_poll_error(rejection))
        self.assertFalse(hooks._should_return_route_recovery_stream(rejection, {}))
        self.assertFalse(hooks._should_count_deployment_failure_for_cooldown(rejection))
        self.assertEqual(
            hooks._recovery_policy_for_exception(rejection),
            hooks._RECOVERY_POLICY_ERROR,
        )
        self.assertEqual(
            hooks._trace_exception(rejection)["reason"],
            "local-gateway-auth-rejected",
        )


class DefaultFallbackProtocolTests(unittest.TestCase):
    """The default fallback names the wire each family is served on.

    A route that states nothing gets ``openai/responses`` for a GPT model,
    ``anthropic`` for a Claude one, and ``openai/chat`` for everything else.
    The fallback is only consulted once the upstream refuses the protocol the
    client used, so it must name the protocol most likely to answer there --
    and a GPT route is pinned to Responses instead, because that is its native
    wire rather than a bridge this app has to rewrite.
    """

    def test_a_non_openai_model_defaults_to_chat(self) -> None:
        from young_router.config import schema as config_schema

        for model in (
            "openai/deepseek-v4.1-flash",
            "openai/kimi-k3",
            "openai/glm-5.2",
            "azure/gpt-4o",
            "openai/gpt-image-2",
        ):
            with self.subTest(model=model):
                self.assertEqual(
                    "openai/chat",
                    config_schema.infer_upstream_fallback_surface(model),
                )

    def test_an_openai_model_defaults_to_responses(self) -> None:
        from young_router.config import schema as config_schema

        for model in ("openai/gpt-5", "gpt-5.1", "openai/gpt-5.1-codex"):
            with self.subTest(model=model):
                self.assertEqual(
                    "openai/responses",
                    config_schema.infer_upstream_fallback_surface(model),
                )
                self.assertEqual(
                    "fixed",
                    config_schema.inferred_upstream_protocol_mode(model),
                )

    def test_a_claude_model_defaults_to_anthropic(self) -> None:
        from young_router.config import schema as config_schema

        for model in ("anthropic/claude-sonnet", "claude-opus-4", "openai/claude-3-5-sonnet"):
            with self.subTest(model=model):
                self.assertEqual(
                    "anthropic",
                    config_schema.infer_upstream_fallback_surface(model),
                )


class HookSlowFailureRecoveryTests(HookTestCase):
    """How long a route took is part of what its refusal means.

    A route that thinks for a minute and only then refuses answered about
    itself -- its capacity, its account, its link -- not about the bytes it was
    sent.  The same replay is judged in milliseconds by a sibling, so the
    refusal must be recoverable even when its status or wording would read as
    the request's own verdict.  A fast refusal keeps that verdict: it is the
    cheapest possible evidence that the request, not the route, was refused.
    """

    def _api_error(self, hooks, status: int, message: str):
        exception = RuntimeError(message)
        exception.status_code = status
        return exception

    def _at_age(self, hooks, seconds: float, exception) -> str:
        token = hooks._CURRENT_ATTEMPT_STARTED_AT.set(
            hooks.time.monotonic() - seconds
        )
        try:
            return hooks._recovery_policy_for_exception(exception)
        finally:
            hooks._CURRENT_ATTEMPT_STARTED_AT.reset(token)

    def test_a_refusal_that_arrives_late_is_recoverable_whatever_it_says(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SLOW_FAILURE_RECOVERY_SECONDS_ENV, "60")

        # The station's channel refusal is recoverable at any age: its own
        # envelope names a channel that is picked per attempt, not our key or
        # these bytes, so waiting for the slow-failure rule to rescue it is not
        # what makes it retryable.
        for label, status, message, expected in (
            ("generic 400", 400, "invalid request", hooks._RECOVERY_POLICY_COOLDOWN),
            (
                "station channel refused",
                502,
                "Upstream access forbidden",
                hooks._RECOVERY_POLICY_RECOVERY,
            ),
            (
                "cloudflare block",
                403,
                "error code: 1010",
                hooks._RECOVERY_POLICY_COOLDOWN,
            ),
        ):
            with self.subTest(case=label):
                exception = self._api_error(hooks, status, message)
                self.assertEqual(expected, self._at_age(hooks, 61.0, exception))

    def test_a_refusal_that_arrives_at_once_keeps_the_request_verdict(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SLOW_FAILURE_RECOVERY_SECONDS_ENV, "60")

        exception = self._api_error(hooks, 400, "invalid request")

        self.assertEqual(
            hooks._RECOVERY_POLICY_ERROR,
            self._at_age(hooks, 5.0, exception),
        )

    def test_an_oversized_payload_stays_the_requests_own_verdict(self) -> None:
        """A minute spent uploading is the payload's delay, not the route's.

        Every sibling answers the same bytes the same way, so cooling the group
        down in turn would park all of it on one oversized request.
        """

        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SLOW_FAILURE_RECOVERY_SECONDS_ENV, "60")

        exception = self._api_error(hooks, 400, "Prompt is too long: 200000 tokens")

        self.assertEqual(
            hooks._RECOVERY_POLICY_ERROR,
            self._at_age(hooks, 61.0, exception),
        )

    def test_the_age_rule_can_be_switched_off(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SLOW_FAILURE_RECOVERY_SECONDS_ENV, "0")

        exception = self._api_error(hooks, 400, "invalid request")

        self.assertEqual(
            hooks._RECOVERY_POLICY_ERROR,
            self._at_age(hooks, 600.0, exception),
        )

    def test_an_unstamped_attempt_cannot_claim_to_have_been_slow(self) -> None:
        """Classification outside the request's task keeps the status verdict."""

        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._SLOW_FAILURE_RECOVERY_SECONDS_ENV, "60")
        hooks._CURRENT_ATTEMPT_STARTED_AT.set(None)

        exception = self._api_error(hooks, 400, "invalid request")

        self.assertIsNone(hooks._current_attempt_elapsed_seconds())
        self.assertEqual(
            hooks._RECOVERY_POLICY_ERROR,
            hooks._recovery_policy_for_exception(exception),
        )

    def test_selecting_a_deployment_starts_the_clock_it_is_judged_by(self) -> None:
        hooks, _proxy_server = load_hook_module()
        hooks._CURRENT_ATTEMPT_STARTED_AT.set(None)

        hooks._remember_selected_deployment(
            {
                "model_info": {"id": "dep-slow", "order": 1},
                "litellm_params": {"api_base": "https://route.test/v1", "model": "m"},
            }
        )

        elapsed = hooks._current_attempt_elapsed_seconds()
        self.assertIsNotNone(elapsed)
        self.assertLess(elapsed, 1.0)


class RuntimeRootStateTests(HookTestCase):
    """Where a deployment says its state lives, it must be honoured.

    A gateway imports this package out of an immutable snapshot directory, not
    out of ``.litellm-runtime``.  Without an env root the cooldown document, the
    cross-worker concurrency leases and the route-recovery state were all
    silently per-process: eight workers each counted their own failures, so a
    route that refused on every request never reached the threshold and was
    never parked.  Observed live 2026-11-04 on the gateway.
    """

    def test_the_configured_runtime_root_owns_the_state_files(self) -> None:
        hooks, _ = load_hook_module()
        state = sys.modules["young_router.proxy.state"]

        with mock.patch.dict(
            os.environ,
            {"LITELLM_RUNTIME_ROOT": "/srv/young-router"},
            clear=False,
        ):
            self.assertEqual(
                "/srv/young-router/.litellm-runtime/deployment-cooldowns.json",
                state._deployment_cooldown_file_path(),
            )
            self.assertEqual(
                "/srv/young-router/.litellm-runtime/deployment-concurrency.json",
                sys.modules["young_router.proxy.concurrency"].file_path(),
            )

    def test_the_fallback_root_is_used_when_the_first_is_absent(self) -> None:
        hooks, _ = load_hook_module()
        state = sys.modules["young_router.proxy.state"]

        environment = {"YOUNG_ROUTER_HOME": "/srv/yr-home"}
        with mock.patch.dict(os.environ, environment, clear=False):
            os.environ.pop("LITELLM_RUNTIME_ROOT", None)
            self.assertEqual(
                "/srv/yr-home/.litellm-runtime/deployment-cooldowns.json",
                state._deployment_cooldown_file_path(),
            )

    def test_no_root_still_answers_none(self) -> None:
        hooks, _ = load_hook_module()
        state = sys.modules["young_router.proxy.state"]

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LITELLM_RUNTIME_ROOT", None)
            os.environ.pop("YOUNG_ROUTER_HOME", None)
            os.environ.pop("YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FILE", None)
            # Imported out of this checkout, which is not a runtime directory.
            self.assertIsNone(state._deployment_cooldown_file_path())


class LocalRefusalReadsAsLocalTests(HookTestCase):
    """This router's own refusal must not be logged as an upstream answer.

    Live 2026-11-04: a group's remaining routes were all at this installation's
    concurrency cap, so each turn was refused here before any upstream was
    called -- and the sanitized copy the client receives wears ``503
    ServiceUnavailableError`` so the client resends.  The request log copied
    that status and class, so the Log tab showed rows identical to the real
    relay 503 arriving on the same model at the same minute: one dead node and
    one full local pool were indistinguishable, and the recovery tab called the
    local cap an upstream rate limit.
    """

    def _sanitized_refusal(self, hooks):
        deployment = {
            "litellm_params": {"model": "openai/deepseek-v4.1-flash"},
            "model_info": {"id": "route-full", "order": 0.5},
        }
        request = {
            "model": "deepseek-v4.1-flash",
            "litellm_params": {"model": "openai/deepseek-v4.1-flash", "order": 0.5},
            "model_info": {"id": "route-full", "order": 0.5},
        }
        refusal = hooks._model_concurrency_rejection_exception(request, deployment)
        # The client-facing copy is what the failure callback logs.
        return request, hooks._sanitized_upstream_route_exception(
            "deepseek-v4.1-flash",
            refusal,
            request,
        )

    def test_the_log_row_does_not_borrow_an_upstream_status_or_class(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request, sanitized = self._sanitized_refusal(hooks)

        summary = hooks._request_log_error_summary({"exception": sanitized}, None)

        self.assertTrue(summary.get("local"))
        self.assertEqual(summary.get("reason"), "model-concurrency-limit")
        # The sanitized copy answers the client with a 503 so it resends; that
        # number belongs to the wire, never to the route record.
        self.assertNotIn("status_code", summary)
        self.assertNotIn("type", summary)
        # The route that refused is still named, which is the actionable half.
        self.assertEqual(summary.get("failed_deployment_id"), "route-full")

    def test_the_recovery_tab_names_the_local_cap_instead_of_a_rate_limit(self) -> None:
        hooks, _proxy_server = load_hook_module()
        _request, sanitized = self._sanitized_refusal(hooks)

        diagnostic = hooks._recovery_diagnostic(sanitized)

        self.assertEqual(diagnostic["kind"], "local_capacity")
        self.assertNotIn("status_code", diagnostic)
        self.assertIn("not sent upstream", diagnostic["detail"])

    def test_a_real_upstream_503_keeps_its_status_and_class(self) -> None:
        """The distinction is origin, not wording: a provider's 503 stays one."""

        hooks, _proxy_server = load_hook_module()
        request = {
            "model": "deepseek-v4.1-flash",
            "litellm_params": {"model": "openai/deepseek-v4.1-flash"},
            "model_info": {"id": "relay-route"},
        }
        upstream = RuntimeError("OpenAIException - Service temporarily unavailable")
        upstream.status_code = 503
        upstream.failed_deployment_id = "relay-route"
        sanitized = hooks._sanitized_upstream_route_exception(
            "deepseek-v4.1-flash",
            upstream,
            request,
        )

        summary = hooks._request_log_error_summary({"exception": sanitized}, None)

        self.assertNotIn("local", summary)
        self.assertEqual(summary.get("status_code"), 503)
        self.assertEqual(summary.get("reason"), "upstream-status-503")
        self.assertEqual(
            hooks._recovery_diagnostic(sanitized)["kind"],
            "unknown",
        )


class RecoveryRoundQueuesForConcurrencyTests(HookTestCase):
    """A full pool is queued by the round that can wait, and only by it.

    Live 2026-11-04: one model group's every route sat at this installation's
    concurrency cap.  Nothing upstream was broken, and the client could only
    complete the turn by retrying the same request at the same full pool, so the
    request log filled with identical refusals.  The queue belongs to the
    recovery round: it is the one attempt the client is watching through
    keepalives, and its own deadline is what bounds the wait -- no separate
    setting, and the recovery window (four hours by default) is the cap.
    """

    def _deadline_seen_by_attempt(self, hooks):
        """Read the queue deadline as the round's attempt would see it."""

        return hooks._concurrency_wait_deadline()

    async def test_the_round_arms_the_queue_and_the_attempt_reads_it(self) -> None:
        """Inside the round the attempt may queue; outside it may not.

        The arming belongs to the round, so the observation point is the round's
        own router call -- the seam the candidate filter sits behind.
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_round = streaming_module._stream_streaming_error_fallback_round
        observed: list[object] = []

        async def round_(request_data, exception, **kwargs):
            observed.append(self._deadline_seen_by_attempt(hooks))
            yield {
                "type": "response.output_text.delta",
                "delta": "served",
            }
            yield {"type": "response.completed", "response": {"id": "resp-queued"}}

        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "60")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        streaming_module._stream_streaming_error_fallback_round = round_
        try:
            request_data = {
                "model": "default-chat",
                "input": [{"role": "user", "content": "Continue."}],
                "stream": True,
                "model_info": {"id": "order1-a", "order": 1},
            }

            async for _chunk in hooks._stream_route_recovery_poll(
                request_data,
                RuntimeError("no deployments available for selected model"),
            ):
                pass
        finally:
            streaming_module._stream_streaming_error_fallback_round = original_round

        self.assertTrue(observed)
        self.assertIsInstance(observed[0], float)
        self.assertIsNone(self._deadline_seen_by_attempt(hooks))

    async def test_an_attempt_outside_the_round_is_not_armed(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.assertIsNone(self._deadline_seen_by_attempt(hooks))
        # The context variable is per task: arming it in one task must not leak
        # into the process's other requests.
        armed = asyncio.Event()
        released = asyncio.Event()

        async def holder():
            hooks._set_concurrency_wait_deadline(time.monotonic() + 5)
            armed.set()
            await released.wait()

        task = asyncio.create_task(holder())
        await armed.wait()
        self.assertIsNone(self._deadline_seen_by_attempt(hooks))
        released.set()
        await task
