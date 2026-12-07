from __future__ import annotations

import copy

from hook_test_utils import HookTestCase, jsonable_stream_chunk, load_hook_module


def _item(events, item, deltas=()):
    index = sum(e["type"] == "response.output_item.done" for e in events)
    key = {"output_index": index, "item_id": item["id"]}
    opening = {**item, "status": "in_progress"}
    kind = item["type"]
    for field in ("summary", "content"):
        if field in opening:
            opening[field] = []
    events.append({"type": "response.output_item.added", "output_index": index, "item": opening})
    if kind == "reasoning":
        text = item["summary"][0]["text"]
        for fragment in deltas or [text]:
            events.append({"type": "response.reasoning_summary_text.delta", **key, "summary_index": 0, "delta": fragment})
        events.append({"type": "response.reasoning_summary_text.done", **key, "summary_index": 0, "text": text})
    elif kind == "message":
        part = item["content"][0]
        key["content_index"] = 0
        events.append({"type": "response.content_part.added", **key, "part": {**part, "text": ""}})
        for fragment in deltas or [part["text"]]:
            events.append({"type": "response.output_text.delta", **key, "delta": fragment})
        events.append({"type": "response.output_text.done", **key, "text": part["text"]})
        events.append({"type": "response.content_part.done", **key, "part": part})
    elif kind == "function_call":
        events.append({"type": "response.function_call_arguments.delta", **key, "delta": item["arguments"]})
        events.append({"type": "response.function_call_arguments.done", **key, "arguments": item["arguments"]})
    events.append({"type": "response.output_item.done", "output_index": index, "item": item})


def _reason(item_id, text="Organizing the Markdown sample", **extra):
    return {"id": item_id, "type": "reasoning", "status": "completed", "summary": [{"type": "summary_text", "text": text}], **extra}


