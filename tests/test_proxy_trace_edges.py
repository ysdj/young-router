from __future__ import annotations

from hook_test_utils import *


class ProxyTraceEdgeTests(HookTestCase):
    def test_p95_text_length_uses_nearest_rank(self) -> None:
        hooks, _ = load_hook_module()
        histories = [
            {"role": "user", "content": "x" * index}
            for index in range(1, 21)
        ]

        shape = hooks._trace_responses_input_shape({"messages": histories})

        self.assertEqual(shape["longest_text_len"], 20)
        self.assertEqual(shape["p95_text_len"], 19)

    def test_media_is_counted_per_image_and_not_as_prompt_text(self) -> None:
        hooks, _ = load_hook_module()
        encoded = "AAAA" * 16384
        url = "data:image/png;base64," + encoded
        messages = [
            {"role": "user", "content": [
                {"type": "text", "text": "caption"},
                {"type": "image_url", "image_url": {"url": url}},
                {"type": "image_url", "image_url": {"url": url}},
            ]},
            {"role": "tool", "content": "test output"},
        ]
        shape = hooks._trace_responses_input_shape({"messages": messages})
        self.assertEqual(shape["inline_image_count"], 2)
        self.assertEqual(shape["inline_image_base64_chars"], 2 * len(encoded))
        self.assertLess(shape["total_text_len"], 60)
        self.assertLess(shape["longest_text_len"], 60)
        self.assertNotIn(encoded[:40], json.dumps(shape))

        history = [{"type": "function_call_output", "output": [
            {"type": "input_image", "image_url": url},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": encoded}},
        ]}]
        shape = hooks._trace_responses_input_shape({"input": history})
        self.assertEqual(shape["inline_image_count"], 2)
        self.assertEqual(shape["inline_image_base64_chars"], 2 * len(encoded))
        self.assertLess(shape["sample_items"][0]["tool_output_text_len"], 40)

    def test_trace_limited_value_marks_a_truncated_list(self) -> None:
        hooks, _ = load_hook_module()

        limited = hooks._trace_limited_value(
            [f"item-{index}" for index in range(25)]
        )

        self.assertEqual(len(limited), 21)
        self.assertEqual(limited[:-1], [f"item-{index}" for index in range(20)])
        self.assertEqual(limited[-1], {"_truncated": True})
        self.assertEqual(hooks._trace_limited_value(["a", "b"]), ["a", "b"])

    def test_route_trace_session_falls_back_to_source_request(self) -> None:
        hooks, _ = load_hook_module()

        with self.assertLogs("young_router.route_trace", level="WARNING") as captured:
            hooks._request_route_trace(
                "retry_start",
                {"request_id": "req-source", "thread_id": "thread-source"},
                trace_request={"request_id": "req-attempt"},
            )

        record = json.loads(captured.output[0].split("litellm_route_trace ", 1)[1])
        self.assertEqual(record["request_id"], "req-attempt")
        self.assertEqual(record["session"]["id"], "thread-source")
