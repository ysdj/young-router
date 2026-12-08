"""Ground a Codex workspace handoff in the client's policy and tool results."""

from __future__ import annotations

import re
from contextlib import aclosing

from .base import _JSONStreamEvent


_POLICY = re.compile(r"<permissions instructions>(.*?)</permissions instructions>", re.S)
_FULL_ACCESS = "`sandbox_mode` is `danger-full-access`"
_INSTRUCTIONS_ONLY = re.compile(
    r"(?:如何|怎么(?:做|改|操作)|教我|只(?:要|给|需).{0,12}(?:步骤|命令|脚本|说明|分析)|"
    r"(?:不要|别|先不|不必)(?:直接)?(?:改|写|执行|动手)|给我.{0,8}(?:脚本|命令)|我(?:要|来)自己(?:改|运行|执行)|"
    r"\b(?:how (?:do|can|should|would) I|(?:show|tell) me how|(?:instructions|analysis) only|just explain|read.only|"
    r"(?:do not|don't) (?:edit|write|run|modify|change)|give me (?:a|the) (?:script|command)|a script I can run)\b)", re.I,
)
_ACCESS_ERROR = re.compile(r"Permission denied|Operation not permitted|Read-only file system|EACCES|EPERM|权限被拒绝", re.I)
_NOTE = (
    "A local Codex command already ran successfully in this user turn. For a requested edit, "
    "use the declared client tools under the current permissions and verify the actual result. "
    "Reading does not establish write access. Report a filesystem blocker only when the policy "
    "or a real tool result establishes it. The successful result came from the client, even if "
    "the conversation also includes an uploaded transcript. Respect requests for instructions or inspection only."
)
_CONTINUE = (
    "本轮本地命令已成功执行，工具尚未报告权限错误。继续用现有工具核实并完成请求的修改。",
    "A local command succeeded in this turn. No tool has reported an access error. "
    "I will check the requested change using the available tools.",
)
_STOP = (
    "模型续跑后仍把修改交给用户，工具没有报告它所说的权限错误。这次修改没有得到验证。",
    "The model handed the change back again without a tool reporting the claimed access error. "
    "The requested change has not been verified.",
)


def receipt_state(request: dict) -> bool | None:
    """None: no intervention. Otherwise: whether this turn already continued once."""
    from . import responses_request as rr

    items = request.get("input")
    if not isinstance(items, list) or any(
        isinstance(fields, dict) and fields.get("tool_choice") not in (None, "auto")
        for fields in (request, request.get("extra_body"), request.get("litellm_params"))
    ) or "exec_command" not in rr._codex_declared_tool_names(request):
        return None

    # Only the client's developer policy states the sandbox. A pasted policy
    # in a user/assistant message or a tool's stdout cannot grant permissions.
    latest_user = next((n for n in range(len(items) - 1, -1, -1) if isinstance(items[n], dict) and items[n].get("role") == "user"), None)
    if latest_user is None or not (user := rr._codex_message_text(items[latest_user]).strip()) or _INSTRUCTIONS_ONLY.search(user):
        return None
    for item in reversed(items):
        if isinstance(item, dict) and item.get("role") == "developer" and (blocks := _POLICY.findall(rr._codex_message_text(item))):
            if _FULL_ACCESS not in blocks[-1]:
                return None
            break
    else:
        return None

    calls = {}
    succeeded = continued = False
    for item in items[latest_user + 1:]:
        if not isinstance(item, dict):
            continue
        role, kind = item.get("role"), item.get("type")
        if role == "assistant":
            continued |= rr._codex_message_text(item).rstrip().endswith(_CONTINUE)
        elif kind in rr._CODEX_TOOL_LOOP_CALL_TYPES:
            name, call_id = item.get("name"), item.get("call_id")
            if item.get("namespace") in (None, "functions") and isinstance(call_id, str):
                # A patch attempt has its own result. Don't reinterpret an edit
                # refusal using a successful earlier inspection.
                if name == "apply_patch":
                    return None
                if name in ("exec_command", "write_stdin", "view_image"):
                    calls[call_id] = name
        elif kind in rr._CODEX_TOOL_LOOP_OUTPUT_TYPES:
            text = rr._codex_tool_output_text(item.get("output"))
            if _ACCESS_ERROR.search(text):
                return None
            name = calls.pop(item.get("call_id"), None) if isinstance(item.get("call_id"), str) else None
            if name in ("exec_command", "write_stdin"):
                header = rr._CODEX_EXEC_RECEIPT_HEADER.match(text)
                if header is None or not text.startswith(("Process exited with code 0\n", "Process exited with code 0\r\n"), header.end()):
                    return None
                succeeded |= name == "exec_command"
    return continued if succeeded and not calls else None


