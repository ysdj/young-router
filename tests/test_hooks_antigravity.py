from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from unittest import mock

from hook_test_utils import HookTestCase, load_hook_module
from young_router import runtime_store


class AntigravityPreCallHookTests(HookTestCase):
    """The hook must hand back the rewritten body, not the original replay."""

    async def test_a_reasoning_suffix_reaches_deployment_selection_as_a_route(self) -> None:
        namespace, _ = load_hook_module()
        hook = namespace.YoungRouterHook()
        with mock.patch.object(
            namespace._antigravity_module,
            "_router_public_names",
            return_value=["chat-model"],
        ):
            rewritten = await hook.async_pre_call_hook(
                {},
                None,
                {
                    "model": "chat-model:high",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                None,
            )
        self.assertIsInstance(rewritten, dict)
        self.assertEqual(rewritten["model"], "chat-model")
        self.assertEqual(rewritten["reasoning_effort"], "high")

    async def test_a_plain_model_is_not_rewritten(self) -> None:
        self.set_env("YOUNG_ROUTER_IMAGE_GENERATION_GUIDANCE_ENABLED", "0")
        self.set_env("YOUNG_ROUTER_VIDEO_GENERATION_GUIDANCE_ENABLED", "0")
        namespace, _ = load_hook_module()
        hook = namespace.YoungRouterHook()
        with mock.patch.object(
            namespace._antigravity_module,
            "_router_public_names",
            return_value=["chat-model"],
        ):
            rewritten = await hook.async_pre_call_hook(
                {},
                None,
                {
                    "model": "chat-model",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                None,
            )
        self.assertIsNone(rewritten)


class AntigravityToolFollowupStreamTests(HookTestCase):
    def request(self) -> dict:
        return {
            "model": "test-neon",
            "stream": True,
            "headers": {"x-young-router-client": "antigravity"},
            "messages": [
                {"role": "user", "content": "Save the fixture result."},
                {"role": "assistant", "tool_calls": [{
                    "id": "read_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"},
                }]},
                {"role": "tool", "tool_call_id": "read_1", "content": "fixture result"},
            ],
            "tools": [{"type": "function", "function": {"name": "save"}}],
        }

    @staticmethod
    def chunk(delta, reason=None):
        return {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}

    async def test_open_plan_rejects_a_chat_only_stop_after_parallel_reads(self) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        data = self.request()
        data["tools"].append({"type": "function", "function": {"name": "update_steps"}})
        data["tools"].append({"type": "function", "function": {"name": "lookup"}})
        user, read, output = data["messages"]

        def plan(status, result='{"output":"OK"}'):
            steps = [
                {"status": "done", "title": "Research"},
                {"status": "in_progress", "title": "Write"},
                {"status": "pending", "title": "Verify"},
            ] if status == "in_progress" else [{"status": status, "title": "Save"}]
            return [
                {"role": "assistant", "tool_calls": [{"type": "function", "id": status, "function": {
                    "name": "update_steps", "arguments": json.dumps({"steps": steps}),
                }}]},
                {"role": "tool", "tool_call_id": status, "content": result},
            ]

        calls, ack = plan("in_progress")
        calls["tool_calls"].extend(read["tool_calls"])
        messages = [user, calls, ack, output]
        data["messages"] = messages
        prepared = await hook.async_pre_call_hook({}, None, data, None)
        self.assertEqual(prepared["tool_choice"], "required")
        self.assertEqual(prepared["messages"][-len(messages):], messages)
        validate = hooks._streaming_module._validate_antigravity_completion
        stop = [self.chunk({"content": "# Unsaved draft"}, "stop")]
        with self.assertRaisesRegex(RuntimeError, "required a tool call"):
            validate(stop, prepared)
        resume = hooks._antigravity_module.continue_open_plan
        for tail in (plan("done"), plan("failed"), plan("skipped"), plan("pending", "error"),
                     [{"role": "user", "content": "Only explain the changes"}, read, output]):
            self.assertIsNone(resume({**data, "messages": messages + tail}))
        for override in ({"headers": {}}, {"tool_choice": "none"}, {"tools": data["tools"][:1]}):
            self.assertIsNone(resume({**data, **override}))
        media = {**data, "headers": {**data["headers"], "x-young-router-antigravity-tool-media": "4"},
                 "messages": [*messages, {"role": "user", "content": [{"type": "image_url"}]}]}
        self.assertEqual(resume(media)["tool_choice"], "required")
        system_media = {
            **media,
            "headers": {**media["headers"], "x-young-router-antigravity-tool-media": "5"},
            "messages": [{"role": "system", "content": "Bridge system prompt."}, *media["messages"]],
        }
        self.assertEqual(resume(system_media)["tool_choice"], "required")

    async def test_buffered_answer_only_closes_an_outstanding_delivered_attempt(self) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        answer = [self.chunk({"content": "done"}), self.chunk({}, "stop")]

        async def sample():
            for part in answer:
                yield part

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recent-requests.jsonl"
            self.set_log_env(path)
            for case in ("direct", "stopped", "callback"):
                data = {**self.request(), "request_id": case, "model_info": {"id": "primary"}}
                hook._record_recent_request_started(data)
                stream = hooks._streaming_module._yield_native_stream_after_terminal(sample(), data)
                self.assertEqual(answer[0], await anext(stream))
                if case == "stopped":
                    await stream.aclose()
                    self.assertTrue(hooks._settle_recent_request(case, "client_disconnect"))
                else:
                    if case == "callback":
                        hooks._append_recent_request({"request_id": case, "status": "success"})
                    self.assertEqual(answer[1:], [part async for part in stream])
                    if case == "direct":
                        await hook.async_log_stream_event(data, answer[0], None, None)
                self.assertNotIn(case, hooks._PENDING_RECENT_REQUESTS)
            rows = [json.loads(line) for line in runtime_store.read_records(path, limit=10)]
            self.assertEqual(["pending", "success", "pending", "aborted", "pending", "success"],
                             [row["status"] for row in rows])

    async def test_buffered_terminal_closes_the_winning_row_without_reading_eof(self) -> None:
        hooks, _ = load_hook_module()
        data = {**self.request(), "request_id": "parent", "model_info": {"id": "primary"},
                "stream_options": {"include_usage": True}}
        peer = {**data, "request_id": "sibling", "model_info": {"id": "peer"}}
        self.set_env(hooks._STREAM_HEDGE_DELAY_SECONDS_ENV, "0.01")
        answer = [self.chunk({"content": "finished"}), self.chunk({}, "stop"),
                  {"choices": [], "usage": {"total_tokens": 23}}]

        async def primary():
            await asyncio.Future()
            yield None

        async def sibling():
            for part in answer:
                yield part
            self.fail("must not wait for EOF after usage")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recent-requests.jsonl"
            self.set_log_env(path)
            hook = hooks.YoungRouterHook()
            hook._record_recent_request_started(data)
            with mock.patch.object(hooks._streaming_module, "_is_head_hedge_attempt", return_value=True):
                hook._record_recent_request_started(peer)
            marker = hooks._selected_deployment_request_marker(peer)
            marker[hooks._routing_module._PENDING_REQUEST_LOG_ID_KEY] = "sibling"
            stream = hooks._routing_module._SelectedDeploymentMarkerStream(sibling(), marker)
            with mock.patch.object(hooks._streaming_module, "_dispatch_stream_hedge", return_value=(stream, peer)):
                async with asyncio.timeout(2):
                    self.assertEqual(answer, [part async for part in hooks._yield_start_buffered_stream_with_error_fallback(primary(), data)])
            rows = [json.loads(line) for line in runtime_store.read_records(path, limit=10)]
            self.assertEqual(["pending", "pending", "aborted", "success"], [row["status"] for row in rows])
            self.assertEqual("head_hedge_lost", rows[-2]["aborted"]["reason"])
            self.assertEqual("sibling", rows[-1]["request_id"])
            self.assertEqual("hedge_winner", rows[-1]["attempt_outcome"])
            self.assertEqual("peer", rows[-1]["deployment_id"])
            self.assertEqual(23, rows[-1]["usage"]["total_tokens"])

    async def test_only_a_complete_valid_sample_can_win_the_bridge_race(self) -> None:
        hooks, proxy_server = load_hook_module()
        self.set_env(hooks._STREAM_HEDGE_DELAY_SECONDS_ENV, "0.03")
        data = {**self.request(), "request_id": "bridge-race", "tool_choice": "required",
                "model_info": {"id": "first", "order": 0},
                "stream_idle_timeout_seconds": 0.02,
                "stream_start_timeout_seconds": 0.02}
        routes = ["first", "silent", "partial", "prose", "ready"]
        attempts = []
        closed = []
        answer = [self.chunk({"tool_calls": [{"index": 0, "id": "valid", "type": "function",
                  "function": {"name": "save", "arguments": "{}"}}]}), self.chunk({}, "tool_calls")]

        async def sample(route):
            try:
                if route == "first":
                    yield self.chunk({"reasoning_content": "planning"})
                    yield self.chunk({"content": "uncommitted"})
                    await asyncio.Future()
                elif route == "silent":
                    await asyncio.Future()
                elif route == "partial":
                    yield self.chunk({"role": "assistant"})
                    yield self.chunk({"reasoning_content": "incomplete"})
                elif route == "prose":
                    yield self.chunk({"content": "not a call"})
                    yield self.chunk({}, "stop")
                else:
                    for frame in answer:
                        yield frame
            finally:
                closed.append(route)

        class Router:
            def _get_all_deployments(self, model_name, team_id=None):
                return [{"model_info": {"id": name, "order": i}} for i, name in enumerate(routes)]

            async def acompletion(self, **payload):
                route = next(name for name in routes if name not in payload["_excluded_deployment_ids"])
                attempts.append(route)
                hooks._remember_selected_deployment({"model_info": {"id": route, "order": routes.index(route)}})
                return sample(route)

        proxy_server.llm_router = Router()
        async with asyncio.timeout(1):
            result = [part async for part in hooks._yield_start_buffered_stream_with_error_fallback(sample("first"), data)]
        self.assertEqual(attempts, routes[1:])
        self.assertCountEqual(closed, routes)
        self.assertEqual(result, answer)

    async def test_buffered_tool_progress_renews_idle_and_ends_the_first_frame_wait(self) -> None:
        hooks, _ = load_hook_module()
        streaming = hooks._streaming_module
        self.set_env(hooks._STREAM_HEDGE_DELAY_SECONDS_ENV, "0.01")
        data = {**self.request(), "model_info": {"id": "primary"}, "stream_idle_timeout_seconds": 0.12}
        frames = [self.chunk({"role": "assistant"}), self.chunk({"reasoning_content": "planning"}),
                  self.chunk({"tool_calls": [{"index": 0, "id": "real", "function": {
                      "name": "save", "arguments": '{"text":"',
                  }}]})]
        frames.extend(self.chunk({"tool_calls": [{"index": 0, "function": {"arguments": part}}]})
                      for part in ("a", "b", "c", '"}'))
        frames.append(self.chunk({}, "tool_calls"))

        async def writing():
            for frame in frames:
                await asyncio.sleep(0.03)
                yield frame

        with mock.patch.object(streaming, "_dispatch_stream_hedge", return_value=None):
            for start in (0.10, 1.0):
                with self.subTest(start=start):
                    data["stream_start_timeout_seconds"] = start
                    chunks = [c async for c in streaming._yield_start_buffered_stream_with_error_fallback(writing(), data)]
                    self.assertEqual(chunks, frames)

    async def test_stalled_primary_keeps_the_valid_tool_call_already_in_flight(self) -> None:
        hooks, _ = load_hook_module()
        streaming = hooks._streaming_module
        self.set_env(hooks._STREAM_HEDGE_DELAY_SECONDS_ENV, "0.01")
        data = {**self.request(), "model_info": {"id": "primary"}, "stream_idle_timeout_seconds": 0.10,
                "stream_start_timeout_seconds": 0.15}
        answer = [self.chunk({"reasoning_content": "working"}) for _ in range(5)]
        answer.extend([self.chunk({"tool_calls": [{"index": 0, "id": "real", "function": {
            "name": "save", "arguments": "{}",
        }}]}), self.chunk({}, "tool_calls")])

        async def primary():
            yield self.chunk({"role": "assistant"})
            while True:
                await asyncio.sleep(0.025)
                yield self.chunk({"content": " "})

        async def sibling():
            for frame in answer:
                await asyncio.sleep(0.03)
                yield frame

        peer = {**data, "model_info": {"id": "peer"}}
        with (mock.patch.object(streaming, "_dispatch_stream_hedge", return_value=(sibling(), peer)) as dispatch,
              mock.patch.object(streaming, "_stream_streaming_error_fallback") as retry,
              mock.patch.object(streaming, "_stream_idle_timeout_exception",
                                wraps=streaming._stream_idle_timeout_exception) as idle):
            async with asyncio.timeout(2):
                delivered = [c async for c in streaming._yield_start_buffered_stream_with_error_fallback(primary(), data)]
        self.assertEqual(delivered, answer)
        self.assertEqual(data["model_info"]["id"], "peer")
        dispatch.assert_awaited_once()
        idle.assert_called_once()
        retry.assert_not_called()

    async def test_two_stalled_bridge_attempts_terminate_with_their_own_route_ids(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming = hooks._streaming_module
        self.set_env(hooks._STREAM_HEDGE_DELAY_SECONDS_ENV, "0.02")
        data = {**self.request(), "request_id": "two-stalls", "model_info": {"id": "primary"},
                "stream_idle_timeout_seconds": 0.08, "stream_start_timeout_seconds": 0.4}
        hooks._remember_selected_deployment(data)
        peer = {**data, "model_info": {"id": "peer"}}

        async def stalled():
            yield self.chunk({"role": "assistant"})
            await asyncio.Future()

        marker = {"model_info": peer["model_info"], streaming._routing_module._PENDING_REQUEST_LOG_ID_KEY: "peer-log"}
        sibling = hooks._wrap_response_with_selected_deployment_marker(stalled(), marker)
        with (mock.patch.object(proxy_server, "llm_router", object()),
              mock.patch.object(streaming, "_configured_deployment_ids", return_value={"primary", "peer"}),
              mock.patch.object(streaming, "_dispatch_stream_hedge", return_value=(sibling, peer)) as dispatch,
              mock.patch.object(streaming, "_stream_streaming_error_fallback") as retry,
              mock.patch.object(streaming._state_module, "_append_recent_request") as log):
            async with asyncio.timeout(2):
                with self.assertRaisesRegex(TimeoutError, "idle timeout") as failure:
                    async for _ in streaming._yield_start_buffered_stream_with_error_fallback(stalled(), data):
                        self.fail("Partial tool output was delivered")
        self.assertEqual(failure.exception.failed_deployment_id, "primary")
        self.assertCountEqual([(record["request_id"], record["deployment_id"]) for (record,), _ in log.call_args_list
                               if record["status"] == "stuck"], [("two-stalls", "primary"), ("peer-log", "peer")])
        dispatch.assert_awaited_once()
        retry.assert_not_called()

    async def test_a_stalled_tool_followup_releases_only_the_siblings_answer(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming = hooks._streaming_module
        data = self.request()
        data["model_info"] = {"id": "primary", "order": 0}
        data["stream_idle_timeout_seconds"] = 0.02
        primary_closed = asyncio.Event()
        recovery_calls = []
        call = {"index": 0, "id": "save_1", "type": "function", "function": {"name": "save", "arguments": "{}"}}
        recovered = [self.chunk({"tool_calls": [call]}), self.chunk({}, "tool_calls")]

        async def primary():
            try:
                yield self.chunk({"reasoning_content": "Planning a file edit."})
                yield self.chunk({"content": "I will start writing now."})
                await asyncio.Event().wait()
            finally:
                primary_closed.set()

        async def recover(request, exception):
            self.assertTrue(primary_closed.is_set())
            self.assertEqual(request["messages"], data["messages"])
            self.assertEqual(request["tools"], data["tools"])
            self.assertEqual(exception.status_code, 504)
            self.assertEqual(request["_excluded_deployment_ids"], ["primary"])
            recovery_calls.append(request)
            for part in recovered:
                yield part

        with (
            mock.patch.object(proxy_server, "llm_router", object()),
            mock.patch.object(streaming, "_configured_deployment_ids", return_value={"primary", "sibling"}),
            mock.patch.object(streaming, "_stream_streaming_error_fallback", recover),
        ):
            result = [part async for part in streaming._yield_start_buffered_stream_with_error_fallback(primary(), data)]

        self.assertEqual(result, recovered)
        self.assertEqual(len(recovery_calls), 1)

    async def test_a_completed_tool_followup_delivers_each_chunk_once(self) -> None:
        hooks, _ = load_hook_module()
        streaming = hooks._streaming_module
        data = self.request()
        open_stream = asyncio.Event()
        waiting_for_terminal = asyncio.Event()
        first = self.chunk({"content": "Fixture complete."})
        terminal = self.chunk({}, "stop")

        async def primary():
            yield first
            waiting_for_terminal.set()
            await open_stream.wait()
            yield terminal

        stream = streaming._yield_start_buffered_stream_with_error_fallback(primary(), data)
        initial = asyncio.create_task(anext(stream))
        try:
            # The follow-up reads up to its terminal while the client is still
            # waiting for its first visible chunk.
            await asyncio.wait_for(waiting_for_terminal.wait(), 1)
            self.assertFalse(initial.done())
            open_stream.set()
            self.assertEqual(await asyncio.wait_for(initial, 1), first)
            self.assertEqual([part async for part in stream], [terminal])
        finally:
            open_stream.set()
            await asyncio.gather(initial, return_exceptions=True)
            await stream.aclose()

    async def test_empty_tool_followup_uses_a_sibling_before_releasing_any_chunks(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming = hooks._streaming_module
        data = self.request()
        data["model_info"] = {"id": "primary", "order": 0}
        recovered = [self.chunk({"content": "Saved and checked."}), self.chunk({}, "stop")]

        async def primary():
            yield self.chunk({"reasoning_content": "Reading the source."})
            yield self.chunk({"content": " \n"})
            yield self.chunk({}, "stop")

        async def recover(request, exception):
            self.assertEqual(exception.status_code, 502)
            self.assertEqual(request["messages"], data["messages"])
            for part in recovered:
                yield part

        with (
            mock.patch.object(proxy_server, "llm_router", object()),
            mock.patch.object(streaming, "_configured_deployment_ids", return_value={"primary", "sibling"}),
            mock.patch.object(streaming, "_stream_streaming_error_fallback", recover),
        ):
            result = [part async for part in streaming._yield_start_buffered_stream_with_error_fallback(primary(), data)]
        self.assertEqual(result, recovered)

    async def test_simulated_file_receipt_cannot_finish_a_tool_followup(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming = hooks._streaming_module
        data = {**self.request(), "model_info": {"id": "primary", "order": 0}}
        answer = [self.chunk({"tool_calls": [{"index": 0, "id": "real", "function": {
            "name": "save", "arguments": '{"text":"draft"}',
        }}]}), self.chunk({}, "tool_calls")]

        async def primary():
            yield self.chunk({"reasoning_content": "planning"})
            yield self.chunk({"content": "Checking.\n[Tool res"})
            yield self.chunk({"content": 'ult for run_command]: ok\n{"output":"14K draft.md"}\n\nSaved.'})
            yield self.chunk({}, "stop")

        async def recover(request, exception):
            self.assertEqual(exception.status_code, 502)
            self.assertIn("simulated tool result", str(exception))
            self.assertEqual(request["_excluded_deployment_ids"], ["primary"])
            self.assertEqual(request["messages"], data["messages"])
            for part in answer:
                yield part

        with (mock.patch.object(proxy_server, "llm_router", object()),
              mock.patch.object(streaming, "_configured_deployment_ids", return_value={"primary", "sibling"}),
              mock.patch.object(streaming, "_stream_streaming_error_fallback", recover)):
            delivered = [part async for part in streaming._yield_start_buffered_stream_with_error_fallback(primary(), data)]
        self.assertEqual(delivered, answer)

        with (mock.patch.object(proxy_server, "llm_router", object()),
              mock.patch.object(streaming, "_configured_deployment_ids", return_value={"primary"})):
            delivered = []
            with self.assertRaisesRegex(RuntimeError, "simulated tool result"):
                async for part in streaming._yield_start_buffered_stream_with_error_fallback(primary(), data):
                    delivered.append(part)
            self.assertEqual(delivered, [])

    async def test_bridge_distinguishes_results_from_examples_and_arguments(self) -> None:
        hooks, _ = load_hook_module()
        validate = hooks._streaming_module._validate_antigravity_completion
        data = self.request()
        data["tools"][0]["function"]["parameters"] = {"required": ["text"]}
        label = "[Tool result for save]: simulated"
        for text in (f"~~~text\n{label}\n~~~", f"> {label}", f"    {label}", "Saved and checked."):
            validate([self.chunk({"content": text}, "stop")], data)
        buffered = {"choices": [{"message": {"content": label + "\n[Assistant]: Saved."}, "finish_reason": "stop"}]}
        with self.assertRaisesRegex(RuntimeError, "simulated tool result"):
            validate([buffered], data)
        validate([buffered], {**data, "headers": {}})
        validate([self.chunk({"content": '<tool_call>{"example": true}</tool_call>'}, "stop")], data)
        for envelope in ('<tool_call>{"id":"fake","name":"save","arguments":{}}</gp_tool_call>',
                         '<act>\n{"arguments":{"CommandLine":"echo sample\\n" bad quote"}}\n</act>',
                         '[Tool Result name="save" call_id=""]: claimed'):
            opening = hooks._antigravity_module.BridgeOpening()
            head = self.chunk({"content": envelope[:4]})
            tail = self.chunk({"content": envelope[4:]}, "stop")
            self.assertIsNone(opening.starts_with_prose(head["choices"]))
            self.assertFalse(opening.starts_with_prose(tail["choices"]))
            with self.assertRaisesRegex(RuntimeError, "simulated tool result"):
                validate([head, tail], data)
            validate([self.chunk({"content": f"~~~text\n{envelope}\n~~~"}, "stop")], data)

        def fragment(name, args):
            return self.chunk({"tool_calls": [{"index": 0, "function": {"name": name, "arguments": args}}]})

        end = self.chunk({}, "tool_calls")
        for choice in ("auto", "required"):
            data["tool_choice"] = choice
            validate([fragment("sa", '{"text":"'), fragment("ve", label + '"}'), end], data)
            for args in ('{"text":', 'null', '[]'):
                with self.subTest(args=args, choice=choice), self.assertRaisesRegex(RuntimeError, "tool arguments"):
                    validate([fragment("save", args), end], data)
            validate([fragment("save", '{}'), end], data)
            incomplete = [fragment("save", '{"other":"value"}'), end]
            validate(incomplete, data)

    async def test_an_output_limit_with_only_reasoning_reaches_the_client(self) -> None:
        hooks, _ = load_hook_module()
        streaming = hooks._streaming_module
        chunks = [self.chunk({"reasoning_content": "Still thinking."}), self.chunk({}, "length")]

        async def primary():
            for part in chunks:
                yield part

        result = [part async for part in streaming._yield_start_buffered_stream_with_error_fallback(primary(), self.request())]
        self.assertEqual(result, chunks)

    async def test_a_required_action_cannot_finish_with_the_document_in_chat(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming = hooks._streaming_module
        data = {**self.request(), "tool_choice": "required", "model_info": {"id": "first", "order": 0}}
        article = "# Draft\n\n" + "An uncopied section.\n" * 1000
        async def plain():
            yield self.chunk({"reasoning_content": "Writing the draft."})
            yield self.chunk({"content": article})
            yield self.chunk({}, "stop")

        async def sibling(request, exception):
            self.assertEqual(exception.status_code, 502)
            self.assertEqual(request["tool_choice"], "required")
            self.assertEqual(request["messages"], data["messages"])
            yield self.chunk({"tool_calls": [{"index": 0, "id": "save2", "function": {"name": "save", "arguments": "{}"}}]})
            yield self.chunk({}, "tool_calls")

        with (mock.patch.object(proxy_server, "llm_router", object()),
              mock.patch.object(streaming, "_configured_deployment_ids", return_value={"first", "sibling"}),
              mock.patch.object(streaming, "_stream_streaming_error_fallback", sibling)):
            recovered = [c async for c in streaming._yield_start_buffered_stream_with_error_fallback(plain(), data)]
        self.assertEqual(len(recovered), 2)
        self.assertEqual(recovered[0]["choices"][0]["delta"]["tool_calls"][0]["id"], "save2")

        with (mock.patch.object(proxy_server, "llm_router", object()),
              mock.patch.object(streaming, "_configured_deployment_ids", return_value={"first"}),
              mock.patch.object(streaming, "_stream_streaming_error_fallback") as retry):
            seen = []
            with self.assertRaisesRegex(RuntimeError, "required a tool call") as failure:
                async for c in streaming._yield_start_buffered_stream_with_error_fallback(plain(), {**data, "metadata": {}}):
                    seen.append(c)
            self.assertEqual(failure.exception.status_code, 502)
            self.assertEqual(seen, [])
            retry.assert_not_called()

    async def test_required_action_keeps_native_safety_limit_and_real_calls_beside_text(self) -> None:
        hooks, _ = load_hook_module()
        streaming = hooks._streaming_module
        data = {**self.request(), "tool_choice": "required"}
        progress = self.chunk({"content": "The draft is ready for the file tool."})
        call = self.chunk({"tool_calls": [{"index": 0, "id": "save", "function": {"name": "save", "arguments": "{}"}}]})
        for chunks in ([progress, call, self.chunk({}, "stop")], [self.chunk({}, "content_filter")], [progress, self.chunk({}, "length")]):
            async def sample():
                for part in chunks: yield part
            self.assertEqual([p async for p in streaming._yield_native_stream_after_terminal(sample(), data)], chunks)
        buffered = {"choices": [{"message": {"content": "# Draft"}, "finish_reason": "stop"}]}
        with self.assertRaisesRegex(RuntimeError, "required a tool call"):
            await hooks.YoungRouterHook().async_post_call_success_deployment_hook({**data, "stream": False}, buffered, "acompletion")
        def named(fragment, index=0):
            return self.chunk({"tool_calls": [{"index": index, "function": {"name": fragment}}]})
        streaming._validate_antigravity_completion([named("sa"), named("ve"), self.chunk({}, "tool_calls")], data)
        with self.assertRaisesRegex(RuntimeError, "outside the tools offered"):
            streaming._validate_antigravity_completion([call, named("update_steps", 1), self.chunk({}, "tool_calls")], data)

    async def test_a_followup_without_a_sibling_keeps_its_original_timeout(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming = hooks._streaming_module
        data = self.request()
        data["model_info"] = {"id": "primary", "order": 0}
        data["stream_idle_timeout_seconds"] = 0.02
        closed = asyncio.Event()
        delivered = []

        async def primary():
            try:
                yield self.chunk({"content": "Unfinished file plan."})
                await asyncio.Event().wait()
            finally:
                closed.set()

        with (
            mock.patch.object(proxy_server, "llm_router", object()),
            mock.patch.object(streaming, "_configured_deployment_ids", return_value={"primary"}),
            mock.patch.object(streaming, "_stream_streaming_error_fallback") as fallback,
        ):
            with self.assertRaises(TimeoutError) as result:
                async for part in streaming._yield_start_buffered_stream_with_error_fallback(primary(), data):
                    delivered.append(part)
        self.assertEqual(result.exception.status_code, 504)
        self.assertEqual(delivered, [])
        self.assertTrue(closed.is_set())
        fallback.assert_not_called()

    async def test_new_turn_rejects_a_split_markdown_call_before_any_delivery(self) -> None:
        hooks, proxy_server = load_hook_module()
        streaming = hooks._streaming_module
        data = self.request()
        data["messages"].append({"role": "user", "content": "Use both options."})
        data["model_info"] = {"id": "primary", "order": 0}
        call = {"index": 0, "id": "real", "function": {"name": "save", "arguments": '{"text":"new"}'}}
        answer = [self.chunk({"tool_calls": [call]}), self.chunk({}, "tool_calls")]

        async def primary():
            yield self.chunk({"role": "assistant"})
            for _ in range(12):
                yield self.chunk({"reasoning_content": "thinking"})
            for text in ("\n`", "``tool_", "call\n", '{"name":"save","arguments":{"text":"',
                         "x" * 20000, '<script type="importmap">"}}\n```'):
                yield self.chunk({"content": text})
            yield self.chunk({}, "stop")

        async def recover(request, exception):
            self.assertEqual(exception.status_code, 502)
            self.assertIn("tool_call", str(exception))
            self.assertEqual(request["_excluded_deployment_ids"], ["primary"])
            self.assertEqual(request["messages"], data["messages"])
            self.assertEqual(request["tools"], data["tools"])
            for part in answer:
                yield part

        with (mock.patch.object(proxy_server, "llm_router", object()),
              mock.patch.object(streaming, "_configured_deployment_ids", return_value={"primary", "sibling"}),
              mock.patch.object(streaming, "_stream_streaming_error_fallback", recover)):
            result = [c async for c in streaming._yield_start_buffered_stream_with_error_fallback(primary(), data)]
        self.assertEqual(result, answer)

        with (mock.patch.object(proxy_server, "llm_router", object()),
              mock.patch.object(streaming, "_configured_deployment_ids", return_value={"primary"}),
              mock.patch.object(streaming, "_stream_streaming_error_fallback") as retry):
            with self.assertRaisesRegex(RuntimeError, "tool_call"):
                async for _ in streaming._yield_start_buffered_stream_with_error_fallback(primary(), data):
                    self.fail("A text-only call reached the client")
            retry.assert_not_called()

    async def test_tool_call_fence_is_never_executed_as_an_assistant_instruction(self) -> None:
        hooks, _ = load_hook_module()
        validate = hooks._streaming_module._validate_antigravity_completion
        data = self.request()
        fence = '```tool_call\n{"name":"save","arguments":{}}\n```'
        message = {"choices": [{"message": {"content": fence}, "finish_reason": "stop"}]}
        for last in ("tool", "user"):
            if last == "user":
                data["messages"].append({"role": "user", "content": "Write it."})
            with self.assertRaisesRegex(RuntimeError, "tool_call"):
                validate([message], data)
            for text in ("Example:\n" + fence, fence.replace("tool_call", "json"), "```tool_call\nexample\n```"):
                validate([self.chunk({"content": text}, "stop")], data)
            for reason in ("length", "content_filter"):
                validate([self.chunk({"content": fence}, reason)], data)
        for override in ({"headers": {}}, {"tools": []}, {"tool_choice": "none"}):
            validate([message], {**data, **override})

    async def test_a_new_user_turn_still_streams_its_first_text_delta(self) -> None:
        hooks, _ = load_hook_module()
        streaming = hooks._streaming_module
        data = self.request()
        data["messages"].append({"role": "user", "content": "Explain the fixture."})
        first = self.chunk({"content": "An ordinary answer."})
        closed = asyncio.Event()

        async def primary():
            try:
                yield first
                await asyncio.Event().wait()
            finally:
                closed.set()

        stream = streaming._yield_start_buffered_stream_with_error_fallback(primary(), data)
        try:
            self.assertEqual(await asyncio.wait_for(anext(stream), 1), first)
        finally:
            await stream.aclose()
        self.assertTrue(closed.is_set())

    async def test_a_split_link_or_code_example_streams_as_soon_as_identified(self) -> None:
        hooks, _ = load_hook_module()
        data = self.request()
        data["messages"].append({"role": "user", "content": "Explain the fixture."})
        for head, rest in (("[", "example](link)"), ("```", "json\n{}")):
            frames = [self.chunk({"reasoning_content": "planning"}), self.chunk({"content": head}),
                      self.chunk({"content": rest})]

            async def primary():
                for frame in frames:
                    yield frame
                await asyncio.Event().wait()

            stream = hooks._streaming_module._yield_start_buffered_stream_with_error_fallback(primary(), data)
            try:
                async with asyncio.timeout(1):
                    self.assertEqual([await anext(stream) for _ in frames], frames)
            finally:
                await stream.aclose()

    def test_only_declared_tool_media_can_follow_a_tool_result(self) -> None:
        from young_router.proxy.antigravity import is_bridge_tool_followup

        data = self.request()
        self.assertTrue(is_bridge_tool_followup(data))
        data["messages"].append({"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]})
        self.assertFalse(is_bridge_tool_followup(data))
        data["headers"]["x-young-router-antigravity-tool-media"] = "3"
        self.assertTrue(is_bridge_tool_followup(data))
        data["headers"] = {"user-agent": "OtherClient"}
        self.assertFalse(is_bridge_tool_followup(data))
