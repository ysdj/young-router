from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

from hook_test_utils import HookTestCase, load_hook_module


class GenerationToolTests(HookTestCase):
    async def asyncSetUp(self):
        hooks, _ = load_hook_module()
        self.media = hooks.generation_tools
        self.hook = hooks.YoungRouterHook()
        self.routes = {
            "image_generation": ["image-model"],
            "video_generation": ["video-model"],
            "audio_generation": ["audio-model"],
        }
        from litellm.proxy._types import UserAPIKeyAuth

        self.auth = UserAPIKeyAuth()
        grants = patch(
            "litellm.proxy.openai_files_endpoints.common_utils.caller_may_use_model",
            new=AsyncMock(side_effect=lambda model, router, auth: model != "private"),
        )
        grants.start()
        self.addCleanup(grants.stop)

    async def test_authorized_tools_preserve_instructions_and_client_ownership(self):
        m = self.media
        data = {"instructions": "brief", "input": "hello", "parallel_tool_calls": True}
        with (
            patch.object(
                m.images,
                "_image_generation_models",
                return_value=["private", "image-model"],
            ),
            patch.object(
                m.videos, "_video_generation_models", return_value=["video-model"]
            ),
            patch.object(
                m.audios, "_audio_generation_models", return_value=["audio-model"]
            ),
        ):
            result = await m.expose(data, "aresponses", self.auth)
            self.assertEqual(m.owned.get(), self.routes)
            for tool in result["tools"]:
                self.assertEqual(tool["parameters"]["properties"], {})
                self.assertNotIn("required", tool["parameters"])
            self.assertEqual(result["instructions"], "brief")
            self.assertTrue(result["parallel_tool_calls"])
            self.assertNotIn("tool_choice", result)
            self.assertNotIn("private", str(result["tools"]))
            self.assertIsNone(await m.expose(result, "aresponses", self.auth))
            self.assertFalse(m.owned.get())
            self.assertIsNone(
                await m.expose(
                    {
                        **data,
                        "tools": [{"type": "image_generation"}],
                        "input": [
                            {
                                "type": "tool_search_output",
                                "tools": [
                                    {"type": "function", "name": "video_generation"},
                                    {"type": "function", "name": "audio_generation"},
                                ],
                            }
                        ],
                    },
                    "aresponses",
                    self.auth,
                )
            )
            for payload in (
                {"input": "请生成一个5秒视频", "tool_choice": "auto"},
                {
                    "input": [
                        {"role": "user", "content": "请生成一个5秒视频"},
                        {"role": "assistant", "content": "好的"},
                        {"role": "user", "content": "continue"},
                    ],
                    "tool_choice": "auto",
                },
            ):
                shown = await m.expose(payload, "aresponses", self.auth)
                self.assertEqual("auto", shown["tool_choice"])
                self.assertEqual(self.routes, m.owned.get())
                self.assertNotIn("tool_choice", data)
            self.assertIsNone(
                await m.expose({**data, "tool_choice": "none"}, "aresponses", self.auth)
            )
            self.assertIsNone(await m.expose(data, "aimage_generation", self.auth))
            for kind in ("IMAGE", "VIDEO", "AUDIO"):
                self.set_env(f"YOUNG_ROUTER_{kind}_GENERATION_GUIDANCE_ENABLED", "0")
            self.assertIsNone(await m.expose(data, "aresponses", self.auth))

    async def test_codex_gets_media_guide_as_developer_message_without_unregistered_tools(self):
        m = self.media
        request = {
            "input": [
                {
                    "type": "additional_tools",
                    "tools": [
                        {"type": "namespace", "name": "functions", "tools": []},
                        {"type": "namespace", "name": "collaboration", "tools": []},
                    ],
                },
                {"role": "developer", "content": "Media generation guide: answer the user."},
                {"role": "user", "content": "生成音频"},
            ],
            "instructions": "Answer the user.",
        }
        with (
            patch.object(m.images, "_image_generation_models", return_value=["image-model"]),
            patch.object(m.videos, "_video_generation_models", return_value=["video-model"]),
            patch.object(m.audios, "_audio_generation_models", return_value=["audio-model"]),
        ):
            result = await m.expose(request, "aresponses", self.auth)
        self.assertNotIn("tools", result)
        self.assertEqual(result["instructions"], request["instructions"])
        self.assertEqual(result["input"][0], request["input"][0])
        self.assertEqual(result["input"][2:], request["input"][1:])
        guidance = result["input"][1]
        self.assertEqual(guidance["role"], "developer")
        text = guidance["content"][0]["text"]
        self.assertNotIn("Young Router", text)
        self.assertEqual(text.count("config.toml (default"), 1)
        self.assertIn("/v1/videos", text)
        self.assertIn("video-model", text)
        self.assertIn("first-frame image", text)
        self.assertIn("identity reference", text)
        self.assertIn("thing to edit", text)
        self.assertIn("Wording sets the scope", text)
        self.assertIn("Identity work has two shapes", text)
        self.assertIn("300 px per side", text)
        self.assertIn("videos` limit of 0", text)
        self.assertIn("Cloudflare Tunnel", text)
        self.assertIn("localhost.run", text)
        self.assertIn("Pinggy", text)
        self.assertIn("Litterbox", text)
        self.assertIn("tmpfile.link", text)
        self.assertNotIn("888api", text.lower())
        self.assertNotIn("young-router", text.lower())
        self.assertNotIn("young router", text.lower())
        self.assertIn("/v1/audio/generations", text)
        self.assertIn("audio-model", text)
        self.assertIn("prefer using the configured media model", text)
        self.assertIn("GET /v1/audio/generations/{id}", text)
        self.assertIn("usually best to submit once", text)
        self.assertIn("result_url", text)
        self.assertIn("public HTTPS", text)
        video_guide = self.media.guide("video_generation", ["video-model"])
        self.assertIn("prefer a local tunnel you run", video_guide)
        self.assertIn("Cloudflare Tunnel", video_guide)
        self.assertIn("Litterbox", video_guide)
        self.assertIn("tmpfile.link", video_guide)
        self.assertIsNone(await m.expose(result, "aresponses", self.auth))
        self.assertFalse(m.owned.get())

    async def test_normal_stream_with_generation_tools_stays_text_and_terminates(self):
        m = self.media

        async def source():
            yield {
                "type": "response.output_text.delta",
                "delta": "继续处理。",
                "output_index": 0,
                "content_index": 0,
                "sequence_number": 1,
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "id": "msg_1",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "继续处理。",
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                },
                "sequence_number": 2,
            }

        events = [
            event
            async for event in m.stream(
                source(),
                {
                    "model": "chat",
                    "input": [
                        {"role": "user", "content": "生成视频"},
                        {"role": "assistant", "content": "好的"},
                        {"role": "user", "content": "continue"},
                    ],
                },
                self.routes,
            )
        ]
        self.assertEqual("response.completed", events[-1]["type"])
        self.assertIn("继续处理。", str(events))

    async def test_manual_returns_client_call_with_original_tools_and_call_id(self):
        m = self.media
        tool = {
            "type": "function",
            "name": "read_docs",
            "parameters": {"type": "object"},
        }
        next_call = {
            "type": "function_call",
            "name": "read_docs",
            "call_id": "client_1",
            "arguments": "{}",
        }
        calls = [{**next_call, "name": name, "call_id": name} for name in self.routes]
        request = {
            "model": "chat",
            "input": "make media",
            "tools": [tool, *({"type": "function", "name": n} for n in self.routes)],
        }

        async def source():
            for i, call in enumerate(calls):
                yield {
                    "type": "response.output_item.added",
                    "output_index": i,
                    "item": call,
                }
            yield {
                "type": "response.completed",
                "response": {"status": "completed", "output": calls},
            }

        with patch("litellm.proxy.proxy_server.llm_router") as router:
            router.aresponses = AsyncMock(
                return_value={"status": "completed", "output": [next_call]}
            )
            events = [e async for e in m.stream(source(), request, self.routes)]
        router.aresponses.assert_awaited_once()
        sent = router.aresponses.await_args.kwargs
        self.assertEqual(sent["tools"], [tool])
        results = [i for i in sent["input"] if i.get("type") == "function_call_output"]
        self.assertEqual([i["call_id"] for i in results], list(self.routes))
        self.assertIn("/v1/images/edits", results[0]["output"])
        self.assertIn("/v1/videos/{id}/content", results[1]["output"])
        self.assertEqual(events[-1]["response"]["output"], [next_call])
        self.assertEqual(events[-2]["item"], next_call)
        self.assertNotIn("image-model", str(events))

    async def test_codex_input_tools_survive_guide_without_duplicate_declarations(self):
        m = self.media
        namespace = {
            "type": "namespace",
            "name": "functions",
            "tools": [
                {
                    "type": "function",
                    "name": "view_image",
                    "parameters": {"type": "object"},
                }
            ],
        }
        next_call = {
            "type": "function_call",
            "namespace": "functions",
            "name": "view_image",
            "call_id": "read",
            "arguments": "{}",
        }
        for carrier in ("additional_tools", "tool_search_output"):
            for name in self.routes:
                registry = {"type": carrier, "tools": [namespace]}
                history = [{"role": "user", "content": "animate this"}, registry]
                request = {
                    "input": history,
                    "model": "chat",
                    "tools": [{"type": "function", "name": n} for n in self.routes],
                }
                call = {
                    "type": "function_call",
                    "name": name,
                    "call_id": "guide",
                    "arguments": "{}",
                }
                with (
                    self.subTest(carrier=carrier, name=name),
                    patch("litellm.proxy.proxy_server.llm_router") as router,
                ):
                    router.aresponses = AsyncMock(
                        return_value={"status": "completed", "output": [next_call]}
                    )
                    result = await m.execute(
                        {"status": "completed", "output": [call]}, self.routes, request
                    )
                    self.assertEqual(result["output"], [next_call])
                    sent = router.aresponses.await_args.kwargs
                    self.assertEqual(sent["tools"], [])
                    self.assertEqual(sent["input"][:-2], history)
                    self.assertEqual(sent["input"][-1]["call_id"], "guide")

    async def test_guide_stream_restores_codex_custom_exec_and_search(self):
        m = self.media
        registry = {
            "type": "additional_tools",
            "tools": [
                {
                    "type": "namespace",
                    "name": "functions",
                    "tools": [{"type": "custom", "name": "exec"}],
                },
                {"type": "tool_search", "execution": "client"},
            ],
        }
        request = {
            "model": "chat",
            "input": [registry, {"role": "user", "content": "animate"}],
        }
        call = {
            "type": "function_call",
            "name": m.VIDEO,
            "call_id": "guide",
            "arguments": "{}",
        }

        async def source():
            yield {
                "type": "response.completed",
                "response": {"status": "completed", "output": [call]},
            }

        with patch("litellm.proxy.proxy_server.llm_router") as router:
            router.aresponses = AsyncMock(
                return_value={
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "name": "exec",
                            "call_id": "run",
                            "arguments": json.dumps({"input": "text(42)"}),
                        },
                        {
                            "type": "function_call",
                            "name": "tool_search",
                            "call_id": "lookup",
                            "arguments": "{}",
                        },
                    ],
                }
            )
            events = [e async for e in m.stream(source(), request, self.routes)]
        done = [e["item"] for e in events if e["type"] == "response.output_item.done"]
        self.assertEqual(done, events[-1]["response"]["output"])
        self.assertEqual(done[0]["type"], "custom_tool_call")
        self.assertEqual(done[0]["namespace"], "functions")
        self.assertEqual(done[0]["input"], "text(42)")
        self.assertEqual(done[0]["call_id"], "run")
        self.assertEqual(done[1]["type"], "tool_search_call")

    async def test_protocol_roundtrips(self):
        m = self.media
        for kind in (
            "acompletion",
            "anthropic_messages",
            "agenerate_content",
            "agenerate_content_stream",
        ):
            for name in self.routes:
                with (
                    self.subTest(kind=kind, name=name),
                    patch.object(
                        m.images,
                        "_image_generation_models",
                        return_value=["image-model"],
                    ),
                    patch.object(
                        m.videos,
                        "_video_generation_models",
                        return_value=["video-model"],
                    ),
                    patch.object(
                        m.audios,
                        "_audio_generation_models",
                        return_value=["audio-model"],
                    ),
                ):
                    req = await m.expose({"messages": []}, kind, self.auth)
                    self.assertIsNone(await m.expose(req, kind, self.auth))
                    args = {}
                    if kind == "acompletion":
                        self.assertIn("function", req["tools"][0])
                        tool = {
                            "index": 0,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        payload = {
                            "choices": [
                                {
                                    "message": {"tool_calls": [tool]},
                                    "finish_reason": "tool_calls",
                                }
                            ]
                        }
                        frames = [
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    **tool,
                                                    "function": {
                                                        "name": name,
                                                        "arguments": "{",
                                                    },
                                                }
                                            ]
                                        }
                                    }
                                ]
                            },
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    "index": 0,
                                                    "function": {
                                                        "arguments": json.dumps(args)[
                                                            1:
                                                        ]
                                                    },
                                                }
                                            ]
                                        }
                                    }
                                ]
                            },
                            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                        ]
                    elif kind == "anthropic_messages":
                        self.assertIn("input_schema", req["tools"][0])
                        block = {"type": "tool_use", "name": name, "input": args}
                        payload = {"content": [block], "stop_reason": "tool_use"}
                        frames = [
                            {
                                "type": "content_block_start",
                                "index": 0,
                                "content_block": {**block, "input": {}},
                            },
                            {
                                "type": "content_block_delta",
                                "index": 0,
                                "delta": {"partial_json": json.dumps(args)},
                            },
                            {"type": "content_block_stop", "index": 0},
                            {
                                "type": "message_delta",
                                "delta": {"stop_reason": "tool_use"},
                            },
                            {"type": "message_stop"},
                        ]
                    else:
                        self.assertIn("function_declarations", req["tools"][0])
                        payload = {
                            "candidates": [
                                {
                                    "content": {
                                        "parts": [
                                            {
                                                "functionCall": {
                                                    "name": name,
                                                    "args": args,
                                                }
                                            }
                                        ]
                                    },
                                    "finishReason": "STOP",
                                }
                            ]
                        }
                        frames = [
                            {
                                "candidates": [
                                    {"content": payload["candidates"][0]["content"]}
                                ]
                            },
                            {"candidates": [{"finishReason": "STOP"}]},
                        ]
                    out = await m.execute(payload, self.routes, {})
                    model = self.routes[name][0]
                    self.assertIn(model, str(out))

                    async def source(events):
                        for e in events:
                            yield e

                    delivered = [
                        e async for e in m.stream(source(frames), {}, self.routes)
                    ]
                    self.assertEqual(str(delivered).count(model), 1)
                    self.assertNotIn(name, str(delivered))
