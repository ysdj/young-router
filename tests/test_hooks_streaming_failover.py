from __future__ import annotations

import asyncio
import copy

from unittest import mock

from hook_test_utils import *


class HookStreamingFailoverTests(HookTestCase):
    def test_a_raw_reasoning_delta_opens_the_public_thinking_window(self) -> None:
        hooks, _proxy_server = load_hook_module()
        raw = {
            "type": "response.reasoning_text.delta",
            "item_id": "reasoning-raw",
            "output_index": 0,
            "content_index": 0,
            "delta": "one step",
        }

        self.assertTrue(
            hooks._stream_chunk_is_public_reasoning_delta(
                raw, {"reasoning": {"effort": "high", "summary": "auto"}}
            )
        )
        self.assertFalse(hooks._stream_chunk_is_public_reasoning_delta(raw, {}))
        self.assertTrue(
            hooks._stream_chunk_has_delivered_output(
                raw, {"reasoning": {"effort": "high", "summary": "auto"}}
            )
        )

    async def test_fallback_start_buffer_delivers_a_reasoning_summary_delta(self) -> None:
        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_fallback = streaming_module._stream_streaming_error_fallback
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_streaming_error_fallback",
            original_fallback,
        )
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0")
        gate = asyncio.Event()

        async def holding_fallback(_request_data, _exception):
            yield {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "reasoning-fallback",
                "output_index": 0,
                "summary_index": 0,
                "delta": "one step",
            }
            await gate.wait()
            yield {
                "type": "response.output_text.delta",
                "item_id": "answer-fallback",
                "output_index": 1,
                "content_index": 0,
                "delta": "the answer",
            }

        streaming_module._stream_streaming_error_fallback = holding_fallback
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }
        stream = hooks._yield_streaming_error_fallback_or_raise(
            request_data,
            RuntimeError("upstream failed"),
        )

        first = await asyncio.wait_for(stream.__anext__(), timeout=1.0)
        self.assertEqual(
            "response.reasoning_summary_text.delta",
            jsonable_stream_chunk(first)["type"],
        )
        gate.set()
        await stream.aclose()

    async def test_terminal_failed_stream_wrapper_is_delivered_once(self) -> None:
        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_fallback = streaming_module._stream_streaming_error_fallback
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_streaming_error_fallback",
            original_fallback,
        )
        fallback_calls = []

        async def unexpected_fallback(_request_data, exception):
            fallback_calls.append(exception)
            raise AssertionError("a terminal wrapper must not be replayed")
            yield None

        streaming_module._stream_streaming_error_fallback = unexpected_fallback
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
        }
        terminal_error = RuntimeError("all available accounts exhausted")
        terminal_error.status_code = 403
        response = hooks._failed_responses_stream_response(
            request_data,
            terminal_error,
        )

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_start_buffered_stream_with_error_fallback(
                response,
                request_data,
            )
        ]

        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["type"], "response.failed")
        self.assertEqual(
            chunks[0]["response"]["error"]["code"],
            "upstream_relay_capacity",
        )
        self.assertEqual(fallback_calls, [])

    async def test_router_generated_terminal_failure_is_not_replayed_as_an_upstream_stream(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_recovery = streaming_module._stream_route_recovery_poll
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_route_recovery_poll",
            original_recovery,
        )
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "60")
        self.set_env(hooks._SAME_DEPLOYMENT_RETRIES_ENV, "0")
        calls = []

        class AccountPoolExhausted(Exception):
            status_code = 403

        terminal_error = AccountPoolExhausted("all available accounts exhausted")

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"order": 0.3},
                        "model_info": {"id": "route-a", "order": 0.3},
                    },
                    {
                        "litellm_params": {"order": 0.3},
                        "model_info": {"id": "route-b", "order": 0.3},
                    },
                ]

            async def aresponses(self, **payload):
                calls.append(payload.copy())
                # This is the terminal wrapper returned by the generic helper
                # after it has exhausted same-order upstream peers. Simulate
                # the terminal event after LiteLLM exposes it as an ordinary
                # async stream: it must be delivered once, not parsed as a new
                # incomplete provider response and replayed.
                async def terminal_stream():
                    yield hooks._synthesized_failed_response_event(
                        payload,
                        terminal_error,
                    )

                return terminal_stream()

        proxy_server.llm_router = FakeRouter()

        async def unexpected_route_recovery(*_args, **_kwargs):
            raise AssertionError("a router-generated terminal event must stop recovery")
            yield None

        streaming_module._stream_route_recovery_poll = unexpected_route_recovery
        upstream_error = RuntimeError("upstream ended before response.completed")
        upstream_error.status_code = 502
        upstream_error.failed_deployment_id = "route-a"
        upstream_error.failed_deployment_order = 0.3
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "route-a", "order": 0.3},
            "proxy_server_request": {"path": "/v1/responses"},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_streaming_error_fallback_or_raise(
                request_data,
                upstream_error,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["type"], "response.failed")
        self.assertEqual(
            chunks[0]["response"]["error"]["code"],
            "upstream_relay_capacity",
        )

    async def test_chat_route_exhaustion_propagates_error_instead_of_cancellation(self) -> None:
        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]
        original_fallback = streaming_module._stream_streaming_error_fallback
        self.addCleanup(
            setattr,
            streaming_module,
            "_stream_streaming_error_fallback",
            original_fallback,
        )
        # Isolate the terminal propagation branch; route-recovery exhaustion
        # with an active polling budget is covered by route-recovery tests.
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0")

        class NoDeploymentsError(Exception):
            pass

        async def failed_fallback(_request_data, _exception):
            raise NoDeploymentsError("No deployments available for selected model")
            yield None

        streaming_module._stream_streaming_error_fallback = failed_fallback
        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
        }

        with self.assertRaisesRegex(
            NoDeploymentsError,
            "No deployments available for selected model",
        ):
            async for _chunk in hooks._yield_streaming_error_fallback_or_raise(
                request_data,
                RuntimeError("upstream failed"),
            ):
                pass

    async def test_chat_completions_clean_eof_before_terminal_falls_back(self) -> None:
        hooks, proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        calls = []

        async def incomplete_stream():
            yield {
                "id": "chatcmpl-incomplete",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant"},
                        "finish_reason": None,
                    }
                ],
            }

        async def recovered_stream():
            yield {
                "id": "chatcmpl-recovered",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "Recovered."},
                        "finish_reason": None,
                    }
                ],
            }
            yield {
                "id": "chatcmpl-recovered",
                "object": "chat.completion.chunk",
                "choices": [
                    {"index": 0, "delta": {}, "finish_reason": "stop"}
                ],
            }

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"model": "provider/default-chat"},
                        "model_info": {"id": "chat-original"},
                    },
                    {
                        "litellm_params": {"model": "provider/default-chat"},
                        "model_info": {"id": "chat-recovered"},
                    },
                ]

            async def acompletion(self, **payload):
                calls.append(payload)
                hooks._remember_selected_deployment(
                    {
                        "litellm_params": {"model": "provider/default-chat"},
                        "model_info": {"id": "chat-recovered", "order": 1},
                    }
                )
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
            "model_info": {"id": "chat-original", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=incomplete_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["_excluded_deployment_ids"], ["chat-original"])
        self.assertEqual(chunks[0]["id"], "chatcmpl-recovered")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")
        self.assertNotIn("chatcmpl-incomplete", json.dumps(chunks))
        self.assertIn("id:chat-original", hooks._DEPLOYMENT_COOLDOWNS)

    async def test_anthropic_clean_eof_before_message_stop_falls_back(self) -> None:
        hooks, proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        calls = []
        incomplete_start = (
            b'event: message_start\n'
            b'data: {"type":"message_start","message":{"id":"msg-incomplete"}}\n\n'
        )
        recovered_chunks = [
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

        async def incomplete_stream():
            yield incomplete_start

        async def recovered_stream():
            for chunk in recovered_chunks:
                yield chunk

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"model": "provider/default-chat"},
                        "model_info": {"id": "messages-original"},
                    },
                    {
                        "litellm_params": {"model": "provider/default-chat"},
                        "model_info": {"id": "messages-recovered"},
                    },
                ]

            async def anthropic_messages(self, **payload):
                calls.append(payload)
                hooks._remember_selected_deployment(
                    {
                        "litellm_params": {"model": "provider/default-chat"},
                        "model_info": {"id": "messages-recovered", "order": 1},
                    }
                )
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "max_tokens": 64,
            "stream": True,
            "proxy_server_request": {"path": "/v1/messages"},
            "model_info": {"id": "messages-original", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=incomplete_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["_excluded_deployment_ids"], ["messages-original"])
        self.assertEqual(chunks, recovered_chunks)
        self.assertNotIn(incomplete_start, chunks)
        self.assertIn("id:messages-original", hooks._DEPLOYMENT_COOLDOWNS)

    async def test_native_stream_partial_output_without_terminal_counts_one_failure(self) -> None:
        hooks, _proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
            "model_info": {"id": "partial-chat-route", "order": 1},
        }

        async def incomplete_stream():
            yield {
                "id": "chatcmpl-partial",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "Partial"},
                        "finish_reason": None,
                    }
                ],
            }

        delivered = []
        with self.assertRaisesRegex(
            RuntimeError,
            "Chat Completions stream ended before a terminal finish_reason",
        ):
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=incomplete_stream(),
                request_data=request_data,
            ):
                delivered.append(chunk)

        self.assertEqual(delivered[0]["choices"][0]["delta"]["content"], "Partial")
        cooldown = hooks._DEPLOYMENT_COOLDOWNS["id:partial-chat-route"]
        self.assertEqual(cooldown["failures"], 1)
        self.assertFalse(cooldown.get("cooldown_until"))

    async def test_a_committed_thinking_only_native_stream_still_recovers(self) -> None:
        """Committing the buffered start must not cost a thinking turn its peer.

        The buffered-start wrapper flushes to the client after 20 chunks so a
        long preamble stays live.  Past that point a stall used to escape the
        native branch as a raw transport error: no peer route was tried, the
        client saw a broken connection, and the route kept its failures.  A
        stream that has delivered thinking but no answer text has nothing to
        reconcile, so it must still advance to the next route.
        """

        hooks, proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        calls = []

        def reasoning_chunk(index: int) -> dict:
            return {
                "id": "chatcmpl-thinking",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "reasoning_content": f"think {index} ",
                        },
                        "finish_reason": None,
                    }
                ],
            }

        async def thinking_then_stall():
            # More chunks than the buffered-start cap, so the client is already
            # holding the preamble when the route stops producing.
            for index in range(24):
                yield reasoning_chunk(index)
            # The stall the user actually hit: the route's socket dies mid-turn
            # and the local gap budget expires with thinking already delivered.
            raise hooks._stream_idle_timeout_exception(
                {}, idle_seconds=120.0, saw_chunk=True
            )

        async def recovered_stream():
            yield {
                "id": "chatcmpl-recovered",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "Recovered."},
                        "finish_reason": None,
                    }
                ],
            }
            yield {
                "id": "chatcmpl-recovered",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"model": "provider/default-chat"},
                        "model_info": {"id": "thinking-original"},
                    },
                    {
                        "litellm_params": {"model": "provider/default-chat"},
                        "model_info": {"id": "thinking-recovered"},
                    },
                ]

            async def acompletion(self, **payload):
                calls.append(payload)
                hooks._remember_selected_deployment(
                    {
                        "litellm_params": {"model": "provider/default-chat"},
                        "model_info": {"id": "thinking-recovered", "order": 1},
                    }
                )
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
            "model_info": {"id": "thinking-original", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=thinking_then_stall(),
                request_data=request_data,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["_excluded_deployment_ids"], ["thinking-original"])
        # The thinking the client already held stays: it was flushed through the
        # buffered-start cap and cannot be unshown.  What changes is that the
        # *answer* now arrives, from the peer route, instead of the turn dying
        # with a raw transport error.
        self.assertEqual(chunks[-2]["id"], "chatcmpl-recovered")
        self.assertEqual(
            chunks[-2]["choices"][0]["delta"], {"content": "Recovered."}
        )
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")
        self.assertIn("chatcmpl-recovered", json.dumps(chunks))
        # A local gap timeout keeps its documented ``recovery`` policy: the peer
        # absorbs the turn without cooling the original route down.
        self.assertNotIn("id:thinking-original", hooks._DEPLOYMENT_COOLDOWNS)

    async def test_a_committed_answer_prefix_never_replays_over_itself(self) -> None:
        """The one boundary that must keep failing in band.

        Once answer *text* has reached the client, replaying another route would
        duplicate it in the transcript.  That stream keeps the pre-existing
        behaviour: the failure is raised after what was already delivered.
        """

        hooks, proxy_server = load_hook_module()
        calls = []

        def visible_chunk(index: int) -> dict:
            return {
                "id": "chatcmpl-visible",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": f"part {index} "},
                        "finish_reason": None,
                    }
                ],
            }

        async def visible_then_stall():
            for index in range(24):
                yield visible_chunk(index)
            raise hooks._stream_idle_timeout_exception(
                {}, idle_seconds=120.0, saw_chunk=True
            )

        class FakeRouter:
            async def acompletion(self, **payload):
                calls.append(payload)
                raise AssertionError(
                    "answer text already reached the client; no replay may follow"
                )

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
            "model_info": {"id": "visible-original", "order": 1},
        }

        delivered = []
        with self.assertRaisesRegex(TimeoutError, "stream idle timeout"):
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=visible_then_stall(),
                request_data=request_data,
            ):
                delivered.append(chunk)

        self.assertEqual(calls, [])
        self.assertEqual(len(delivered), 24)
        self.assertEqual(delivered[-1]["choices"][0]["delta"]["content"], "part 23 ")

    async def test_incomplete_responses_stream_after_tool_activity_counts_one_failure(self) -> None:
        hooks, _proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, None)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Run the command."}],
            "stream": True,
            "model_info": {
                "id": "partial-tool-route",
                "route_key": "provider / openai/default-chat / key=primary / order=1",
                "order": 1,
            },
        }

        async def incomplete_stream():
            yield {
                "type": "response.created",
                "response": {"id": "resp-partial", "status": "in_progress"},
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "call-partial",
                    "type": "function_call",
                    "name": "exec",
                    "arguments": "{",
                },
            }
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-partial",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "stream_interrupted"},
                },
            }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=incomplete_stream(),
                request_data=request_data,
            )
        ]

        self.assertEqual(chunks[-1]["type"], "response.failed")
        cooldown = hooks._DEPLOYMENT_COOLDOWNS["id:partial-tool-route"]
        self.assertEqual(cooldown["failures"], 1)
        self.assertFalse(cooldown.get("cooldown_until"))

    def _capped_turn(self, text: str = "") -> "callable":
        def capped():
            async def stream():
                yield {"type": "response.created", "response": {"id": "resp-cap"}}
                yield {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs_1",
                    "output_index": 0,
                    "delta": "weighing the two explanations",
                }
                if text:
                    yield {
                        "type": "response.output_text.delta",
                        "item_id": "msg_1",
                        "output_index": 1,
                        "delta": text,
                    }
                yield {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cap",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [{"type": "reasoning", "id": "rs_1"}],
                    },
                }

            return stream()

        return capped

    async def test_a_cap_after_a_finished_tool_call_ends_the_step_not_the_turn(
        self,
    ) -> None:
        """Work that already happened must reach the loop, not a stop.

        Live 2026-11-20 13:35: tken cut thread 01a1ee60 again while the response
        held a finished tool call.  Delivered as ``response.incomplete`` that
        became "Incomplete response returned, reason: max_messages" and the
        turn ended; delivered as the end of *this step*, Codex runs the call and
        asks for the next one, so the agent keeps working.
        """

        hooks, proxy_server = load_hook_module()

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("a step that produced work is not replayed")

        proxy_server.llm_router = FakeRouter()

        async def capped_after_tool_call():
            yield {"type": "response.created", "response": {"id": "resp-cap"}}
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"id": "call-1", "type": "function_call", "name": "exec", "arguments": ""},
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "call-1",
                    "type": "function_call",
                    "name": "exec",
                    "arguments": '{"cmd":"rg -n report.md"}',
                    "call_id": "call-1",
                    "status": "completed",
                },
            }
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-cap",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_messages"},
                    "output": [
                        {
                            "id": "call-1",
                            "type": "function_call",
                            "name": "exec",
                            "arguments": '{"cmd":"rg -n report.md"}',
                            "call_id": "call-1",
                            "status": "completed",
                        }
                    ],
                },
            }

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "litellm_call_id": "call-cap-with-work",
            "client_metadata": {"thread_id": "thread-cap-with-work"},
            "model_info": {
                "id": "capping-route",
                "route_key": "provider / openai/default-chat / key=primary / order=1",
                "order": 1,
            },
        }
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=capped_after_tool_call(),
                request_data=request_data,
            )
        ]
        types = [chunk.get("type") for chunk in chunks]

        self.assertNotIn("response.incomplete", types)
        self.assertNotIn("response.failed", types)
        self.assertEqual("response.completed", types[-1])
        output = chunks[-1]["response"].get("output") or []
        self.assertTrue(
            any(item.get("type") == "function_call" for item in output),
            output,
        )

    async def test_repeated_item_cap_continuations_do_not_park_the_route(self) -> None:
        """An unfinished step cannot cool the only route out of its next sample."""

        hooks, _proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, None)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        capped = self._capped_turn("the answer, written out at length. " * 20)

        async def run(call_id: str) -> None:
            request_data = {
                "model": "default-chat",
                "input": [{"role": "user", "content": "Continue."}],
                "stream": True,
                "litellm_call_id": call_id,
                "client_metadata": {"thread_id": "thread-" + call_id},
                "model_info": {
                    "id": "capping-route",
                    "route_key": "provider / openai/default-chat / key=primary / order=1",
                    "order": 1,
                },
            }
            async for _chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=capped(),
                request_data=request_data,
            ):
                pass

        await run("cap-one")
        state = hooks._DEPLOYMENT_COOLDOWNS.get("id:capping-route") or {}
        self.assertFalse(state.get("cooldown_until"))
        self.assertFalse(state.get("item_cap_strikes"))

        await run("cap-two")
        state = hooks._DEPLOYMENT_COOLDOWNS.get("id:capping-route") or {}
        self.assertFalse(state.get("cooldown_until"))
        self.assertFalse(state.get("item_cap_strikes"))

    async def test_an_item_cap_after_delivered_reasoning_closes_with_continuation(self) -> None:
        """Delivered reasoning is not replayed when its route hits the item cap."""

        hooks, proxy_server = load_hook_module()
        routing = importlib.import_module("young_router.proxy.routing")
        routing._THINKING_ONLY_CUT_RETRY_REQUESTS.clear()
        self.addCleanup(routing._THINKING_ONLY_CUT_RETRY_REQUESTS.clear)
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, None)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")

        class FakeRouter:
            async def aresponses(self, **payload):
                raise AssertionError("delivered reasoning must not be replayed")

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/responses"},
            "litellm_call_id": "call-cap-hop",
            "client_metadata": {"thread_id": "thread-cap-hop"},
            "model_info": {
                "id": "capping-route",
                "route_key": "provider / openai/default-chat / key=primary / order=1",
                "order": 1,
            },
        }
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=self._capped_turn()(),
                request_data=request_data,
            )
        ]

        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertNotIn("the answer", [chunk.get("delta") for chunk in chunks])
        self.assertTrue(any(
            item.get("phase") == "commentary"
            and "Continue the original request" in item["content"][0]["text"]
            for item in chunks[-1]["response"]["output"]
        ))
        state = hooks._DEPLOYMENT_COOLDOWNS.get("id:capping-route") or {}
        self.assertFalse(state.get("cooldown_until"))
        self.assertFalse(state.get("item_cap_strikes"))

    async def test_a_completed_item_cap_does_not_charge_a_route_strike(self) -> None:
        """A safe continuation is a completed step, not a route failure."""

        hooks, _proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, None)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        capped = self._capped_turn("the answer, written out at length. " * 20)

        async def run(call_id: str) -> None:
            request_data = {
                "model": "default-chat",
                "input": [{"role": "user", "content": "Continue."}],
                "stream": True,
                "litellm_call_id": call_id,
                "client_metadata": {"thread_id": "thread-" + call_id},
                "model_info": {
                    "id": "capping-route",
                    "route_key": "provider / openai/default-chat / key=primary / order=1",
                    "order": 1,
                },
            }
            async for _chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=capped(),
                request_data=request_data,
            ):
                pass
            hooks._record_deployment_success_for_cooldown(request_data)

        for index in range(6):
            await run(f"cap-{index}")

        state = hooks._DEPLOYMENT_COOLDOWNS.get("id:capping-route") or {}
        self.assertFalse(state.get("cooldown_until"))
        self.assertFalse(state.get("item_cap_strikes"))

    async def test_a_completed_item_cap_does_not_create_a_cooldown_strike(self) -> None:
        """A prior transient failure does not turn safe continuation into failure."""

        hooks, _proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, None)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        hooks._DEPLOYMENT_COOLDOWNS["id:capping-route"] = {
            "failures": 1,
            "last_failure_at": time.time() - 600,
            "deployment_id": "capping-route",
        }

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "litellm_call_id": "cap-late",
            "client_metadata": {"thread_id": "thread-cap-late"},
            "model_info": {
                "id": "capping-route",
                "route_key": "provider / openai/default-chat / key=primary / order=1",
                "order": 1,
            },
        }
        capped = self._capped_turn("the answer, written out at length. " * 20)
        async for _chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
            user_api_key_dict=None,
            response=capped(),
            request_data=request_data,
        ):
            pass

        state = hooks._DEPLOYMENT_COOLDOWNS["id:capping-route"]
        self.assertFalse(state.get("cooldown_until"))
        self.assertFalse(state.get("item_cap_strikes"))

    def test_route_recovery_rejects_reasoning_only_completed_response(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }
        reasoning_only = {
            "type": "response.completed",
            "response": {
                "id": "resp-reasoning-only",
                "status": "completed",
                "output": [
                    {
                        "id": "reasoning-only",
                        "type": "reasoning",
                        "summary": [
                            {
                                "type": "summary_text",
                                "text": "internal reasoning",
                            }
                        ],
                    }
                ],
            },
        }
        tool_call = {
            "type": "response.completed",
            "response": {
                "id": "resp-tool-call",
                "status": "completed",
                "output": [
                    {
                        "id": "call-tool",
                        "type": "function_call",
                        "name": "exec_command",
                        "arguments": "{}",
                    }
                ],
            },
        }

        self.assertFalse(
            hooks._stream_chunk_has_deliverable_route_recovery_output(
                reasoning_only, request_data
            )
        )
        self.assertTrue(
            hooks._stream_chunk_has_deliverable_route_recovery_output(
                tool_call, request_data
            )
        )

    def test_route_recovery_delivers_reasoning_summary_as_it_streams(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "reasoning": {"effort": "high", "summary": "auto"},
        }
        delta = {
            "type": "response.reasoning_summary_text.delta",
            "item_id": "reasoning-stream",
            "output_index": 0,
            "summary_index": 0,
            "delta": "one step",
        }
        part_added = {
            "type": "response.reasoning_summary_part.added",
            "item_id": "reasoning-stream",
            "output_index": 0,
            "summary_index": 0,
            "part": {"type": "summary_text", "text": ""},
        }

        self.assertTrue(
            hooks._stream_chunk_has_deliverable_route_recovery_output(
                delta, request_data
            )
        )
        self.assertFalse(
            hooks._stream_chunk_has_deliverable_route_recovery_output(
                part_added, request_data
            )
        )

    def _large_codex_turn(self) -> dict:
        return {
            "model": "default-chat",
            "stream": True,
            "input": [{"role": "user", "content": "Continue."}],
            "reasoning": {"summary": "detailed"},
            "proxy_server_request": {
                "path": "/v1/responses",
                "headers": {"originator": "Codex Desktop"},
            },
            "litellm_metadata": {"young_router_replay_payload_bytes": 2**21},
            "model_info": {"id": "summary-primary", "order": 0},
        }

    async def _opening_summary(self):
        for event in ("response.created", "response.in_progress"):
            yield {"type": event, "response": {"id": "resp-first", "status": "in_progress"}}
        yield {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "reasoning", "id": "rs_first", "summary": []},
        }
        part = {"output_index": 0, "item_id": "rs_first", "summary_index": 0}
        yield {
            **part, "type": "response.reasoning_summary_part.added",
            "part": {"type": "summary_text", "text": ""},
        }
        yield {**part, "type": "response.reasoning_summary_text.delta", "delta": "checking"}
        yield {**part, "type": "response.reasoning_summary_text.done", "text": "checking"}
        yield {
            **part, "type": "response.reasoning_summary_part.done",
            "part": {"type": "summary_text", "text": "checking"},
        }

    async def test_large_codex_turn_recovers_from_500_just_after_first_summary(self) -> None:
        hooks, proxy_server = load_hook_module()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        calls = []

        async def interrupted(error_frame):
            async for frame in self._opening_summary():
                yield frame
            if error_frame is not None:
                yield error_frame
            else:
                error = RuntimeError("server error")
                error.status_code = 500
                raise error

        async def recovered():
            yield {"type": "response.output_text.delta", "delta": "recovered"}
            yield {"type": "response.completed", "response": {"id": "resp-next", "status": "completed"}}

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"model": "provider/default-chat", "order": order},
                        "model_info": {"id": route, "order": order},
                    }
                    for order, route in enumerate(("summary-primary", "summary-peer"))
                ]

            async def aresponses(self, **payload):
                calls.append(payload)
                return recovered()

        proxy_server.llm_router = FakeRouter()
        failure = {"message": "server error", "status_code": 500}
        for error_frame in (
            None,
            {"type": "error", "error": failure},
            {"type": "response.failed", "response": {"status": "failed", "error": failure}},
        ):
            with self.subTest(error_frame=error_frame):
                hooks._DEPLOYMENT_COOLDOWNS.clear()
                calls.clear()
                chunks = [
                    jsonable_stream_chunk(chunk)
                    async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                        user_api_key_dict=None, response=interrupted(error_frame),
                        request_data=self._large_codex_turn(),
                    )
                ]
                self.assertEqual([chunk["type"] for chunk in chunks], [
                    "response.created", "response.in_progress",
                    "response.output_text.delta", "response.completed",
                ])
                self.assertEqual(chunks[2]["delta"], "recovered")
                self.assertEqual(chunks[0]["response"]["id"], chunks[-1]["response"]["id"])
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["_excluded_deployment_ids"], ["summary-primary"])
                self.assertEqual(calls[0]["_target_order"], 1)
                self.assertEqual(hooks._DEPLOYMENT_COOLDOWNS["id:summary-primary"]["failures"], 1)

    async def test_large_codex_turn_releases_summary_while_next_read_is_pending(self) -> None:
        hooks, _ = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        waiting = asyncio.Event()
        resume = asyncio.Event()
        closed = asyncio.Event()
        frames = [frame async for frame in self._opening_summary()]
        answer = {"type": "response.output_text.delta", "delta": "answer"}

        async def slow():
            try:
                for frame in frames:
                    yield frame
                waiting.set()
                await resume.wait()
                yield answer
            finally:
                closed.set()

        with mock.patch.object(streaming, "_OPENING_SUMMARY_WAIT_SECONDS", 0.04):
            for disconnect in (True, False):
                with self.subTest(disconnect=disconnect):
                    waiting.clear()
                    closed.clear()
                    stream = hooks._stream_with_idle_timeout(slow(), self._large_codex_turn())
                    async with asyncio.timeout(2):
                        for frame in frames[:5]:
                            self.assertEqual(await anext(stream), frame)
                        self.assertTrue(waiting.is_set())
                        self.assertFalse(closed.is_set())
                        if disconnect:
                            await stream.aclose()
                        else:
                            resume.set()
                            self.assertEqual([chunk async for chunk in stream], frames[5:] + [answer])
                        self.assertTrue(closed.is_set())

    async def test_large_codex_turn_never_replays_after_answer_or_tool(self) -> None:
        hooks, proxy_server = load_hook_module()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        retry = mock.AsyncMock()
        proxy_server.llm_router = mock.Mock(aresponses=retry)

        async def interrupted(output):
            async for frame in self._opening_summary():
                yield frame
            yield output
            error = RuntimeError("server error")
            error.status_code = 500
            raise error

        for output in (
            {"type": "response.output_text.delta", "delta": "started"},
            {
                "type": "response.output_item.added", "output_index": 1,
                "item": {"type": "function_call", "name": "read", "call_id": "call_1",
                         "id": "fc_1", "arguments": ""},
            },
        ):
            with self.subTest(output=output):
                hooks._DEPLOYMENT_COOLDOWNS.clear()
                chunks = [
                    jsonable_stream_chunk(chunk)
                    async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                        user_api_key_dict=None, response=interrupted(output),
                        request_data=self._large_codex_turn(),
                    )
                ]
                self.assertEqual([c.get("delta") for c in chunks].count("checking"), 1)
                self.assertEqual(chunks[-2]["type"], output["type"])
                self.assertEqual(chunks[-1]["type"], "response.failed")
                retry.assert_not_awaited()

    async def test_codex_output_limit_mid_call_continues_without_cooling_or_executing_prefix(self) -> None:
        hooks, proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        retry = mock.AsyncMock()
        proxy_server.llm_router = mock.Mock(aresponses=retry)
        usage = {"input_tokens": 50, "output_tokens": 128, "total_tokens": 178}

        async def capped(kind, mirrored):
            yield {"type": "response.created", "response": {"id": "resp-budget"}}
            custom = kind == "custom_tool_call"
            field = "input" if custom else "arguments"
            event = "response.custom_tool_call_input" if custom else "response.function_call_arguments"
            prefix = 'first line of a note' if custom else '{"sample":"unfinished'
            item = {"id": "item-cut", "call_id": "call-cut", "type": kind, "name": "note"}
            yield {
                "type": "response.output_item.added", "output_index": 0,
                "item": {**item, "status": "in_progress", field: ""},
            }
            pos = {"output_index": 0, "item_id": item["id"]}
            yield {"type": event + ".delta", **pos, "delta": prefix}
            partial = {**item, "status": "incomplete", field: prefix}
            if mirrored:
                yield {"type": event + ".done", **pos, field: prefix}
                yield {"type": "response.output_item.done", "output_index": 0, "item": partial}
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-budget", "status": "incomplete", "usage": usage,
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [partial] if mirrored else [{"type": "reasoning", "summary": []}],
                },
            }

        for kind in ("function_call", "custom_tool_call"):
            for mirrored in (False, True):
                with self.subTest(kind=kind, mirrored=mirrored):
                    request = self._large_codex_turn()
                    request["max_output_tokens"] = 128
                    chunks = [
                        jsonable_stream_chunk(chunk)
                        async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                            None, capped(kind, mirrored), request,
                        )
                    ]
                    self.assertEqual(chunks[-1]["type"], "response.completed")
                    step = chunks[-1]["response"]
                    self.assertIs(step.get("end_turn"), False)
                    self.assertEqual(step["id"], chunks[0]["response"]["id"])
                    self.assertEqual(step["usage"]["output_tokens"], 128)
                    self.assertFalse(any(i["type"] == kind for i in step["output"]))
                    self.assertEqual(step["output"][-1]["phase"], "commentary")
                    done = [e for e in chunks if e["type"] == "response.output_item.done"]
                    self.assertEqual([e["item"] for e in done], [step["output"][-1]])
                    self.assertEqual(done[0]["output_index"], 1)
                    text = "".join(e["delta"] for e in chunks if e["type"] == "response.output_text.delta")
                    self.assertEqual(text, done[0]["item"]["content"][0]["text"])
                    self.assertIn("smaller calls", text)
                    self.assertNotIn("id:summary-primary", hooks._DEPLOYMENT_COOLDOWNS)
                    retry.assert_not_awaited()

    async def test_codex_output_limit_keeps_first_call_once_and_drops_second(self) -> None:
        hooks, proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        retry = mock.AsyncMock()
        proxy_server.llm_router = mock.Mock(aresponses=retry)
        complete = {
            "id": "fc-read", "call_id": "call-read", "type": "function_call",
            "name": "read", "arguments": '{"page":1}', "status": "completed",
        }
        partial = {
            "id": "ct-cut", "call_id": "call-cut", "type": "custom_tool_call",
            "name": "note", "input": "unfinished", "status": "incomplete",
        }

        async def capped(first):
            yield {"type": "response.created", "response": {"id": "resp-many"}}
            if first != "snapshot":
                yield {
                    "type": "response.output_item.added", "output_index": 0,
                    "item": {**complete, "arguments": "", "status": "in_progress"},
                }
                if first == "done":
                    yield {"type": "response.output_item.done", "output_index": 0, "item": complete}
                yield {
                    "type": "response.output_item.added", "output_index": 1,
                    "item": {**partial, "input": "", "status": "in_progress"},
                }
                yield {
                    "type": "response.custom_tool_call_input.delta", "output_index": 1,
                    "item_id": partial["id"], "delta": partial["input"],
                }
            yield {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-many", "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [complete, partial],
                },
            }

        for first in ("done", "added", "snapshot"):
            with self.subTest(first=first):
                chunks = [
                    jsonable_stream_chunk(chunk)
                    async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                        None, capped(first), self._large_codex_turn(),
                    )
                ]
                self.assertEqual(chunks[-1]["type"], "response.completed")
                self.assertIs(chunks[-1]["response"]["end_turn"], False)
                self.assertEqual(chunks[-1]["response"]["output"], [complete])
                done = [e["item"] for e in chunks if e["type"] == "response.output_item.done"]
                added = [e["item"]["id"] for e in chunks if e["type"] == "response.output_item.added"]
                self.assertEqual(done, [complete])
                self.assertEqual(added.count(complete["id"]), 1)
                self.assertNotIn("id:summary-primary", hooks._DEPLOYMENT_COOLDOWNS)
                retry.assert_not_awaited()

    async def test_reasoning_only_clean_eof_fails_over_instead_of_completing(self) -> None:
        hooks, proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, None)
        calls = []

        async def reasoning_only_stream():
            yield {
                "type": "response.created",
                "response": {"id": "resp-reasoning-eof", "status": "in_progress"},
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "reasoning-eof",
                    "type": "reasoning",
                    "status": "in_progress",
                    "summary": [],
                },
            }
            for index in range(20):
                yield {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "reasoning-eof",
                    "output_index": 0,
                    "summary_index": 0,
                    "delta": f"step {index}",
                }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "reasoning-eof",
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [
                        {
                            "type": "summary_text",
                            "text": "internal reasoning only",
                        }
                    ],
                },
            }

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered"}
            yield {
                "type": "response.completed",
                "response": {"id": "resp-recovered", "status": "completed"},
            }

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {
                "id": "reasoning-eof-route",
                "route_key": "provider / openai/default-chat / key=primary / order=1",
                "order": 1,
            },
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=reasoning_only_stream(),
                request_data=request_data,
            )
        ]

        # The turn is opened by the router before either route answers, so the
        # recovered answer arrives inside a turn the client already has.
        self.assertEqual(
            [chunk["type"] for chunk in chunks],
            [
                "response.created",
                "response.in_progress",
                "response.output_text.delta",
                "response.completed",
            ],
        )
        self.assertEqual(chunks[2]["delta"], "recovered")
        self.assertEqual(chunks[-1]["response"]["status"], "completed")
        self.assertEqual(chunks[-1]["response"]["id"], chunks[0]["response"]["id"])
        self.assertEqual(len(calls), 1)
        self.assertIn("id:reasoning-eof-route", hooks._DEPLOYMENT_COOLDOWNS)

    async def test_reasoning_only_completion_after_delivered_thinking_fails_the_turn(self) -> None:
        """A bridged chat route cut mid-thinking must not finish the turn.

        LiteLLM's completion bridge fabricates ``response.completed`` from
        whatever it collected the moment the upstream chat stream stops, so a
        route that died after 108 reasoning tokens arrives here as a *finished*
        response whose only item is the thinking.  Codex records no answer and
        no call from it and ends the turn with ``last_agent_message: null``:
        observed as a 414s turn that stopped mid-task at 01:17 with no error at
        all.  The empty-completion check used to be waived because thinking had
        already reached the client, so this exact frame order was delivered as
        a completed turn.
        """

        hooks, proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, None)
        reasoning = "We need continue. Need create document."

        async def thinking_only_stream():
            yield {
                "type": "response.created",
                "response": {"id": "resp-thinking", "status": "in_progress"},
            }
            yield {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "reasoning-cut",
                    "type": "reasoning",
                    "status": "in_progress",
                    "summary": [],
                },
            }
            yield {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "reasoning-cut",
                "output_index": 0,
                "summary_index": 0,
                "delta": reasoning,
            }
            yield {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "reasoning-cut",
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": reasoning}],
                },
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-thinking",
                    "status": "completed",
                    "output": [
                        {
                            "id": "reasoning-cut",
                            "type": "reasoning",
                            "summary": [{"type": "summary_text", "text": reasoning}],
                        }
                    ],
                },
            }

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                raise AssertionError("a turn that already showed thinking is pinned")

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            # Codex asks for thinking on screen; without it this router hides
            # the summary frames and the empty completion fails over instead.
            "reasoning": {"effort": "medium", "summary": "auto"},
            "model_info": {
                "id": "thinking-only-route",
                "route_key": "provider / openai/default-chat / key=primary / order=1",
                "order": 1,
            },
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=thinking_only_stream(),
                request_data=request_data,
            )
        ]

        types = [chunk.get("type") for chunk in chunks]
        # The thinking the reader already has stays delivered; the fabricated
        # ``response.completed`` must not, or the turn ends with no outcome.
        self.assertIn("response.reasoning_summary_text.delta", types)
        self.assertNotIn("response.completed", types)
        self.assertEqual(types[-1], "response.failed")
        self.assertEqual(chunks[-1]["response"]["status"], "failed")
        error = chunks[-1]["response"]["error"]
        self.assertEqual(error["type"], "server_error")
        self.assertEqual(error["code"], "upstream_stream_interrupted")
        self.assertIn("ended without", error["message"])
        self.assertNotIn("could not classify the stop", error["message"])

    async def test_reasoning_only_completed_chunk_in_replayed_buffer_fails_the_turn(self) -> None:
        """The same cut, read from an already-buffered start."""

        hooks, _proxy_server = load_hook_module()
        reasoning = "We need continue."
        buffered = [
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "reasoning-cut",
                    "type": "reasoning",
                    "status": "in_progress",
                    "summary": [],
                },
            },
            {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "reasoning-cut",
                "output_index": 0,
                "summary_index": 0,
                "delta": reasoning,
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp-thinking",
                    "status": "completed",
                    "output": [
                        {
                            "id": "reasoning-cut",
                            "type": "reasoning",
                            "summary": [{"type": "summary_text", "text": reasoning}],
                        }
                    ],
                },
            },
        ]

        async def empty_stream():
            return
            yield  # pragma: no cover - an exhausted stream has no frames

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "reasoning": {"effort": "medium", "summary": "auto"},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._yield_guarded_original_stream(
                buffered,
                empty_stream(),
                request_data,
            )
        ]

        types = [chunk.get("type") for chunk in chunks]
        self.assertIn("response.reasoning_summary_text.delta", types)
        self.assertNotIn("response.completed", types)
        self.assertEqual(types[-1], "response.failed")
        self.assertEqual(
            chunks[-1]["response"]["error"]["code"],
            "upstream_stream_interrupted",
        )

    async def test_whitespace_only_completed_text_fails_over_instead_of_completing(self) -> None:
        hooks, proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, None)
        calls = []

        async def whitespace_only_stream():
            yield {
                "type": "response.created",
                "response": {"id": "resp-whitespace", "status": "in_progress"},
            }
            yield {"type": "response.output_text.delta", "delta": "   "}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-whitespace",
                    "status": "completed",
                    "output": [
                        {
                            "id": "msg-whitespace",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": "   ", "annotations": []}
                            ],
                        }
                    ],
                },
            }

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered"}
            yield {
                "type": "response.completed",
                "response": {"id": "resp-recovered", "status": "completed"},
            }

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()

        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {
                "id": "whitespace-eof-route",
                "route_key": "provider / openai/default-chat / key=primary / order=1",
                "order": 1,
            },
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=whitespace_only_stream(),
                request_data=request_data,
            )
        ]

        # The turn is opened by the router before either route answers, so the
        # recovered answer arrives inside a turn the client already has.
        self.assertEqual(
            [chunk["type"] for chunk in chunks],
            [
                "response.created",
                "response.in_progress",
                "response.output_text.delta",
                "response.completed",
            ],
        )
        self.assertEqual(chunks[2]["delta"], "recovered")
        self.assertEqual(chunks[-1]["response"]["status"], "completed")
        self.assertEqual(chunks[-1]["response"]["id"], chunks[0]["response"]["id"])
        self.assertEqual(len(calls), 1)
        self.assertIn("id:whitespace-eof-route", hooks._DEPLOYMENT_COOLDOWNS)

    async def test_route_recovery_reasoning_only_completion_returns_failure(self) -> None:
        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.01")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        calls = []

        async def reasoning_only_stream():
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-reasoning-only",
                    "status": "completed",
                    "output": [{"id": "reasoning-only", "type": "reasoning", "summary": []}],
                },
            }

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                calls.append(payload)
                return reasoning_only_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }
        failure = RuntimeError("temporary upstream failure")
        failure.status_code = 503

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks._stream_route_recovery_poll(request_data, failure)
        ]

        self.assertGreaterEqual(len(calls), 1)
        self.assertEqual([chunk["type"] for chunk in chunks], ["response.failed"])

    async def test_empty_non_streaming_responses_result_enters_route_recovery(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "recovered"}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-recovered",
                    "status": "completed",
                    "output": [
                        {
                            "id": "msg-recovered",
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "recovered",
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
                        "model_info": {"id": "route-recovery"},
                    }
                ]

            async def aresponses(self, **payload):
                calls.append(payload)
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        hook = hooks.YoungRouterHook()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {"id": "route-original", "order": 1},
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response={
                    "id": "resp-empty",
                    "object": "response",
                    "status": "completed",
                    "output": [],
                },
                request_data=request_data,
            )
        ]

        self.assertEqual(chunks[0]["delta"], "recovered")
        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("resp-empty", json.dumps(chunks))

    async def test_non_streaming_responses_tool_call_is_not_empty(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Call the tool."}],
            "stream": True,
        }
        response = {
            "id": "resp-tool",
            "object": "response",
            "status": "completed",
            "output": [
                {
                    "id": "call-tool",
                    "type": "function_call",
                    "name": "exec",
                    "arguments": "{}",
                }
            ],
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=response,
                request_data=request_data,
            )
        ]

        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertEqual(chunks[-1]["response"]["output"][0]["type"], "function_call")

    async def test_non_streaming_compaction_response_is_not_empty(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "model": "default-chat",
            "input": [
                {"type": "compaction_trigger", "id": "compact-now"},
            ],
            "stream": True,
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"compaction"}',
            },
        }
        response = {
            "id": "resp-compaction",
            "object": "response",
            "status": "completed",
            "output": [
                {
                    "id": "cmp-summary",
                    "type": "compaction",
                    "encrypted_content": "encrypted-summary",
                }
            ],
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=response,
                request_data=request_data,
            )
        ]

        self.assertEqual(chunks[-1]["type"], "response.completed")
        self.assertEqual(
            chunks[-1]["response"]["output"][0]["encrypted_content"],
            "encrypted-summary",
        )

    async def test_non_streaming_reasoning_only_response_enters_route_recovery(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        async def recovered_stream():
            yield {"type": "response.output_text.delta", "delta": "answer"}
            yield {"type": "response.completed", "response": {"id": "resp-answer"}}

        class FakeRouter:
            async def aresponses(self, **payload):
                calls.append(payload)
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response={
                    "id": "resp-reasoning-only",
                    "object": "response",
                    "status": "completed",
                    "output": [
                        {
                            "id": "reasoning-1",
                            "type": "reasoning",
                            "summary": [{"type": "summary_text", "text": "internal"}],
                        }
                    ],
                },
                request_data=request_data,
            )
        ]

        self.assertEqual(chunks[0]["delta"], "answer")
        self.assertEqual(len(calls), 1)

    async def test_context_truncation_stream_closes_after_completed_event(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class HangingAfterCompletionStream:
            def __init__(self) -> None:
                self.events = iter(
                    [
                        {"type": "response.created", "response": {"id": "resp-done"}},
                        {"type": "response.output_text.delta", "delta": "done"},
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp-done",
                                "status": "completed",
                                "output": [],
                            },
                        },
                    ]
                )
                self.closed = False
                self.read_count = 0
                self.completed_response = None

            def __aiter__(self):
                return self

            async def __anext__(self):
                self.read_count += 1
                try:
                    event = next(self.events)
                except StopIteration:
                    await asyncio.sleep(60)
                    raise StopAsyncIteration
                if event.get("type") == "response.completed":
                    self.completed_response = event
                return event

            async def aclose(self) -> None:
                self.closed = True

        source = HangingAfterCompletionStream()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "finish"}],
            "stream": True,
        }
        wrapped = hooks._with_responses_context_truncation_fallback_stream(
            source,
            request_data,
            lambda **_kwargs: None,
        )

        async def collect() -> list:
            return [chunk async for chunk in wrapped]

        chunks = await asyncio.wait_for(collect(), 0.5)

        self.assertEqual(
            [chunk["type"] for chunk in chunks],
            ["response.created", "response.output_text.delta", "response.completed"],
        )
        self.assertTrue(source.closed)
        self.assertEqual(source.read_count, 3)
        self.assertEqual(
            wrapped.completed_response,
            source.completed_response["response"],
        )

    async def test_empty_completed_event_is_not_treated_as_success(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class EmptyCompletedStream:
            def __init__(self) -> None:
                self.events = iter(
                    [
                        {
                            "type": "response.created",
                            "response": {"id": "resp-empty"},
                        },
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp-empty",
                                "status": "completed",
                                "output": [],
                            },
                        },
                    ]
                )
                self.closed = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.events)
                except StopIteration:
                    raise AssertionError("the wrapper must stop at the empty terminal")

            async def aclose(self) -> None:
                self.closed = True

        source = EmptyCompletedStream()
        wrapped = hooks._with_responses_context_truncation_fallback_stream(
            source,
            {
                "model": "default-chat",
                "input": [{"role": "user", "content": "finish"}],
                "stream": True,
            },
            lambda **_kwargs: None,
        )

        with self.assertRaisesRegex(
            RuntimeError,
            "Responses stream incomplete: response.completed without usable output",
        ):
            async for _chunk in wrapped:
                pass

        self.assertTrue(source.closed)

    async def test_context_truncation_stream_closes_after_failed_event(self) -> None:
        hooks, _proxy_server = load_hook_module()

        class HangingAfterFailureStream:
            def __init__(self) -> None:
                self.events = iter(
                    [
                        {
                            "type": "response.created",
                            "response": {"id": "resp-failed", "status": "in_progress"},
                        },
                        {
                            "type": "response.failed",
                            "response": {
                                "id": "resp-failed",
                                "status": "failed",
                                "error": {
                                    "code": "invalid_request_error",
                                    "message": "synthetic failure",
                                },
                            },
                        },
                    ]
                )
                self.closed = False
                self.read_count = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                self.read_count += 1
                try:
                    return next(self.events)
                except StopIteration:
                    await asyncio.sleep(60)
                    raise StopAsyncIteration

            async def aclose(self) -> None:
                self.closed = True

        source = HangingAfterFailureStream()
        wrapped = hooks._with_responses_context_truncation_fallback_stream(
            source,
            {
                "model": "default-chat",
                "input": [{"role": "user", "content": "finish"}],
                "stream": True,
            },
            lambda **_kwargs: None,
        )

        async def collect() -> list:
            return [chunk async for chunk in wrapped]

        chunks = await asyncio.wait_for(collect(), 0.5)

        self.assertEqual(
            [chunk["type"] for chunk in chunks],
            ["response.created", "response.failed"],
        )
        self.assertTrue(source.closed)
        self.assertEqual(source.read_count, 2)
        self.assertEqual(wrapped.completed_response, chunks[-1]["response"])

    async def test_structured_compaction_uses_longer_stream_start_deadline(self) -> None:
        hooks, _proxy_server = load_hook_module()
        routing_module = importlib.import_module("young_router.proxy.routing")
        previous_compaction_timeout = (
            routing_module._CODEX_COMPACTION_STREAM_START_TIMEOUT_DEFAULT_SECONDS
        )
        routing_module._CODEX_COMPACTION_STREAM_START_TIMEOUT_DEFAULT_SECONDS = 0.05
        self.addCleanup(
            setattr,
            routing_module,
            "_CODEX_COMPACTION_STREAM_START_TIMEOUT_DEFAULT_SECONDS",
            previous_compaction_timeout,
        )
        # The fake call must outlive the ordinary start budget but fit the
        # compaction one, so the wrapper proves it applied the latter.
        self.set_env(hooks._STREAM_START_TIMEOUT_SECONDS_ENV, "0.01")
        self.set_env(hooks._REQUEST_TIMEOUT_SECONDS_ENV, "1")

        async def delayed_stream():
            yield {"type": "response.completed", "response": {"id": "resp-compact"}}

        async def original_generic_function(**_kwargs):
            await asyncio.sleep(0.02)
            return delayed_stream()

        request = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": [
                {"type": "message", "role": "user", "content": "continue"},
                {"type": "compaction_trigger", "id": "compact-now"},
            ],
            "stream": True,
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"compaction"}',
            },
            "_target_order": 1,
        }

        self.assertEqual(
            hooks._stream_start_timeout_seconds_for_request(request),
            0.05,
        )
        response = await hooks._wrap_generic_function_for_deployment_failover(
            original_generic_function
        )(**request)
        chunks = [chunk async for chunk in response]

        self.assertEqual(
            chunks,
            [{"type": "response.completed", "response": {"id": "resp-compact"}}],
        )

    def test_structured_compaction_stream_start_deadline_respects_request_override(self) -> None:
        hooks, _proxy_server = load_hook_module()
        self.set_env(hooks._STALL_TIMEOUT_SECONDS_ENV, "120")
        request = {
            "call_type": "aresponses",
            "input": [{"type": "compaction_trigger"}],
            "stream": True,
            "litellm_metadata": {
                "route_recovery_attempt_timeout_seconds": 17,
            },
        }

        self.assertEqual(
            hooks._stream_start_timeout_seconds_for_request(request),
            17.0,
        )

    def test_streaming_fallback_preserves_leading_additional_tools_and_controls(self) -> None:
        hooks, _proxy_server = load_hook_module()
        additional_tools = {
            "type": "additional_tools",
            "role": "developer",
            "tools": [
                {"type": "custom", "name": "exec"},
                {
                    "type": "namespace",
                    "name": "collaboration",
                    "tools": [{"type": "function", "name": "spawn_agent"}],
                },
            ],
        }
        request = {
            "model": "default-chat",
            "input": [
                additional_tools,
                {"role": "user", "content": "Inspect the workspace."},
            ],
            "stream": True,
            "tools": [],
            "tool_choice": {"type": "custom", "name": "exec"},
            "parallel_tool_calls": False,
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
        }

        payload = hooks._build_streaming_error_fallback_payload(
            request,
            method_name="aresponses",
        )

        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload["input"][0], additional_tools)
        self.assertEqual(payload["tools"], [])
        self.assertEqual(
            payload["tool_choice"],
            {"type": "custom", "name": "exec"},
        )
        self.assertFalse(payload["parallel_tool_calls"])

    async def test_context_fallback_preserves_history_on_same_deployment(self) -> None:
        hooks, _proxy_server = load_hook_module()
        calls = []
        original_input = [
            {
                "type": "message",
                "id": "developer-keep",
                "role": "developer",
                "content": "d" * 100,
            },
            {
                "type": "custom_tool_call",
                "id": "old-call",
                "call_id": "call-old",
                "name": "exec",
                "input": "old input",
            },
            {
                "type": "custom_tool_call_output",
                "id": "old-output",
                "call_id": "call-old",
                "output": "o" * 900,
            },
            {
                "type": "message",
                "id": "assistant-recent",
                "role": "assistant",
                "content": "a" * 100,
            },
            {
                "type": "function_call",
                "id": "recent-call",
                "call_id": "call-recent",
                "name": "inspect",
                "arguments": "r" * 100,
            },
            {
                "type": "function_call_output",
                "id": "recent-output",
                "call_id": "call-recent",
                "output": "v" * 300,
            },
            {
                "type": "message",
                "id": "latest-user",
                "role": "user",
                "content": "continue from the latest result",
            },
        ]

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            if len(calls) == 1:
                exc = RuntimeError(
                    "context_length_exceeded: input exceeds the context window"
                )
                exc.status_code = 400
                raise exc
            return {"ok": True}

        wrapped = hooks._wrap_generic_function_for_deployment_failover(
            original_generic_function
        )
        response = await wrapped(
            call_type="aresponses",
            model="configured-upstream-model",
            input=original_input,
            stream=True,
            client_metadata={
                "x-codex-turn-metadata": '{"request_kind":"turn"}'
            },
            model_info={
                "id": "same-deployment",
                "route_key": "provider / configured-upstream-model / key=primary",
            },
        )

        self.assertEqual(response, {"ok": True})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["truncation"], "auto")
        self.assertEqual(calls[1]["model"], "configured-upstream-model")
        self.assertEqual(calls[1]["model_info"]["id"], "same-deployment")
        self.assertIs(calls[1]["input"], original_input)
        self.assertNotIn("_excluded_deployment_ids", calls[1])

    def test_context_fallback_with_token_counts_preserves_history(self) -> None:
        hooks, _proxy_server = load_hook_module()
        exc = RuntimeError(
            "This model's maximum context length is 100,000 tokens, "
            "but the input contains 200,000 tokens."
        )
        request = {
            "call_type": "aresponses",
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": f"old-{index}-" + ("x" * 20_000),
                }
                for index in range(5)
            ]
            + [
                {
                    "type": "message",
                    "role": "user",
                    "content": "latest request",
                }
            ],
            "stream": True,
        }

        retry = hooks._responses_context_truncation_fallback_kwargs(exc, request)

        self.assertIsNotNone(retry)
        assert retry is not None
        self.assertEqual(retry["truncation"], "auto")
        self.assertIs(retry["input"], request["input"])

    def test_context_fallback_honors_explicit_auto_without_rewriting_history(self) -> None:
        hooks, _proxy_server = load_hook_module()
        exc = RuntimeError(
            "context_length_exceeded: input exceeds the context window"
        )
        request = {
            "call_type": "aresponses",
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": "old history " + ("x" * 450_000),
                },
                {
                    "type": "message",
                    "role": "user",
                    "content": "latest request",
                },
            ],
            "stream": True,
            "truncation": "auto",
        }

        retry = hooks._responses_context_truncation_fallback_kwargs(exc, request)

        self.assertIsNotNone(retry)
        assert retry is not None
        self.assertEqual(retry["truncation"], "auto")
        self.assertIs(retry["input"], request["input"])

    async def test_generic_response_wrapper_retries_context_error_with_native_truncation(self) -> None:
        hooks, _proxy_server = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        calls = []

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

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            exc = RuntimeError(
                "context_length_exceeded: your input exceeds the context window"
            )
            exc.status_code = 400
            raise exc

        first_output = [
            {"type": "input_text", "text": "alpha-" + ("a" * 125000)},
            {"type": "input_text", "text": "-omega"},
        ]
        second_output = [
            {"type": "input_text", "text": "start-" + ("b" * 125000)},
            {"type": "input_text", "text": "-finish"},
        ]
        original_input = [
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
        ]

        async def succeeds_with_truncation(**kwargs):
            calls.append(kwargs.copy())
            if len(calls) == 1:
                exc = RuntimeError(
                    "context_length_exceeded: your input exceeds the context window"
                )
                exc.status_code = 400
                raise exc
            return {"ok": True}

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            succeeds_with_truncation,
            call_type="aresponses",
            input=original_input,
            stream=True,
            client_metadata={
                "thread_id": "thread-context-retry",
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            model_info={"id": "same-deployment"},
        )

        self.assertEqual(response, {"ok": True})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["input"], original_input)
        self.assertNotIn("truncation", calls[0])
        self.assertEqual(calls[1]["truncation"], "auto")
        self.assertEqual(calls[1]["model_info"], {"id": "same-deployment"})
        self.assertTrue(
            calls[1]["litellm_metadata"][
                hooks._RESPONSES_CONTEXT_TRUNCATION_FALLBACK_METADATA_KEY
            ]
        )
        self.assertEqual(original_input[2]["output"], first_output)
        # With no measured size there is nothing to scale from, so this retry
        # carries the payload unchanged and leans on ``truncation=auto`` alone.
        self.assertIs(calls[1]["input"], original_input)

    async def test_a_measured_refusal_shortens_the_payload_the_relay_refuses(self) -> None:
        """A relay may hold the model to a window its route never declared.

        Codex's turn then dies with "ran out of room" for a request the router
        was happy to send.  ``truncation=auto`` alone did not help: the real
        log shows the flag going out and the same oversized prompt coming back
        refused.  When the pre-call pass measured the request, the retry has to
        carry a shorter payload, and the ladder has to keep descending while
        the relay keeps refusing.
        """

        hooks, _proxy_server = load_hook_module()
        context_window = hooks._context_window_module
        router_module = types.ModuleType("litellm.router")
        sizes = []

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
                "type": "function_call",
                "call_id": "call_big",
                "name": "shell",
                "arguments": "{}",
            },
            {
                "type": "function_call_output",
                "call_id": "call_big",
                "output": "x" * 900000,
            },
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Continue."}],
            },
        ]

        async def always_refused(**kwargs):
            sizes.append(len(str(kwargs.get("input"))))
            exc = RuntimeError(
                "workbuddy upstream failed: prompt is too long (upstream code 11115)"
            )
            exc.status_code = 400
            raise exc

        context_window._MEASURED_INPUT_TOKENS.set(900000)
        try:
            await Router()._ageneric_api_call_with_fallbacks_helper(
                "deepseek-v4.1-flash",
                always_refused,
                call_type="aresponses",
                input=original_input,
                stream=True,
                client_metadata={"thread_id": "thread-relay-ceiling"},
            )
        except Exception:
            # The ladder is exhausted and the relay's own refusal is what the
            # caller gets; the sizes it saw are the point of this test.
            pass

        # Two rungs of the ladder, each shorter than the last.
        self.assertGreaterEqual(len(sizes), 2)
        self.assertLess(sizes[1], sizes[0])
        if len(sizes) > 2:
            self.assertLess(sizes[2], sizes[1])
        # The refusal that ends the turn is still the relay's own.
        self.assertEqual(original_input[1]["output"][:1], "x")

    async def test_generic_response_wrapper_does_not_override_explicit_truncation(self) -> None:
        hooks, _proxy_server = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        calls = []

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

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            exc = RuntimeError(
                "context_length_exceeded: your input exceeds the context window"
            )
            exc.status_code = 400
            raise exc

        large_output = "x" * 250000
        with self.assertRaises(RuntimeError):
            await hooks._wrap_generic_function_for_deployment_failover(
                original_generic_function,
                outer_request_kwargs={"truncation": "disabled"},
            )(
                input=[
                    {"type": "message", "role": "user", "content": "Continue."},
                    {
                        "type": "function_call_output",
                        "call_id": "call_large",
                        "output": large_output,
                    },
                ],
                stream=True,
                truncation="disabled",
                client_metadata={
                    "thread_id": "thread-context-retry",
                    "x-codex-turn-metadata": '{"request_kind":"turn"}',
                },
            )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["input"][1]["output"], large_output)

    async def test_chat_bridge_preemptive_refusal_is_retried_shorter(self) -> None:
        """The bridge is the deployment's first call, so nothing retries it.

        Real turn: a Chat-only relay answered the preemptive bridge with
        "prompt is too long (upstream code 11115)" and the turn ended as
        "Codex ran out of room" -- no truncation fallback, no second attempt,
        because that repair lives on the native-Responses path below it.
        """

        hooks, _proxy_server = load_hook_module()
        context_window = hooks._context_window_module
        sizes = []

        async def original_generic_function(**kwargs):
            sizes.append(len(str(kwargs.get("input"))))
            if len(sizes) == 1:
                exc = RuntimeError(
                    "workbuddy upstream failed: prompt is too long (upstream code 11115)"
                )
                exc.status_code = 400
                raise exc
            return {"ok": True}

        wrapped = hooks._wrap_generic_function_for_deployment_failover(
            original_generic_function
        )
        context_window._MEASURED_INPUT_TOKENS.set(900000)
        response = await wrapped(
            call_type="aresponses",
            model="deepseek-v4.1-flash",
            input=[
                {
                    "type": "function_call",
                    "call_id": "call_big",
                    "name": "shell",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_big",
                    "output": "x" * 900000,
                },
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Continue."}],
                },
            ],
            stream=True,
            model_info={
                "provider": "workbuddy",
                "upstream_url_surface": "openai/chat",
            },
            _young_router_upstream_url_surface="openai/chat",
            client_metadata={"thread_id": "thread-relay-ceiling"},
        )

        self.assertEqual(response, {"ok": True})
        self.assertEqual(len(sizes), 2)
        self.assertLess(sizes[1], sizes[0])

    async def test_a_tool_adapter_refusal_is_retried_shorter(self) -> None:
        """The adapter is the deployment's first call, so nothing retries it.

        Live 2026-11-20 05:46Z: a 387-item Codex replay was refused by the relay
        at 1,048,636 tokens > 1,048,576 -- 60 tokens over.  The preemptive tool
        adapter had rewritten the Codex namespace tools, so the 400 surfaced
        inside ``_execute_responses_tool_adapter_call`` and the turn ended as
        "Codex ran out of room": the truncation fallback below it only wraps
        the plain dispatch, which this branch had already returned from.
        """

        hooks, _proxy_server = load_hook_module()
        context_window = hooks._context_window_module
        sizes = []

        async def original_generic_function(**kwargs):
            sizes.append(len(str(kwargs.get("input"))))
            if len(sizes) == 1:
                exc = RuntimeError(
                    "litellm.BadRequestError: OpenAIException - "
                    '{"error":{"message":"prompt is too long: '
                    '1048636 tokens > 1048576 maximum"}}'
                )
                exc.status_code = 400
                raise exc
            return {"ok": True}

        wrapped = hooks._wrap_generic_function_for_deployment_failover(
            original_generic_function
        )
        context_window._MEASURED_INPUT_TOKENS.set(1048636)
        response = await wrapped(
            call_type="aresponses",
            model="deepseek-v4.1-flash",
            input=[
                {
                    "type": "function_call",
                    "call_id": "call_big",
                    "name": "shell",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_big",
                    "output": "x" * 900000,
                },
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Continue."}],
                },
            ],
            tools=[
                {"type": "custom", "name": "apply_patch", "description": "Edit files."},
                {"type": "tool_search"},
            ],
            stream=True,
            model_info={
                "id": "third-party-responses",
                "provider": "youyangai",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": True,
                "supported_upstream_url_surfaces": ["openai/responses", "openai/chat"],
            },
            client_metadata={"thread_id": "thread-tool-adapter-ceiling"},
        )

        self.assertEqual(response, {"ok": True})
        self.assertEqual(len(sizes), 2)
        self.assertLess(sizes[1], sizes[0])

    async def test_generic_response_wrapper_does_not_context_retry_compaction_request(self) -> None:
        hooks, _proxy_server = load_hook_module()
        calls = []

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            exc = RuntimeError(
                "context_length_exceeded: your input exceeds the context window"
            )
            exc.status_code = 400
            raise exc

        wrapped = hooks._wrap_generic_function_for_deployment_failover(
            original_generic_function
        )
        with self.assertRaises(RuntimeError):
            await wrapped(
                call_type="aresponses",
                model="default-chat",
                input=[
                    {"type": "message", "role": "user", "content": "history"},
                    {"type": "compaction_trigger", "id": "compact-now"},
                ],
                stream=True,
                client_metadata={
                    "x-codex-turn-metadata": '{"request_kind":"compaction"}'
                },
            )

        self.assertEqual(len(calls), 1)
        self.assertNotIn("truncation", calls[0])

    async def test_stream_context_terminal_retries_before_failed_events_are_delivered(self) -> None:
        hooks, _proxy_server = load_hook_module()
        calls = []

        async def first_stream():
            yield {
                "type": "response.created",
                "response": {"id": "resp-too-large", "status": "in_progress"},
            }
            yield {
                "type": "response.failed",
                "response": {
                    "id": "resp-too-large",
                    "status": "failed",
                    "error": {
                        "code": "context_length_exceeded",
                        "type": "invalid_request_error",
                        "message": "Your input exceeds the context window of this model.",
                    },
                },
            }

        async def retry_stream():
            yield {
                "type": "response.created",
                "response": {"id": "resp-truncated", "status": "in_progress"},
            }
            yield {"type": "response.output_text.delta", "delta": "continued"}
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp-truncated",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": "continued"}
                            ],
                        }
                    ],
                },
            }

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            return first_stream() if len(calls) == 1 else retry_stream()

        wrapped = hooks._wrap_generic_function_for_deployment_failover(
            original_generic_function
        )
        response = await wrapped(
            call_type="aresponses",
            model="configured-upstream-model",
            input=[{"type": "message", "role": "user", "content": "continue"}],
            stream=True,
            client_metadata={
                "thread_id": "thread-stream-context",
                "x-codex-turn-metadata": '{"request_kind":"turn"}',
            },
            model_info={"id": "same-deployment", "order": 2},
        )
        chunks = [chunk async for chunk in response]

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["truncation"], "auto")
        self.assertEqual(calls[1]["model"], "configured-upstream-model")
        self.assertEqual(
            calls[1]["model_info"],
            {"id": "same-deployment", "order": 2},
        )
        serialized = json.dumps(chunks)
        self.assertNotIn("resp-too-large", serialized)
        self.assertNotIn("response.failed", serialized)
        self.assertIn("resp-truncated", serialized)
        self.assertIn("continued", serialized)
        self.assertEqual(response.completed_response["id"], "resp-truncated")
        self.assertEqual(response.completed_response["status"], "completed")

    async def test_stream_context_fallback_exception_does_not_loop(self) -> None:
        hooks, _proxy_server = load_hook_module()
        calls = []

        async def context_exception_stream():
            raise RuntimeError(
                "context_length_exceeded: input exceeds the context window"
            )
            yield  # pragma: no cover

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            return context_exception_stream()

        wrapped = hooks._wrap_generic_function_for_deployment_failover(
            original_generic_function
        )
        response = await wrapped(
            call_type="aresponses",
            model="configured-upstream-model",
            input=[{"type": "message", "role": "user", "content": "continue"}],
            stream=True,
            client_metadata={
                "x-codex-turn-metadata": '{"request_kind":"turn"}'
            },
            model_info={"id": "same-deployment"},
        )

        with self.assertRaisesRegex(RuntimeError, "context_length_exceeded"):
            async for _chunk in response:
                pass

        self.assertEqual(len(calls), 2)
        self.assertNotIn("truncation", calls[0])
        self.assertEqual(calls[1]["truncation"], "auto")

    async def test_second_context_terminal_never_becomes_deployment_failover(self) -> None:
        hooks, proxy_server = load_hook_module()
        calls = []

        def context_failed_stream(response_id):
            async def stream():
                yield {
                    "type": "response.created",
                    "response": {"id": response_id, "status": "in_progress"},
                }
                yield {
                    "type": "response.failed",
                    "response": {
                        "id": response_id,
                        "status": "failed",
                        "error": {
                            "type": "invalid_request_error",
                            "code": "context_length_exceeded",
                            "message": "Input exceeds the context window.",
                        },
                    },
                }

            return stream()

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            return context_failed_stream(f"resp-{len(calls)}")

        class FakeRouter:
            async def aresponses(self, **_payload):
                raise AssertionError("context fallback must not re-enter Router")

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "call_type": "aresponses",
            "model": "configured-upstream-model",
            "input": [
                {"type": "message", "role": "user", "content": "continue"}
            ],
            "stream": True,
            "client_metadata": {
                "x-codex-turn-metadata": '{"request_kind":"turn"}'
            },
            "model_info": {
                "id": "same-deployment",
                "route_key": "provider / configured-upstream-model / key=primary",
            },
        }
        wrapped = hooks._wrap_generic_function_for_deployment_failover(
            original_generic_function
        )
        response = await wrapped(**request_data)

        with self.assertRaises(RuntimeError) as raised:
            async for _chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=response,
                request_data=request_data,
            ):
                pass

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["truncation"], "auto")
        self.assertTrue(hooks._is_context_size_error(raised.exception))
        self.assertFalse(hasattr(raised.exception, "failed_deployment_id"))
        self.assertNotIn("_excluded_deployment_ids", request_data)

    async def test_stream_context_error_after_visible_output_is_not_replayed(self) -> None:
        hooks, _proxy_server = load_hook_module()
        calls = []

        async def visible_then_context_error():
            yield {
                "type": "response.created",
                "response": {"id": "resp-visible", "status": "in_progress"},
            }
            yield {"type": "response.output_text.delta", "delta": "visible"}
            raise RuntimeError(
                "context_length_exceeded: input exceeds the context window"
            )

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            return visible_then_context_error()

        wrapped = hooks._wrap_generic_function_for_deployment_failover(
            original_generic_function
        )
        response = await wrapped(
            call_type="aresponses",
            model="configured-upstream-model",
            input=[{"type": "message", "role": "user", "content": "continue"}],
            stream=True,
            client_metadata={
                "x-codex-turn-metadata": '{"request_kind":"turn"}'
            },
            model_info={"id": "same-deployment"},
        )

        chunks = []
        with self.assertRaisesRegex(RuntimeError, "context_length_exceeded"):
            async for chunk in response:
                chunks.append(chunk)

        self.assertEqual(len(calls), 1)
        self.assertEqual(
            chunks[-1],
            {"type": "response.output_text.delta", "delta": "visible"},
        )
    async def test_pre_call_deployment_hook_preserves_upstream_metadata_when_opted_in(self) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        original = {
            "metadata": {"trace_id": "client-trace"},
            "litellm_metadata": {"model_group": "default-chat"},
            "model_info": {"forward_metadata_to_upstream": True},
        }

        modified = await hook.async_pre_call_deployment_hook(original, call_type=None)

        self.assertIsNotNone(modified)
        assert modified is not None
        self.assertEqual(modified["metadata"], {"trace_id": "client-trace"})
        self.assertEqual(modified["litellm_metadata"]["trace_id"], "client-trace")
        self.assertEqual(modified["litellm_metadata"]["model_group"], "default-chat")

    async def test_generic_response_wrapper_marks_plain_upstream_403_for_failover(self) -> None:
        hooks, _ = load_hook_module()

        class UpstreamForbidden(Exception):
            status_code = 403

        error = UpstreamForbidden("plain forbidden")

        async def original_generic_function(**kwargs):
            raise error

        request_kwargs = {"original_generic_function": original_generic_function}
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)
        wrapped = request_kwargs["original_generic_function"]
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)

        self.assertIs(request_kwargs["original_generic_function"], wrapped)
        with self.assertRaises(UpstreamForbidden) as raised:
            await wrapped(model="default-chat", model_info={"id": "failed-deployment"})

        self.assertIs(raised.exception, error)
        self.assertEqual(error.failed_deployment_id, "failed-deployment")
        self.assertEqual(error.num_retries, 0)

    async def test_generic_response_wrapper_times_out_before_stream_object(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._REQUEST_TIMEOUT_SECONDS_ENV, "60")
        self.set_env(hooks._STREAM_START_TIMEOUT_SECONDS_ENV, "0.01")

        async def original_generic_function(**kwargs):
            await asyncio.sleep(60)

        request_kwargs = {"original_generic_function": original_generic_function}
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)

        with self.assertRaises(TimeoutError) as context:
            await request_kwargs["original_generic_function"](
                model="balanced-chat",
                input=[{"role": "user", "content": "hi"}],
                stream=True,
                model_info={"id": "slow-before-stream"},
            )

        exc = context.exception
        self.assertEqual(getattr(exc, "status_code", None), 504)
        self.assertEqual(getattr(exc, "body", {}).get("reason"), "stream_start_timeout")
        self.assertEqual(getattr(exc, "failed_deployment_id", None), "slow-before-stream")
        self.assertNotIn("_excluded_deployment_ids", request_kwargs)

    def test_responses_tool_adapter_uses_first_event_timeout(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._REQUEST_TIMEOUT_SECONDS_ENV, "123")
        self.set_env(hooks._STREAM_START_TIMEOUT_SECONDS_ENV, "45")
        request_kwargs = {
            "call_type": "aresponses",
            "model": "balanced-chat",
            "input": "hi",
            "stream": True,
            "tools": [
                {"type": "custom", "name": "apply_patch", "description": "Edit files."},
                {"type": "tool_search"},
            ],
            "model_info": {
                "id": "third-party-responses",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": True,
                "supported_upstream_url_surfaces": ["openai/responses", "openai/chat"],
            },
        }

        bridge_kwargs = hooks._responses_tool_adapter_preemptive_kwargs(
            request_kwargs
        )

        self.assertIsNotNone(bridge_kwargs)
        assert bridge_kwargs is not None
        self.assertEqual(
            hooks._stream_start_timeout_seconds_for_request(bridge_kwargs),
            45.0,
        )
        self.assertEqual(hooks._request_timeout_seconds(), 123.0)

    def test_responses_tool_adapter_stream_start_timeout_does_not_get_chat_retry(self) -> None:
        hooks, _ = load_hook_module()
        request_kwargs = {
            "call_type": "aresponses",
            "model": "balanced-chat",
            "input": "hi",
            "stream": True,
            "tools": [
                {"type": "custom", "name": "apply_patch", "description": "Edit files."},
                {"type": "tool_search"},
            ],
            "model_info": {
                "id": "third-party-responses",
                "provider": "third-party",
                "upstream_url_surface": "openai/responses",
                "supports_responses_client_tools": False,
                "supports_responses_function_tools": True,
                "supported_upstream_url_surfaces": ["openai/responses", "openai/chat"],
            },
        }
        bridge_kwargs = hooks._responses_tool_adapter_preemptive_kwargs(
            request_kwargs
        )
        self.assertIsNotNone(bridge_kwargs)
        assert bridge_kwargs is not None
        exc = TimeoutError("stream did not start")
        exc.status_code = 504
        exc.body = {"reason": "stream_start_timeout"}

        self.assertIsNone(hooks._responses_chat_bridge_retry_kwargs(exc, request_kwargs, None))
        self.assertIsNone(hooks._responses_chat_bridge_retry_kwargs(exc, bridge_kwargs, None))

    async def test_generic_wrapper_does_not_chat_bridge_after_responses_tool_adapter_start_timeout(self) -> None:
        hooks, _ = load_hook_module()
        calls = []
        exc = TimeoutError("stream did not start")
        exc.status_code = 504
        exc.body = {"reason": "stream_start_timeout"}

        async def original_generic_function(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise exc
            return {"ok": True}

        request_kwargs = {"original_generic_function": original_generic_function}
        hooks._with_generic_deployment_failover_wrapper(request_kwargs)

        with self.assertRaises(TimeoutError):
            await request_kwargs["original_generic_function"](
                call_type="aresponses",
                model="balanced-chat",
                input="hi",
                stream=True,
                tools=[
                    {"type": "custom", "name": "apply_patch", "description": "Edit files."},
                    {"type": "tool_search"},
                ],
                model_info={
                    "id": "third-party-responses",
                    "provider": "third-party",
                    "upstream_url_surface": "openai/responses",
                    "supports_responses_client_tools": False,
                    "supports_responses_function_tools": True,
                    "supported_upstream_url_surfaces": ["openai/responses", "openai/chat"],
                },
            )

        self.assertEqual(len(calls), 1)
        self.assertNotIn("use_chat_completions_api", calls[0])
        self.assertTrue(
            calls[0]["litellm_metadata"][
                hooks._RESPONSES_TOOL_ADAPTER_METADATA_KEY
            ]
        )

    def test_streaming_and_chat_bridge_fallback_payloads_preserve_xhigh(self) -> None:
        hooks, _ = load_hook_module()

        request_data = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": [{"role": "user", "content": "hi"}],
            "stream": True,
            "reasoning": {"effort": "xhigh"},
        }
        streaming_payload = hooks._build_streaming_error_fallback_payload(
            request_data,
            method_name="aresponses",
        )
        self.assertIsNotNone(streaming_payload)
        assert streaming_payload is not None
        self.assertEqual(streaming_payload["reasoning"]["effort"], "xhigh")

        class ResponsesNotFound(Exception):
            status_code = 404

        bridge_payload = hooks._responses_chat_bridge_retry_kwargs(
            ResponsesNotFound("OpenAIException - not found"),
            request_data,
            None,
        )
        self.assertIsNotNone(bridge_payload)
        assert bridge_payload is not None
        self.assertEqual(bridge_payload["reasoning"]["effort"], "xhigh")

    async def test_generic_streaming_fallback_times_out_silent_route_and_reaches_next_order(self) -> None:
        hooks, _ = load_hook_module()
        self.set_env(hooks._REQUEST_TIMEOUT_SECONDS_ENV, "60")
        self.set_env(hooks._STREAM_START_TIMEOUT_SECONDS_ENV, "0.01")
        router_module = types.ModuleType("litellm.router")
        calls = []

        class Router:
            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                for deployment in (
                    {"id": "cheap", "order": 1},
                    {"id": "plus", "order": 2},
                    {"id": "pro", "order": 3},
                ):
                    excluded = set(kwargs.get("_excluded_deployment_ids") or [])
                    if deployment["id"] in excluded:
                        continue
                    try:
                        response_kwargs = {
                            "stream": True,
                            "input": [{"role": "user", "content": "hi"}],
                            "model_info": {
                                "id": deployment["id"],
                                "order": deployment["order"],
                                "route_key": f"compat_provider / openai/default-chat / key=x-{deployment['id']}",
                            },
                        }
                        return await original_generic_function(
                            **response_kwargs,
                        )
                    except Exception as exc:
                        if hooks._is_priority_deployment_failover_error(exc):
                            await hooks._sleep_before_final_route_retry(
                                model,
                                exc,
                                kwargs,
                                attempt=len(calls),
                                max_retries=5,
                                configured_delay_seconds=0,
                            )
                            continue
                        raise
                raise RuntimeError("no route reached")

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        class ServiceUnavailable(Exception):
            status_code = 503

        async def pro_stream():
            yield {"type": "response.output_text.delta", "delta": "from pro"}
            yield {"type": "response.completed", "response": {"id": "resp-pro"}}

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            deployment_id = kwargs["model_info"]["id"]
            if deployment_id == "cheap":
                raise ServiceUnavailable("service temporarily unavailable")
            if deployment_id == "plus":
                await asyncio.sleep(60)
                return pro_stream()
            return pro_stream()

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
        )
        chunks = [chunk async for chunk in response]

        self.assertEqual(
            [call["model_info"]["id"] for call in calls],
            ["cheap", "plus", "pro"],
        )
        self.assertNotIn("_excluded_deployment_ids", calls[1])
        self.assertNotIn("_excluded_deployment_ids", calls[2])
        self.assertEqual(
            chunks,
            [
                {"type": "response.output_text.delta", "delta": "from pro"},
                {"type": "response.completed", "response": {"id": "resp-pro"}},
            ],
        )

    async def test_generic_responses_stream_final_route_failure_returns_failed_event(self) -> None:
        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0")
        router_module = types.ModuleType("litellm.router")
        calls = []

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

        class ServiceUnavailable(Exception):
            status_code = 503

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            raise ServiceUnavailable("upstream temporarily unavailable")

        class FakeRouter:
            async def aresponses(self, **_payload):
                raise AssertionError("terminal failed stream must not retry through router")

        proxy_server.llm_router = FakeRouter()
        helper_kwargs = {
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "model_info": {
                "id": "failing-route",
                "order": 3,
                "route_key": "compat_provider / openai/default-chat / key=x-pro",
            },
        }

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            **helper_kwargs,
        )
        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=response,
                request_data=helper_kwargs,
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertNotIn("use_chat_completions_api", calls[0])
        self.assertEqual([chunk.get("type") for chunk in chunks], ["response.failed"])
        self.assertEqual(chunks[0]["response"]["status"], "failed")
        # A 5xx route failure the router already classified as retryable names
        # that cause; the unclassified sentence is reserved for a stop nothing
        # here explains, and Pi's retry classifier matches none of it.
        self.assertEqual(
            chunks[0]["response"]["error"]["code"],
            "upstream_stream_interrupted",
        )
        self.assertIn("ended without", chunks[0]["response"]["error"]["message"])
        self.assertNotIn(
            "could not classify the stop",
            chunks[0]["response"]["error"]["message"],
        )
        self.assertEqual(chunks[0]["response"]["model"], "default-chat")

    async def test_generic_responses_stream_final_route_failure_advances_order_before_failed_stream(self) -> None:
        hooks, _proxy_server = load_hook_module()
        router_module = types.ModuleType("litellm.router")
        calls = []

        deployments = [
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

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return deployments

            async def _ageneric_api_call_with_fallbacks_helper(
                self,
                model,
                original_generic_function,
                **kwargs,
            ):
                excluded = set(kwargs.get("_excluded_deployment_ids") or [])
                target_order = kwargs.get("_target_order")
                candidates = [
                    deployment
                    for deployment in deployments
                    if deployment["model_info"]["id"] not in excluded
                ]
                if target_order is not None:
                    candidates = [
                        deployment
                        for deployment in candidates
                        if deployment["litellm_params"]["order"] == target_order
                    ]
                selected = candidates[0]
                call_kwargs = kwargs.copy()
                call_kwargs["model_info"] = selected["model_info"] | {
                    "order": selected["litellm_params"]["order"],
                }
                return await original_generic_function(**call_kwargs)

        router_module.Router = Router
        sys.modules["litellm.router"] = router_module
        hooks._install_generic_deployment_failover_patch()

        async def pro_stream():
            yield {"type": "response.output_text.delta", "delta": "from pro"}
            yield {"type": "response.completed", "response": {"id": "resp-pro"}}

        async def original_generic_function(**kwargs):
            calls.append(kwargs.copy())
            if kwargs["model_info"]["id"] == "cheap":
                exc = TimeoutError("stream start timeout")
                exc.status_code = 504
                exc.body = {"reason": "stream_start_timeout"}
                raise exc
            return pro_stream()

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            input=[{"role": "user", "content": "continue"}],
            stream=True,
        )
        chunks = [chunk async for chunk in response]

        self.assertEqual([call["model_info"]["id"] for call in calls], ["cheap", "pro"])
        self.assertEqual(calls[1]["_target_order"], 3)
        self.assertEqual(calls[1]["_excluded_deployment_ids"], ["cheap"])
        self.assertEqual(
            chunks,
            [
                {"type": "response.output_text.delta", "delta": "from pro"},
                {"type": "response.completed", "response": {"id": "resp-pro"}},
            ],
        )

    async def test_generic_responses_stream_final_route_failure_enters_route_recovery_poll_after_stream_fallback_marker(self) -> None:
        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.004")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        self.set_env(hooks._REQUEST_TIMEOUT_SECONDS_ENV, "0.01")
        router_module = types.ModuleType("litellm.router")
        original_calls = []
        recovery_calls = []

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

        class ServiceUnavailable(Exception):
            status_code = 503

        async def original_generic_function(**kwargs):
            original_calls.append(kwargs.copy())
            raise ServiceUnavailable("upstream temporarily unavailable")

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return []

            async def aresponses(self, **payload):
                recovery_calls.append(payload)
                raise ServiceUnavailable("No deployments available for selected model")

        proxy_server.llm_router = FakeRouter()
        helper_kwargs = {
            "input": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "litellm_metadata": {
                hooks._STREAM_ERROR_FALLBACK_METADATA_KEY: True,
            },
            "model_info": {
                "id": "failing-route",
                "order": 3,
                "route_key": "compat_provider / openai/default-chat / key=x-pro",
            },
        }

        response = await Router()._ageneric_api_call_with_fallbacks_helper(
            "default-chat",
            original_generic_function,
            **helper_kwargs,
        )
        self.assertTrue(hooks._is_route_recovery_stream_response(response))

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=response,
                request_data=helper_kwargs,
            )
        ]

        self.assertEqual(len(original_calls), 1)
        self.assertGreaterEqual(len(recovery_calls), 1)
        self.assertTrue(
            all(
                call["litellm_metadata"][hooks._STREAM_ERROR_FALLBACK_METADATA_KEY]
                for call in recovery_calls
            )
        )
        self.assertFalse(any(isinstance(chunk, str) for chunk in chunks))
        assert_upstream_route_failed_terminal(self, chunks)

    async def test_responses_stream_web_search_tool_without_evidence_preserves_context_in_route_recovery(self) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0.004")
        self.set_env(hooks._RECOVERY_INTERVAL_SECONDS_ENV, "0.001")
        streaming_module = importlib.import_module("young_router.proxy.streaming")
        original_route_recovery_poll = streaming_module._stream_route_recovery_poll
        recovery_requests = []

        class ServiceUnavailable(Exception):
            status_code = 503

        async def fake_route_recovery_poll(request_data, exception):
            recovery_requests.append(copy.deepcopy(request_data))
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_recovered_context",
                    "object": "response",
                    "status": "completed",
                    "output_text": "Recovered with original context.",
                    "output": [
                        {
                            "id": "msg_recovered_context",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Recovered with original context.",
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
        request_input = [
            {"role": "user", "content": "先调查 externalwebsearch 的失败。"},
            {"role": "assistant", "content": "已经定位到 streaming fallback。"},
            {"role": "user", "content": "继续"},
        ]
        request_data = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": request_input,
            "stream": True,
            "tools": [{"type": "web_search"}],
        }
        exception = ServiceUnavailable("upstream temporarily unavailable")
        response = hooks._route_recovery_stream_response(request_data, exception)

        chunks = [
            jsonable_stream_chunk(chunk)
            async for chunk in hook.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=response,
                request_data=request_data,
            )
        ]

        self.assertEqual(len(recovery_requests), 1)
        self.assertEqual(recovery_requests[0]["input"], request_input)
        self.assertIsInstance(recovery_requests[0]["input"], list)
        self.assertNotIn("Original user request", json.dumps(recovery_requests[0]))
        self.assertNotIn("Retrieved evidence:", json.dumps(recovery_requests[0]))
        self.assertNotIn("external_web_search_synthesis", recovery_requests[0].get("litellm_metadata", {}))
        self.assertEqual(chunks[-1]["type"], "response.completed")