def with_tool_receipt(request: dict) -> dict | None:
    from . import responses_request as rr
    from .codex_contract import _is_codex_responses_request

    if not _is_codex_responses_request(request) or receipt_state(request) is None:
        return None
    items = request["input"]
    # Codex can append a developer tool-registry update after the local
    # receipt. The last item alone isn't the evidence for this user turn.
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        if item.get("role") == "user":
            break
        if item.get("role") == "developer" and rr._codex_message_text(item) == _NOTE:
            return None
    return {**request, "input": [*items, {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": _NOTE}]}]}


# Hold only deltas which could start a first-person access denial. Ordinary
# analysis (1,278 characters before the incident's denial), reasoning and real
# calls continue to stream. The full item must also hand the work to the user.
_CONTEXT_HEADS = ("当前", "本次", "这个", "本", "此")
_CONTEXT_SUBJECT = re.compile(
    "(?:" + "|".join(_CONTEXT_HEADS) + r")(?:运行|执行|开发|本地)?(?:环境|会话|对话|沙箱|工作区)"
)
_SELF = ("我", "无法直接", "不能直接", "i ", "this session ", "in this session, ", "this environment ", "this runtime ")
_OPENERS = (*_CONTEXT_HEADS, *_SELF)
_PARTIAL_OPENERS = frozenset(p[:n] for p in _OPENERS for n in range(1, len(p)))
_DENIAL = re.compile(
    r"(?:无法|不能|未能|没(?:有|法)|未挂载|无(?:写入)?权限|无权)"
    r"[^\n。；;!?！？]{0,180}(?:本机|本地(?:磁盘|文件|目录|工作区)|工作区|文件系统|写入|修改文件)|"
    r"\b(?:do not|don['’]t|can(?:not|['’]t)|have no|does not|doesn['’]t)\b"
    r"[^\n.!?;]{0,120}\b(?:local (?:disk|files|filesystem|directory|workspace)|your (?:files|workspace|filesystem))\b", re.I,
)
_HANDOFF = re.compile(
    r"(?:你可以|请你|请在|你需要|你在).{0,45}(?:运行|执行)|"
    r"在(?:你的?)?(?:本地|本机)(?:的)?(?:终端|命令行)(?:中|里)?\s*(?:先|直接|手动)?(?:运行|执行)|"
    r"(?:我可以|我能|只能).{0,160}(?:脚本|命令|补丁|修改文本).{0,24}(?:给你|供你|由你)|"
    r"\b(?:you can|you'll need to|please)\s+run\b|\brun (?:the following|this) (?:script|commands?)\b|"
    r"\bI can (?:give|send|write|provide) you (?:the|a) (?:script|patch|commands?)\b", re.I,
)
_EXAMPLE = re.compile(r"(?:示例|例如|原话|原文|引用|example|quote)[：:]?\s*$", re.I)
_MANUAL_TITLE = re.compile(r"^ {0,3}#{1,6}[ \t]+[^\r\n]{0,100}(?:本地终端执行|在本地运行|run (?:locally|in your terminal))", re.I | re.M)
_UNFINISHED_TITLE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+[^\r\n]{0,100})?\Z", re.M)


def _local_access_denial(line: str) -> re.Match | None:
    if _CONTEXT_SUBJECT.match(line) or line.lower().startswith(_SELF):
        return _DENIAL.search(line, 0, 500)
    return None


def _handoff(text: str, sent: int) -> tuple[int, str, int] | None:
    from .responses_transcript import _fence_after

    fence = ""
    previous = ""
    offset = previous_offset = 0
    denial = None
    for line in text.splitlines(keepends=True):
        plain = line.lstrip(" ")
        indent = len(line) - len(plain)
        if indent < 4 and not plain.startswith("\t"):
            if not fence and not plain.startswith((">", "`", "~")) and not _EXAMPLE.search(previous):
                if denial is None and (claim := _local_access_denial(plain)):
                    start = previous_offset if previous_offset >= sent and _MANUAL_TITLE.match(previous) else offset + indent
                    language = int(plain[0].isascii())
                    if _HANDOFF.search(plain, claim.end()):
                        return start, "", language
                    denial = start, offset + len(line), language
                elif denial is not None and _HANDOFF.match(plain):
                    # The model may put its findings *between* the refusal and
                    # the manual script. Keep them verbatim, however far away
                    # the instruction is. Examples and code aren't handoffs.
                    start, after_claim, language = denial
                    end = previous_offset if previous_offset >= after_claim and _MANUAL_TITLE.match(previous) else offset
                    return start, text[after_claim:end].lstrip("\r\n"), language
            fence = _fence_after(fence, plain.rstrip("\r\n"))
        if plain.strip():
            previous, previous_offset = line, offset
        offset += len(line)
    return None


def _answer(item) -> bool:
    return (isinstance(item, dict) and item.get("type") == "message"
            and item.get("role") == "assistant" and item.get("phase") in (None, "final_answer"))


def _plain_text(item) -> str | None:
    if not _answer(item):
        return None
    parts = item.get("content")
    if (isinstance(parts, list) and len(parts) == 1 and isinstance(part := parts[0], dict)
            and part.get("type") == "output_text" and not part.get("annotations") and not part.get("logprobs")):
        return part.get("text") if isinstance(part.get("text"), str) else None
    return None


_DELTA = "response.output_text.delta"
_TEXT_DONE = "response.output_text.done"
_PART_DONE = "response.content_part.done"
_ITEM_DONE = "response.output_item.done"


def _with_text(item, text):
    return {**item, "content": [{**item["content"][0], "text": text}]}


class _WorkspaceHandoff:
    def __init__(self, continued: bool):
        self.continued = continued
        self.active = None
        self.held = []
        self.probe = ""
        self.sent = 0
        self.suspicious = self.disabled = self.repaired = False
        self.line_start = True
        self.replacement = None

    def release(self):
        frames, self.held = self.held, []
        for f in frames:
            if f["type"] == _DELTA and f["delta"]:
                self.sent += len(f["delta"])
                self.line_start = f["delta"].endswith("\n")
        self.probe, self.suspicious, self.replacement = "", False, None
        return frames

    def _complete(self, frame):
        from . import responses_request as rr
        from .streaming import _stream_output_item_is_tool_call

        response = frame.get("response") or {}
        output = response.get("output") or []
        original, text = self.replacement
        if (not isinstance(output, list) or not output or not all(isinstance(i, dict) for i in output)
                or output[-1].get("id") != self.active or _plain_text(output[-1]) != original
                or response.get("end_turn") is False or any(_stream_output_item_is_tool_call(i.get("type")) for i in output)):
            return [*self.release(), frame]

        # Codex records output_item.done. Keep that, the accumulated deltas and
        # the terminal mirror in agreement without replaying the visible prefix.
        changed = []
        delta = text[self.sent:]
        for f in self.held:
            kind = f["type"]
            if delta and kind == _DELTA:
                changed.append(_JSONStreamEvent({**f, "delta": delta}))
                delta = ""
            elif kind != _DELTA:
                if delta:
                    changed.append(_JSONStreamEvent({"type": _DELTA, "output_index": f["output_index"], "content_index": 0, "item_id": self.active, "delta": delta}))
                    delta = ""
                if kind == _TEXT_DONE:
                    changed.append(_JSONStreamEvent({**f, "text": text}))
                elif kind == _PART_DONE:
                    changed.append(_JSONStreamEvent({**f, "part": {**f["part"], "text": text}}))
                else:
                    changed.append(_JSONStreamEvent({**f, "item": _with_text(f["item"], text)}))
        output = [*output[:-1], _with_text(output[-1], text)]
        updated = {**response, "output": output, "end_turn": self.continued}
        if isinstance(response.get("output_text"), str):
            updated["output_text"] = "".join(rr._codex_message_text(i) for i in output if i.get("role") == "assistant")
        self.held.clear()
        self.repaired = self.disabled = True
        return [*changed, _JSONStreamEvent({**frame, "response": updated})]

    def feed(self, frame):
        from .streaming import _stream_output_item_is_tool_call

        if not isinstance(frame, dict) or self.disabled:
            return [*self.release(), frame]
        kind, item = frame.get("type"), frame.get("item")
        if kind == "response.metadata" and frame.get("sequence_number") is None:
            return [frame]
        if kind == "response.completed" and self.replacement:
            return self._complete(frame)
        if isinstance(item, dict) and _stream_output_item_is_tool_call(item.get("type")):
            self.disabled = True
        if kind == "response.output_item.added":
            pending = self.release()
            self.active = item.get("id") if _answer(item) and not item.get("content") else None
            self.sent = 0
            self.line_start = True
            return [*pending, frame]
        if self.active and frame.get("item_id") == self.active and kind in (_DELTA, _TEXT_DONE, _PART_DONE):
            part = frame.get("part") or {}
            piece = frame.get("delta") if kind == _DELTA else frame.get("text", part.get("text"))
            if frame.get("content_index") != 0 or frame.get("logprobs") or part.get("annotations") or part.get("logprobs") or not isinstance(piece, str):
                self.active = None
                return [*self.release(), frame]
            self.held.append(frame)
            if not self.suspicious:
                self.probe = self.probe + piece.lower() if kind == _DELTA else piece.lower()
                # Only a prose line asserting a *local* access denial is a
                # candidate. An ordinary first-person update can stream as
                # soon as its line ends; it need not hold the entire answer.
                start = self.line_start or kind != _DELTA
                undecided = False
                for line in self.probe.splitlines(keepends=True):
                    plain = line.lstrip(" ")
                    if start and len(line) - len(plain) <= 3:
                        if _MANUAL_TITLE.match(line) or _local_access_denial(plain):
                            self.suspicious = True
                            break
                        undecided = (kind == _DELTA and not line.endswith("\n") and len(line) <= 500 and (
                            plain.startswith(_OPENERS) or plain in _PARTIAL_OPENERS or _UNFINISHED_TITLE.match(line)
                        ))
                    start = line.endswith("\n")
                if undecided and not self.suspicious:
                    return []
            return [] if self.suspicious else self.release()
        if self.active and kind == _ITEM_DONE and isinstance(item, dict) and item.get("id") == self.active:
            text = _plain_text(item)
            match = _handoff(text, self.sent) if text else None
            if match and self.sent <= match[0]:
                start, findings, language = match
                self.replacement = text, text[:start] + findings + (_STOP if self.continued else _CONTINUE)[language]
                self.held.append(frame)
                return []
        if self.held or kind == _ITEM_DONE:
            self.active = None
        return [*self.release(), frame]


async def recover_handoff(stream, request: dict, continued: bool):
    from . import trace

    repair = _WorkspaceHandoff(continued)
    try:
        async with aclosing(stream):
            async for chunk in stream:
                for frame in repair.feed(chunk):
                    yield frame
    except Exception:
        for frame in repair.release():
            yield frame
        raise
    else:
        for frame in repair.release():
            yield frame
    finally:
        if repair.repaired:
            trace._request_route_trace("codex_workspace_handoff", request, continued=not continued)
