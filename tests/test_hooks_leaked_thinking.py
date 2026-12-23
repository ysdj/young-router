from __future__ import annotations

import copy

from hook_test_utils import HookTestCase, jsonable_stream_chunk, load_hook_module


LEAKED = (
    "User had Google tabs already. We can use their existing Google search tab to search queries, "
    "but careful not altering? Read-only lookup okay; can create own tab in Chrome extension or IAB. "
    "We can navigate existing search? Better create new Chrome tab via browser tabs new, but easier "
    "CUA. Use gtab goto search query maybe modifies user tab (not ideal), but it's already user's "
    "search. Could create browser new tab. CUA getState has browser ID 3. "
    "`let b=await agent.browsers.get('3')`? agent global in persistent REPL. Could browser.tabs.new() "
    "and goto google. Let's use. Search specific phrase with snippets. Need sources.\n\n"
    "Potential key data in IPO prospectus PDF. HKEX listing document likely has trial details with "
    "safety. Search within PDF for NCT05803018 and gynecologic data. Download PDF via curl from URL "
    "then pdftotext. Great. It is 2026-08-06, likely updated prospectus with clinical data cutoff. "
    "User asks全网搜. This may be a goldmine. Let's download and inspect."
)

# Live 2026-12-24, deepseek-v4.1-flash on hanbao, delivered as phase=commentary
# right before an ``exec`` custom tool call.
LEAKED_UPLOAD = (
    "The tool output shows the upload API. I need to upload my two local files: target_face.png and "
    "source_clip.mp4. I can use the 888API key from config (api_key for the 888api provider). I must "
    "keep it in memory and not print it.\n\n"
    "Let me first look at the source clip to see what it looks like, and check the config for the "
    "888api key field.\n\n"
    "Plan:\n1. View source_clip contact sheet.\n2. Upload target_face.png and source_clip.mp4 to the "
    "reference-upload endpoints.\n3. Submit the edit test to the local gateway.\n"
)


def _item(events, item, deltas=()):
    index = sum(e["type"] == "response.output_item.done" for e in events)
    key = {"output_index": index, "item_id": item["id"]}
    opening = {**item, "status": "in_progress"}
    for field in ("summary", "content"):
        if field in opening:
            opening[field] = []
    events.append({"type": "response.output_item.added", "output_index": index, "item": opening})
    if item["type"] == "reasoning":
        text = item["summary"][0]["text"]
        for fragment in deltas or [text]:
            events.append({"type": "response.reasoning_summary_text.delta", **key, "summary_index": 0, "delta": fragment})
        events.append({"type": "response.reasoning_summary_text.done", **key, "summary_index": 0, "text": text})
    elif item["type"] == "message":
        part = item["content"][0]
        key["content_index"] = 0
        events.append({"type": "response.content_part.added", **key, "part": {**part, "text": ""}})
        for fragment in deltas or [part["text"]]:
            events.append({"type": "response.output_text.delta", **key, "delta": fragment})
        events.append({"type": "response.output_text.done", **key, "text": part["text"]})
        events.append({"type": "response.content_part.done", **key, "part": part})
    elif item["type"] == "function_call":
        events.append({"type": "response.function_call_arguments.delta", **key, "delta": item["arguments"]})
        events.append({"type": "response.function_call_arguments.done", **key, "arguments": item["arguments"]})
    events.append({"type": "response.output_item.done", "output_index": index, "item": item})


def _reason(item_id, text="Organizing sources", **extra):
    return {"id": item_id, "type": "reasoning", "status": "completed",
            "summary": [{"type": "summary_text", "text": text}], **extra}