class HookNativeStreamTerminalErrorTests(HookTestCase):
    """The Chat/Anthropic terminal error must name the cause it stands for.

    Every exhausted route used to reach a native event-stream client as one
    hardcoded ``upstream_route_failure`` line, so an idle timeout, a relay
    channel outage, and a worker replacement all arrived as the same
    unexplained stop at whatever text had already streamed.
    """

    def _chat_request(self) -> dict:
        return {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
        }

    def _timeout_exception(self, reason: str, **body: object) -> Exception:
        exception = RuntimeError(f"probe {reason}")
        exception.status_code = 504  # type: ignore[attr-defined]
        exception.body = {"reason": reason, **body}  # type: ignore[attr-defined]
        return exception

    async def test_idle_timeout_is_named_instead_of_a_generic_route_failure(self) -> None:
        hooks, _proxy_server = load_hook_module()
        exception = self._timeout_exception(
            "stream_idle_timeout",
            idle_seconds=120.0,
            saw_chunk=True,
        )

        chunk = hooks._synthesized_native_stream_error_chunk(
            self._chat_request(),
            exception,
        )

        self.assertEqual(chunk["error"]["code"], "upstream_stream_idle_timeout")
        self.assertNotEqual(chunk["error"]["code"], "upstream_route_failure")
        self.assertIn("stopped sending", chunk["error"]["message"])

    async def test_start_timeout_keeps_its_own_code(self) -> None:
        # The router's timeout predicate answers for both reasons, so the
        # narrower start timeout has to be read before the idle one.
        hooks, _proxy_server = load_hook_module()
        exception = self._timeout_exception(
            "stream_start_timeout",
            start_seconds=120.0,
            saw_chunk=False,
            buffered_chunks=0,
        )

        chunk = hooks._synthesized_native_stream_error_chunk(
            self._chat_request(),
            exception,
        )

        self.assertEqual(chunk["error"]["code"], "upstream_stream_start_timeout")
        self.assertIn("no response in time", chunk["error"]["message"])

    async def test_truncated_native_stream_is_named_as_incomplete(self) -> None:
        hooks, _proxy_server = load_hook_module()
        exception = RuntimeError(
            "Chat Completions stream ended before a terminal finish_reason"
        )
        exception.status_code = 503  # type: ignore[attr-defined]
        exception.stream_incomplete = True  # type: ignore[attr-defined]
        exception.body = {  # type: ignore[attr-defined]
            "reason": "chat_completions_stream_incomplete",
            "buffered_chunks": 3,
        }

        chunk = hooks._synthesized_native_stream_error_chunk(
            self._chat_request(),
            exception,
        )

        self.assertEqual(chunk["error"]["code"], "upstream_stream_incomplete")
        self.assertIn("before it reported the response as finished", chunk["error"]["message"])

    async def test_anthropic_terminal_error_keeps_its_wire_shape(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "model": "default-claude",
            "messages": [{"role": "user", "content": "Continue."}],
            "stream": True,
            "proxy_server_request": {"url": "http://127.0.0.1:12390/v1/messages"},
        }
        exception = self._timeout_exception(
            "stream_idle_timeout",
            idle_seconds=120.0,
            saw_chunk=True,
        )

        payload = hooks._synthesized_native_stream_error_chunk(
            request_data,
            exception,
        )
        decoded = payload.decode("utf-8")

        self.assertTrue(decoded.startswith("event: error\ndata: "))
        event = json.loads(decoded.split("data: ", 1)[1])
        self.assertEqual(event["type"], "error")
        self.assertEqual(event["error"]["type"], "api_error")
        self.assertIn("stopped sending", event["error"]["message"])


