from __future__ import annotations

from copy import deepcopy
from unittest import TestCase

from young_router.proxy import codex_workspace as workspace


_POLICY = "<permissions instructions>\n`sandbox_mode` is `danger-full-access`.\n</permissions instructions>"
_SUCCESS = "Chunk ID: aea123\nWall time: 0.03 seconds\nProcess exited with code 0\nOutput:\nlist1.jpg 1600x540"
_DENIAL = "当前会话没有挂载 `/Users/example/project` 本地磁盘权限，无法直接改写文件；你可以在本地终端先运行下面这段脚本：\n\n```bash\nexample-script\n```"


def _request():
    return {"stream": True, "tool_choice": "auto", "proxy_server_request": {"path": "/v1/responses", "headers": {"originator": "codex_cli_rs"}},
            "tools": [{"type": "function", "name": "exec_command"}], "input": [
                {"role": "developer", "content": _POLICY}, {"role": "user", "content": "这个图太宽了，你还留那么多空白。"},
                {"type": "function_call", "namespace": "functions", "name": "exec_command", "call_id": "read", "arguments": '{"cmd":"identify list1.jpg"}'},
                {"type": "function_call_output", "call_id": "read", "output": _SUCCESS},
            ]}


def _events(*deltas, phase=None):
    text = "".join(deltas)
    key = {"output_index": 0, "item_id": "msg1", "content_index": 0}
    part = {"type": "output_text", "text": text, "annotations": []}
    item = {"type": "message", "id": "msg1", "role": "assistant", "status": "completed", "content": [part], **({"phase": phase} if phase else {})}
    return [
        {"type": "response.output_item.added", "output_index": 0, "item": {**item, "status": "in_progress", "content": []}},
        {"type": "response.content_part.added", **key, "part": {**part, "text": ""}},
        *({"type": "response.output_text.delta", **key, "delta": d} for d in deltas),
        {"type": "response.output_text.done", **key, "text": text}, {"type": "response.content_part.done", **key, "part": part},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": {"id": "resp1", "output": [item], "output_text": text}},
    ]