def _message(item_id, text, **extra):
    return {"id": item_id, "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}], **extra}


class CodexResponsesFragmentTests(HookTestCase):
    async def _deliver(self, events, *, codex=True, tool_history=False, output_text=None):
        hooks, _ = load_hook_module()
        response = {"id": "resp_fixture", "object": "response", "status": "completed", "model": "fixture", "output": [e["item"] for e in events if e["type"] == "response.output_item.done"], "usage": {"input_tokens": 32, "output_tokens": 64, "total_tokens": 96}}
        if output_text is not None:
            response["output_text"] = output_text
        created = {**response, "status": "in_progress", "output": [], "usage": None}

        async def upstream():
            frames = [{"type": "response.created", "response": created}, *events, {"type": "response.completed", "response": response}]
            for sequence_number, frame in enumerate(frames):
                yield copy.deepcopy({**frame, "sequence_number": sequence_number})

        request = {
            "model": "fixture", "input": [{"role": "user", "content": "Write a Markdown sample."}],
            "stream": True, "reasoning": {"summary": "detailed"},
            "proxy_server_request": {"path": "/v1/responses", "headers": {"originator": "codex_cli_rs" if codex else "other"}},
            "litellm_metadata": {"stream_keepalive_interval_seconds": 0},
        }
        if tool_history:
            request["input"] += [
                {"type": "function_call", "call_id": "call_prior", "name": "check", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "call_prior", "output": "Actual tool receipt."},
            ]
        return [jsonable_stream_chunk(e) async for e in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(None, upstream(), request)]

    async def test_fake_tool_transcript_never_reaches_a_codex_text_event(self):
        events = []
        head = "\n\n[Tool result for check]: ✅ Command succeeded.\nexample.png 2400x1200\n"
        # This is model output posing as tool history. Neither these receipts
        # nor a call written inside them is an actual tool event.
        head += '<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="fake_check"></｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>\n[Ass'
        tail = 'istant]:\n### Done\n\n- Wrote `example.png`.\n'
        expected = '### Done\n\n- Wrote `example.png`.\n'
        _item(events, _reason("rs_0"))
        _item(events, _message("msg_echo", head), [head[:8], head[8:24], head[24:]])
        _item(events, _reason("rs_1", "Different reasoning"))
        _item(events, _message("msg_answer", tail), [tail[:5], tail[5:11], tail[11:]])
        # Do not scrub real tool arguments, even when they quote the marker.
        tool = {"id": "fc_check", "type": "function_call", "call_id": "call_check", "name": "check", "arguments": '{"text":"[Assistant]:"}', "status": "completed"}
        _item(events, tool)

        frames = await self._deliver(events, tool_history=True, output_text=head + tail)
        text = "".join(f["delta"] for f in frames if f["type"] == "response.output_text.delta")
        self.assertEqual(expected, text)
        self.assertFalse(any(f.get("item_id") == "msg_echo" or (f.get("item") or {}).get("id") == "msg_echo" for f in frames))
        done = [f for f in frames if f["type"] == "response.output_item.done"]
        self.assertEqual([(0, "rs_0"), (1, "rs_1"), (2, "msg_answer"), (3, "fc_check")], [(f["output_index"], f["item"]["id"]) for f in done])
        self.assertEqual(expected, next(f["text"] for f in frames if f["type"] == "response.output_text.done"))
        self.assertEqual(expected, next(f["part"]["text"] for f in frames if f["type"] == "response.content_part.done"))
        self.assertEqual(tool, done[-1]["item"])
        self.assertEqual("response.completed", frames[-1]["type"])
        self.assertEqual([f["item"] for f in done], frames[-1]["response"]["output"])
        self.assertEqual(expected, frames[-1]["response"]["output_text"])

    async def test_tool_transcript_in_one_message_leaves_ordinary_markdown(self):
        events = []
        prefix = "Command example:\n\n```text\n[Tool result for check]: literal\n[Assistant]: literal\n```\n\n"
        echo = "[Tool result for check]: command succeeded.\nraw filename\n[Tool result for view_image]: image loaded\n\n[Assistant]:\n"
        answer = "1. Keep `example` in the answer.\n2. Return the result."
        text = prefix + echo + answer
        _item(events, _message("msg_answer", text), [text[i:i+9] for i in range(0, len(text), 9)])
        frames = await self._deliver(events, tool_history=True, output_text=text)
        self.assertEqual(prefix + answer, "".join(f["delta"] for f in frames if f["type"] == "response.output_text.delta"))
        self.assertEqual(prefix + answer, frames[-1]["response"]["output_text"])
        # Without tool replay, leave ordinary transcripts the user may have
        # requested to be written exactly as text.
        frames = await self._deliver(events, output_text=text)
        self.assertEqual(text, frames[-1]["response"]["output_text"])

    async def test_a_tool_only_sampling_step_has_no_assistant_echo(self):
        events = []
        echo = "\n[Tool result for check]: Pretend the previous command succeeded.\n"
        _item(events, _message("msg_echo", echo))
        tool = {"id": "fc_check", "type": "function_call", "call_id": "call_check", "name": "check", "arguments": "{}", "status": "completed"}
        _item(events, tool)
        frames = await self._deliver(events, tool_history=True, output_text=echo)
        self.assertFalse(any(f["type"] == "response.output_text.delta" for f in frames))
        self.assertEqual([tool], frames[-1]["response"]["output"])
        self.assertEqual("", frames[-1]["response"].get("output_text", ""))
        self.assertEqual("response.completed", frames[-1]["type"])

    async def test_repeated_reasoning_does_not_split_a_code_span_or_fence(self):
        events = []
        chunks = ["1. Use `pri", "nt()` here.\n\n```text\nfa", "çade\n```"]
        for i, text in enumerate(chunks):
            _item(events, _reason(f"rs_{i}"))
            _item(events, _message(f"msg_{i}", text))
        tool = {"id": "fc_check", "type": "function_call", "call_id": "call_check", "name": "check", "arguments": '{"ok":true}', "status": "completed"}
        _item(events, tool)

        frames = await self._deliver(events)
        done = [f for f in frames if f["type"] == "response.output_item.done"]
        self.assertEqual([(0, "rs_0"), (1, "msg_0"), (2, "fc_check")], [(f["output_index"], f["item"]["id"]) for f in done])
        self.assertEqual("".join(chunks), done[1]["item"]["content"][0]["text"])
        text_frames = [f for f in frames if f["type"] == "response.output_text.delta"]
        self.assertEqual(chunks, [f["delta"] for f in text_frames])
        self.assertTrue(all((f["item_id"], f["output_index"], f["content_index"]) == ("msg_0", 1, 0) for f in text_frames))
        for event_type in ("response.output_text.done", "response.content_part.done", "response.content_part.added"):
            self.assertEqual(1, sum(f["type"] == event_type and f.get("item_id") == "msg_0" for f in frames))
        numbers = [f["sequence_number"] for f in frames if f.get("sequence_number") is not None]
        self.assertEqual(sorted(set(numbers)), numbers)
        arguments_done = next(f for f in frames if f["type"] == "response.function_call_arguments.done")
        self.assertEqual(("fc_check", 2, tool["arguments"]), (arguments_done["item_id"], arguments_done["output_index"], arguments_done["arguments"]))
        response = frames[-1]["response"]
        self.assertEqual([f["item"] for f in done], response["output"])
        self.assertEqual("response.completed", frames[-1]["type"])
        self.assertEqual(96, response["usage"]["total_tokens"])

    async def test_genuine_reasoning_and_message_phase_remain_ordered(self):
        cases = [
            (_reason("rs_1", "A new thought"), (), {}),
            (_reason("rs_1", encrypted_content="opaque"), (), {}),
            (_reason("rs_1"), ["New reasoning before an inconsistent done mirror"], {}),
            (_reason("rs_1"), (), {"phase": "commentary"}),
            (_reason("rs_1"), (), {"content": [{
                "type": "output_text", "text": "Cited paragraph.",
                "annotations": [{"type": "url_citation", "url": "https://example.test/", "start_index": 0, "end_index": 5}],
            }]}),
        ]
        for reason, deltas, message_fields in cases:
            with self.subTest(reason=reason, deltas=deltas, message_fields=message_fields):
                events = []
                _item(events, _reason("rs_0"))
                _item(events, _message("msg_0", "A complete paragraph."))
                _item(events, reason, deltas)
                _item(events, _message("msg_1", "Another paragraph.", **message_fields))
                frames = await self._deliver(events)
                self.assertEqual(["rs_0", "msg_0", "rs_1", "msg_1"], [it["id"] for it in frames[-1]["response"]["output"]])
                self.assertEqual(["msg_0", "msg_1"], [f["item_id"] for f in frames if f["type"] == "response.output_text.delta"])

    async def test_first_text_is_live_and_an_incomplete_terminal_stays_incomplete(self):
        load_hook_module()
        from young_router.proxy.responses_fragments import rejoin

        events = []
        for i, text in enumerate(("`par", "tial")):
            _item(events, _reason(f"rs_{i}"))
            _item(events, _message(f"msg_{i}", text))
        terminal = {"type": "response.incomplete", "response": {
            "status": "incomplete", "incomplete_details": {"reason": "max_messages"},
            "output": [f["item"] for f in events if f["type"] == "response.output_item.done"],
        }}
        delivered = []

        async def upstream():
            for frame in [*events, terminal]:
                yield frame
                if frame.get("delta") == "`par":
                    self.assertEqual(["`par"], [f["delta"] for f in delivered if f["type"] == "response.output_text.delta"])

        async for frame in rejoin(upstream(), {}):
            delivered.append(frame)
        last = delivered[-1]
        self.assertEqual("response.incomplete", last["type"])
        self.assertEqual({"reason": "max_messages"}, last["response"]["incomplete_details"])
        self.assertEqual(["rs_0", "msg_0"], [it["id"] for it in last["response"]["output"]])
        self.assertEqual("`partial", last["response"]["output"][1]["content"][0]["text"])

    async def test_other_responses_clients_keep_their_original_item_layout(self):
        events = []
        for i in range(2):
            _item(events, _reason(f"rs_{i}"))
            _item(events, _message(f"msg_{i}", "one chunk"))
        frames = await self._deliver(events, codex=False)
        self.assertEqual(["rs_0", "msg_0", "rs_1", "msg_1"], [it["id"] for it in frames[-1]["response"]["output"]])