class HookOutputStreamContinuationTests(HookTestCase):
    """A route that hits its own output ceiling must not end the answer.

    ``finish_reason: "length"`` is the route saying "the answer is not
    finished".  It is not a failure, so no recovery path ran and a
    full-document translation stopped mid-sentence while the client reported a
    successful turn.
    """

    def _chat_request(self) -> dict:
        return {
            "model": "default-chat",
            "messages": [{"role": "user", "content": "翻译这篇文献。"}],
            "stream": True,
            "proxy_server_request": {"path": "/v1/chat/completions"},
        }

    async def test_file_turn_empty_stop_retries_original_and_checks_peer(self) -> None:
        load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        request = self._chat_request()
        parts = [{"type": "file", "file": {"file_id": "document"}},
                 {"type": "text", "text": "Summarize"}]
        request["messages"][0]["content"] = parts
        stop = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        answer = {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}

        async def upstream(frame):
            yield frame

        async def retry(data, exc):
            self.assertTrue(exc.empty_completion)
            self.assertEqual(data["messages"], [{"role": "user", "content": parts}])
            async for chunk in streaming._yield_native_stream_after_terminal(upstream(answer), data):
                yield chunk

        with mock.patch.object(streaming, "_yield_streaming_error_fallback_or_raise", retry):
            delivered = [chunk async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(stop), request
            )]
        self.assertEqual(delivered, [answer])
        with self.assertRaisesRegex(RuntimeError, "without an answer"):
            async for chunk in streaming._yield_native_stream_after_terminal(upstream(stop), request):
                self.fail("empty fallback should not reach the client")

    async def test_length_finish_reason_is_recognized(self) -> None:
        hooks, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]

        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
        }
        self.assertEqual(
            continuation_module._native_stream_output_limit_reason(ceiling),
            "length",
        )

        stopped = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        self.assertIsNone(
            continuation_module._native_stream_output_limit_reason(stopped)
        )

    async def test_a_request_that_requires_a_tool_is_never_extended(self) -> None:
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        request_data = self._chat_request()
        request_data["tools"] = [{"type": "function", "function": {"name": "probe"}}]
        request_data["tool_choice"] = "required"

        self.assertFalse(
            continuation_module._request_is_continuable_native_stream(request_data)
        )

    async def test_a_plain_multiturn_conversation_is_continuable(self) -> None:
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        request_data = self._chat_request()
        request_data["messages"] = [
            {"role": "system", "content": "Keep the original language."},
            {"role": "user", "content": "First question."},
            {"role": "assistant", "content": "First answer."},
            {"role": "user", "content": "Continue from that answer."},
        ]

        self.assertTrue(
            continuation_module._request_is_continuable_native_stream(request_data)
        )
        payload = continuation_module._continuation_request_payload(
            request_data,
            "The current answer so far.",
        )
        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(
            payload["messages"][:4],
            request_data["messages"],
        )
        self.assertEqual(
            [message["role"] for message in payload["messages"]],
            ["system", "user", "assistant", "user", "assistant", "user"],
        )

    async def test_an_unsupported_attachment_is_never_extended(self) -> None:
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        request_data = self._chat_request()
        request_data["messages"][0]["content"] = [
            {"type": "text", "text": "Transcribe this clip."},
            {"type": "input_audio", "input_audio": {"data": "sample", "format": "wav"}},
        ]

        self.assertFalse(
            continuation_module._request_is_continuable_native_stream(request_data)
        )

    async def test_a_client_supplied_ceiling_does_not_block_continuation(self) -> None:
        """A ``max_tokens`` in the body is not proof the user chose one.

        Cherry Studio sends the assistant's ``maxTokens`` (4096 by default) on
        every request even when the per-assistant limit is switched off, so
        refusing to continue any request that carries one disabled the repair
        for exactly the client whose translations were being cut off at 4096.
        """
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        request_data = self._chat_request()
        request_data["max_tokens"] = 4096

        self.assertTrue(
            continuation_module._request_is_continuable_native_stream(request_data)
        )

    async def test_the_continuation_drops_the_clients_ceiling(self) -> None:
        # Keeping the client's ceiling would stop the continuation at the same
        # place and never make progress.
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        request_data = self._chat_request()
        request_data["max_tokens"] = 4096
        request_data["max_completion_tokens"] = 4096

        payload = continuation_module._continuation_request_payload(
            request_data,
            "已经译好的内容。",
        )

        self.assertIsNotNone(payload)
        self.assertNotIn("max_tokens", payload)
        self.assertNotIn("max_completion_tokens", payload)

    async def test_continuation_off_leaves_a_client_answered_to_its_own_ceiling(self) -> None:
        """A budget the client stated, and was answered to, is not overrun.

        The switch is off by default and it is what decides this case: the
        answer stopped exactly where the request asked it to, so continuing
        would spend an upstream call to overrun a ceiling somebody chose.
        """
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        request_data = self._chat_request()
        request_data["max_tokens"] = 4096
        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 4096},
        }

        self.assertFalse(
            continuation_module._continuation_is_decided_by_the_engine(
                request_data,
                ceiling,
            )
        )

    async def test_a_route_ceiling_below_the_clients_budget_is_continued(self) -> None:
        """The live 2026-11-05 case: the route's own ceiling cut the answer.

        A relay serving `gemini-3.8-flash` answered a 400-row document table with
        `finish_reason: length` and `completion_tokens: 8188` while the request
        stated `max_tokens: 32000`, so the ceiling was the route's own and the
        turn arrived as a `success` with 24 rows of 400. There is nothing in the
        client to change, so the numbers alone decide it, with the switch off.
        """
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        request_data = self._chat_request()
        request_data["max_tokens"] = 32000
        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 8188},
        }

        self.assertFalse(
            continuation_module._routing_module._env_bool(
                continuation_module._STREAM_CONTINUATION_ENV,
                False,
            )
        )
        self.assertTrue(
            continuation_module._continuation_is_decided_by_the_engine(
                request_data,
                ceiling,
            )
        )

    async def test_a_request_that_states_no_budget_is_continued(self) -> None:
        """Nothing asked for this ceiling, so the route imposed it."""
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 8188},
        }

        self.assertTrue(
            continuation_module._continuation_is_decided_by_the_engine(
                self._chat_request(),
                ceiling,
            )
        )

    async def test_a_concluded_list_answer_is_not_continued(self) -> None:
        """Measured on Kelivo 2026-11-29: a closed list, then a second bucket.

        The route ended on ``length`` after the thinking had spent the output
        budget, so the ceiling was real -- but the answer was one closed
        ``<ul>`` of 12 points and the continuation round answered with a fresh
        ``<ul>`` of 18 more.  The answer says it is whole; nothing is resumed.
        """
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 8188},
        }
        concluded = "<ul>\n  <li>第一条要点。</li>\n  <li>第二条要点。</li>\n</ul>"

        self.assertTrue(
            continuation_module._answer_concluded_its_structure(concluded)
        )
        self.assertFalse(
            continuation_module._continuation_is_decided_by_the_engine(
                self._chat_request(),
                ceiling,
                delivered_text=concluded,
            )
        )
        # The switch overruns a client's own budget; it does not ask for a
        # second structure beside an answer that already closed one.
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        self.assertFalse(
            continuation_module._continuation_is_decided_by_the_engine(
                self._chat_request(),
                ceiling,
                delivered_text=concluded,
            )
        )

    async def test_a_list_cut_inside_an_item_is_still_continued(self) -> None:
        """The case the repair exists for: the block never closed."""
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 8188},
        }
        cut_open = (
            "<table>\n  <tr><td>第 24 行</td></tr>\n  <tr><td>第 25"
        )

        self.assertFalse(
            continuation_module._answer_concluded_its_structure(cut_open)
        )
        self.assertTrue(
            continuation_module._continuation_is_decided_by_the_engine(
                self._chat_request(),
                ceiling,
                delivered_text=cut_open,
            )
        )

    async def test_a_translation_cut_mid_sentence_is_still_continued(self) -> None:
        # Prose written so far ends a sentence; that is not a closed structure
        # and it is not this answer's shape, so the resume still runs.
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 8188},
        }
        prose = "第一段已经译好的内容。\n\n第二段译到一半"

        self.assertFalse(continuation_module._answer_concluded_its_structure(prose))
        self.assertTrue(
            continuation_module._continuation_is_decided_by_the_engine(
                self._chat_request(),
                ceiling,
                delivered_text=prose,
            )
        )

    async def test_a_document_with_a_closed_section_is_still_continued(self) -> None:
        # A list that closed in the middle of an answer is one section of it,
        # not the whole answer: the rest of the document is still unwritten.
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 8188},
        }
        sectioned = "## 研究背景\n\n前文译好的段落。\n\n<ul>\n  <li>一条要点。</li>\n</ul>"

        self.assertFalse(
            continuation_module._answer_concluded_its_structure(sectioned)
        )
        self.assertTrue(
            continuation_module._continuation_is_decided_by_the_engine(
                self._chat_request(),
                ceiling,
                delivered_text=sectioned,
            )
        )

    async def test_an_unknown_output_count_leaves_the_answer_alone(self) -> None:
        # No number is proof either way, so the client's own budget wins: the
        # answer already ends where somebody asked it to.
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        request_data = self._chat_request()
        request_data["max_tokens"] = 4096
        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
        }

        self.assertFalse(
            continuation_module._continuation_is_decided_by_the_engine(
                request_data,
                ceiling,
            )
        )

    async def test_the_runtime_toggle_extends_a_client_answered_to_its_ceiling(self) -> None:
        """The switch is still what lets an operator overrun a client budget."""
        hooks, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        request_data = self._chat_request()
        request_data["max_tokens"] = 4096
        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 4096},
        }
        self.assertFalse(
            continuation_module._continuation_is_decided_by_the_engine(
                request_data,
                ceiling,
            )
        )

        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        self.assertTrue(
            continuation_module._continuation_is_decided_by_the_engine(
                request_data,
                ceiling,
            )
        )
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "0")

    async def test_the_continuation_refuses_a_turn_it_cannot_run(self) -> None:
        # The shape test still runs first: a tool turn, a Responses stream, and
        # a non-streaming request are never continued, whatever the toggle says.
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        ceiling = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
        }
        tool_turn = self._chat_request()
        tool_turn["tools"] = [{"type": "function", "function": {"name": "probe"}}]
        tool_turn["tool_choice"] = {"type": "function", "function": {"name": "probe"}}

        self.assertFalse(
            continuation_module._continuation_is_decided_by_the_engine(
                tool_turn,
                ceiling,
            )
        )

        responses_turn = self._chat_request()
        responses_turn.pop("messages")
        responses_turn["input"] = [{"role": "user", "content": "hi"}]
        responses_turn["proxy_server_request"] = {"path": "/v1/responses"}

        self.assertFalse(
            continuation_module._continuation_is_decided_by_the_engine(
                responses_turn,
                ceiling,
            )
        )

        non_stream_turn = self._chat_request()
        non_stream_turn["stream"] = False

        self.assertFalse(
            continuation_module._continuation_is_decided_by_the_engine(
                non_stream_turn,
                ceiling,
            )
        )

    async def test_the_continuation_request_carries_the_delivered_tail(self) -> None:
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        request_data = self._chat_request()
        request_data["temperature"] = 0.2
        request_data["original_generic_function"] = lambda **kwargs: None
        request_data["_target_order"] = 1

        request_data["generationConfig"] = {
            "temperature": 0.35,
            "topP": 0.8,
            "maxOutputTokens": 777,
        }

        payload = continuation_module._continuation_request_payload(
            request_data,
            "第一段已经译好的内容",
        )

        self.assertIsNotNone(payload)
        messages = payload["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "user"])
        self.assertEqual(messages[1]["content"], "第一段已经译好的内容")
        self.assertEqual(payload["temperature"], 0.2)
        self.assertEqual(payload["generationConfig"], request_data["generationConfig"])
        self.assertTrue(payload["stream"])
        # The router's own dispatch state must never ride along on the call.
        self.assertNotIn("original_generic_function", payload)
        self.assertNotIn("_target_order", payload)

    async def test_the_request_key_set_excludes_live_router_state(self) -> None:
        # A live request holds the running event loop, which cannot be copied.
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]

        self.assertNotIn("original_generic_function", continuation_module._CONTINUATION_REQUEST_KEYS)
        self.assertNotIn("litellm_metadata", continuation_module._CONTINUATION_REQUEST_KEYS)
        self.assertNotIn("_target_order", continuation_module._CONTINUATION_REQUEST_KEYS)
        self.assertNotIn("_excluded_deployment_ids", continuation_module._CONTINUATION_REQUEST_KEYS)

    async def test_rounds_splice_the_continuation_into_one_answer(self) -> None:
        """The end-to-end shape: a ceiling, then the rest, as one answer.

        Driving the real helper against a stub route pins the whole contract --
        the resumed prompt carries what was already written, the continuation's
        frames are spliced into the answer, and the answer ends once on the
        continuation's own ``stop`` rather than on the withheld ``length``.
        """
        hooks, proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        # Each round adds the next piece and reports a ceiling until the last
        # one, which closes the answer normally.
        rounds = [
            "第二段接着译的内容。",
            "第三段收尾的内容。",
            "",
        ]
        seen_prompts: list[list[dict]] = []

        class StubRouter:
            def __init__(self) -> None:
                self.calls = 0

            async def acompletion(self, **kwargs):
                index = min(self.calls, len(rounds) - 1)
                self.calls += 1
                seen_prompts.append(kwargs.get("messages"))

                async def stream():
                    text = rounds[index]
                    if text:
                        yield {
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": text},
                                    "finish_reason": None,
                                }
                            ]
                        }
                    yield {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {},
                                "finish_reason": (
                                    "length" if index < len(rounds) - 1 else "stop"
                                ),
                            }
                        ]
                    }

                return stream()

        original_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", original_router)

        request_data = self._chat_request()
        chunks = [
            chunk
            async for chunk in continuation_module._stream_native_continuation_rounds(
                request_data,
                "第一段已经译好的内容。",
                stream_idle_timeout_seconds=5.0,
                ceiling_chunk={
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
                },
            )
        ]

        delivered = [
            (chunk.get("choices") or [{}])[0].get("delta", {}).get("content")
            for chunk in chunks
        ]
        # The helper yields only the continuation's own frames, in order: the
        # text each round added, and nothing of the answer the client already
        # read.
        self.assertEqual(
            [text for text in delivered if text],
            ["第二段接着译的内容。", "第三段收尾的内容。"],
        )
        terminal = [
            (chunk.get("choices") or [{}])[0].get("finish_reason")
            for chunk in chunks
            if (chunk.get("choices") or [{}])[0].get("finish_reason")
        ]
        self.assertEqual(terminal, ["stop"])
        # The resumed prompt carries the answer so the model continues it.
        self.assertEqual(
            [m["role"] for m in seen_prompts[0]],
            ["user", "assistant", "user"],
        )
        self.assertIn("第一段已经译好的内容。", seen_prompts[0][1]["content"])

    async def test_the_round_limit_is_configurable(self) -> None:
        # The bound is a setting, not a constant: a long document may need more
        # rounds than a short one, and an operator may want fewer upstream
        # calls. 0 keeps the route's truncated answer as it was.
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]

        self.assertEqual(continuation_module._max_continuation_rounds(), 8)
        self.set_env(continuation_module._MAX_CONTINUATION_ROUNDS_ENV, "3")
        self.assertEqual(continuation_module._max_continuation_rounds(), 3)
        self.set_env(continuation_module._MAX_CONTINUATION_ROUNDS_ENV, "0")
        self.assertEqual(continuation_module._max_continuation_rounds(), 0)
        self.set_env(continuation_module._MAX_CONTINUATION_ROUNDS_ENV, "not-a-number")
        self.assertEqual(continuation_module._max_continuation_rounds(), 8)

    async def test_a_zero_round_limit_delivers_no_continuation(self) -> None:
        hooks, proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._MAX_CONTINUATION_ROUNDS_ENV, "0")

        calls: list[int] = []

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(1)

                async def stream():
                    yield {"choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": None}]}

                return stream()

        original_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", original_router)

        chunks = [
            chunk
            async for chunk in continuation_module._stream_native_continuation_rounds(
                self._chat_request(),
                "已经译好的内容",
                stream_idle_timeout_seconds=5.0,
                ceiling_chunk={
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
                },
            )
        ]

        self.assertEqual(chunks, [])
        self.assertEqual(calls, [])

    async def test_exhausting_the_rounds_reports_an_incomplete_answer(self) -> None:
        _, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        self.set_env(continuation_module._MAX_CONTINUATION_ROUNDS_ENV, "2")

        class StubRouter:
            def __init__(self) -> None:
                self.calls = 0

            async def acompletion(self, **kwargs):
                self.calls += 1

                async def stream():
                    yield {
                        "choices": [
                            {"index": 0, "delta": {"content": "继续写。"}, "finish_reason": None}
                        ]
                    }
                    # Every round stops at the ceiling again.
                    yield {
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
                    }

                return stream()

        original_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", original_router)

        async def upstream():
            yield {
                "choices": [
                    {"index": 0, "delta": {"content": "第一段。"}, "finish_reason": None}
                ]
            }
            yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}

        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [],
                upstream(),
                {
                    "model": "default-chat",
                    "stream": True,
                    "messages": [{"role": "user", "content": "写长一点。"}],
                    "proxy_server_request": {"path": "/v1/chat/completions"},
                },
                stream_started_at=0.0,
            )
        ]

        reasons = [
            choice.get("finish_reason")
            for chunk in delivered
            for choice in (chunk.get("choices") or [])
            if choice.get("finish_reason")
        ]
        self.assertEqual(reasons, [])
        self.assertEqual(proxy_server.llm_router.calls, 2)
        self.assertEqual(delivered[-1]["error"]["code"], "upstream_stream_incomplete")
        self.assertIn("The answer is incomplete.", delivered[-1]["error"]["message"])
        text = "".join(
            (choice.get("delta") or {}).get("content") or ""
            for chunk in delivered
            for choice in (chunk.get("choices") or [])
        )
        self.assertEqual(text, "第一段。继续写。继续写。")

    async def test_reasoning_only_length_is_continued_without_visible_text(self) -> None:
        """Kelivo must not persist a reasoning-only capped answer as success."""
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        calls: list[dict] = []

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)

                async def stream():
                    yield {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "续传正文。"},
                                "finish_reason": None,
                            }
                        ]
                    }
                    yield {
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": "stop"}
                        ]
                    }

                return stream()

        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", None)

        async def upstream():
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning_content": "先思考。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
            }
            yield {
                "choices": [],
                "usage": {"completion_tokens": 8192, "prompt_tokens": 10},
            }

        request = self._chat_request()
        request["stream_options"] = {"include_usage": True}
        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), request
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["messages"], request["messages"])
        self.assertEqual(
            [
                choice.get("finish_reason")
                for chunk in delivered
                for choice in (chunk.get("choices") or [])
                if choice.get("finish_reason")
            ],
            ["stop"],
        )
        self.assertIn(
            "续传正文。",
            "".join(
                (choice.get("delta") or {}).get("content") or ""
                for chunk in delivered
                for choice in (chunk.get("choices") or [])
            ),
        )

    async def test_an_implicit_8192_stop_with_trailing_usage_is_continued(self) -> None:
        """A relay-mapped stop at 8192 is still an unfinished answer."""
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "0")
        calls: list[dict] = []

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)

                async def stream():
                    yield {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "续传到完整答案。"},
                                "finish_reason": None,
                            }
                        ]
                    }
                    yield {
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": "stop"}
                        ]
                    }

                return stream()

        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", None)

        async def upstream():
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "前半段已经到达。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            yield {
                "choices": [],
                "usage": {"completion_tokens": 8192, "prompt_tokens": 100},
            }

        request = self._chat_request()
        request["max_tokens"] = 32000
        request["stream_options"] = {"include_usage": True}
        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), request
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertEqual(
            [
                choice.get("finish_reason")
                for chunk in delivered
                for choice in (chunk.get("choices") or [])
                if choice.get("finish_reason")
            ],
            ["stop"],
        )
        text = "".join(
            (choice.get("delta") or {}).get("content") or ""
            for chunk in delivered
            for choice in (chunk.get("choices") or [])
        )
        self.assertEqual(text, "前半段已经到达。续传到完整答案。")

    async def test_implicit_8192_stop_is_not_a_continuation_for_a_matching_client_budget(self) -> None:
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]

        self.assertTrue(
            continuation_module._native_stream_usage_is_implicit_output_limit(
                {"max_tokens": 32000}, 8192
            )
        )
        self.assertTrue(
            continuation_module._native_stream_usage_is_implicit_output_limit(
                {}, 8192
            )
        )
        self.assertFalse(
            continuation_module._native_stream_usage_is_implicit_output_limit(
                {"max_tokens": 8192}, 8192
            )
        )
        self.assertFalse(
            continuation_module._native_stream_usage_is_implicit_output_limit(
                {"max_tokens": 32000}, 8386
            )
        )

    async def test_reasoning_only_normal_stop_does_not_become_empty_success(self) -> None:
        """A normal stop after private reasoning still needs an answer."""
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")

        calls = []

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)

                async def stream():
                    yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

                return stream()

        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", None)

        async def upstream():
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning_content": "只思考。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), self._chat_request()
            )
        ]

        self.assertEqual([call["messages"] for call in calls], [self._chat_request()["messages"]])
        self.assertFalse(
            any(
                choice.get("finish_reason") == "stop"
                for chunk in delivered
                for choice in (chunk.get("choices") or [])
            )
        )
        errors = [chunk.get("error") for chunk in delivered if chunk.get("error")]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "upstream_stream_incomplete")

    async def test_the_continuation_preserves_the_entire_original_prompt(self) -> None:
        """Every original message and multipart part remains in order."""
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        long_system = "System instruction. " * 300
        long_user = "Source document. " * 1200
        multipart = [
            {"type": "text", "text": "Summarize these figures."},
            {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
            {"type": "text", "text": "Keep their order."},
        ]
        original_messages = [
            {"role": "system", "content": long_system},
            {"role": "user", "content": long_user},
            {"role": "assistant", "content": "Earlier plain answer."},
            {"role": "user", "content": multipart},
        ]
        request_data = {
            "model": "default-chat",
            "stream": True,
            "messages": original_messages,
        }
        delivered = "The complete answer already delivered."

        payload = continuation_module._continuation_request_payload(
            request_data,
            delivered,
        )

        self.assertIsNotNone(payload)
        assert payload is not None
        messages = payload["messages"]
        self.assertEqual(messages[:4], original_messages)
        self.assertIsNot(messages[0], original_messages[0])
        self.assertIsNot(messages[3]["content"], original_messages[3]["content"])
        self.assertEqual(messages[0]["content"], long_system)
        self.assertEqual(messages[1]["content"], long_user)
        self.assertEqual(messages[3]["content"], multipart)
        for blank in ("", "  \n", "\u200b"):
            retry = continuation_module._continuation_request_payload(
                request_data, blank, require_visible_text=True,
            )
            self.assertEqual(retry["messages"], original_messages)
            self.assertIsNot(retry["messages"][3]["content"], multipart)
        self.assertEqual(messages[4], {"role": "assistant", "content": delivered})
        self.assertEqual(
            messages[5],
            {"role": "user", "content": continuation_module._CONTINUATION_INSTRUCTION},
        )

    async def test_historical_tool_or_structured_messages_are_not_continuable(self) -> None:
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        for historical in (
            {"role": "tool", "content": "command output"},
            {
                "role": "assistant",
                "content": "Calling a tool.",
                "tool_calls": [{"id": "call-1", "type": "function"}],
            },
            {
                "role": "assistant",
                "content": [{"type": "audio", "audio": {"id": "a1"}}],
            },
        ):
            with self.subTest(historical=historical):
                request_data = self._chat_request()
                request_data["messages"] = [
                    {"role": "user", "content": "Earlier request."},
                    historical,
                    {"role": "user", "content": "Current request."},
                ]
                self.assertFalse(
                    continuation_module._request_is_continuable_native_stream(request_data)
                )

    async def test_the_continuation_keeps_the_original_request_as_context(self) -> None:
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        original = {"role": "user", "content": "英文原文。" * 500}
        payload = continuation_module._continuation_request_payload(
            {
                "model": "default-chat",
                "stream": True,
                "messages": [original],
            },
            "已译内容。",
        )

        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload["messages"][0], original)
        self.assertEqual(
            payload["messages"][-1]["content"],
            continuation_module._CONTINUATION_INSTRUCTION,
        )

    async def test_a_delivered_answer_reaches_the_continuation_in_full(self) -> None:
        """The resume context must be the answer the client actually read.

        An accumulator that only saw the last few frames handed the
        continuation an almost empty answer, so the model had nothing to
        resume from.
        """
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        captured: dict = {}

        class StubRouter:
            async def acompletion(self, **kwargs):
                captured["messages"] = kwargs.get("messages")

                async def stream():
                    yield {
                        "choices": [
                            {"index": 0, "delta": {"content": "[续写]"}, "finish_reason": None}
                        ]
                    }
                    yield {
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": "stop"}
                        ]
                    }

                return stream()

        original_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", original_router)

        frames = [
            {"choices": [{"index": 0, "delta": {"content": f"第{i}句译文。"}, "finish_reason": None}]}
            for i in range(300)
        ]
        frames.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]})

        async def upstream():
            for frame in frames:
                yield frame

        request_data = {
            "model": "default-chat",
            "stream": True,
            "messages": [{"role": "user", "content": "翻译全文。"}],
            "proxy_server_request": {"path": "/v1/chat/completions"},
        }

        async for _chunk in streaming._yield_native_stream_with_output_limit_continuation(
            [],
            upstream(),
            request_data,
            stream_started_at=0.0,
        ):
            pass

        assistant_text = captured["messages"][-2]["content"]
        expected = "".join(f"第{i}句译文。" for i in range(300))
        self.assertEqual(
            assistant_text,
            expected,
        )

    async def test_a_route_ceiling_is_continued_with_the_switch_off(self) -> None:
        """The live case end to end: 8192 tokens under a 32000-token budget.

        Cherry Studio's 默认助手 had its per-assistant limit off, so no ceiling
        in the client could be fixed; the relay reported `length` at its own
        8188 tokens anyway and the turn arrived as a `success` with the table
        ending at row 24. The delivery loop must splice the rest in without an
        operator toggle, and the answer must end once -- on the continuation's
        own `stop`, never on the withheld `length`.

        The route states its usage in a *trailing* frame, after the one that
        carries `finish_reason` (that is what `stream_options.include_usage`
        buys, and what the live route did).  Reading only the ceiling frame
        found no number there and refused the continuation, so the answer still
        stopped at the route's ceiling with the fix in place.
        """
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, None)
        calls: list[dict] = []

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)

                async def stream():
                    yield {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "| 25 | 2025-08-13 | 周疗 |"},
                                "finish_reason": None,
                            }
                        ]
                    }
                    yield {
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": "stop"}
                        ]
                    }

                return stream()

        original_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", original_router)

        async def upstream():
            for row in range(24):
                yield {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": f"| {row} | 2021-07-{row:02d} |\n"},
                            "finish_reason": None,
                        }
                    ]
                }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": None}],
                "usage": {"completion_tokens": 8188, "prompt_tokens": 3320},
            }

        request_data = {
            "model": "default-chat",
            "stream": True,
            "max_tokens": 32000,
            "messages": [{"role": "user", "content": "整理成一张治疗表格。"}],
            "proxy_server_request": {"path": "/v1/chat/completions"},
        }

        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [],
                upstream(),
                request_data,
                stream_started_at=0.0,
            )
        ]

        # One continuation round was asked for, and it dropped the ceiling the
        # route had already ignored once.
        self.assertEqual(len(calls), 1)
        self.assertNotIn("max_tokens", calls[0])
        self.assertIn("| 0 | 2021-07-00 |", calls[0]["messages"][-2]["content"])

        reasons = [
            choice.get("finish_reason")
            for chunk in delivered
            for choice in (chunk.get("choices") or [])
            if choice.get("finish_reason")
        ]
        self.assertEqual(reasons, ["stop"])
        text = "".join(
            (choice.get("delta") or {}).get("content") or ""
            for chunk in delivered
            for choice in (chunk.get("choices") or [])
        )
        self.assertIn("| 25 | 2025-08-13 | 周疗 |", text)

    async def test_a_silent_continuation_fails_over_to_a_sibling_route(self) -> None:
        """A route that answered the ceiling must not own a silent resume forever."""
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0")
        calls: list[dict] = []

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)
                if len(calls) == 1:
                    raise streaming._stream_start_timeout_exception(
                        kwargs,
                        start_seconds=0.01,
                        saw_chunk=False,
                        buffered_chunks=0,
                        phase=streaming._STREAM_START_TIMEOUT_DISPATCH_PHASE,
                    )

                async def stream():
                    yield {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "续写完成。"},
                                "finish_reason": None,
                            }
                        ]
                    }
                    yield {
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": "stop"}
                        ]
                    }

                return stream()

        original_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", original_router)

        request_data = self._chat_request()
        request_data["model_info"] = {"id": "silent-ceiling-route"}

        async def upstream():
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "前半句。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
            }

        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), request_data
            )
        ]

        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[0][continuation_module._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY],
            ["silent-ceiling-route"],
        )
        self.assertNotIn(
            continuation_module._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY,
            calls[1],
        )
        self.assertEqual(calls[1]["_excluded_deployment_ids"], ["silent-ceiling-route"])
        reasons = [
            choice.get("finish_reason")
            for chunk in delivered
            for choice in (chunk.get("choices") or [])
            if choice.get("finish_reason")
        ]
        self.assertEqual(reasons, ["stop"])
        text = "".join(
            (choice.get("delta") or {}).get("content") or ""
            for chunk in delivered
            for choice in (chunk.get("choices") or [])
        )
        self.assertEqual(text, "前半句。续写完成。")

    async def test_a_continuation_dispatch_failure_is_a_native_error(self) -> None:
        """A partial answer must not be closed as a successful length stop."""
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0")
        calls: list[dict] = []

        class RouterRateLimitError(Exception):
            status_code = 429

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)
                raise RouterRateLimitError(
                    "No deployments available for selected model"
                )

        async def no_sibling_fallback(*_args, **_kwargs):
            return None

        previous_router = getattr(proxy_server, "llm_router", None)
        previous_fallback = streaming._streaming_error_fallback_response
        proxy_server.llm_router = StubRouter()
        streaming._streaming_error_fallback_response = no_sibling_fallback
        self.addCleanup(setattr, proxy_server, "llm_router", previous_router)
        self.addCleanup(
            setattr,
            streaming,
            "_streaming_error_fallback_response",
            previous_fallback,
        )

        async def upstream():
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "前半句。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
            }

        request_data = self._chat_request()
        chunks = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), request_data
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertEqual(
            "前半句。",
            "".join(
                (choice.get("delta") or {}).get("content") or ""
                for chunk in chunks
                for choice in (chunk.get("choices") or [])
            ),
        )
        self.assertFalse(
            any(
                choice.get("finish_reason") == "length"
                for chunk in chunks
                for choice in (chunk.get("choices") or [])
            )
        )
        errors = [chunk["error"] for chunk in chunks if chunk.get("error")]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "upstream_stream_incomplete")

    async def test_a_midstream_continuation_failure_keeps_text_and_reports_error(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0")

        class StubRouter:
            async def acompletion(self, **_kwargs):
                async def stream():
                    yield {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "续写了一部分。"},
                                "finish_reason": None,
                            }
                        ]
                    }
                    raise RuntimeError("continuation connection closed")

                return stream()

        async def no_sibling_fallback(*_args, **_kwargs):
            return None

        previous_router = getattr(proxy_server, "llm_router", None)
        previous_fallback = streaming._streaming_error_fallback_response
        proxy_server.llm_router = StubRouter()
        streaming._streaming_error_fallback_response = no_sibling_fallback
        self.addCleanup(setattr, proxy_server, "llm_router", previous_router)
        self.addCleanup(
            setattr,
            streaming,
            "_streaming_error_fallback_response",
            previous_fallback,
        )

        async def upstream():
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "前半句。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
            }

        chunks = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), self._chat_request()
            )
        ]
        text = "".join(
            (choice.get("delta") or {}).get("content") or ""
            for chunk in chunks
            for choice in (chunk.get("choices") or [])
        )
        self.assertEqual(text, "前半句。续写了一部分。")
        self.assertFalse(
            any(
                choice.get("finish_reason") == "length"
                for chunk in chunks
                for choice in (chunk.get("choices") or [])
            )
        )
        self.assertEqual(
            [chunk["error"]["code"] for chunk in chunks if chunk.get("error")],
            ["upstream_stream_incomplete"],
        )

    async def test_a_continuation_that_adds_no_text_resumes_on_a_sibling_route(
        self,
    ) -> None:
        """A resume answered with thinking only must not end the turn.

        Live 2026-12-10: ``gemini-4-neon`` spent the first attempt on reasoning
        and hit its ceiling, then answered the resume with reasoning and its own
        ``stop``.  Nothing had reached the reader, yet the turn died with
        ``upstream_stream_incomplete`` and the sentence for a stream that was
        cut -- a stop the route never made -- leaving the reader to resend onto
        the route that had just answered nothing.
        """
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0")
        calls: list[dict] = []

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)
                if len(calls) == 1:

                    async def reasoning_only_resume():
                        yield {
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"reasoning_content": "又只思考。"},
                                    "finish_reason": None,
                                }
                            ]
                        }
                        yield {
                            "choices": [
                                {"index": 0, "delta": {}, "finish_reason": "stop"}
                            ]
                        }

                    return reasoning_only_resume()

                async def answered():
                    yield {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "换一条路线后的答案。"},
                                "finish_reason": None,
                            }
                        ]
                    }
                    yield {
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": "stop"}
                        ]
                    }

                return answered()

        original_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", original_router)

        request_data = self._chat_request()
        request_data["model_info"] = {"id": "reasoning-only-route"}

        async def upstream():
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning_content": "先思考。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
            }

        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), request_data
            )
        ]

        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[1]["_excluded_deployment_ids"],
            ["reasoning-only-route"],
        )
        self.assertEqual([c["messages"] for c in calls], [request_data["messages"]] * 2)
        self.assertEqual(
            [
                choice.get("finish_reason")
                for chunk in delivered
                for choice in (chunk.get("choices") or [])
                if choice.get("finish_reason")
            ],
            ["stop"],
        )
        self.assertEqual(
            "".join(
                (choice.get("delta") or {}).get("content") or ""
                for chunk in delivered
                for choice in (chunk.get("choices") or [])
            ),
            "换一条路线后的答案。",
        )
        self.assertEqual(
            [chunk for chunk in delivered if chunk.get("error")],
            [],
        )

    async def test_a_continuation_cut_without_a_terminal_resumes_on_a_sibling(
        self,
    ) -> None:
        """A cut resume is continued on the next route from the text delivered."""
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "0")
        calls: list[dict] = []

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)
                if len(calls) == 1:

                    async def cut():
                        yield {
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": "续写的前半段。"},
                                    "finish_reason": None,
                                }
                            ]
                        }
                        # The peer closed the body mid-answer: no terminal.

                    return cut()

                async def answered():
                    yield {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "续写的后半段。"},
                                "finish_reason": None,
                            }
                        ]
                    }
                    yield {
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": "stop"}
                        ]
                    }

                return answered()

        original_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", original_router)

        request_data = self._chat_request()
        request_data["model_info"] = {"id": "cut-resume-route"}

        async def upstream():
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "前半句。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
            }

        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), request_data
            )
        ]

        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[1]["_excluded_deployment_ids"],
            ["cut-resume-route"],
        )
        self.assertEqual(
            calls[1]["messages"][-2],
            {"role": "assistant", "content": "前半句。续写的前半段。"},
        )
        self.assertEqual(
            "".join(
                (choice.get("delta") or {}).get("content") or ""
                for chunk in delivered
                for choice in (chunk.get("choices") or [])
            ),
            "前半句。续写的前半段。续写的后半段。",
        )
        self.assertEqual(
            [chunk for chunk in delivered if chunk.get("error")],
            [],
        )

    async def test_a_continuation_recovery_poll_can_finish_the_answer(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")
        calls: list[dict] = []
        poll_calls: list[tuple[dict, Exception]] = []

        class NoDeploymentsError(Exception):
            status_code = 429

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)
                raise NoDeploymentsError(
                    "No deployments available for selected model"
                )

        async def no_sibling_fallback(*_args, **_kwargs):
            return None

        async def recovered_poll(request_data, exception):
            poll_calls.append((request_data, exception))
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "恢复完成。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {
                "choices": [
                    {"index": 0, "delta": {}, "finish_reason": "stop"}
                ]
            }

        previous_router = getattr(proxy_server, "llm_router", None)
        previous_fallback = streaming._streaming_error_fallback_response
        previous_poll = streaming._stream_route_recovery_poll
        proxy_server.llm_router = StubRouter()
        streaming._streaming_error_fallback_response = no_sibling_fallback
        streaming._stream_route_recovery_poll = recovered_poll
        self.addCleanup(setattr, proxy_server, "llm_router", previous_router)
        self.addCleanup(
            setattr,
            streaming,
            "_streaming_error_fallback_response",
            previous_fallback,
        )
        self.addCleanup(
            setattr,
            streaming,
            "_stream_route_recovery_poll",
            previous_poll,
        )

        async def upstream():
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "前半句。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
            }

        chunks = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), self._chat_request()
            )
        ]

        self.assertEqual(len(calls), 1)
        self.assertEqual(len(poll_calls), 1)
        self.assertEqual(
            "前半句。恢复完成。",
            "".join(
                (choice.get("delta") or {}).get("content") or ""
                for chunk in chunks
                for choice in (chunk.get("choices") or [])
            ),
        )
        self.assertEqual(
            [
                choice.get("finish_reason")
                for chunk in chunks
                for choice in (chunk.get("choices") or [])
                if choice.get("finish_reason")
            ],
            ["stop"],
        )

    async def test_an_exhausted_continuation_recovery_poll_reports_error(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, "1")
        self.set_env(hooks._RECOVERY_MAX_SECONDS_ENV, "1")

        class NoDeploymentsError(Exception):
            status_code = 429

        class StubRouter:
            async def acompletion(self, **_kwargs):
                raise NoDeploymentsError(
                    "No deployments available for selected model"
                )

        async def no_sibling_fallback(*_args, **_kwargs):
            return None

        async def exhausted_poll(_request_data, _exception):
            if False:
                yield None

        previous_router = getattr(proxy_server, "llm_router", None)
        previous_fallback = streaming._streaming_error_fallback_response
        previous_poll = streaming._stream_route_recovery_poll
        proxy_server.llm_router = StubRouter()
        streaming._streaming_error_fallback_response = no_sibling_fallback
        streaming._stream_route_recovery_poll = exhausted_poll
        self.addCleanup(setattr, proxy_server, "llm_router", previous_router)
        self.addCleanup(
            setattr,
            streaming,
            "_streaming_error_fallback_response",
            previous_fallback,
        )
        self.addCleanup(
            setattr,
            streaming,
            "_stream_route_recovery_poll",
            previous_poll,
        )

        async def upstream():
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "前半句。"},
                        "finish_reason": None,
                    }
                ]
            }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
            }

        chunks = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), self._chat_request()
            )
        ]

        self.assertEqual(
            "前半句。",
            "".join(
                (choice.get("delta") or {}).get("content") or ""
                for chunk in chunks
                for choice in (chunk.get("choices") or [])
            ),
        )
        self.assertFalse(
            any(
                choice.get("finish_reason") == "length"
                for chunk in chunks
                for choice in (chunk.get("choices") or [])
            )
        )
        errors = [chunk["error"] for chunk in chunks if chunk.get("error")]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "upstream_stream_incomplete")

    async def test_chat_continues_the_image_answer_but_not_a_partial_tool_call(self) -> None:
        """A text answer can hit the upstream limit even with tools available."""
        _, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env("YOUNG_ROUTER_STREAM_CONTINUATION_ENABLED", "0")
        calls = []

        def frame(delta, finish_reason=None, *, id="chatcmpl-first"):
            return {
                "id": id,
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "default-chat",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }

        class Router:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)

                async def stream():
                    yield frame({"content": " from the figures."}, "stop", id="chatcmpl-resume")
                    yield {**frame({}, id="chatcmpl-resume"), "choices": [], "usage": {"completion_tokens": 12}}

                return stream()

        with mock.patch.object(proxy_server, "llm_router", Router()):
            for tool_called in (False, True):
                with self.subTest(tool_called=tool_called):
                    calls.clear()
                    request = self._chat_request()
                    request["reasoning_effort"] = "high"
                    request["stream_options"] = {"include_usage": True}
                    request["model_info"] = {"id": "vision-route"}
                    parts = [
                        {"type": "text", "text": "Summarize both figures"},
                        {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
                        {"type": "text", "text": "in this order."},
                        {"type": "image_url", "image_url": {"url": "https://example.test/b.png"}},
                    ]
                    request["messages"][0]["content"] = parts
                    request["tools"] = [{"type": "function", "function": {"name": "lookup"}}]
                    request["tool_choice"] = "auto"
                    partial_call = {"tool_calls": [{"index": 0, "function": {"arguments": "{"}}]}

                    async def upstream():
                        yield frame({"reasoning_content": "thinking"})
                        yield frame({"content": "This is a finding"})
                        if tool_called:
                            yield frame(partial_call)
                        yield frame({"content": ":"} if not tool_called else {}, "length")
                        yield {**frame({}), "choices": [], "usage": {"completion_tokens": 325}}

                    chunks = [
                        chunk async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                            [], upstream(), request
                        )
                    ]
                    choices = [choice for chunk in chunks for choice in chunk.get("choices", [])]
                    reasons = [choice["finish_reason"] for choice in choices if choice.get("finish_reason")]
                    if tool_called:
                        self.assertEqual(calls, [])
                        self.assertEqual(reasons, ["length"])
                        self.assertIn(partial_call, [choice["delta"] for choice in choices])
                        continue

                    self.assertEqual(len(calls), 1)
                    resume = calls[0]
                    self.assertEqual(resume["messages"][0]["content"], parts)
                    self.assertEqual(resume["messages"][1]["content"], "This is a finding:")
                    self.assertEqual(
                        resume["messages"][2]["content"],
                        continuation_module._CONTINUATION_INSTRUCTION,
                    )
                    self.assertEqual(resume[streaming._VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY], ["vision-route"])
                    self.assertEqual(resume["stream_options"], {"include_usage": True})
                    self.assertNotIn("tools", resume)
                    self.assertNotIn("tool_choice", resume)
                    self.assertEqual(reasons, ["stop"])
                    self.assertEqual({chunk["id"] for chunk in chunks}, {"chatcmpl-first"})
                    self.assertEqual([chunk.get("usage") for chunk in chunks if chunk.get("usage")], [{"completion_tokens": 337}])
                    self.assertEqual(chunks[-1]["choices"], [])
                    self.assertEqual(
                        "".join(choice["delta"].get("content", "") for choice in choices),
                        "This is a finding: from the figures.",
                    )

    async def test_a_client_answered_to_its_own_ceiling_is_left_alone(self) -> None:
        """With the switch off, a ceiling the client chose is not overrun.

        The same delivery loop, one number apart: the route stopped at the
        budget the request stated, so the withheld frame is what the client
        gets and no upstream call is spent.
        """
        hooks, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, None)
        calls: list[dict] = []

        class StubRouter:
            async def acompletion(self, **kwargs):
                calls.append(kwargs)
                raise AssertionError("a client ceiling must not be overrun")

        original_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = StubRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", original_router)

        async def upstream():
            yield {
                "choices": [
                    {"index": 0, "delta": {"content": "Half an answer."}, "finish_reason": None}
                ]
            }
            yield {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
                "usage": {"completion_tokens": 4096, "prompt_tokens": 100},
            }

        request_data = {
            "model": "default-chat",
            "stream": True,
            "max_tokens": 4096,
            "messages": [{"role": "user", "content": "写一段话。"}],
            "proxy_server_request": {"path": "/v1/chat/completions"},
        }

        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [],
                upstream(),
                request_data,
                stream_started_at=0.0,
            )
        ]

        self.assertEqual(calls, [])
        reasons = [
            choice.get("finish_reason")
            for chunk in delivered
            for choice in (chunk.get("choices") or [])
            if choice.get("finish_reason")
        ]
        self.assertEqual(reasons, ["length"])


