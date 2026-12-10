from __future__ import annotations

from hook_test_utils import *


class ProxyStreamingEdgeTests(HookTestCase):

    def test_context_length_text_is_not_read_as_an_output_limit(self) -> None:
        hooks, _ = load_hook_module()

        for text in (
            "context_length_exceeded",
            "This model's maximum context length is 128000 tokens.",
        ):
            self.assertIsNone(
                hooks._output_limit_incomplete_reason_from_text(text), text
            )
        self.assertEqual(
            hooks._output_limit_incomplete_reason_from_text(
                "stream disconnected: Incomplete response returned, reason: max_output_tokens"
            ),
            "max_output_tokens",
        )

    def test_context_length_incomplete_is_not_dressed_as_completed(self) -> None:
        hooks, _ = load_hook_module()
        chunk = {
            "type": "response.incomplete",
            "response": {
                "id": "resp-cut",
                "status": "incomplete",
                "incomplete_details": {
                    "message": "context_length_exceeded: input exceeds the context window"
                },
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "half"}],
                    }
                ],
            },
        }

        self.assertIsNone(
            hooks._responses_output_limit_incomplete_as_completed_chunk(chunk, {})
        )

    def test_encoded_responses_frames_keep_the_announced_response_id(self) -> None:
        hooks, _ = load_hook_module()
        request_data = {
            "call_type": "aresponses",
            "input": "say hello",
            hooks._ANNOUNCED_RESPONSE_ID_KEY: "resp-announced",
        }
        completed = (
            'data: {"type":"response.completed",'
            '"response":{"id":"resp-upstream","status":"completed"}}\n\n'
        )

        delivered = hooks._responses_stream_chunk_for_delivery(completed, request_data)

        self.assertIn("resp-announced", delivered)
        self.assertNotIn("resp-upstream", delivered)

    def test_encoded_upstream_opening_is_dropped_under_the_announced_id(self) -> None:
        hooks, _ = load_hook_module()
        request_data = {
            "call_type": "aresponses",
            "input": "say hello",
            hooks._ANNOUNCED_RESPONSE_ID_KEY: "resp-announced",
        }
        opening = 'data: {"type":"response.created","response":{"id":"resp-upstream"}}\n\n'

        self.assertIsNone(
            hooks._responses_stream_chunk_for_delivery(opening, request_data)
        )

    def test_thinking_is_not_output_the_client_can_act_on(self) -> None:
        """Reasoning is shown, but it is never the turn's answer.

        Live 2026-12-10 05:58: ``deepseek-v4.1-flash`` spent the whole output
        budget (12459 tokens, the budget the router had clamped to) thinking and
        stopped at ``response.incomplete`` / ``max_output_tokens`` with one
        reasoning item and an empty assistant message.  The compatibility path
        asked ``_response_is_effectively_empty``, which reads reasoning summaries
        as text, so the stop was rewritten into ``response.completed``: the
        client saw a finished turn with no answer and did not retry.
        """

        hooks, _ = load_hook_module()
        request_data = {
            "model": "default-chat",
            "input": [{"role": "user", "content": "Decide which option wins."}],
            "stream": True,
            "max_output_tokens": 12459,
        }

        def terminal(output):
            return {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-cut",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": output,
                    "usage": {
                        "input_tokens": 480000,
                        "output_tokens": 12459,
                        "total_tokens": 492459,
                    },
                },
            }

        reasoning_item = {
            "id": "rs-1",
            "type": "reasoning",
            "status": "completed",
            "summary": [{"type": "summary_text", "text": "Weighing the options."}],
        }
        empty_message = {
            "id": "msg-1",
            "type": "message",
            "status": "incomplete",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "", "annotations": []}],
        }
        answer_message = {
            "id": "msg-2",
            "type": "message",
            "status": "incomplete",
            "role": "assistant",
            "content": [
                {"type": "output_text", "text": "Option A.", "annotations": []}
            ],
        }
        tool_call = {
            "id": "call-1",
            "type": "function_call",
            "call_id": "call-1",
            "name": "exec_command",
            "arguments": "{}",
        }

        self.assertFalse(hooks._response_carries_client_output(terminal([reasoning_item])["response"]))
        self.assertFalse(
            hooks._response_carries_client_output(
                terminal([reasoning_item, empty_message])["response"]
            )
        )
        self.assertTrue(
            hooks._response_carries_client_output(
                terminal([reasoning_item, answer_message])["response"]
            )
        )
        self.assertTrue(
            hooks._response_carries_client_output(
                terminal([reasoning_item, tool_call])["response"]
            )
        )

        self.assertIsNone(
            hooks._responses_output_limit_incomplete_as_completed_chunk(
                terminal([reasoning_item, empty_message]),
                request_data,
            )
        )
        self.assertIsNotNone(
            hooks._responses_output_limit_incomplete_as_completed_chunk(
                terminal([reasoning_item, answer_message]),
                request_data,
            )
        )

    def test_a_thinking_delta_is_not_visible_answer_output(self) -> None:
        """The two questions stay apart: thinking is read, not answered."""

        hooks, _ = load_hook_module()
        request_data = {"reasoning": {"summary": "auto"}}
        summary_delta = {
            "type": "response.reasoning_summary_text.delta",
            "output_index": 0,
            "item_id": "rs-1",
            "summary_index": 0,
            "delta": "Weighing the options.",
        }
        raw_delta = {
            "type": "response.reasoning_text.delta",
            "output_index": 0,
            "item_id": "rs-1",
            "delta": "Weighing the options.",
        }
        answer_delta = {"type": "response.output_text.delta", "delta": "Option A."}
        blank_delta = {"type": "response.output_text.delta", "delta": "   "}
        reasoning_done = {
            "type": "response.output_item.done",
            "item": {
                "id": "msg-1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "  "}],
            },
        }

        for thinking in (summary_delta, raw_delta):
            self.assertFalse(hooks._stream_chunk_has_visible_output(thinking))
            self.assertTrue(
                hooks._stream_chunk_is_public_reasoning_delta(thinking, request_data)
            )
        self.assertTrue(hooks._stream_chunk_has_visible_output(answer_delta))
        self.assertFalse(hooks._stream_chunk_has_visible_output(blank_delta))
        self.assertFalse(hooks._stream_chunk_has_visible_output(reasoning_done))