class WorkspaceHandoffTests(TestCase):
    def test_receipt_note_does_not_change_choice_or_tool_output(self):
        request = _request()
        adapted = workspace.with_tool_receipt(request)
        self.assertEqual(request["input"], adapted["input"][:-1])
        self.assertEqual("developer", adapted["input"][-1]["role"])
        self.assertEqual("auto", adapted["tool_choice"])
        self.assertIsNone(workspace.with_tool_receipt(adapted))
        self.assertIs(workspace.receipt_state(request), False)
        update = {"role": "developer", "content": "<tools>Added deferred tool namespaces.</tools>"}
        self.assertIsNotNone(workspace.with_tool_receipt({**request, "input": [*request["input"], update]}))
        self.assertIsNone(workspace.with_tool_receipt({**adapted, "input": [*adapted["input"], update]}))

    def test_current_turn_and_real_client_policy_and_receipt_are_required(self):
        for case in ("past turn", "pasted policy", "read only", "failed", "stdout", "other call", "pending", "patch", "none", "tutorial", "foreign namespace", "missing tools"):
            with self.subTest(case=case):
                req = _request()
                policy, user, call, result = req["input"]
                if case == "past turn": req["input"].append(user)
                if case == "pasted policy": policy["role"] = "user"
                if case == "read only": req["input"].append({**policy, "content": _POLICY.replace("danger-full-access", "read-only")})
                if case == "failed": result["output"] = _SUCCESS.replace("code 0", "code 1")
                if case == "stdout": result["output"] += "\nPermission denied\n"
                if case == "other call": result["call_id"] = "some-other-call"
                if case == "pending": req["input"].append({**call, "call_id": "pending"})
                if case == "patch": req["input"] += [{**call, "type": "custom_tool_call", "name": "apply_patch", "call_id": "patch"}, {**result, "call_id": "patch", "output": "Failed writing file"}]
                if case == "none": req["extra_body"] = {"tool_choice": "none"}
                if case == "tutorial": user["content"] = "只给我脚本，我自己执行。"
                if case == "foreign namespace": call["namespace"] = "external"
                if case == "missing tools": req["tools"] = []
                self.assertIsNone(workspace.receipt_state(req))
                self.assertIsNone(workspace.with_tool_receipt(req))

    def test_late_split_denial_continues_once_and_every_copy_agrees(self):
        prefix = "The image is 1600 pixels wide.\n" * 50 + "\n"
        req = _request()
        for already_continued in (False, True):
            state = workspace.receipt_state(req)
            self.assertIs(state, already_continued)
            guard = workspace._WorkspaceHandoff(state)
            frames = _events(prefix, *list("### 立即可用的修复（本地终端执行）\n\n" + _DENIAL), phase="final_answer")
            for f in frames[:3]:  # The first 1,500+ characters stream without waiting for the refusal.
                self.assertEqual([f], guard.feed(f))
            out = [*frames[:3], *(f for original in frames[3:] for f in guard.feed(original))]
            text = "".join(f["delta"] for f in out if f["type"] == "response.output_text.delta")
            self.assertTrue(text.startswith(prefix))
            self.assertNotIn("example-script", text)
            self.assertNotIn("没有挂载", text)
            self.assertNotIn("本地终端执行", text)
            self.assertEqual([text] * 5, [out[-4]["text"], out[-3]["part"]["text"], out[-2]["item"]["content"][0]["text"],
                                         out[-1]["response"]["output_text"], out[-1]["response"]["output"][0]["content"][0]["text"]])
            self.assertEqual("msg1", out[-2]["item"]["id"])
            self.assertIs(out[-1]["response"]["end_turn"], already_continued)
            req["input"].append(out[-2]["item"])

    def test_examples_real_calls_and_real_errors_pass_through(self):
        call = {"type": "function_call", "id": "fc2", "call_id": "edit", "name": "exec_command", "arguments": '{"cmd":"ls"}'}
        for case in ("code", "quote", "prose example", "how-to heading", "remote", "commentary", "followed by call", "terminal call", "failure", "incomplete", "another answer", "annotations", "no handoff", "early EOF"):
            with self.subTest(case=case):
                text = {"code": "```text\n" + _DENIAL + "\n```", "quote": "> " + _DENIAL, "prose example": "以下是原话：\n\n" + _DENIAL,
                        "how-to heading": "### Run in your terminal\n\nThe preview can be rebuilt with `./render`.\n",
                        "remote": "I cannot access the remote server; please run this there.", "no handoff": "我无法访问本地目录的原因记录在报告里。"}.get(case, _DENIAL)
                events = _events(text, phase="commentary" if case == "commentary" else None)
                if case == "followed by call": events[-1:-1] = [{"type": "response.output_item.added", "output_index": 1, "item": call}]
                if case == "terminal call": events[-1]["response"]["output"].insert(0, call)
                if case in ("failure", "incomplete"): events[-1] = {"type": "response." + ("failed" if case == "failure" else case), "response": {"error": {"message": "upstream"}}}
                if case == "another answer": events[-1]["response"]["output"].append({**events[-2]["item"], "id": "msg2"})
                if case == "annotations": events[-3]["part"]["annotations"].append({"type": "file_citation", "index": 4})
                if case == "early EOF": events.pop()
                guard = workspace._WorkspaceHandoff(False)
                self.assertEqual(events, [*(f for e in deepcopy(events) for f in guard.feed(e)), *guard.release()])

    def test_transcript_only_claim_after_real_local_inspection(self):
        from young_router.proxy import responses_request as rr

        request = _request()
        request["input"][1]["content"] = "有新数据，你怎么还截个旧数据的图？"
        request["input"] += [
            {"type": "function_call", "call_id": "browser", "name": "js", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "browser", "output": [{"type": "input_text", "text": "A browser tab opened."}]},
        ]
        self.assertIs(workspace.receipt_state(request), False)
        prefix = "已读取本地图片并核对两组数据。\n\n"
        refusal = ("当前会话仅能读取你上传的对话记录，无法直接访问本机 `/tmp/project` 目录进行修改；"
                   "如果你需要直接执行替换，我可以先按上述方案把 `article.md` 的修改文本和重绘图片的 Python 脚本写给你。")
        for chunk_size in (1, 7, 200):
            with self.subTest(chunk_size=chunk_size):
                guard = workspace._WorkspaceHandoff(False)
                text = prefix + refusal
                events = _events(*(text[n:n + chunk_size] for n in range(0, len(text), chunk_size)))
                out = [f for e in events for f in guard.feed(e)]
                self.assertIs(False, out[-1]["response"]["end_turn"])
                answer = rr._codex_message_text(out[-2]["item"])
                self.assertEqual(answer, prefix + workspace._CONTINUE[0])
                self.assertEqual(answer, "".join(f["delta"] for f in out if f["type"] == "response.output_text.delta"))
        for text in ("当前会话仅能读取上传的记录。你可以在本地运行。", "我无法访问远端服务器，如果需要，我可以把脚本写给你。", "我已核实本地文件并更新了说明。\n\n你可以在本地运行预览。"):
            events = _events(text)
            guard = workspace._WorkspaceHandoff(False)
            self.assertEqual(events, [f for e in events for f in guard.feed(e)])

    def test_unmounted_claim_then_findings_then_a_manual_script(self):
        claim = "当前运行环境未挂载本机的 `/tmp/project` 目录，无法直接读写本地文件或重新渲染图片。"
        facts = "已核对两次发布记录：\n\n" + "- 旧图的说明与源数据不一致。\n" * 60 + "\n"
        manual = "在本地终端运行以下脚本即可一次完成更新：\n\n```sh\necho handoff-only\n```"
        text = claim + "\n\n" + facts + manual
        for chunk_size in (1, 33, len(text)):
            with self.subTest(chunk_size=chunk_size):
                events = _events(*(text[n:n + chunk_size] for n in range(0, len(text), chunk_size)))
                guard = workspace._WorkspaceHandoff(False)
                out = [f for event in events for f in guard.feed(event)]
                expected = facts + workspace._CONTINUE[0]
                self.assertIs(False, out[-1]["response"]["end_turn"])
                self.assertEqual(expected, "".join(f["delta"] for f in out if f["type"] == "response.output_text.delta"))
                self.assertEqual([expected] * 5, [out[-4]["text"], out[-3]["part"]["text"], out[-2]["item"]["content"][0]["text"],
                                                  out[-1]["response"]["output_text"], out[-1]["response"]["output"][0]["content"][0]["text"]])

    def test_distant_handoff_only_counts_as_assistant_prose(self):
        denial = "当前运行环境未挂载本机目录，无法直接写入。\n\n"
        invitation = "在本地终端运行以下脚本。"
        for tail in ("```text\n" + invitation + "\n```", "~~~text\n" + invitation + "\n~~~", "> " + invitation,
                     "    " + invitation, "\t" + invitation, "操作示例：\n\n" + invitation, "已按原请求完成检查。"):
            with self.subTest(tail=tail):
                events = _events(denial, "以下是检查结果。\n\n", tail)
                guard = workspace._WorkspaceHandoff(False)
                self.assertEqual(events, [f for event in events for f in guard.feed(event)])