class HookCoalescedNativeReadTests(HookTestCase):
    """One transport read is not one frame, and must not be classified as one.

    A provider hands over whatever bytes a single socket read returned, so
    ``message_delta`` and ``message_stop`` -- and the lifecycle frames of any
    fast answer -- routinely arrive together.  Reading such a read by joining
    every ``data:`` line into one payload produced no parseable frame at all, so
    the terminal frame was invisible, the ceiling reason beside it was lost, and
    a delivered answer read as a route that had produced nothing.  The user saw
    a truncated reply followed by "Anthropic Messages stream ended before a
    terminal message_stop".
    """

    def _anthropic_request(self) -> dict:
        return {
            "model": "default-claude",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128000,
            "stream": True,
            "proxy_server_request": {"path": "/v1/messages"},
            "model_info": {"id": "msgs-coalesced", "order": 1},
        }

    async def test_anthropic_continuation_uses_messages_wire_and_new_indices(self) -> None:
        _, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation._STREAM_CONTINUATION_ENV, "1")
        calls = []

        def event(payload):
            return (
                f'event: {payload["type"]}\ndata: '
                + json.dumps(payload, ensure_ascii=False)
                + "\n\n"
            ).encode()

        def message(text, reason):
            return [
                {"type": "message_start", "message": {"id": "m"}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": reason}},
                {"type": "message_stop"},
            ]

        class FakeRouter:
            async def anthropic_messages(self, **payload):
                calls.append(payload)
                reason = "max_tokens" if len(calls) == 1 else "end_turn"
                text = " 中间" if len(calls) == 1 else " 末尾"

                async def stream():
                    wire = b"".join(event(frame) for frame in message(text, reason))
                    # Keep several SSE events in the first read, then split a
                    # code point and the final event delimiter across reads.
                    split = wire.index(text.strip().encode()) + 1
                    yield wire[:split]
                    yield wire[split:-1]
                    yield wire[-1:]

                return stream()

        previous_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = FakeRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", previous_router)
        request = self._anthropic_request()
        request["system"] = "Preserve the source language."
        request["metadata"] = {"trace": "continuation"}

        async def upstream():
            for frame in message("begin", "max_tokens"):
                yield event(frame)

        chunks = [
            chunk async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), request, stream_started_at=0.0
            )
        ]
        frames = [frame for chunk in chunks for frame in streaming._stream_chunk_dumps(chunk)]
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call["max_tokens"] == request["max_tokens"] for call in calls))
        self.assertTrue(all(call["system"] == request["system"] for call in calls))
        self.assertTrue(all(call["metadata"] == request["metadata"] for call in calls))
        self.assertIn("begin 中间", str(calls[1]["messages"]))
        self.assertEqual(
            [frame["delta"]["text"] for frame in frames if frame.get("type") == "content_block_delta"],
            ["begin", " 中间", " 末尾"],
        )
        self.assertEqual(
            [frame["index"] for frame in frames if frame.get("type") == "content_block_start"],
            [0, 1, 2],
        )
        self.assertEqual(
            [frame["index"] for frame in frames if frame.get("type") == "content_block_stop"],
            [0, 1, 2],
        )
        self.assertEqual([frame["type"] for frame in frames[-2:]], ["message_delta", "message_stop"])
        self.assertEqual(frames[-2]["delta"]["stop_reason"], "end_turn")

    async def test_anthropic_coalesced_ceiling_keeps_text_for_continuation(self) -> None:
        _, proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation._STREAM_CONTINUATION_ENV, "1")
        calls = []

        def event(payload):
            return (
                f'event: {payload["type"]}\ndata: '
                + json.dumps(payload, ensure_ascii=False)
                + "\n\n"
            ).encode()

        def message(text, reason):
            return [
                {"type": "message_start", "message": {"id": "m"}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": reason}},
                {"type": "message_stop"},
            ]

        class FakeRouter:
            async def anthropic_messages(self, **payload):
                calls.append(payload)
                async def stream():
                    for frame in message(" end", "end_turn"):
                        yield event(frame)
                return stream()

        previous_router = getattr(proxy_server, "llm_router", None)
        proxy_server.llm_router = FakeRouter()
        self.addCleanup(setattr, proxy_server, "llm_router", previous_router)
        request = self._anthropic_request()

        async def upstream():
            yield b"".join(event(frame) for frame in message("begin", "max_tokens"))

        chunks = [
            chunk async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [], upstream(), request, stream_started_at=0.0
            )
        ]
        frames = [frame for chunk in chunks for frame in streaming._stream_chunk_dumps(chunk)]
        self.assertEqual(len(calls), 1)
        self.assertIn("begin", str(calls[0]["messages"]))
        self.assertEqual(
            [frame["index"] for frame in frames if frame.get("type") == "content_block_start"],
            [0, 1],
        )
        text = "".join(
            (frame.get("delta") or {}).get("text", "")
            for frame in frames
            if frame.get("type") == "content_block_delta"
        )
        self.assertEqual(text, "begin end")
        self.assertEqual([frame["type"] for frame in frames[-2:]], ["message_delta", "message_stop"])

    async def test_a_coalesced_terminal_read_is_recognized_as_terminal(self) -> None:
        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        read = (
            b'event: message_delta\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )

        self.assertEqual(streaming._stream_chunk_type(read), "message_stop")
        self.assertTrue(
            streaming._anthropic_messages_stream_chunk_is_terminal(read)
        )
        self.assertEqual(
            [payload.get("type") for payload in streaming._sse_stream_chunk_payloads(read)],
            ["message_delta", "message_stop"],
        )

    async def test_a_coalesced_read_still_counts_as_visible_output(self) -> None:
        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        read = (
            b'event: content_block_delta\n'
            b'data: {"type":"content_block_delta","index":0,'
            b'"delta":{"type":"text_delta","text":"Hi there"}}\n\n'
            b'event: content_block_stop\n'
            b'data: {"type":"content_block_stop","index":0}\n\n'
        )

        self.assertTrue(streaming._stream_chunk_has_visible_output(read))
        self.assertTrue(streaming._stream_chunk_has_meaningful_delta(read))

    async def test_a_relay_upstream_error_frame_is_the_stations_channel_refusal(
        self,
    ) -> None:
        """The station's own `upstream_error` frame is about its channel.

        Live 2026-11-11: flux-code answered mid-stream with HTTP-200 SSE
        ``{"type":"error","error":{"type":"upstream_error","message":"Upstream
        access forbidden, please contact administrator"}}`` after 3m20s of
        thinking.  The frame carries no status, so nothing classified it: the
        turn ended on it, and Claude Code's own non-streaming fallback replayed
        the same 655k-byte request into the relay's ~2-minute silent-connection
        ceiling nine times.

        The station's envelope is about the channel it selected, not about this
        route's credential: the key had already been accepted (the route
        generated), and the station picks a channel per attempt.  So the class
        is recoverable -- retried on the same route when it has no sibling --
        and must never count a cooldown: on a single-route group that park
        emptied the only pool entry and every retry then failed locally with
        "no deployments available" (live 2026-11-12).
        """

        hooks, _proxy_server = load_hook_module()
        streaming_module = sys.modules["young_router.proxy.streaming"]

        access_forbidden = (
            b'event: error\n'
            b'data: {"type":"error","error":{"type":"upstream_error","message":'
            b'"Upstream access forbidden, please contact administrator"}}\n\n'
        )
        exception = streaming_module._stream_chunk_error_exception(
            access_forbidden
        )
        self.assertIsNotNone(exception)
        self.assertEqual(502, getattr(exception, "status_code", None))
        self.assertTrue(hooks._is_upstream_channel_refused_error(exception))
        self.assertFalse(hooks._is_upstream_session_rejected_error(exception))
        self.assertEqual(
            hooks._RECOVERY_POLICY_RECOVERY,
            hooks._recovery_policy_for_exception(exception),
        )
        self.assertTrue(hooks._is_priority_deployment_failover_error(exception))
        self.assertFalse(
            hooks._should_count_deployment_failure_for_cooldown(exception)
        )
        self.assertEqual(
            "upstream-channel-refused",
            hooks._trace_exception(exception)["reason"],
        )

        # The station's other upstream_error sentence is transient; it must
        # still be a route failure and not an unclassified stop.
        transient = streaming_module._stream_chunk_error_exception(
            b'event: error\n'
            b'data: {"type":"error","error":{"type":"upstream_error","message":'
            b'"Upstream request failed"}}\n\n'
        )
        self.assertEqual(502, getattr(transient, "status_code", None))
        self.assertTrue(hooks._is_priority_deployment_failover_error(transient))
        self.assertEqual(
            hooks._RECOVERY_POLICY_COOLDOWN,
            hooks._recovery_policy_for_exception(transient),
        )

        # A field the route's validator refused keeps its own branch: the
        # envelope type does not turn a payload verdict into a route failure.
        field_refusal = streaming_module._stream_chunk_error_exception(
            b'event: error\n'
            b'data: {"type":"error","error":{"type":"upstream_error","message":'
            b'"tools: tool names must be unique."}}\n\n'
        )
        self.assertTrue(hooks._is_upstream_request_field_rejected_error(field_refusal))
        self.assertEqual(
            "upstream-request-field-rejected",
            hooks._trace_exception(field_refusal)["reason"],
        )

    async def test_a_coalesced_error_frame_is_still_an_error(self) -> None:
        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        read = (
            b'event: content_block_delta\n'
            b'data: {"type":"content_block_delta","index":0,'
            b'"delta":{"type":"text_delta","text":"Hi"}}\n\n'
            b'event: error\n'
            b'data: {"type":"error","error":{"type":"overloaded_error","message":"boom"}}\n\n'
        )

        exception = streaming._stream_chunk_error_exception(read)
        self.assertIsNotNone(exception)
        self.assertIn("boom", str(exception))

    async def test_a_coalesced_ceiling_read_keeps_its_ceiling_reason(self) -> None:
        _, _proxy_server = load_hook_module()
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        read = (
            b'event: message_delta\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"},'
            b'"usage":{"output_tokens":20}}\n\n'
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )

        self.assertEqual(
            continuation_module._native_stream_output_limit_reason(read),
            "max_tokens",
        )

    async def test_a_fragmented_read_is_never_mistaken_for_a_frame(self) -> None:
        # A read that stops mid-frame carries no complete frame, so it answers
        # nothing: treating its partial JSON as a payload would invent a frame
        # the provider has not finished writing.
        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        torn = b'event: message_stop\ndata: {"type":"mess'

        self.assertEqual(streaming._stream_chunk_type(torn), "")
        self.assertFalse(
            streaming._anthropic_messages_stream_chunk_is_terminal(torn)
        )

    async def test_a_coalesced_read_delivers_its_terminal_frame(self) -> None:
        """The end-to-end shape the user hit: one read, one complete answer."""

        hooks, proxy_server = load_hook_module()
        reads = [
            (
                b'event: message_start\n'
                b'data: {"type":"message_start","message":{"id":"msg-coalesced"}}\n\n'
                b'event: content_block_start\n'
                b'data: {"type":"content_block_start","index":0,'
                b'"content_block":{"type":"text","text":""}}\n\n'
            ),
            (
                b'event: content_block_delta\n'
                b'data: {"type":"content_block_delta","index":0,'
                b'"delta":{"type":"text_delta","text":"Hi there!"}}\n\n'
            ),
            (
                b'event: message_delta\n'
                b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
                b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
            ),
        ]

        async def upstream():
            for read in reads:
                yield read

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"model": "provider/default-claude"},
                        "model_info": {"id": "msgs-coalesced"},
                    }
                ]

            async def anthropic_messages(self, **payload):
                raise AssertionError("a complete answer must not be replayed")

        proxy_server.llm_router = FakeRouter()
        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=upstream(),
                request_data=self._anthropic_request(),
            )
        ]

        self.assertEqual(chunks, reads)
        self.assertIn(b"event: message_stop", chunks[-1])

    async def test_a_ceiling_read_withholds_the_stop_that_closes_it(self) -> None:
        """The ceiling frame and the stop that ends it must travel together.

        A route states its output ceiling in ``message_delta`` and closes the
        answer in a separate ``message_stop``.  Withholding the ceiling frame
        and returning from the delivery loop dropped the stop, so with no
        continuation possible the client received ``max_tokens`` as the last
        frame of the answer and never the terminal event: a finished reply
        rendered as one cut off at the route's output limit.
        """
        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        self.set_env(continuation_module._STREAM_CONTINUATION_ENV, None)
        delta = (
            b'event: content_block_delta\n'
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hi there"}}\n\n'
        )
        ceiling = (
            b'event: message_delta\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"}}\n\n'
        )
        stop = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

        for label, reads in (
            ("coalesced", [delta + ceiling + stop]),
            ("separate reads", [delta, ceiling, stop]),
        ):
            async def upstream(reads=reads):
                for read in reads:
                    yield read

            delivered = [
                chunk
                async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                    [],
                    upstream(),
                    self._anthropic_request(),
                    stream_started_at=0.0,
                )
            ]
            types = [
                frame.get("type")
                for chunk in delivered
                for frame in streaming._stream_chunk_dumps(chunk)
            ]
            with self.subTest(reads=label):
                self.assertIn("message_stop", types)
                self.assertEqual("message_stop", types[-1])


    async def test_a_disabled_continuation_restores_the_anthropic_stop(self) -> None:
        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        delta = (
            b'event: content_block_delta\n'
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hi there"}}\n\n'
        )
        ceiling = (
            b'event: message_delta\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"}}\n\n'
        )
        stop = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        async def upstream():
            for read in (delta, ceiling, stop):
                yield read

        self.set_env(continuation_module._MAX_CONTINUATION_ROUNDS_ENV, "0")
        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [],
                upstream(),
                self._anthropic_request(),
                stream_started_at=0.0,
            )
        ]
        frames = [
            frame for chunk in delivered for frame in streaming._stream_chunk_dumps(chunk)
        ]
        types = [frame.get("type") for frame in frames]
        self.assertEqual(["message_delta", "message_stop"], types[-2:])
        self.assertEqual("max_tokens", frames[-2]["delta"]["stop_reason"])
        self.assertEqual(frames[0]["delta"]["text"], "Hi there")

    async def test_a_continuation_that_stopped_is_not_closed_twice(self) -> None:
        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        continuation_module = sys.modules["young_router.proxy.stream_continuation"]
        delta = (
            b'event: content_block_delta\n'
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hi there"}}\n\n'
        )
        ceiling = (
            b'event: message_delta\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"}}\n\n'
        )
        stop = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        more = (
            b'event: content_block_delta\n'
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":" and more"}}\n\n'
        )
        natural_stop = (
            b'event: message_delta\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
        )

        async def rounds_that_stop(*_args, **_kwargs):
            # What the continuation yields for a route that finished: its text,
            # its stop reason, and the frame that closes the message.
            yield more
            yield natural_stop
            yield stop

        async def upstream():
            for read in (delta, ceiling, stop):
                yield read

        with mock.patch.object(
            continuation_module, "_stream_native_continuation_rounds", rounds_that_stop
        ):
            delivered = [
                chunk
                async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                    [],
                    upstream(),
                    self._anthropic_request(),
                    stream_started_at=0.0,
                )
            ]
        frames = [
            frame for chunk in delivered for frame in streaming._stream_chunk_dumps(chunk)
        ]
        reasons = [
            frame.get("delta", {}).get("stop_reason")
            for frame in frames
            if frame.get("type") == "message_delta"
        ]
        self.assertEqual(["end_turn"], reasons)
        self.assertEqual(1, [frame.get("type") for frame in frames].count("message_stop"))