def _message(item_id, text, **extra):
    return {"id": item_id, "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}], **extra}


def _call(item_id="fc_exec", call_id="call_exec"):
    return {"id": item_id, "type": "function_call", "call_id": call_id, "name": "exec",
            "arguments": '{"cmd":"ls"}', "status": "completed"}


class LeakedThinkingTests(HookTestCase):
    async def _deliver(self, events, *, codex=True, output_text=None):
        hooks, _ = load_hook_module()
        response = {
            "id": "resp_fixture", "object": "response", "status": "completed", "model": "fixture",
            "output": [e["item"] for e in events if e["type"] == "response.output_item.done"],
            "usage": {"input_tokens": 32, "output_tokens": 64, "total_tokens": 96},
        }
        created = {**response, "status": "in_progress", "output": [], "usage": None}
        if output_text is not None:
            response["output_text"] = output_text

        async def upstream():
            frames = [{"type": "response.created", "response": created}, *events,
                      {"type": "response.completed", "response": response}]
            for sequence_number, frame in enumerate(frames):
                yield copy.deepcopy({**frame, "sequence_number": sequence_number})

        request = {
            "model": "fixture", "input": [
                {"role": "user", "content": "查一下 NCT05803018"},
                {"type": "function_call", "call_id": "call_prior", "name": "exec", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "call_prior", "output": "ok"},
            ],
            "stream": True, "reasoning": {"summary": "detailed"},
            "proxy_server_request": {"path": "/v1/responses",
                                     "headers": {"originator": "codex_cli_rs" if codex else "other"}},
            "litellm_metadata": {"stream_keepalive_interval_seconds": 0},
        }
        return [jsonable_stream_chunk(e) async for e in hooks.YoungRouterHook().async_post_call_streaming_iterator_hook(None, upstream(), request)]

    def test_leaked_planning_openers_match_live_messages(self):
        hooks, _ = load_hook_module()
        for text in (
            LEAKED,
            "  The user's added requirement likely refers to Finder's file list: after 上一级 ...",
            "Let me look at the documents names and what antigravity state exists in runtime-state.db.",
            "Now let me quantify before and decide the concrete deletion list.",
            "Now let me look into the UURemote logs.",
            "Let's inspect original config generation and actual local config.",
            "Need inspect config `extra_headers` sources.",
            "Now I need to simplify the awkward opaque_document_tokens function.",
            "We need the trial's Grade>=3 numbers before answering.",
            "OK, let me check what the response item looks like.",
            LEAKED_UPLOAD,
        ):
            with self.subTest(text=text[:40]):
                self.assertTrue(hooks._leaked_planning_text(text))

        for text in (
            "我会先核对 NCT05803018 对应的药物、瘤种和临床阶段。",
            "I'll start by inspecting the current routes.rs public-model inspector.",
            "The live Antigravity bridge confirms the root cause: it publishes deepseek-v4.1-flash.",
            "We’ve added four more behaviors from the original streaming suite.",
            "Now Yarn succeeded with Node 22, but verifyVendor failed.",
            "User-facing text should keep its Markdown.",
            "## User request\n\nUse the local workflow and investigate the trial.",
            "他说 \"Let me check\" 只是引用，这句话不是计划草稿。",
            "The tool output shows three failures in the parser.",
            "The tool output shows the upload API. I need to upload the clip.",
            "The output shows the build is green.",
            "The docs say the endpoint needs a bearer token.",
        ):
            with self.subTest(text=text[:40]):
                self.assertFalse(hooks._leaked_planning_text(text))

    def test_leaked_planning_prefix_holds_only_while_it_can_still_become_one(self):
        hooks, _ = load_hook_module()
        for text in (
            "L", "Let m", "Now l", "The u", "User ha", "Need ins", "OK, let",
            "The tool out", "Tool out", "The output sh", "The docs sa",
        ):
            with self.subTest(partial=text):
                self.assertTrue(hooks._leaked_planning_text(text, partial=True))
        for text in ("Let it", "The live", "I'll st", "Now Yarn", "User-facing", "Needle"):
            with self.subTest(partial=text):
                self.assertFalse(hooks._leaked_planning_text(text, partial=True))

    async def test_leaked_planning_before_a_call_never_reaches_the_client(self):
        events = []
        _item(events, _reason("rs_0"))
        _item(events, _message("msg_leak", LEAKED), [LEAKED[i:i + 23] for i in range(0, len(LEAKED), 23)])
        call = _call()
        _item(events, call)

        frames = await self._deliver(events, output_text=LEAKED)
        self.assertFalse(any(
            frame.get("item_id") == "msg_leak" or (frame.get("item") or {}).get("id") == "msg_leak"
            for frame in frames
        ))
        self.assertFalse(any(frame["type"] == "response.output_text.delta" for frame in frames))
        done = [f for f in frames if f["type"] == "response.output_item.done"]
        self.assertEqual([(0, "rs_0"), (1, "fc_exec")],
                         [(f["output_index"], f["item"]["id"]) for f in done])
        added_call = next(
            f for f in frames
            if f["type"] == "response.output_item.added" and f["item"]["id"] == "fc_exec"
        )
        self.assertEqual(1, added_call["output_index"])
        terminal = frames[-1]
        self.assertEqual("response.completed", terminal["type"])
        self.assertEqual([f["item"] for f in done], terminal["response"]["output"])
        self.assertFalse(terminal["response"].get("output_text"))

    async def test_leaked_prose_without_a_following_call_is_delivered(self):
        events = []
        _item(events, _message("msg_answer", LEAKED), [LEAKED[:9], LEAKED[9:]])
        frames = await self._deliver(events, output_text=LEAKED)
        self.assertEqual(LEAKED, "".join(f["delta"] for f in frames if f["type"] == "response.output_text.delta"))
        self.assertEqual(LEAKED, frames[-1]["response"]["output_text"])

    async def test_ordinary_progress_and_report_openings_are_kept(self):
        for text in (
            "我会先核对 NCT05803018 对应的药物、瘤种和临床阶段，再交叉查找血液学不良事件。",
            "I'll start by inspecting the current routes.rs public-model inspector.",
            "The live Antigravity bridge confirms the root cause: it publishes deepseek-v4.1-flash.",
            "Two subagents finished with verified results; I found fresh uncommitted changes in the repo.",
        ):
            with self.subTest(text=text[:36]):
                events = []
                _item(events, _message("msg_progress", text), [text[:7], text[7:]])
                _item(events, _call())
                frames = await self._deliver(events, output_text=text)
                deltas = "".join(f["delta"] for f in frames if f["type"] == "response.output_text.delta")
                self.assertEqual(text, deltas)

    async def test_placeholder_content_does_not_hide_ordinary_progress(self):
        text = "我会先核对 NCT05803018 对应的药物、瘤种和临床阶段。"
        message = _message("msg_progress", text)
        events = [{"type": "response.output_item.added", "output_index": 0,
                   "item": {**message, "status": "in_progress",
                            "content": [{"type": "output_text", "text": "", "annotations": []}]}}]
        key = {"output_index": 0, "item_id": "msg_progress", "content_index": 0}
        events.append({"type": "response.content_part.added", **key,
                       "part": {"type": "output_text", "text": "", "annotations": []}})
        events.append({"type": "response.output_text.delta", **key, "delta": text})
        events.append({"type": "response.output_text.done", **key, "text": text})
        events.append({"type": "response.content_part.done", **key, "part": message["content"][0]})
        events.append({"type": "response.output_item.done", "output_index": 0, "item": message})
        _item(events, _call())

        frames = await self._deliver(events, output_text=text)
        deltas = "".join(f["delta"] for f in frames if f["type"] == "response.output_text.delta")
        self.assertEqual(text, deltas)
        self.assertEqual("response.completed", frames[-1]["type"])
        self.assertEqual([message, _call()], frames[-1]["response"]["output"])

    async def test_leaked_planning_is_dropped_when_the_call_opens_before_the_message_closes(self):
        # hanbao's deepseek-v4.1-flash stream (live 2026-12-23) opened the
        # following call before the message item closed: the call added frame
        # sits between the last text delta and output_text.done.
        events = []
        _item(events, _reason("rs_0"))
        message = _message("msg_leak", LEAKED)
        call = _call()
        events.append({"type": "response.output_item.added", "output_index": 1,
                       "item": {**message, "status": "in_progress",
                                "content": [{"type": "output_text", "text": "", "annotations": []}]}})
        key = {"output_index": 1, "item_id": "msg_leak", "content_index": 0}
        events.append({"type": "response.content_part.added", **key,
                       "part": {"type": "output_text", "text": "", "annotations": []}})
        for i in range(0, len(LEAKED), 23):
            events.append({"type": "response.output_text.delta", **key, "delta": LEAKED[i:i + 23]})
        events.append({"type": "response.output_item.added", "output_index": 2,
                       "item": {**call, "status": "in_progress", "arguments": ""}})
        events.append({"type": "response.function_call_arguments.delta", "output_index": 2,
                       "item_id": "fc_exec", "delta": call["arguments"]})
        events.append({"type": "response.output_text.done", **key, "text": LEAKED})
        events.append({"type": "response.content_part.done", **key, "part": message["content"][0]})
        events.append({"type": "response.output_item.done", "output_index": 1, "item": message})
        events.append({"type": "response.function_call_arguments.done", "output_index": 2,
                       "item_id": "fc_exec", "arguments": call["arguments"]})
        events.append({"type": "response.output_item.done", "output_index": 2, "item": call})

        frames = await self._deliver(events, output_text=LEAKED)
        self.assertFalse(any(
            frame.get("item_id") == "msg_leak" or (frame.get("item") or {}).get("id") == "msg_leak"
            for frame in frames
        ))
        self.assertFalse(any(frame["type"] == "response.output_text.delta" for frame in frames))
        added_call = next(
            f for f in frames
            if f["type"] == "response.output_item.added" and f["item"]["id"] == "fc_exec"
        )
        self.assertEqual(1, added_call["output_index"])
        terminal = frames[-1]
        self.assertEqual("response.completed", terminal["type"])
        self.assertEqual(["rs_0", "fc_exec"],
                         [item["id"] for item in terminal["response"]["output"]])
        self.assertFalse(terminal["response"].get("output_text"))

    def test_replayed_leaked_progress_is_removed_but_other_commentary_stays(self):
        hooks, _ = load_hook_module()
        call = {"type": "function_call", "name": "exec", "call_id": "call_exec", "arguments": "{}"}
        output = {"type": "function_call_output", "call_id": "call_exec", "output": "ok"}
        leaked = _message("msg_leak", LEAKED, phase="commentary")
        leaked_unphased = _message("msg_leak2", LEAKED)
        progress = _message("msg_progress", "已确认 NCT 登记页没有分级数据，继续查论文。", phase="commentary")
        items = [leaked, call, output, leaked_unphased, call, output, progress, call, output]
        request = {
            "input": items, "stream": True,
            "proxy_server_request": {"path": "/v1/responses", "headers": {"originator": "codex_cli_rs"}},
        }
        clean = hooks._with_replayed_tool_control_transcripts_removed(request)
        self.assertEqual([call, output, call, output, progress, call, output], clean["input"])
        self.assertEqual(9, len(request["input"]))

    async def test_commentary_phase_leak_is_dropped_when_the_call_opens_first(self):
        # Live 2026-12-24: the leaked note carried phase="commentary" and the
        # upstream opened the exec custom_tool_call before the message closed.
        events = []
        _item(events, _reason("rs_0"))
        message = _message("msg_leak", LEAKED_UPLOAD, phase="commentary")
        call = {
            "id": "ctc_exec", "type": "custom_tool_call", "call_id": "call_exec",
            "name": "exec", "input": "ls", "status": "completed",
        }
        events.append({"type": "response.output_item.added", "output_index": 1,
                       "item": {**message, "status": "in_progress",
                                "content": [{"type": "output_text", "text": "", "annotations": []}]}})
        key = {"output_index": 1, "item_id": "msg_leak", "content_index": 0}
        events.append({"type": "response.content_part.added", **key,
                       "part": {"type": "output_text", "text": "", "annotations": []}})
        for i in range(0, len(LEAKED_UPLOAD), 29):
            events.append({"type": "response.output_text.delta", **key, "delta": LEAKED_UPLOAD[i:i + 29]})
        events.append({"type": "response.output_item.added", "output_index": 2,
                       "item": {**call, "status": "in_progress", "input": ""}})
        events.append({"type": "response.custom_tool_call_input.delta", "output_index": 2,
                       "item_id": "ctc_exec", "delta": call["input"]})
        events.append({"type": "response.output_text.done", **key, "text": LEAKED_UPLOAD})
        events.append({"type": "response.content_part.done", **key, "part": message["content"][0]})
        events.append({"type": "response.output_item.done", "output_index": 1, "item": message})
        events.append({"type": "response.custom_tool_call_input.done", "output_index": 2,
                       "item_id": "ctc_exec", "input": call["input"]})
        events.append({"type": "response.output_item.done", "output_index": 2, "item": call})

        frames = await self._deliver(events, output_text=LEAKED_UPLOAD)
        self.assertFalse(any(
            frame.get("item_id") == "msg_leak" or (frame.get("item") or {}).get("id") == "msg_leak"
            for frame in frames
        ))
        self.assertFalse(any(frame["type"] == "response.output_text.delta" for frame in frames))
        added_call = next(
            f for f in frames
            if f["type"] == "response.output_item.added" and f["item"]["id"] == "ctc_exec"
        )
        self.assertEqual(1, added_call["output_index"])
        terminal = frames[-1]
        self.assertEqual("response.completed", terminal["type"])
        self.assertEqual(["rs_0", "ctc_exec"],
                         [item["id"] for item in terminal["response"]["output"]])
        self.assertFalse(terminal["response"].get("output_text"))

    async def test_commentary_phase_leak_is_dropped_when_the_message_closes_first(self):
        events = []
        _item(events, _reason("rs_0"))
        message = _message("msg_leak", LEAKED_UPLOAD, phase="commentary")
        _item(events, message, [LEAKED_UPLOAD[i:i + 31] for i in range(0, len(LEAKED_UPLOAD), 31)])
        _item(events, _call())

        frames = await self._deliver(events, output_text=LEAKED_UPLOAD)
        self.assertFalse(any(
            frame.get("item_id") == "msg_leak" or (frame.get("item") or {}).get("id") == "msg_leak"
            for frame in frames
        ))
        self.assertFalse(any(frame["type"] == "response.output_text.delta" for frame in frames))
        terminal = frames[-1]
        self.assertEqual(["rs_0", "fc_exec"],
                         [item["id"] for item in terminal["response"]["output"]])
        self.assertFalse(terminal["response"].get("output_text"))

    async def test_commentary_phase_progress_and_observation_still_stream(self):
        for text in (
            "Checking the sample status.",
            "The tool output shows three failures in the parser.",
            "The output shows the build is green.",
        ):
            with self.subTest(text=text[:36]):
                events = []
                _item(events, _message("msg_progress", text, phase="commentary"), [text[:9], text[9:]])
                _item(events, _call())
                frames = await self._deliver(events, output_text=text)
                deltas = "".join(f["delta"] for f in frames if f["type"] == "response.output_text.delta")
                self.assertEqual(text, deltas)
