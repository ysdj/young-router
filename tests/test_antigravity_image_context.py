from __future__ import annotations

import asyncio
import base64
import json
import os
import unittest
from unittest import mock

from hook_test_utils import load_hook_module
from test_image_context import _png
from young_router.proxy import image_context as cam


def _picture(seed: int) -> dict:
    data = base64.b64encode(_png(120, 90, noisy=True, seed=seed)).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}


def _user(text: str, *pictures: dict) -> dict:
    return {"role": "user", "content": [{"type": "text", "text": text}, *pictures]}


def _call(call_id: str) -> dict:
    return {"role": "assistant", "content": None, "reasoning_content": "tool needed", "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": "capture", "arguments": "{}"}},
    ]}


def _result(call_id: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": '{"status":"done"}'}


def _request(messages: list, *positions: int) -> dict:
    return {"model": "route", "messages": messages, "proxy_server_request": {"headers": {
        "X-Young-Router-Client": "antigravity",
        "X-Young-Router-Antigravity-Tool-Media": ",".join(str(i) for i in positions),
    }}}


def _pics(messages: list) -> list:
    return [part for message in messages if isinstance(message.get("content"), list)
            for part in message["content"] if part.get("type") == "image_url"]


class AntigravityImageContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {
            cam.ANTIGRAVITY_IMAGE_CONTEXT_ENABLED_ENV: "1",
            cam.IMAGE_CONTEXT_MIN_BYTES_ENV: "0",
            cam.IMAGE_CONTEXT_KEEP_RECENT_ENV: "0",
            cam.IMAGE_CONTEXT_INSIDE_TURN_ENV: "turn",
            cam._VISIBLE_PICTURES_ENV: "2",
            cam._VISIBLE_TOKENS_ENV: "30000",
        }))

    def test_one_turn_keeps_the_upload_and_fresh_tool_results_and_bounds_a_seen_batch(self) -> None:
        upload = _picture(1)
        batch = [_picture(seed) for seed in range(2, 10)]
        fresh = _picture(10)
        messages = [_user("inspect", upload), _call("first"), _result("first"), _user("old screenshots", *batch),
                    _call("second"), _result("second"), _user("new screenshot", fresh)]
        raw = _request(messages, 3, 6)
        rewrite = cam._with_antigravity_image_context(raw)
        self.assertIsNotNone(rewrite)
        self.assertEqual([upload, batch[0], batch[-1], fresh], _pics(rewrite["messages"]))
        self.assertEqual([messages[i] for i in (1, 2, 4, 5)], [rewrite["messages"][i] for i in (1, 2, 4, 5)])
        self.assertIn("[Image IMG-003 omitted", rewrite["messages"][3]["content"][3]["text"])
        self.assertEqual(len(_pics(messages)), 10)

    def test_next_request_carries_only_the_old_image_the_assistant_named(self) -> None:
        images = [_picture(seed) for seed in range(11, 14)]
        first = _user("older images", *images)
        ask = {"role": "assistant", "content": "need IMG-002"}
        now = _picture(81)
        messages = [first, {"role": "assistant", "content": "Ready"}, _user("look again", now), ask, _user("continue")]
        rewritten = cam._with_antigravity_image_context(_request(messages))
        self.assertEqual(_pics(rewritten["messages"]), [images[1]])
        self.assertIn("IMG-002 provided", rewritten["messages"][0]["content"][2]["text"])
        latest = [*messages, {"role": "assistant", "content": "I saw it"}, _user("continue")]
        self.assertEqual(_pics(cam._with_antigravity_image_context(_request(latest))["messages"]), [])

    def test_old_tool_media_does_not_distract_from_its_text_result(self) -> None:
        source = {"role": "tool", "tool_call_id": "read", "content": '{"text":"the local source"}'}
        messages = [
            _user("Finish work from the local source"), _call("read"), source,
            _user("Supplemental figures", _picture(15), _picture(16)), _user("continue"),
        ]
        tools = [{"type": "function", "function": {"name": "read_file"}}]
        rewritten = cam._with_antigravity_image_context({**_request(messages, 3), "tools": tools})
        self.assertEqual(rewritten["messages"][2], source)
        self.assertEqual(rewritten["messages"][-1], messages[-1])
        self.assertEqual(rewritten["tools"], tools)
        self.assertEqual(_pics(rewritten["messages"]), [])
        replay = json.dumps(rewritten["messages"])
        self.assertIn("IMG-001 omitted", replay)
        self.assertIn("IMG-002 omitted", replay)
        self.assertEqual(1, replay.count("need IMG-"))

    def test_guarded_gateway_keeps_the_current_upload_when_tool_media_has_no_marker(self) -> None:
        current, screenshot = _picture(20), _picture(21)
        history = [_user("old", _picture(19)), {"role": "assistant", "content": "ok"},
                   _user("today", current), _call("scan"), _result("scan"), _user("tool screenshot", screenshot)]
        request = {"model": "route", "messages": history,
                   "headers": {"User-Agent": "antigravity/2.38.0 (aidev_client; auth_method=gateway)"}}
        rewrite = cam._with_antigravity_image_context(request)
        self.assertEqual(_pics(rewrite["messages"]), [current, screenshot])
        request["headers"] = {"User-Agent": "openai-python/2.0.0"}
        self.assertIsNone(cam._with_antigravity_image_context(request))

    def test_pre_call_hook_consumes_positions_before_deployment_and_respects_off(self) -> None:
        hooks, _ = load_hook_module()
        # In the native bridge, a real upload after a text-only tool result is
        # unmarked and opens a new turn. No guess based on adjacent roles.
        current = _picture(31)
        history = [_user("old", _picture(30)), _call("scan"), _result("scan"), _user("now", current)]
        request = _request(history, 2, 100)  # Invalid positions cannot mark the new upload.
        rewrite = asyncio.run(hooks.YoungRouterHook().async_pre_call_hook(None, None, request, "completion"))
        self.assertEqual(_pics(rewrite["messages"]), [current])
        with mock.patch.dict(os.environ, {cam.ANTIGRAVITY_IMAGE_CONTEXT_ENABLED_ENV: "0"}):
            self.assertIsNone(cam._with_antigravity_image_context(request))