class HookNativeFallbackDispatchTests(HookTestCase):
    """The replay's own protocol name is not a router dispatch kwarg.

    LiteLLM binds every router method to its call type
    (``factory_function(..., call_type=...)``) and the generic dispatch that
    ``anthropic_messages`` uses re-passes that value by keyword, so a replay
    payload carrying ``call_type`` as well raised ``got multiple values for
    keyword argument 'call_type'`` before any upstream call.  The one failover
    that could have replaced a truncated Anthropic stream therefore failed as a
    ``TypeError`` and the client was handed the original truncation.
    """

    async def test_the_dispatch_kwargs_drop_call_type(self) -> None:
        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        payload = {
            "model": "default-claude",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128000,
            "stream": True,
            "call_type": "anthropic_messages",
            "generationConfig": {
                "temperature": 0.35,
                "topP": 0.8,
            },
        }

        dispatched = streaming._streaming_error_fallback_dispatch_kwargs(payload)

        self.assertNotIn("call_type", dispatched)
        # Routing still classifies the retry from the payload's own copy.
        self.assertEqual(payload["call_type"], "anthropic_messages")
        self.assertEqual(dispatched["max_tokens"], 128000)
        self.assertEqual(dispatched["generationConfig"], payload["generationConfig"])

    async def test_a_truncated_anthropic_stream_fails_over_to_a_peer(self) -> None:
        hooks, proxy_server = load_hook_module()
        hooks._DEPLOYMENT_COOLDOWNS.clear()
        self.addCleanup(hooks._DEPLOYMENT_COOLDOWNS.clear)
        calls = []
        recovered = [
            (
                b'event: message_start\n'
                b'data: {"type":"message_start","message":{"id":"msg-recovered"}}\n\n'
            ),
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]

        async def truncated():
            yield (
                b'event: message_start\n'
                b'data: {"type":"message_start","message":{"id":"msg-truncated"}}\n\n'
            )

        async def recovered_stream():
            for chunk in recovered:
                yield chunk

        class FakeRouter:
            def _get_all_deployments(self, model_name, team_id=None):
                return [
                    {
                        "litellm_params": {"model": "provider/default-claude"},
                        "model_info": {"id": "msgs-original"},
                    },
                    {
                        "litellm_params": {"model": "provider/default-claude"},
                        "model_info": {"id": "msgs-peer", "order": 2},
                    },
                ]

            async def anthropic_messages(self, **payload):
                calls.append(payload)
                hooks._remember_selected_deployment(
                    {
                        "litellm_params": {"model": "provider/default-claude"},
                        "model_info": {"id": "msgs-peer", "order": 2},
                    }
                )
                return recovered_stream()

        proxy_server.llm_router = FakeRouter()
        request_data = {
            "model": "default-claude",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128000,
            "stream": True,
            "proxy_server_request": {"path": "/v1/messages"},
            "model_info": {"id": "msgs-original", "order": 1},
        }

        chunks = [
            chunk
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                user_api_key_dict=None,
                response=truncated(),
                request_data=request_data,
            )
        ]

        self.assertEqual(len(calls), 1)
        # The replay reached the router instead of dying on its own kwarg.
        self.assertNotIn("call_type", calls[0])
        self.assertEqual(calls[0]["_excluded_deployment_ids"], ["msgs-original"])
        self.assertEqual(chunks, recovered)

    def _dsml_messages_request(self) -> dict:
        return {
            "model": "default-claude",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1024,
            "stream": True,
            "proxy_server_request": {"path": "/v1/messages"},
            "model_info": {"id": "msgs-dsml", "order": 1},
        }

    def _anthropic_messages_frames(self, delivered):
        """Every Messages frame in a delivered stream, in order."""

        frames = []
        for chunk in delivered:
            frames.extend(sys.modules["young_router.proxy.streaming"]._stream_chunk_dumps(chunk))
        return frames

    async def test_dsml_markup_becomes_a_tool_use_block_on_a_messages_stream(self) -> None:
        """A Messages client must receive the call as a call, not as XML.

        Measured on the live gateway 2026-11-16: the answer for the PIK3CA
        thread began ``\\n\\n<｜｜DSML｜｜ calls>\\n<｜｜DSML｜｜ invoke
        name="Bash">`` and the client rendered it as text it could not
        execute.  The same markup is a real call here.
        """
        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        markup = (
            '\n\n<｜｜DSML｜｜ calls>\n'
            '<｜｜DSML｜｜ invoke name="Bash">\n'
            '<｜｜DSML｜｜ parameter name="command" string="true">sed -n 1,80p /tmp/x'
            "</｜｜DSML｜｜ parameter>\n"
            "</｜｜DSML｜｜ invoke>\n"
            "</｜｜DSML｜｜ calls>"
        )

        def text_delta(text):
            return (
                'event: content_block_delta\ndata: '
                + json.dumps(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": text},
                    }
                )
                + "\n\n"
            ).encode()

        open_text = (
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,'
            b'"content_block":{"type":"text","text":""}}\n\n'
        )
        # Split mid-tag, the way a stream arrives.
        reads = [open_text]
        for index in range(0, len(markup), 7):
            reads.append(text_delta(markup[index : index + 7]))
        reads.append(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')

        async def upstream():
            for read in reads:
                yield read

        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [],
                upstream(),
                self._dsml_messages_request(),
                stream_started_at=0.0,
            )
        ]
        frames = self._anthropic_messages_frames(delivered)
        types = [frame.get("type") for frame in frames]
        visible = "".join(
            frame["delta"]["text"]
            for frame in frames
            if frame.get("type") == "content_block_delta"
            and (frame.get("delta") or {}).get("type") == "text_delta"
        )
        calls = [
            frame
            for frame in frames
            if frame.get("type") == "content_block_start"
            and (frame.get("content_block") or {}).get("type") == "tool_use"
        ]

        self.assertNotIn("DSML", visible)
        self.assertEqual(1, len(calls))
        self.assertEqual("Bash", calls[0]["content_block"]["name"])
        command = "".join(
            frame["delta"]["partial_json"]
            for frame in frames
            if frame.get("type") == "content_block_delta"
            and (frame.get("delta") or {}).get("type") == "input_json_delta"
        )
        self.assertIn("sed -n 1,80p /tmp/x", command)

        # The text block is closed before the call's block opens: a client that
        # never sees its stop keeps block 0 dangling while the tool runs.
        start_positions = [
            position for position, frame in enumerate(frames)
            if frame.get("type") == "content_block_start"
            and (frame.get("content_block") or {}).get("type") == "tool_use"
        ]
        stop_positions = [
            position for position, frame in enumerate(frames)
            if frame.get("type") == "content_block_stop" and frame.get("index") == 0
        ]
        self.assertEqual(1, len(stop_positions))
        self.assertLess(stop_positions[0], start_positions[0])

    async def test_a_dangling_dsml_closer_never_reaches_the_client(self) -> None:
        """The shape that leaked on this build: a closer with no block."""

        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        text = "<thinking> </thinking>\n\n</｜｜DSML｜｜ calls>"

        def text_delta(piece):
            return (
                'event: content_block_delta\ndata: '
                + json.dumps(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": piece},
                    }
                )
                + "\n\n"
            ).encode()

        reads = [text_delta(text[index : index + 3]) for index in range(0, len(text), 3)]
        reads.append(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')

        async def upstream():
            for read in reads:
                yield read

        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [],
                upstream(),
                self._dsml_messages_request(),
                stream_started_at=0.0,
            )
        ]
        frames = self._anthropic_messages_frames(delivered)
        visible = "".join(
            frame["delta"]["text"]
            for frame in frames
            if frame.get("type") == "content_block_delta"
            and (frame.get("delta") or {}).get("type") == "text_delta"
        )

        self.assertNotIn("DSML", visible)
        self.assertIn("<thinking> </thinking>", visible)

    async def test_two_calls_in_one_block_get_two_tool_use_blocks(self) -> None:
        """Parallel calls arrive in one block and must stay separate calls."""

        _, _proxy_server = load_hook_module()
        streaming = sys.modules["young_router.proxy.streaming"]
        markup = (
            "<｜｜DSML｜｜ calls>\n"
            '<｜｜DSML｜｜ invoke name="Bash">\n'
            '<｜｜DSML｜｜ parameter name="command" string="true">ls -la</｜｜DSML｜｜ parameter>\n'
            "</｜｜DSML｜｜ invoke>\n"
            '<｜｜DSML｜｜ invoke name="Read">\n'
            '<｜｜DSML｜｜ parameter name="path" string="true">/tmp/a.png</｜｜DSML｜｜ parameter>\n'
            '<｜｜DSML｜｜ parameter name="offset" string="false">12</｜｜DSML｜｜ parameter>\n'
            "</｜｜DSML｜｜ invoke>\n"
            "</｜｜DSML｜｜ calls>"
        )
        read = (
            'event: content_block_delta\ndata: '
            + json.dumps(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": markup},
                }
            )
            + "\n\n"
            + 'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        ).encode()

        async def upstream():
            yield read

        delivered = [
            chunk
            async for chunk in streaming._yield_native_stream_with_output_limit_continuation(
                [],
                upstream(),
                self._dsml_messages_request(),
                stream_started_at=0.0,
            )
        ]
        frames = self._anthropic_messages_frames(delivered)
        starts = [
            frame
            for frame in frames
            if frame.get("type") == "content_block_start"
            and (frame.get("content_block") or {}).get("type") == "tool_use"
        ]
        inputs = {}
        for frame in frames:
            delta = frame.get("delta") or {}
            if frame.get("type") == "content_block_delta" and delta.get("type") == "input_json_delta":
                inputs[frame["index"]] = inputs.get(frame["index"], "") + delta["partial_json"]

        self.assertEqual(["Bash", "Read"], [frame["content_block"]["name"] for frame in starts])
        self.assertEqual([900, 901], [frame["index"] for frame in starts])
        self.assertEqual({"command": "ls -la"}, json.loads(inputs[900]))
        self.assertEqual({"path": "/tmp/a.png", "offset": 12}, json.loads(inputs[901]))


