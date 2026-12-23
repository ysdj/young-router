from __future__ import annotations

from hook_test_utils import *


def _handoff_summary_text() -> str:
    return (
        "1. Primary Request and Intent:\n"
        "   The user asked to clean local leftover files to free disk space.\n"
        "2. Key Technical Concepts:\n"
        "   - macOS disk usage with df and du.\n"
        "3. Files and Code Sections:\n"
        "   - work/tmp-kill-list.txt records the deletion list.\n"
        "4. Errors and fixes:\n"
        "   - Three temp directories were owned by root.\n"
        "5. Problem Solving:\n"
        "   - Deleted 582 entries under /private/tmp.\n"
        "6. All user messages:\n"
        "   - Clean up local leftover files.\n"
        "7. Pending Tasks:\n"
        "   - Clear ~/.codex/.tmp, caches and logs next.\n"
        "8. Current Work:\n"
        "   - Just finished the /private/tmp deletion.\n"
        "9. Optional Next Step:\n"
        "   - Continue with stale ~/.codex/.tmp git-* directories.\n"
    )


class HandoffSummaryBoundaryTests(HookTestCase):
    def _request(self, *tail: dict) -> dict:
        return {
            "call_type": "aresponses",
            "model": "default-chat",
            "stream": True,
            "model_info": {"supports_responses_web_search": False},
            "client_metadata": {"x-codex-turn-metadata": '{"request_kind":"turn"}'},
            "proxy_server_request": {
                "path": "/v1/responses",
                "headers": {"Originator": "Codex Desktop"},
            },
            "input": [
                {"role": "user", "content": "清理本机残留/垃圾文件以腾出空间"},
                {
                    "type": "function_call_output",
                    "call_id": "call-delete",
                    "output": "deleted 582 errors 3 bytes 7083358965",
                },
                *tail,
            ],
            "tools": [{"type": "function", "name": "exec_command"}],
        }

    @staticmethod
    def _stream(text: str, *, extra_output: list[dict] | None = None, end_turn: bool | None = None):
        message = {
            "id": "msg-answer",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
        output = [message, *(extra_output or [])]
        terminal: dict = {
            "id": "resp-answer",
            "object": "response",
            "status": "completed",
            "output": output,
            "usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
        }
        if end_turn is not None:
            terminal["end_turn"] = end_turn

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

    async def _deliver(self, request: dict, stream) -> list[dict]:
        hooks, _ = load_hook_module()
        return [
            jsonable_stream_chunk(chunk)
            async for chunk in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(
                None, stream, request,
            )
        ]

    async def test_handoff_summary_is_kept_as_commentary_and_the_turn_continues(self) -> None:
        from young_router.proxy import codex_edit_replay

        hooks, _ = load_hook_module()
        text = _handoff_summary_text()
        self.assertTrue(hooks.is_context_handoff_summary(text))

        chunks = await self._deliver(self._request(), self._stream(text))
        terminal = chunks[-1]
        self.assertEqual("response.completed", terminal["type"])
        response = terminal["response"]
        self.assertIs(False, response["end_turn"])
        messages = [item for item in response["output"] if item.get("type") == "message"]
        self.assertTrue(messages)
        self.assertTrue(all(item.get("phase") == "commentary" for item in messages))
        self.assertEqual(text, messages[0]["content"][0]["text"])
        self.assertEqual(
            codex_edit_replay.HANDOFF_CONTINUATION_MESSAGE,
            messages[-1]["content"][0]["text"],
        )
        closed = next(
            chunk for chunk in chunks
            if chunk.get("type") == "response.output_item.done"
            and chunk.get("item", {}).get("id") == "msg-answer"
        )
        self.assertEqual("commentary", closed["item"]["phase"])

    async def test_plain_answer_is_untouched(self) -> None:
        chunks = await self._deliver(
            self._request(),
            self._stream("已删除 582 个条目，释放约 7 GB 空间。", end_turn=True),
        )
        response = chunks[-1]["response"]
        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertIs(True, response["end_turn"])
        self.assertNotIn("phase", response["output"][0])
        self.assertEqual(1, len(response["output"]))

    async def test_answer_that_carries_a_tool_call_is_untouched(self) -> None:
        call = {
            "id": "fc-next",
            "type": "function_call",
            "call_id": "call-next",
            "name": "exec_command",
            "arguments": '{"cmd":"df -k"}',
            "status": "completed",
        }
        chunks = await self._deliver(
            self._request(), self._stream(_handoff_summary_text(), extra_output=[call]),
        )
        response = chunks[-1]["response"]
        self.assertEqual("response.completed", chunks[-1]["type"])
        self.assertNotIn("end_turn", response)
        self.assertEqual(2, len(response["output"]))
        self.assertEqual("function_call", response["output"][1]["type"])
        self.assertEqual(_handoff_summary_text(), response["output"][0]["content"][0]["text"])

    async def test_a_second_handoff_summary_after_continuation_stops_the_turn(self) -> None:
        previous = {
            "type": "message",
            "role": "assistant",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": _handoff_summary_text()}],
        }
        chunks = await self._deliver(
            self._request(previous), self._stream(_handoff_summary_text()),
        )
        terminal = chunks[-1]
        self.assertEqual("response.failed", terminal["type"])
        error = terminal["response"]["error"]
        self.assertEqual("invalid_prompt", error["code"])
        self.assertIn("handoff", error["message"].lower())

    def test_handoff_summary_contract_asks_the_next_sample_to_continue(self) -> None:
        from young_router.proxy import codex_edit_replay

        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        request = self._request({
            "type": "message",
            "role": "assistant",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": _handoff_summary_text()}],
        })
        modified = contract.with_handoff_summary_contract(request)
        self.assertIsNotNone(modified)
        note = modified["input"][-1]
        self.assertEqual("developer", note["role"])
        self.assertEqual(
            codex_edit_replay.HANDOFF_CONTINUATION_MESSAGE,
            note["content"][0]["text"],
        )
        self.assertIsNone(contract.with_handoff_summary_contract(modified))

        plain = self._request({
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "已完成清理。"}],
        })
        self.assertIsNone(contract.with_handoff_summary_contract(plain))

    def test_handoff_summary_contract_skips_compaction_and_goal_continuations(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        handoff = {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": _handoff_summary_text()}],
        }
        compaction = self._request(handoff)
        compaction["client_metadata"] = {
            "x-codex-turn-metadata": '{"request_kind":"compaction"}'
        }
        self.assertIsNone(contract.with_handoff_summary_contract(compaction))

        goal = self._request(handoff)
        goal["input"] = [
            {"role": "user", "content": '<codex_internal_context source="goal">continue</codex_internal_context>'},
            handoff,
        ]
        self.assertIsNone(contract.with_handoff_summary_contract(goal))

        self.assertFalse(hooks.latest_user_is_goal_context(self._request()))
        self.assertTrue(hooks.latest_user_is_goal_context(goal))
