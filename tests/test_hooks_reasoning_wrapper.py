from __future__ import annotations

import json

from hook_test_utils import *


LEAKED_TEXT = "<thinking>**Searching official sources**\n**Planning label review**"
LEAKED_TAIL = "**Searching official sources**\n**Planning label review**"


class HookReasoningWrapperTests(HookTestCase):
    def test_strip_removes_a_closed_wrapper_and_keeps_its_summary(self) -> None:
        hooks, _proxy_server = load_hook_module()

        self.assertEqual(
            hooks._strip_reasoning_wrapper(
                "<thinking>**Weighing options**</thinking>\nThe answer is 4."
            ),
            "**Weighing options**\nThe answer is 4.",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("<think>draft</think>answer"),
            "draftanswer",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("<budget:thinking>draft</budget:thinking>x"),
            "draftx",
        )

    def test_strip_removes_an_unclosed_opener_and_keeps_its_summary(self) -> None:
        hooks, _proxy_server = load_hook_module()

        self.assertEqual(
            hooks._strip_reasoning_wrapper(LEAKED_TEXT),
            LEAKED_TAIL,
        )

    def test_strip_removes_malformed_and_line_boundary_markers(self) -> None:
        hooks, _proxy_server = load_hook_module()

        # The DeepSeek route has emitted all of these shapes: an opener whose
        # ``>`` was lost, a closer attached to the last word, and a new
        # malformed opener on the next line.
        self.assertEqual(
            hooks._strip_reasoning_wrapper("<thinkingThe window is open.</thinking>"),
            "The window is open.",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper(
                "<thinking[reasoning unavailable]></thinking>"
            ),
            "",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper(
                "<thinking[reasoning unavailable]</thinking>\n<thinkingNow update"
            ),
            "Now update",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper(
                "Build now.</thinking>\n<thinkingNext step"
            ),
            "Build now.\nNext step",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("<thinking-out-loud>answer"),
            "<thinking-out-loud>answer",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper(
                "[reasoning unavailable]The session is still running."
            ),
            "The session is still running.",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper(
                "[reasoning unavailable][reasoning unavailable]\n\nNext step"
            ),
            "Next step",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("[reasoning unavailable]"),
            "",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper(
                "Keep literal [reasoning unavailable] in prose."
            ),
            "Keep literal [reasoning unavailable] in prose.",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper(
                "[reasoning unavailable]<thinkingThe window is open.</thinking>"
            ),
            "The window is open.",
        )

    def test_strip_keeps_leading_whitespace_and_plain_text(self) -> None:
        hooks, _proxy_server = load_hook_module()

        self.assertEqual(
            hooks._strip_reasoning_wrapper("\n  <thinking>summary"),
            "\n  summary",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("plain answer"),
            "plain answer",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("see the <thinking> tag"),
            "see the <thinking> tag",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("<thinking-out-loud>answer"),
            "<thinking-out-loud>answer",
        )

    def test_analysis_block_is_removed_and_summary_content_is_kept(self) -> None:
        hooks, _proxy_server = load_hook_module()

        self.assertEqual(
            hooks._strip_reasoning_wrapper(
                "<analysis>scratch work</analysis>\n\n<summary>answer</summary>"
            ),
            "answer",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper(
                "[reasoning unavailable]<analysis>scratch</analysis>\n\n"
                "<summary>answer</summary>"
            ),
            "answer",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("<analysis>unfinished scratch"),
            "",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("<analysis>scratch</analysis>"),
            "",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("<summary>answer</summary>"),
            "answer",
        )
        self.assertEqual(
            hooks._strip_reasoning_wrapper("plain <summary> tag"),
            "plain <summary> tag",
        )

    def test_strip_is_idempotent(self) -> None:
        hooks, _proxy_server = load_hook_module()

        for text in (
            LEAKED_TEXT,
            "<thinking>**Weighing options**</thinking>\nThe answer is 4.",
            "<thinkingThe window is open.</thinking>",
            "<thinking[reasoning unavailable]</thinking>\n<thinkingNow update",
            "Build now.</thinking>\n<thinkingNext step",
            "[reasoning unavailable][reasoning unavailable]\n\nNext step",
            "[reasoning unavailable]<thinkingThe window is open.</thinking>",
            "<analysis>scratch</analysis>\n\n<summary>answer</summary>",
            "plain answer",
        ):
            once = hooks._strip_reasoning_wrapper(text)
            self.assertEqual(hooks._strip_reasoning_wrapper(once), once)

    def test_stream_filter_matches_the_finished_text_for_every_split(self) -> None:
        hooks, _proxy_server = load_hook_module()

        for text in (
            LEAKED_TEXT,
            "<thinking>**Weighing options**</thinking>\nThe answer is 4.",
            "<thinkingThe window is open.</thinking>",
            "<thinking[reasoning unavailable]></thinking>\n<thinkingNow update",
            "Build now.</thinking>\n<thinkingNext step",
            "[reasoning unavailable][reasoning unavailable]\n\nNext step",
            "[reasoning unavailable]<thinkingThe window is open.</thinking>",
            "<analysis>scratch</analysis>\n\n<summary>answer</summary>",
            "<think>a</think>b",
            "plain answer",
            "<thinking-out-loud>answer",
            "  <thinking>**Summary**",
            "<thinking>",
        ):
            expected = hooks._strip_reasoning_wrapper(text)
            for split in range(len(text) + 1):
                stream_state = hooks._ReasoningWrapperStreamState()
                delivered = stream_state.consume_delta("item_1", text[:split])
                delivered += stream_state.consume_delta("item_1", text[split:])
                self.assertEqual(
                    delivered,
                    expected,
                    msg=f"split={split} text={text!r}",
                )

    def test_delivery_strips_a_wrapper_split_across_deltas(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {"model": "default-chat", "stream": True, "input": "go"}
        item_id = "item_c7047b533f79442c12ca4c77"

        delivered = "".join(
            hooks._responses_stream_chunk_for_delivery(
                {"type": "response.output_text.delta", "item_id": item_id, "delta": delta},
                request_data,
            )["delta"]
            for delta in ("<thin", "king>**Searching", " official sources**")
        )

        self.assertEqual(delivered, "**Searching official sources**")

    def test_delivery_passes_a_malformed_event_type_through(self) -> None:
        """A non-text ``type`` must not raise out of the delivery path.

        The sanitizer tests the event type against a frozenset, so an event
        whose type is a list or a dict used to raise TypeError for every
        delivered chunk instead of being passed through untouched.
        """

        hooks, _proxy_server = load_hook_module()
        request_data = {"model": "default-chat", "stream": True, "input": "go"}
        for malformed in ([], {}, ["response.output_text.delta"]):
            event = {"type": malformed, "delta": "kept"}
            with self.subTest(malformed=malformed):
                delivered = hooks._responses_stream_chunk_for_delivery(event, request_data)
                self.assertEqual(delivered["delta"], "kept")
                self.assertEqual(delivered["type"], malformed)

    def test_delivery_keeps_item_identity_and_untouched_events(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {"model": "default-chat", "stream": True, "input": "go"}

        added = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.output_item.added",
                "output_index": 3,
                "item": {
                    "type": "message",
                    "id": "item_a187c8829689d43c857685ce",
                    "role": "assistant",
                    "status": "in_progress",
                    "content": [{"type": "output_text", "text": "", "annotations": []}],
                },
            },
            request_data,
        )
        done = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.output_item.done",
                "output_index": 3,
                "item": {
                    "type": "message",
                    "id": "item_a187c8829689d43c857685ce",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": LEAKED_TEXT}],
                },
            },
            request_data,
        )
        reasoning_request = {
            **request_data,
            "reasoning": {"effort": "high", "summary": "auto"},
        }
        reasoning = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "item_318fad174018cec3980401ab",
                "delta": "<thinking>not message text</thinking>",
            },
            reasoning_request,
        )
        part = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.content_part.done",
                "item_id": "item_reasoning",
                "content_index": 0,
                "part": {"type": "reasoning_text", "text": "<thinking>kept</thinking>"},
            },
            request_data,
        )

        self.assertEqual(added["item"]["id"], "item_a187c8829689d43c857685ce")
        self.assertEqual(added["output_index"], 3)
        self.assertEqual(done["item"]["id"], "item_a187c8829689d43c857685ce")
        self.assertEqual(done["item"]["type"], "message")
        self.assertEqual(done["output_index"], 3)
        self.assertEqual(done["item"]["content"][0]["text"], LEAKED_TAIL)
        self.assertEqual(reasoning["delta"], "not message text")
        self.assertEqual(part["part"]["text"], "kept")

    def test_reasoning_stream_cleans_malformed_markers_across_deltas(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "model": "default-chat",
            "stream": True,
            "input": "go",
            "reasoning": {"effort": "high", "summary": "auto"},
        }
        deltas = []
        for delta in (
            "Build now.</think",
            "ing>\n<think",
            "ingNext step",
        ):
            chunk = hooks._responses_stream_chunk_for_delivery(
                {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs_split",
                    "delta": delta,
                },
                request_data,
            )
            deltas.append(chunk["delta"])

        self.assertEqual("".join(deltas), "Build now.\nNext step")

        done = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.reasoning_summary_text.done",
                "item_id": "rs_split",
                "text": "<thinkingThe window is open.</thinking>",
            },
            request_data,
        )
        self.assertEqual(done["text"], "The window is open.")
        item_done = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "reasoning",
                    "id": "rs_split",
                    "summary": [
                        {"type": "summary_text", "text": "Build now.</thinking>"}
                    ],
                },
            },
            request_data,
        )
        self.assertEqual(
            item_done["item"]["summary"][0]["text"],
            "Build now.",
        )

    def test_reasoning_unavailable_markers_are_cleaned_from_stream_and_items(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "model": "default-chat",
            "stream": True,
            "input": "go",
            "reasoning": {"effort": "high", "summary": "auto"},
        }

        deltas = []
        for delta in (
            "[reason",
            "ing unavailable]The session is still running.",
        ):
            chunk = hooks._responses_stream_chunk_for_delivery(
                {
                    "type": "response.output_text.delta",
                    "item_id": "msg_placeholder",
                    "delta": delta,
                },
                request_data,
            )
            deltas.append(chunk["delta"])
        self.assertEqual("".join(deltas), "The session is still running.")

        reasoning_deltas = []
        for delta in (
            "[reasoning unavailable][reason",
            "ing unavailable]\n\nNext step",
        ):
            chunk = hooks._responses_stream_chunk_for_delivery(
                {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs_placeholder",
                    "delta": delta,
                },
                request_data,
            )
            reasoning_deltas.append(chunk["delta"])
        self.assertEqual("".join(reasoning_deltas), "Next step")

        done = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "type": "message",
                    "id": "msg_placeholder",
                    "role": "assistant",
                    "status": "completed",
                    "phase": "commentary",
                    "content": [
                        {
                            "type": "output_text",
                            "text": (
                                "[reasoning unavailable]The session is still "
                                "running.</thinking>"
                            ),
                        }
                    ],
                },
            },
            request_data,
        )
        self.assertEqual(
            done["item"]["content"][0]["text"],
            "The session is still running.",
        )

    def test_analysis_block_is_not_streamed_and_summary_is_delivered(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {"model": "default-chat", "stream": True, "input": "go"}
        delivered = []
        for delta in (
            "<ana",
            "lysis>scratch work</ana",
            "lysis>\n\n<sum",
            "mary>answer</sum",
            "mary>",
        ):
            chunk = hooks._responses_stream_chunk_for_delivery(
                {
                    "type": "response.output_text.delta",
                    "item_id": "msg_analysis",
                    "delta": delta,
                },
                request_data,
            )
            delivered.append(chunk["delta"])

        self.assertEqual("".join(delivered), "answer")
        self.assertNotIn("scratch work", "".join(delivered))

    def test_repeated_delivery_of_a_cleaned_delta_does_not_corrupt_the_stream(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {"model": "default-chat", "stream": True, "input": "go"}
        delivered = []
        for delta in (
            "[reasoning unavailable]<analysis>scratch</analysis>\n\n<sum",
            "mary>answer</summary>",
        ):
            event = {
                "type": "response.output_text.delta",
                "item_id": "msg_double",
                "delta": delta,
            }
            first = hooks._responses_stream_chunk_for_delivery(event, request_data)
            second = hooks._responses_stream_chunk_for_delivery(first, request_data)
            delivered.append(second["delta"])

        self.assertEqual("".join(delivered), "answer")
        self.assertNotIn("</summary>", "".join(delivered))

    def test_repeated_delivery_of_a_cleaned_thinking_close_keeps_the_text(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {"model": "default-chat", "stream": True, "input": "go"}
        delivered = []
        for delta in ("Build now.</thinking>", "\nNext step"):
            event = {
                "type": "response.output_text.delta",
                "item_id": "msg_double_thinking",
                "delta": delta,
            }
            first = hooks._responses_stream_chunk_for_delivery(event, request_data)
            second = hooks._responses_stream_chunk_for_delivery(first, request_data)
            delivered.append(second["delta"])

        self.assertEqual("".join(delivered), "Build now.\nNext step")

    def test_reasoning_items_are_cleaned_in_the_finished_payload(self) -> None:
        hooks, _proxy_server = load_hook_module()
        payload = {
            "id": "resp_reasoning_clean",
            "object": "response",
            "status": "completed",
            "output": [
                {
                    "type": "reasoning",
                    "id": "rs_clean",
                    "summary": [
                        {
                            "type": "summary_text",
                            "text": (
                                "[reasoning unavailable]"
                                "[reasoning unavailable]Build now.</thinking>"
                            ),
                        }
                    ],
                    "content": [
                        {
                            "type": "reasoning_text",
                            "text": (
                                "[reasoning unavailable]"
                                "<thinkingThe window is open.</thinking>"
                            ),
                        }
                    ],
                },
                {
                    "type": "message",
                    "id": "msg_clean",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": (
                                "[reasoning unavailable]"
                                "<thinkingNow update</thinking>\nDone."
                            ),
                            "annotations": [],
                        }
                    ],
                },
            ],
        }

        cleaned = hooks._sanitize_reasoning_wrapper_response(
            payload,
            {"model": "default-chat", "input": "go"},
        )

        self.assertEqual(cleaned["output"][0]["summary"][0]["text"], "Build now.")
        self.assertEqual(
            cleaned["output"][0]["content"][0]["text"],
            "The window is open.",
        )
        self.assertEqual(
            cleaned["output"][1]["content"][0]["text"],
            "Now update\nDone.",
        )
        self.assertEqual(cleaned["output"][0]["id"], "rs_clean")

    def test_public_reasoning_follows_the_summary_the_request_named(self) -> None:
        hooks, _proxy_server = load_hook_module()
        chunk = {
            "type": "response.reasoning_summary_text.delta",
            "item_id": "rs_1",
            "delta": "We need inspect the state.",
        }
        done_chunk = {
            "type": "response.output_item.done",
            "item": {
                "type": "reasoning",
                "id": "rs_1",
                "summary": [
                    {
                        "type": "summary_text",
                        "text": "We need inspect the state.",
                    }
                ],
            },
        }
        response = {
            "id": "resp_1",
            "status": "completed",
            "output": [
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "summary": [
                        {"type": "summary_text", "text": "We need inspect the state."}
                    ],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "done"}],
                },
            ],
        }

        # ``summary: "auto"`` asks for the thinking (it is what pi sends), so
        # the summary frame and the item that carries it are delivered.
        asked_for_summary = {"reasoning": {"effort": "high", "summary": "auto"}}
        # The delivered reasoning item carries the thinking on the field the
        # next replay is read from, so what the client stores is accepted back.
        # Everything else about the item is untouched.
        self.assertEqual(
            hooks._sanitize_web_search_stream_chunk(chunk, asked_for_summary),
            chunk,
        )
        done = hooks._sanitize_web_search_stream_chunk(done_chunk, asked_for_summary)
        self.assertEqual(
            done["item"]["content"],
            [{"type": "reasoning_text", "text": "We need inspect the state."}],
        )
        self.assertEqual(
            done["item"]["summary"],
            [{"type": "summary_text", "text": "We need inspect the state."}],
        )
        self.assertEqual(done["item"]["id"], "rs_1")
        named = hooks._sanitize_response_stream_payload(
            response,
            asked_for_summary,
        )
        self.assertEqual(
            [item["type"] for item in named["output"]],
            ["reasoning", "message"],
        )

        # A request that named no summary asked to see nothing.
        silent = {"reasoning": {"effort": "high"}}
        self.assertIsNone(
            hooks._sanitize_web_search_stream_chunk(chunk, silent)
        )
        self.assertIsNone(
            hooks._sanitize_web_search_stream_chunk(done_chunk, silent)
        )
        sanitized = hooks._sanitize_response_stream_payload(response, silent)
        self.assertEqual(
            [item["type"] for item in sanitized["output"]],
            ["message"],
        )

        self.assertEqual(
            hooks._sanitize_web_search_stream_chunk(
                chunk,
                {"reasoning": {"effort": "high", "summary": "raw"}},
            ),
            chunk,
        )

    def test_a_raw_reasoning_delta_reaches_the_delivery_mirror(self) -> None:
        """A DeepSeek Responses route streams its thinking raw, not as a summary.

        The sanitizer used to drop every ``response.reasoning_*`` frame before
        the delivery loop could mirror a raw delta into the summary frames the
        client renders.  The client then got a reasoning item whose summary was
        empty, so the thinking disappeared while the answer streamed normally.
        """

        hooks, _proxy_server = load_hook_module()
        chunk = {
            "type": "response.reasoning_text.delta",
            "item_id": "rs_1",
            "output_index": 0,
            "content_index": 0,
            "delta": "We need answer.",
        }
        asked_for_summary = {"reasoning": {"effort": "max", "summary": "auto"}}

        sanitized = hooks._sanitize_web_search_stream_chunk(
            chunk, asked_for_summary
        )
        self.assertEqual(chunk, sanitized)
        mirrored = hooks._patches_module.ReasoningSummaryDelivery(asked_for_summary).feed(sanitized)
        self.assertEqual(
            [
                "response.reasoning_summary_part.added",
                "response.reasoning_summary_text.delta",
            ],
            [event["type"] for event in mirrored],
        )
        self.assertEqual("We need answer.", mirrored[-1]["delta"])

        # A request that named no summary still sees no raw thinking.
        self.assertIsNone(
            hooks._sanitize_web_search_stream_chunk(
                chunk, {"reasoning": {"effort": "max"}}
            )
        )

    def test_delivery_sanitizes_the_finished_payloads(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {"model": "default-chat", "stream": True, "input": "go"}
        item = {
            "type": "message",
            "id": "item_a187c8829689d43c857685ce",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": LEAKED_TEXT, "annotations": []}],
        }

        text_done = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.output_text.done",
                "item_id": item["id"],
                "text": LEAKED_TEXT,
            },
            request_data,
        )
        part_done = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.content_part.done",
                "item_id": item["id"],
                "content_index": 0,
                "part": {"type": "output_text", "text": LEAKED_TEXT},
            },
            request_data,
        )
        completed = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "object": "response",
                    "status": "completed",
                    "output_text": LEAKED_TEXT,
                    "output": [item],
                },
            },
            request_data,
        )

        self.assertEqual(text_done["text"], LEAKED_TAIL)
        self.assertEqual(part_done["part"]["text"], LEAKED_TAIL)
        self.assertEqual(completed["response"]["output"][0]["content"][0]["text"], LEAKED_TAIL)
        self.assertEqual(completed["response"]["output_text"], LEAKED_TAIL)
        self.assertEqual(completed["response"]["output"][0]["id"], item["id"])
        self.assertEqual(
            completed["response"]["output"][0]["type"],
            "message",
        )

    def test_delivery_leaves_a_plain_message_alone(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {"model": "default-chat", "stream": True, "input": "go"}
        chunk = {
            "type": "response.output_text.delta",
            "item_id": "item_plain",
            "delta": "The file is at src/main.py.",
        }

        delivered = hooks._responses_stream_chunk_for_delivery(chunk, request_data)

        self.assertEqual(delivered["delta"], chunk["delta"])

    def test_delivery_strips_without_a_request_scope(self) -> None:
        hooks, _proxy_server = load_hook_module()

        delivered = hooks._responses_stream_chunk_for_delivery(
            {
                "type": "response.output_text.delta",
                "item_id": "item_1",
                "delta": LEAKED_TEXT,
            }
        )

        self.assertEqual(delivered["delta"], LEAKED_TAIL)

    def test_sse_text_delivery_strips_the_wrapper(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {"model": "default-chat", "stream": True, "input": "go"}
        payload = json.dumps(
            {
                "type": "response.output_text.delta",
                "item_id": "item_1",
                "delta": LEAKED_TEXT,
            }
        )
        chunk = f"event: response.output_text.delta\ndata: {payload}\n\n".encode("utf-8")

        delivered = hooks._responses_stream_chunk_for_delivery(chunk, request_data)
        delivered_payload = json.loads(
            delivered.decode("utf-8").split("data: ", 1)[1].split("\n", 1)[0]
        )

        self.assertEqual(delivered_payload["delta"], LEAKED_TAIL)
        self.assertEqual(delivered_payload["item_id"], "item_1")

    def test_delivered_thinking_is_replayable_as_it_stands(self) -> None:
        """What the client stores has to be what the wire will accept back.

        The sanitizer used to strip ``content`` so raw reasoning never left the
        proxy, and the strip was the refusal: a client replays exactly what it
        was given, so it replayed a summary with no content, while the
        thinking-mode wire reads ``content[].reasoning_text`` and nothing else.
        Measured on api.deepseek.com with a tool declaration: that replay
        answers 400, and the same words on that one field answer 200.

        The text is moved onto the field rather than out of the item, so the
        summary, the blob and the identity all still reach the client.
        """

        hooks, _proxy_server = load_hook_module()
        request_data = {
            "model": "default-chat",
            "input": "go",
            "reasoning": {"effort": "high", "summary": "auto"},
        }
        thinking = "I should run ls before answering."
        payload = {
            "id": "resp_1",
            "object": "response",
            "status": "completed",
            "output": [
                {
                    "type": "reasoning",
                    "id": "item_reasoning",
                    "summary": [{"type": "summary_text", "text": thinking}],
                    "encrypted_content": "opaque-blob",
                }
            ],
        }

        sanitized = hooks._sanitize_response_stream_payload(payload, request_data)
        item = sanitized["output"][0]

        self.assertEqual(
            [{"type": "reasoning_text", "text": thinking}], item["content"]
        )
        # Nothing else about the item moved: the client still renders the
        # summary and still stores the replay token and the id.
        self.assertEqual(
            [{"type": "summary_text", "text": thinking}], item["summary"]
        )
        self.assertEqual("opaque-blob", item["encrypted_content"])
        self.assertEqual("item_reasoning", item["id"])

    def test_whole_response_sanitizer_preserves_the_item_identity(self) -> None:
        hooks, _proxy_server = load_hook_module()
        request_data = {
            "model": "default-chat",
            "input": "go",
            "reasoning": {"effort": "high", "summary": "raw"},
        }
        payload = {
            "id": "resp_1",
            "object": "response",
            "status": "completed",
            "output": [
                {
                    "type": "reasoning",
                    "id": "item_reasoning",
                    "summary": [{"type": "summary_text", "text": "**Planning**"}],
                    "content": None,
                    "encrypted_content": None,
                },
                {
                    "type": "message",
                    "id": "item_message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": LEAKED_TEXT, "annotations": []}
                    ],
                },
            ],
        }

        sanitized = hooks._sanitize_reasoning_wrapper_response(payload, request_data)

        self.assertEqual(sanitized["output"][1]["content"][0]["text"], LEAKED_TAIL)
        self.assertEqual(sanitized["output"][1]["id"], "item_message")
        self.assertEqual(sanitized["output"][0], payload["output"][0])
        json.dumps(sanitized)

    async def test_post_call_delivery_strips_the_wrapper(self) -> None:
        hooks, _proxy_server = load_hook_module()
        hook = hooks.YoungRouterHook()
        request_data = {
            "call_type": "aresponses",
            "model": "default-chat",
            "input": "go",
        }
        response = {
            "id": "resp_1",
            "object": "response",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "id": "item_message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": LEAKED_TEXT, "annotations": []}
                    ],
                }
            ],
        }

        delivered = await hook.async_post_call_success_deployment_hook(
            request_data,
            response,
            "aresponses",
        )

        self.assertEqual(delivered["output"][0]["content"][0]["text"], LEAKED_TAIL)
        self.assertEqual(delivered["output"][0]["id"], "item_message")
        self.assertEqual(delivered["output"][0]["type"], "message")