class ResponsesReasoningElisionTests(HookTestCase):
    """A size refusal is answered by resending a shorter history, once."""

    def _request(self, *, reasoning: int = 12, keep_env: str = "8") -> dict:
        self.set_env("YOUNG_ROUTER_REPLAY_REASONING_ELISION_KEEP", keep_env)
        items = []
        for index in range(reasoning):
            items.append({"type": "message", "role": "user", "content": f"turn {index}"})
            items.append({"type": "reasoning", "id": f"rs_{index}", "summary": []})
            items.append(
                {
                    "type": "function_call",
                    "call_id": f"call_{index}",
                    "name": "shell",
                    "arguments": "{}",
                }
            )
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": f"call_{index}",
                    "output": "ok",
                }
            )
        return {
            "model": "gpt-6.2-astra",
            "input": items,
            "stream": True,
            "litellm_params": {"litellm_call_id": "call-elide-1"},
        }

    def test_an_item_cap_refusal_is_retried_with_older_reasoning_elided(self) -> None:
        hooks, _ = load_hook_module()
        module = hooks._responses_request_module
        request = self._request()
        refusal = RuntimeError(
            "Responses stream incomplete: terminal response event before "
            "response.completed"
        )
        setattr(refusal, hooks._UPSTREAM_INPUT_ITEM_LIMIT_ATTR, True)

        retry = module._responses_context_truncation_fallback_kwargs(
            refusal, request
        )

        self.assertIsNotNone(retry)
        self.assertTrue(retry[hooks._REPLAY_REASONING_ELIDED_REQUEST_KEY])
        reasoning = [item for item in retry["input"] if item.get("type") == "reasoning"]
        self.assertEqual(8, len(reasoning))
        self.assertEqual("rs_4", reasoning[0]["id"])
        # Everything that carries the turn's meaning is still there, in order.
        self.assertEqual(
            [item for item in request["input"] if item.get("type") != "reasoning"],
            [item for item in retry["input"] if item.get("type") != "reasoning"],
        )
        self.assertLess(len(retry["input"]), len(request["input"]))

    def test_a_context_overflow_is_answered_the_same_way(self) -> None:
        hooks, _ = load_hook_module()
        module = hooks._responses_request_module
        request = self._request()
        refusal = RuntimeError(
            "litellm.ContextWindowExceededError: This model's maximum context "
            "length is 400000 tokens, but the input is too long."
        )
        refusal.status_code = 400

        retry = module._responses_context_truncation_fallback_kwargs(
            refusal, request
        )

        self.assertIsNotNone(retry)
        self.assertEqual(
            8,
            len([item for item in retry["input"] if item.get("type") == "reasoning"]),
        )

    def test_reasoning_elision_preserves_the_encrypted_prefix(self) -> None:
        hooks, _ = load_hook_module()
        module = hooks._responses_request_module
        items = self._request(reasoning=12)["input"]
        reasoning = [item for item in items if item.get("type") == "reasoning"]
        for item in reasoning:
            item["encrypted_content"] = "opaque"
        self.assertIsNone(module._responses_input_with_elided_reasoning_items(items, keep=2))

        for item in reasoning[3:]:
            item.pop("encrypted_content")
        prefix_end = items.index(reasoning[2]) + 1
        elided = module._responses_input_with_elided_reasoning_items(items, keep=2)
        self.assertEqual(elided[:prefix_end], items[:prefix_end])
        self.assertEqual(
            [item["id"] for item in elided if item.get("type") == "reasoning"],
            ["rs_0", "rs_1", "rs_2", "rs_10", "rs_11"],
        )

    def test_only_one_elision_per_turn(self) -> None:
        hooks, _ = load_hook_module()
        module = hooks._responses_request_module
        refusal = RuntimeError("maximum context length exceeded")
        refusal.status_code = 400
        request = self._request()

        first = module._responses_context_truncation_fallback_kwargs(
            refusal, request
        )
        second = module._responses_context_truncation_fallback_kwargs(
            refusal, first
        )

        self.assertTrue(first[hooks._REPLAY_REASONING_ELIDED_REQUEST_KEY])
        # The second answer is the API's own truncation retry; the history is
        # not shortened a second time.
        self.assertEqual("auto", second["truncation"])
        self.assertEqual(first["input"], second["input"])
        # Another copy of the same turn -- a fallback round rebuilds the body
        # from the original -- must not elide either.
        rebuilt = {
            "model": "gpt-6.2-astra",
            "input": request["input"],
            "stream": True,
            "litellm_params": {"litellm_call_id": "call-elide-1"},
        }
        self.assertIsNone(
            module._responses_reasoning_elision_fallback_kwargs(refusal, rebuilt)
        )

    def test_the_switch_turns_elision_off(self) -> None:
        hooks, _ = load_hook_module()
        module = hooks._responses_request_module
        self.set_env(hooks._REPLAY_REASONING_ELISION_ENABLED_ENV, "0")
        request = self._request()
        refusal = RuntimeError("maximum context length exceeded")
        refusal.status_code = 400

        retry = module._responses_context_truncation_fallback_kwargs(
            refusal, request
        )
        self.assertNotIn(hooks._REPLAY_REASONING_ELIDED_REQUEST_KEY, retry)
        self.assertEqual(request["input"], retry["input"])
        # With the switch off, an item-cap refusal is not retried at all.
        item_cap = RuntimeError("Responses stream incomplete")
        setattr(item_cap, hooks._UPSTREAM_INPUT_ITEM_LIMIT_ATTR, True)
        self.assertIsNone(
            module._responses_context_truncation_fallback_kwargs(
                item_cap, request
            )
        )

    def test_nothing_is_elided_without_a_refusal(self) -> None:
        hooks, _ = load_hook_module()
        module = hooks._responses_request_module
        request = self._request()
        self.assertIsNone(
            module._responses_context_truncation_fallback_kwargs(
                RuntimeError("upstream ended the turn"), request
            )
        )
        self.assertEqual(len(request["input"]), 48)

    def test_a_replay_with_nothing_to_drop_is_left_alone(self) -> None:
        hooks, _ = load_hook_module()
        module = hooks._responses_request_module
        refusal = RuntimeError("maximum context length exceeded")
        refusal.status_code = 400
        request = self._request(reasoning=3)

        retry = module._responses_context_truncation_fallback_kwargs(
            refusal, request
        )
        self.assertNotIn(hooks._REPLAY_REASONING_ELIDED_REQUEST_KEY, retry)
        self.assertEqual(request["input"], retry["input"])


class ResponsesReasoningElisionStreamTests(HookTestCase):
    """The size refusal is answered inside the turn, before the reader sees it."""

    def _request(self) -> dict:
        items = []
        for index in range(12):
            items.append({"type": "message", "role": "user", "content": f"turn {index}"})
            items.append({"type": "reasoning", "id": f"rs_{index}", "summary": []})
        return {"model": "default-chat", "input": items, "stream": True}

    class _Stream:
        def __init__(self, events):
            self.events = list(events)
            self.closed = False
            self.completed_response = None

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.events:
                raise StopAsyncIteration
            return self.events.pop(0)

        async def aclose(self) -> None:
            self.closed = True

    def _item_cap_stream(self):
        return self._Stream(
            [
                {"type": "response.created", "response": {"id": "resp-cap"}},
                {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cap",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [{"type": "reasoning", "id": "rs_11"}],
                    },
                },
            ]
        )

    def _answer_stream(self):
        return self._Stream(
            [
                {"type": "response.created", "response": {"id": "resp-ok"}},
                {"type": "response.output_text.delta", "delta": "the answer"},
                {
                    "type": "response.completed",
                    "response": {"id": "resp-ok", "status": "completed", "output": []},
                },
            ]
        )

    async def test_an_item_cap_before_any_output_is_retried_shorter(self) -> None:
        hooks, _ = load_hook_module()
        calls: list = []

        def original(**kwargs):
            calls.append(kwargs)
            return self._answer_stream()

        request = self._request()
        wrapped = hooks._with_responses_context_truncation_fallback_stream(
            self._item_cap_stream(), request, original
        )

        async def collect() -> list:
            return [chunk async for chunk in wrapped]

        chunks = await asyncio.wait_for(collect(), 5)

        self.assertEqual(1, len(calls))
        self.assertTrue(calls[0][hooks._REPLAY_REASONING_ELIDED_REQUEST_KEY])
        self.assertEqual(
            8,
            len([item for item in calls[0]["input"] if item.get("type") == "reasoning"]),
        )
        self.assertIn("the answer", [chunk.get("delta") for chunk in chunks])

    async def test_an_item_cap_after_visible_output_is_not_replayed(self) -> None:
        hooks, _ = load_hook_module()
        calls: list = []

        def original(**kwargs):
            calls.append(kwargs)
            return self._answer_stream()

        source = self._Stream(
            [
                {"type": "response.created", "response": {"id": "resp-cap"}},
                {"type": "response.output_text.delta", "delta": "partial"},
                {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cap",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [],
                    },
                },
            ]
        )
        wrapped = hooks._with_responses_context_truncation_fallback_stream(
            source, self._request(), original
        )

        async def collect() -> list:
            return [chunk async for chunk in wrapped]

        chunks = await asyncio.wait_for(collect(), 5)

        # Replaying here would duplicate the part the reader already has.
        self.assertEqual([], calls)
        self.assertIn("partial", [chunk.get("delta") for chunk in chunks])


class ReplayLadderTests(HookTestCase):
    """A refused thread walks down the ladder, keeping as much history as fits."""

    def setUp(self) -> None:
        super().setUp()
        # The mark is shared through a runtime document now; a test must not
        # write into the real runtime root, and each test starts with none.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.set_env(
            "YOUNG_ROUTER_REPLAY_SHORTENING_FILE",
            str(Path(directory.name) / "replay-shortening.json"),
        )
        hooks, _ = load_hook_module()
        hooks._REPLAY_TOO_LARGE_SESSIONS.clear()
        self.addCleanup(hooks._REPLAY_TOO_LARGE_SESSIONS.clear)

    def _request(self, thread: str) -> dict:
        items: list = [{"type": "additional_tools"}]
        for turn in range(6):
            items.append({"role": "user", "type": "message", "content": f"task {turn}"})
            for k in range(200):
                items.append({"type": "function_call", "call_id": f"c{turn}_{k}"})
                items.append(
                    {"type": "function_call_output", "call_id": f"c{turn}_{k}"}
                )
        return {
            "model": "gpt-6.2-astra",
            "input": items,
            "client_metadata": {"thread_id": thread},
        }

    def test_reasoning_goes_first_then_whole_turns(self) -> None:
        hooks, _ = load_hook_module()
        hooks._REPLAY_TOO_LARGE_SESSIONS.clear()
        self.addCleanup(hooks._REPLAY_TOO_LARGE_SESSIONS.clear)
        request = self._request("thread-ladder")

        # Nothing happens until a route has refused this thread.
        self.assertIsNone(hooks._session_replay_shortening(request))
        self.assertIsNone(
            hooks._with_session_replay_reasoning_elided(request)
        )

        hooks._remember_replay_too_large(request)
        self.assertEqual((8, None), hooks._session_replay_shortening(request))

        shortened: list = []
        for _stage in range(3):
            hooks._remember_replay_too_large(request)
            out = hooks._with_session_replay_reasoning_elided(request)
            shortened.append(len(out["input"]))

        # 2000, 1200, 700 -- each the largest tail of whole turns that fits.
        self.assertEqual([1606, 804, 403], shortened)
        out = hooks._with_session_replay_reasoning_elided(request)
        # Every cut happened at a user message: the first one (the task) and
        # the newest turns survive, and no call is separated from its output.
        roles = [item.get("role") for item in out["input"] if item.get("type") == "message"]
        self.assertEqual("user", roles[0])
        calls = [item["call_id"] for item in out["input"] if item.get("type") == "function_call"]
        outputs = [
            item["call_id"]
            for item in out["input"]
            if item.get("type") == "function_call_output"
        ]
        self.assertEqual(calls, outputs)

    def test_another_thread_is_not_shortened(self) -> None:
        hooks, _ = load_hook_module()
        hooks._REPLAY_TOO_LARGE_SESSIONS.clear()
        self.addCleanup(hooks._REPLAY_TOO_LARGE_SESSIONS.clear)
        refused = self._request("thread-refused")
        hooks._remember_replay_too_large(refused)

        other = self._request("thread-untouched")

        self.assertIsNone(hooks._session_replay_shortening(other))
        self.assertIsNone(hooks._with_session_replay_reasoning_elided(other))

    def test_the_mark_is_read_under_the_public_model_group(self) -> None:
        """The refusal and the pre-call hook spell one thread's group differently.

        The mark is written while streaming, where ``model`` still carries the
        group the client asked for; the replay step runs in the deployment
        pre-call hook, where LiteLLM has rewritten ``model`` to the deployment's
        upstream name (``openai/gpt-6.2-astra``).  A key built from ``model``
        alone never matched, so the shortened replay was never sent and every
        request in the thread was refused the same way (2026-11-20).
        """

        hooks, _ = load_hook_module()
        refused = self._request("thread-model-group")
        hooks._remember_replay_too_large(refused)

        pre_call = copy.deepcopy(refused)
        pre_call["model"] = "openai/gpt-6.2-astra"
        pre_call["model_info"] = {
            "id": "deployment-1",
            "model_group": "gpt-6.2-astra",
        }

        self.assertEqual((8, None), hooks._session_replay_shortening(pre_call))

    def test_another_worker_reads_the_mark_from_the_shared_document(self) -> None:
        """A reconnect lands on a different worker and must still shorten.

        ``_REPLAY_TOO_LARGE_SESSIONS`` is per process and the proxy runs sixteen
        workers, so a mark that never leaves its author is not remembered at
        all -- the reconnect asks a worker that has never seen the refusal.
        """

        hooks, _ = load_hook_module()
        request = self._request("thread-shared")
        hooks._remember_replay_too_large(request)
        self.assertEqual((8, None), hooks._session_replay_shortening(request))

        # Another worker: same shared document, empty process-local registry.
        hooks._REPLAY_TOO_LARGE_SESSIONS.clear()

        self.assertEqual((8, None), hooks._session_replay_shortening(request))

    def test_a_cap_that_follows_delivered_thinking_is_not_a_replay_refusal(self) -> None:
        """The cap was counting what the response generated, not the replay.

        Live 2026-11-20 thread ``01a1ee60``: both relays ended four-minute
        thinking turns with ``response.incomplete`` ``max_messages`` right after
        the summary had been streamed.  Every one of those was remembered as
        "this replay is too large", the ladder reached its last step inside one
        afternoon, and from then on each turn was dispatched with 197 of the
        thread's 5,160 items -- the model answered blind and was asked again.
        """

        hooks, _ = load_hook_module()
        request = self._request("thread-cap-after-thinking")
        exception = hooks._responses_incomplete_stream_exception(
            "terminal response event before response.completed",
            buffer=[
                {"type": "response.created", "response": {"id": "resp-cap"}},
                {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs_1",
                    "output_index": 0,
                    "delta": "weighing the two explanations",
                },
                {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cap",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [{"type": "reasoning", "id": "rs_1"}],
                    },
                },
            ],
            request_data=request,
        )

        self.assertFalse(hooks._is_upstream_input_item_limit_error(exception))
        self.assertIsNone(hooks._session_replay_shortening(request))

    def test_a_cap_that_followed_output_never_marks_the_thread(self) -> None:
        """A hop's buffer is a tail, not evidence: delivered output is.

        Live 2026-11-20 11:34: the hop's exception was built from a buffer that
        held only the terminal, so a cap that had streamed thinking for three
        minutes was read as a refused replay and wrote stage 3 on the thread --
        every later turn was cut to 422 items with ``kept_reasoning: 0`` and the
        model re-derived the same work for hours.
        """

        hooks, _ = load_hook_module()
        request = self._request("thread-cap-after-output")
        exception = hooks._responses_incomplete_stream_exception(
            "terminal response event before response.completed",
            buffer=[
                {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cap",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [{"type": "reasoning", "id": "rs_1"}],
                    },
                },
            ],
            request_data=request,
            delivered_output=True,
        )

        self.assertFalse(hooks._is_upstream_input_item_limit_error(exception))
        self.assertIsNone(hooks._session_replay_shortening(request))

    def test_a_turn_that_answers_with_a_shortened_replay_forgets_the_mark(
        self,
    ) -> None:
        """A stage is evidence about one request, not a permanent sentence."""

        hooks, _ = load_hook_module()
        request = self._request("thread-shortened-then-answered")
        hooks._remember_replay_too_large(request)
        self.assertIsNotNone(hooks._session_replay_shortening(request))

        request["litellm_call_id"] = "call-shortened-then-answered"
        hooks._mark_request_replay_reasoning_elided(request)
        self.assertTrue(hooks._request_replay_reasoning_elided(request))
        hooks._record_deployment_success_for_cooldown(request)

        self.assertIsNone(hooks._session_replay_shortening(request))

    def test_a_cap_before_anything_was_delivered_still_marks_the_thread(self) -> None:
        """A bare refusal marks a heavy replay that can actually be shortened."""

        hooks, _ = load_hook_module()
        request = self._request("thread-cap-before-output")
        request["input"] = [
            *[
                {"type": "reasoning", "id": f"rs-{index}", "summary": []}
                for index in range(150)
            ],
            {"type": "message", "role": "user", "content": "Continue."},
        ]
        exception = hooks._responses_incomplete_stream_exception(
            "terminal response event before response.completed",
            buffer=[
                {"type": "response.created", "response": {"id": "resp-cap"}},
                {
                    "type": "response.incomplete",
                    "response": {
                        "id": "resp-cap",
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_messages"},
                        "output": [],
                    },
                },
            ],
            request_data=request,
        )

        self.assertTrue(hooks._is_upstream_input_item_limit_error(exception))
        self.assertEqual(
            hooks._REPLAY_TOO_LARGE_SHORTENING_LADDER[0],
            hooks._session_replay_shortening(request),
        )

    def test_a_bare_cap_on_a_short_replay_does_not_add_a_shortening_mark(self) -> None:
        hooks, _ = load_hook_module()
        request = self._request("thread-short-cap-before-output")
        request["input"] = [
            {"type": "message", "role": "user", "content": "Continue."}
        ]
        terminal = {
            "type": "response.incomplete",
            "response": {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_messages"},
                "output": [],
            },
        }

        exception = hooks._responses_incomplete_stream_exception(
            "terminal response event before response.completed",
            buffer=[terminal],
            request_data=request,
        )

        self.assertTrue(hooks._is_upstream_input_item_limit_error(exception))
        self.assertIsNone(hooks._session_replay_shortening(request))

    def test_a_mark_written_before_the_cap_was_told_apart_is_not_evidence(self) -> None:
        """Old entries meant "some item cap", so they cannot keep shortening."""

        hooks, _ = load_hook_module()
        request = self._request("thread-legacy-mark")
        hooks._remember_replay_too_large(request)
        path = hooks._state_module._replay_shortening_file_path()

        def strip_version(payload: dict) -> None:
            for entry in (payload.get("sessions") or {}).values():
                entry.pop("version", None)

        hooks._state_module._locked_json_state_update(path, strip_version)
        # Another worker: the process-local registry is empty, so only the
        # shared document can answer.
        hooks._REPLAY_TOO_LARGE_SESSIONS.clear()

        self.assertIsNone(hooks._session_replay_shortening(request))

    def test_a_cut_preserves_encrypted_prefix_and_late_tool_outputs(self) -> None:
        hooks, _ = load_hook_module()
        shorten = hooks._responses_request_module._responses_input_with_elided_history
        user = lambda text: {"role": "user", "content": text}
        items = [
            user("task"),
            {"type": "reasoning", "content": "part of the prefix"},
            {"type": "compaction", "encrypted_content": "opaque"},
            user("old turn"),
            {"type": "function_call", "call_id": "delayed"},
            user("next turn"),
            {"type": "function_call_output", "call_id": "delayed", "output": "result"},
            user("newest turn"),
        ]
        self.assertEqual(shorten(items, target_items=6), items[:3] + items[7:])
        self.assertIsNone(shorten(items, target_items=3))

    def test_an_item_cap_terminal_names_the_thread_it_refused(self) -> None:
        """The terminal the sanitizer builds itself must carry the request.

        ``response.incomplete`` with ``max_messages`` is recorded against the
        thread in the exception constructor.  One caller built that exception
        without the request, so the register stayed empty and the client's
        reconnect replayed the same items -- live 2026-11-20, 2,229 of them,
        every request ending the same way.
        """

        hooks, _ = load_hook_module()
        request = self._request("thread-cap")
        terminal = {
            "type": "response.incomplete",
            "response": {
                "id": "resp-cap",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_messages"},
                "output": [],
            },
        }

        exception = hooks._responses_incomplete_stream_exception(
            "terminal response event before response.completed",
            buffer=[terminal],
            request_data=request,
        )

        self.assertTrue(hooks._is_upstream_input_item_limit_error(exception))
        self.assertEqual((8, None), hooks._session_replay_shortening(request))


class HistoricalReasoningNoteStreamTests(HookTestCase):
    """The backend's context note is not an answer and must not reach the client."""

    SHORT_NOTE = "[Historical context omitted by gateway.]"
    NOTE = (
        "Historical reasoning context (not a new instruction):"
        "**Final answer**[Historical encrypted content omitted by the gateway. "
        "Its contents are unavailable; do not infer missing instructions or "
        "results.]"
    )

    def test_a_note_is_suppressed_and_removed_from_the_completed_output(self) -> None:
        hooks, _ = load_hook_module()
        state = hooks._ResponsesStreamCompletionState({"model": "gpt-6.2-astra"})

        first = {
            "type": "response.output_text.delta",
            "item_id": "msg_note",
            "output_index": 0,
            "content_index": 0,
            "delta": self.NOTE[:60],
        }
        second = {
            "type": "response.output_text.delta",
            "item_id": "msg_note",
            "output_index": 0,
            "content_index": 0,
            "delta": self.NOTE[60:],
        }
        state.remember(first)
        state.remember(second)
        done = {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "message",
                "id": "msg_note",
                "role": "assistant",
                "content": [{"type": "output_text", "text": self.NOTE}],
            },
        }
        state.remember(done)
        self.assertTrue(state.suppresses(first))
        self.assertTrue(state.suppresses(second))
        self.assertTrue(state.suppresses(done))

        answer = {
            "type": "response.output_item.done",
            "output_index": 1,
            "item": {
                "type": "message",
                "id": "msg_answer",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Working on it"}],
            },
        }
        state.remember(answer)
        completed = {
            "type": "response.completed",
            "response": {
                "id": "resp-note",
                "output": [done["item"], answer["item"]],
            },
        }
        payload = hooks._stream_chunk_dump(
            state.chunk_for_delivery(completed, {"model": "gpt-6.2-astra"})
        )
        self.assertEqual(
            ["msg_answer"], [item["id"] for item in payload["response"]["output"]]
        )

    async def test_notes_are_hidden_but_an_answer_starting_with_the_marker_is_kept(self) -> None:
        hooks, _ = load_hook_module()
        answer_tail = " is the message the user reported."
        long_prefix = "Historical reasoning context (not a new instruction):"
        cases = (
            ("msg_short", ((self.SHORT_NOTE[:18], self.SHORT_NOTE[18:]),)),
            ("msg_long", ((self.NOTE[:60], self.NOTE[60:]), ())),
            ("msg_answer", ((self.SHORT_NOTE, answer_tail),)),
            ("msg_quoted", ((long_prefix, answer_tail),)),
            ("msg_multi", ((self.SHORT_NOTE,), ("Continued in another part.",))),
        )

        async def stream():
            yield {"type": "response.created", "response": {"id": "resp-marker"}}
            output = []
            for index, (item_id, parts) in enumerate(cases):
                item = {"type": "message", "id": item_id, "role": "assistant", "content": []}
                yield {"type": "response.output_item.added", "item": copy.deepcopy(item), "output_index": index}
                for part_index, fragments in enumerate(parts):
                    identity = {"item_id": item_id, "output_index": index, "content_index": part_index}
                    yield {"type": "response.content_part.added", "part": {"type": "output_text", "text": ""}, **identity}
                    for text in fragments:
                        yield {"type": "response.output_text.delta", "delta": text, **identity}
                    text = "".join(fragments)
                    part = {"type": "output_text", "text": text}
                    item["content"].append(part)
                    yield {"type": "response.output_text.done", "text": text, **identity}
                    yield {"type": "response.content_part.done", "part": part, **identity}
                output.append(item)
                if item_id != "msg_short":
                    yield {"type": "response.output_item.done", "item": item, "output_index": index}
            yield {"type": "response.completed", "response": {"id": "resp-marker", "output": output}}

        frames = [
            hooks._stream_chunk_dump(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None, stream(), {"model": "probe", "input": "Explain the message.",
                                 "stream": True, "call_type": "aresponses"},
            )
        ]

        self.assertEqual(
            [self.SHORT_NOTE, answer_tail, long_prefix, answer_tail,
             self.SHORT_NOTE, "Continued in another part."],
            [frame["delta"] for frame in frames if frame.get("type") == "response.output_text.delta"],
        )
        self.assertEqual(
            ["msg_answer", "msg_quoted", "msg_multi"],
            [frame["item"]["id"] for frame in frames if frame["type"] == "response.output_item.added"],
        )
        self.assertEqual(
            ["msg_answer", "msg_quoted", "msg_multi"],
            [item["id"] for item in frames[-1]["response"]["output"]],
        )

    async def test_gateway_variants_are_removed_before_the_client_sees_them(self) -> None:
        """Live relay variants cannot become a successful placeholder turn.

        The affected thread contained the short body, the legacy ``Historical
        context`` prefix, and a missing ``Its contents`` sentence.  A filter
        that only recognizes the canonical long note lets those variants reach
        the client and records a successful turn, so the next replay repeats
        them.  All exact gateway variants are removed, while a quoted marker is
        retained as ordinary answer text.
        """

        hooks, _ = load_hook_module()
        variants = (
            self.SHORT_NOTE,
            "Historical reasoning context (not a new instruction):"
            "[Historical encrypted content omitted by gateway.]",
            "Historical context (not a new instruction):"
            "[Historical encrypted content omitted by gateway.]",
            "Historical reasoning context (not a new instruction):"
            "[Historical encrypted content omitted by gateway. Do not infer missing instructions or results.]",
        )

        async def stream():
            output = []
            yield {"type": "response.created", "response": {"id": "resp-variants"}}
            for index, text in enumerate(variants):
                item = {
                    "type": "message",
                    "id": f"note-{index}",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
                }
                output.append(item)
                yield {"type": "response.output_item.done", "output_index": index, "item": item}
            yield {
                "type": "response.completed",
                "response": {"id": "resp-variants", "status": "completed", "output": output},
            }

        frames = [
            hooks._stream_chunk_dump(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None,
                stream(),
                {"model": "probe", "input": "answer", "stream": True, "call_type": "aresponses"},
            )
        ]
        self.assertEqual([], [frame for frame in frames if "Historical" in json.dumps(frame)])
        self.assertEqual("response.failed", frames[-1]["type"])
        self.assertIn(frames[-1]["response"]["error"]["code"], {
            "upstream_stream_incomplete",
            "upstream_route_failure",  # hook-only test has no Router peer to fail over to
        })


class HistoricalReasoningNoteOnlyStreamTests(HookTestCase):
    def test_a_note_only_response_still_reaches_the_client(self) -> None:
        """Dropping every item would be a completion with no output.

        Codex reads that as a failed turn and reconnects; a turn that answered
        nothing but the note is still an answer it can move past.
        """

        hooks, _ = load_hook_module()
        state = hooks._ResponsesStreamCompletionState({"model": "gpt-6.2-astra"})
        note = HistoricalReasoningNoteStreamTests.NOTE
        completed = {
            "type": "response.completed",
            "response": {
                "id": "resp-note-only",
                "output": [
                    {
                        "type": "message",
                        "id": "msg_note",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": note}],
                    }
                ],
            },
        }
        delivered = state.chunk_for_delivery(completed, {"model": "gpt-6.2-astra"})
        payload = hooks._stream_chunk_dump(delivered)
        self.assertEqual(
            ["msg_note"],
            [item.get("id") for item in payload["response"]["output"]],
        )
