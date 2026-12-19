from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hook_test_utils import HookTestCase, VALID_IMAGE_RESULT, load_hook_module


class GenerationToolTests(HookTestCase):
    async def asyncSetUp(self):
        hooks, _ = load_hook_module()
        self.media = hooks.generation_tools
        self.hook = hooks.YoungRouterHook()
        self.routes = {
            "image_generation": ["image-model"],
            "video_generation": ["video-model"],
        }
        from litellm.proxy._types import UserAPIKeyAuth

        self.auth = UserAPIKeyAuth()
        grants = patch(
            "litellm.proxy.openai_files_endpoints.common_utils.caller_may_use_model",
            new=AsyncMock(side_effect=lambda model, router, auth: model != "private"),
        )
        grants.start()
        self.addCleanup(grants.stop)
        authorization = patch(
            "litellm.proxy.openai_files_endpoints.common_utils.authorize_model_for_key",
            new=AsyncMock(return_value=None),
        )
        self.authorize = authorization.start()
        self.addCleanup(authorization.stop)

    @patch("litellm.proxy.proxy_server.llm_router")
    async def test_denied_model_never_reaches_image_endpoint(self, router):
        router.aresponses = AsyncMock(
            return_value={
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": "Model explained rejection"}
                        ],
                    }
                ]
            }
        )
        self.authorize.side_effect = PermissionError("private detail")
        with patch(
            "litellm.proxy.image_endpoints.endpoints.image_generation"
        ) as create:
            result = await self.media.execute(
                {"status": "completed", "output": [self.call(self.media.IMAGE)]},
                self.auth,
                self.routes,
                {"model": "chat", "input": "draw"},
            )
        self.authorize.assert_awaited_once()
        create.assert_not_called()
        self.assertNotIn("private detail", str(result))
        self.assertIn("Model explained rejection", str(result))
        self.assertNotIn("private detail", str(router.aresponses.await_args))

    async def test_stream_404_goes_to_model_once(self):
        from litellm.proxy._types import ProxyException

        m = self.media
        call = self.call(m.VIDEO)
        call["call_id"] = "call_video"

        async def source():
            yield {
                "type": "response.completed",
                "response": {"status": "completed", "output": [call]},
            }

        with (
            patch("litellm.proxy.proxy_server.llm_router") as router,
            patch.object(
                m,
                "generate",
                new=AsyncMock(
                    side_effect=ProxyException(
                        message="Model not available for this group",
                        type="not_found",
                        param=None,
                        code=404,
                    )
                ),
            ) as submit,
        ):
            router.aresponses = AsyncMock(
                return_value={
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {"type": "output_text", "text": "Reply from model"}
                            ],
                        }
                    ]
                }
            )
            events = [
                e
                async for e in m.stream(
                    source(),
                    {"model": "chat", "input": "make video"},
                    self.auth,
                    self.routes,
                )
            ]
        submit.assert_awaited_once()
        router.aresponses.assert_awaited_once()
        sent = router.aresponses.await_args.kwargs
        self.assertEqual(sent["tools"], [])
        pair = [
            item
            for item in sent["input"]
            if isinstance(item, dict)
            and item.get("type") in ("function_call", "function_call_output")
        ]
        self.assertEqual([i["call_id"] for i in pair], ["call_video"] * 2)
        self.assertEqual(pair[1]["type"], "function_call_output")
        self.assertEqual(
            json.loads(pair[1]["output"]),
            {
                "ok": False,
                "model": "video-model",
                "http_status": 404,
                "error": "model_not_available_for_this_group",
                "detail": "Model not available for this group",
                "request_summary": {
                    "operation": "video_generation",
                    "endpoint": "/v1/videos",
                    "model": None,
                    "parameter_keys": [],
                    "asset_count": 0,
                },
            },
        )
        self.assertIn("Reply from model", str(events[-1]))

    async def test_failed_video_call_does_not_retry_generation_automatically(self):
        from litellm.proxy._types import ProxyException

        m = self.media
        routes = {"video_generation": ["muse-video", "wan3.0-video"]}
        call = self.call(m.VIDEO)
        call["call_id"] = "call_muse"
        with (
            patch("litellm.proxy.proxy_server.llm_router") as router,
            patch.object(
                m,
                "generate",
                new=AsyncMock(
                    side_effect=ProxyException(
                        message="Model muse-video is not available for this group",
                        type="not_found",
                        param=None,
                        code=404,
                    )
                ),
            ) as submit,
        ):
            router.aresponses = AsyncMock(
                return_value={
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Muse is unavailable; no video was created.",
                                }
                            ],
                        }
                    ]
                }
            )
            result = await m.execute(
                {"status": "completed", "output": [call]},
                self.auth,
                routes,
                {"model": "chat", "input": "make a video"},
            )

        submit.assert_awaited_once()
        router.aresponses.assert_awaited_once()
        sent = router.aresponses.await_args.kwargs
        self.assertEqual(sent["tools"], [])
        self.assertIn("Muse is unavailable", str(result))

    async def test_failed_explanation_falls_back_without_raising(self):
        from litellm.proxy._types import ProxyException

        m = self.media
        call = self.call(m.VIDEO)
        with (
            patch("litellm.proxy.proxy_server.llm_router") as router,
            patch.object(
                m,
                "generate",
                new=AsyncMock(
                    side_effect=ProxyException(
                        message="Model muse-video is not available for this group",
                        type="not_found",
                        param=None,
                        code=404,
                    )
                ),
            ),
        ):
            router.aresponses = AsyncMock(side_effect=RuntimeError("upstream down"))
            result = await m.execute(
                {"status": "completed", "output": [call]},
                self.auth,
                {"video_generation": ["muse-video"]},
                {"model": "chat", "input": "make a video"},
            )
        self.assertIn("Media generation failed", str(result))
        self.assertIn("HTTP 404", str(result))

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
        ):
            result = await m.expose(data, "aresponses", self.auth)
            self.assertEqual(m.owned.get(), self.routes)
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
                                    {"type": "function", "name": "video_generation"}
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
            for kind in ("IMAGE", "VIDEO"):
                self.set_env(f"YOUNG_ROUTER_{kind}_GENERATION_GUIDANCE_ENABLED", "0")
            self.assertIsNone(await m.expose(data, "aresponses", self.auth))

    def call(self, name):
        return {
            "type": "function_call",
            "name": name,
            "id": "fc_1",
            "call_id": "call_1",
            "arguments": json.dumps({"prompt": "test"}),
        }

    async def test_provider_parameters_are_forwarded_without_gateway_schema(self):
        m = self.media
        with patch(
            "litellm.proxy.image_endpoints.endpoints.image_generation",
            new=AsyncMock(return_value={"data": [{"b64_json": VALID_IMAGE_RESULT}]}),
        ) as create:
            await m.generate(
                {
                    "name": m.IMAGE,
                    "arguments": json.dumps({
                        "prompt": "draw",
                        "model": "image-model",
                        "parameters": {"new_vendor_flag": True, "future_enum": "v3"},
                    }),
                },
                self.routes,
                self.auth,
            )
        sent = create.await_args.args[0]
        body = await sent.json()
        self.assertEqual(body["new_vendor_flag"], True)
        self.assertEqual(body["future_enum"], "v3")

    async def test_provider_parameter_controls_and_nested_secrets_are_rejected(self):
        m = self.media
        for parameters in (
            {"authorization": "Bearer secret"},
            {"nested": {"api_key": "secret"}},
            {"model": "other-model"},
        ):
            with self.assertRaises(ValueError):
                await m.generate(
                    {
                        "name": m.IMAGE,
                        "arguments": json.dumps({"prompt": "draw", "parameters": parameters}),
                    },
                    self.routes,
                    self.auth,
                )

    async def test_image_result_replaces_only_owned_call(self):
        m = self.media
        m.owned.set(self.routes)
        other = self.call("client")
        with patch(
            "litellm.proxy.image_endpoints.endpoints.image_generation",
            new=AsyncMock(return_value={"data": [{"b64_json": VALID_IMAGE_RESULT}]}),
        ) as create:
            result = await self.hook.async_post_call_success_hook(
                self.auth,
                {},
                {"status": "completed", "output": [other, self.call(m.IMAGE)]},
            )
        create.assert_awaited_once()
        self.assertEqual(result["output"][0], other)
        self.assertEqual(result["output"][1]["result"], VALID_IMAGE_RESULT)
        self.assertEqual(result["output"][1]["type"], "image_generation_call")
        self.assertIs(create.await_args.kwargs["user_api_key_dict"], self.auth)

    async def test_stream_delivers_progress_before_authenticated_create_and_poll(self):
        m = self.media
        call = self.call(m.VIDEO)
        progress = {"type": "response.output_text.delta", "delta": "Preparing"}

        async def source():
            yield progress
            yield {
                "type": "response.output_item.added",
                "item": call,
                "output_index": 1,
            }
            yield {
                "type": "response.function_call_arguments.delta",
                "output_index": 1,
                "delta": "hidden",
            }
            yield {
                "type": "response.completed",
                "response": {
                    "id": "resp_id",
                    "status": "completed",
                    "output": [{"type": "message"}, call],
                },
            }

        with tempfile.TemporaryDirectory() as codex_home:
            self.set_env("CODEX_HOME", codex_home)
            with (
                patch("litellm.proxy.proxy_server.llm_router") as router,
                patch(
                    "litellm.proxy.video_endpoints.endpoints.video_generation",
                    new=AsyncMock(return_value={"id": "video_1", "status": "queued"}),
                ) as create,
                patch(
                    "litellm.proxy.video_endpoints.endpoints.video_status",
                    new=AsyncMock(return_value={"id": "video_1", "status": "completed"}),
                ) as poll,
                patch(
                    "litellm.proxy.video_endpoints.endpoints.video_content",
                    new=AsyncMock(
                        return_value=SimpleNamespace(body=b"\x00\x00\x00\x18ftypmp42")
                    ),
                ) as content,
                patch.object(m.videos.asyncio, "sleep", new=AsyncMock()),
            ):
                router.aresponses = AsyncMock(
                    return_value={
                        "output": [
                            {
                                "type": "message",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": "视频已生成，可以直接查看。",
                                    }
                                ],
                            }
                        ]
                    }
                )
                stream = m.stream(
                    source(),
                    {"model": "chat", "input": "make a video"},
                    self.auth,
                    self.routes,
                )
                self.assertIs(await anext(stream), progress)
                create.assert_not_awaited()
                events = [e async for e in stream]
            saved = list(Path(codex_home).rglob("*.mp4"))
            saved_bytes = saved[0].read_bytes() if len(saved) == 1 else b""
        create.assert_awaited_once()
        poll.assert_awaited_once()
        content.assert_awaited_once()
        self.assertIs(poll.await_args.kwargs["user_api_key_dict"], self.auth)
        self.assertEqual(poll.await_args.args[0], "video_1")
        router.aresponses.assert_awaited_once()
        sent = router.aresponses.await_args.kwargs
        self.assertEqual(sent["tools"], [])
        self.assertNotIn(
            "![Video]",
            json.dumps(sent["input"], ensure_ascii=False),
        )
        self.assertNotIn(
            str(saved[0]),
            json.dumps(sent["input"], ensure_ascii=False),
        )
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved_bytes, b"\x00\x00\x00\x18ftypmp42")
        self.assertEqual(events[-1]["response"]["id"], "resp_id")
        self.assertNotIn("function_call", str(events))
        self.assertIn("视频已生成", str(events))
        self.assertIn(f"![Video](<{saved[0]}>)", str(events[-1]))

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
                self.auth,
                self.routes,
            )
        ]
        self.assertEqual("response.completed", events[-1]["type"])
        self.assertIn("继续处理。", str(events))

    async def test_video_success_result_is_interpreted_by_model(self):
        m = self.media
        call = self.call(m.VIDEO)
        raw = (
            "Video generation completed. Model: wan3.0-video. Task ID: task_1. "
            "Download endpoint: GET /v1/videos/task_1/content."
        )
        with (
            patch("litellm.proxy.proxy_server.llm_router") as router,
            patch.object(
                m, "generate", new=AsyncMock(return_value=raw)
            ) as submit,
        ):
            router.aresponses = AsyncMock(
                return_value={
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {"type": "output_text", "text": "视频已经生成完成。"}
                            ],
                        }
                    ]
                }
            )
            result = await m.execute(
                {"status": "completed", "output": [call]},
                self.auth,
                self.routes,
                {"model": "chat", "input": "用wan生成一个5秒视频试试"},
            )
        submit.assert_awaited_once()
        router.aresponses.assert_awaited_once()
        sent = router.aresponses.await_args.kwargs
        self.assertEqual(sent["tools"], [])
        outputs = [
            item
            for item in sent["input"]
            if isinstance(item, dict) and item.get("type") == "function_call_output"
        ]
        self.assertEqual(outputs[-1]["output"], raw)
        self.assertIn("The media tool call for this turn has already finished", str(sent["input"]))
        self.assertIn("视频已经生成完成。", str(result))
        self.assertNotIn("Download endpoint:", str(result))

    async def test_video_saved_reference_survives_model_reply(self):
        m = self.media
        call = self.call(m.VIDEO)
        raw = (
            "Video generation completed. Model: wan3.0-video. "
            "Saved video file: /tmp/clip.mp4\n\n![Video](</tmp/clip.mp4>)"
        )
        with (
            patch("litellm.proxy.proxy_server.llm_router") as router,
            patch.object(
                m, "generate", new=AsyncMock(return_value=raw)
            ) as submit,
        ):
            router.aresponses = AsyncMock(
                return_value={
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {"type": "output_text", "text": "视频好了，可以直接查看。"}
                            ],
                        }
                    ]
                }
            )
            result = await m.execute(
                {"status": "completed", "output": [call]},
                self.auth,
                self.routes,
                {"model": "chat", "input": "make video"},
            )
        submit.assert_awaited_once()
        sent = router.aresponses.await_args.kwargs
        self.assertNotIn("/tmp/clip.mp4", str(sent["input"]))
        self.assertNotIn("![Video]", str(sent["input"]))
        self.assertIn("视频好了", str(result))
        self.assertIn("![Video](</tmp/clip.mp4>)", str(result))

    async def test_failure_explanation_strips_client_tool_declarations(self):
        from litellm.proxy._types import ProxyException

        m = self.media
        call = self.call(m.VIDEO)
        request = {
            "model": "chat",
            "input": [
                {
                    "type": "additional_tools",
                    "tools": [
                        {
                            "type": "function",
                            "name": "client_tool",
                            "parameters": {"type": "object", "properties": {}},
                        }
                    ],
                },
                {"role": "user", "content": "用wan生成一个1秒测试视频"},
            ],
        }
        with (
            patch("litellm.proxy.proxy_server.llm_router") as router,
            patch.object(
                m,
                "generate",
                new=AsyncMock(
                    side_effect=ProxyException(
                        message="wan3.0-video 的时长需在 2–30 秒之间，本次为 1 秒。",
                        type="bad_request",
                        param=None,
                        code=400,
                    )
                ),
            ),
        ):
            router.aresponses = AsyncMock(
                return_value={
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Wan 视频时长需在 2–30 秒之间，请改为 5 秒。",
                                }
                            ],
                        }
                    ]
                }
            )
            result = await m.execute(
                {"status": "completed", "output": [call]},
                self.auth,
                self.routes,
                request,
            )
        sent = router.aresponses.await_args.kwargs
        self.assertEqual(sent["tools"], [])
        self.assertNotIn(
            "additional_tools",
            [item.get("type") for item in sent["input"] if isinstance(item, dict)],
        )
        outputs = [
            item
            for item in sent["input"]
            if isinstance(item, dict) and item.get("type") == "function_call_output"
        ]
        failure = json.loads(outputs[-1]["output"])
        self.assertIn("2–30", failure["detail"])
        self.assertIn("时长需在", str(result))

    async def test_video_status_polling_backs_off_and_marks_poll_calls(self):
        from young_router.proxy import state as state_module
        from young_router.proxy import video_generation as video

        m = self.media
        create = AsyncMock(return_value={"id": "video_1", "status": "queued"})
        poll = AsyncMock(
            side_effect=[
                {"id": "video_1", "status": "queued"},
                {"id": "video_1", "status": "queued"},
                {"id": "video_1", "status": "completed"},
            ]
        )
        content = AsyncMock(
            return_value=SimpleNamespace(body=b"\x00\x00\x00\x18ftypmp42")
        )
        with tempfile.TemporaryDirectory() as codex_home:
            self.set_env("CODEX_HOME", codex_home)
            with (
                patch(
                    "litellm.proxy.video_endpoints.endpoints.video_generation",
                    new=create,
                ),
                patch(
                    "litellm.proxy.video_endpoints.endpoints.video_status",
                    new=poll,
                ),
                patch(
                    "litellm.proxy.video_endpoints.endpoints.video_content",
                    new=content,
                ),
                patch.object(state_module, "_settle_async_request") as settle,
                patch.object(video.asyncio, "sleep", new=AsyncMock()) as sleep,
            ):
                result = await video.create_and_wait(
                    {"model": "wan3.0-video", "prompt": "sunset"},
                    120,
                    self.auth,
                    {"model": "chat", "input": "make video", "client_metadata": {"thread_id": "t1"}},
                    {"call_id": "call_video", "name": "video_generation"},
                )
            saved = list(Path(codex_home).rglob("*.mp4"))
            saved_bytes = saved[0].read_bytes() if len(saved) == 1 else b""
        self.assertIn("Video generation completed", result)
        self.assertIn("![Video](<", result)
        self.assertEqual([c.args[0] for c in sleep.await_args_list], [5.0, 10.0, 20.0])
        self.assertEqual(poll.await_count, 3)
        create_request = create.await_args.args[0]
        create_call_id = create_request.headers.get("x-litellm-call-id")
        self.assertTrue(
            m._is_async_generation_call({"litellm_call_id": create_call_id})
        )
        for poll_call in poll.await_args_list:
            request = poll_call.args[1]
            call_id = request.headers.get("x-litellm-call-id")
            self.assertTrue(m._is_inner_status_call({"litellm_call_id": call_id}))
        content_request = content.await_args.args[1]
        content_call_id = content_request.headers.get("x-litellm-call-id")
        self.assertTrue(m._is_inner_status_call({"litellm_call_id": content_call_id}))
        self.assertTrue(m._is_inner_status_call({"litellm_call_id": "not-inner"}) is False)
        settle.assert_called_once_with(
            create_call_id,
            status="success",
            error=None,
        )
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved_bytes, b"\x00\x00\x00\x18ftypmp42")
        self.assertIn(str(saved[0]), result)

    async def test_video_status_polling_queued_and_failed_settle_real_status(self):
        from young_router.proxy import state as state_module
        from young_router.proxy import video_generation as video

        create = AsyncMock(return_value={"id": "video_1", "status": "queued"})
        with (
            patch(
                "litellm.proxy.video_endpoints.endpoints.video_generation",
                new=create,
            ),
            patch(
                "litellm.proxy.video_endpoints.endpoints.video_status",
                new=AsyncMock(return_value={"id": "video_1", "status": "queued"}),
            ),
            patch.object(state_module, "_settle_async_request") as settle,
            patch.object(video.asyncio, "sleep", new=AsyncMock()),
        ):
            result = await video.create_and_wait(
                {"model": "wan3.0-video", "prompt": "sunset"},
                0,
                self.auth,
            )
        self.assertIn("still queued", result)
        settle.assert_called_once()
        self.assertEqual(settle.call_args.kwargs["status"], "queued")

        create = AsyncMock(return_value={"id": "video_1", "status": "queued"})
        poll = AsyncMock(
            return_value={
                "id": "video_1",
                "status": "failed",
                "error": {"message": "render failed"},
            }
        )
        with (
            patch(
                "litellm.proxy.video_endpoints.endpoints.video_generation",
                new=create,
            ),
            patch(
                "litellm.proxy.video_endpoints.endpoints.video_status",
                new=poll,
            ),
            patch.object(state_module, "_settle_async_request") as settle,
            patch.object(video.asyncio, "sleep", new=AsyncMock()),
        ):
            with self.assertRaises(self.media.MediaFailure) as raised:
                await video.create_and_wait(
                    {"model": "wan3.0-video", "prompt": "sunset"},
                    120,
                    self.auth,
                )
        self.assertIn("video_generation_failed", str(raised.exception))
        settle.assert_called_once()
        self.assertEqual(settle.call_args.kwargs["status"], "failure")
        self.assertEqual(
            settle.call_args.kwargs["error"]["reason"], "video_generation_failed"
        )
        self.assertIn("render failed", settle.call_args.kwargs["error"]["detail"])

    async def test_status_poll_does_not_publish_request_row(self):
        m = self.media
        call_id = m._remember_status_call_id()
        with patch(
            "young_router.proxy.hook._state_module._append_recent_request"
        ) as append:
            self.hook._record_recent_request_started({"litellm_call_id": call_id})
        append.assert_not_called()

    async def test_status_poll_callbacks_skip_rows_and_release_slots(self):
        from young_router.proxy import hook

        m = self.media
        call_id = m._remember_status_call_id()
        kwargs = {"litellm_call_id": call_id}
        with (
            patch.object(
                hook._routing_module, "_release_request_concurrency_slots"
            ) as release,
            patch.object(
                hook._state_module, "_append_recent_request"
            ) as append,
        ):
            await self.hook.async_log_success_event(kwargs, None, None, None)
            await self.hook.async_log_failure_event(kwargs, None, None, None)
        self.assertEqual(release.call_count, 2)
        append.assert_not_called()

    async def test_async_video_create_success_keeps_pending_row_until_task_settles(self):
        from young_router.proxy import hook

        call_id = self.media._remember_async_generation_call_id()
        kwargs = {"litellm_call_id": call_id, "model": "wan3.0-video"}
        with (
            patch.object(
                hook._routing_module, "_release_request_concurrency_slots"
            ) as release,
            patch.object(
                hook._routing_module,
                "_request_log_record",
                return_value={"request_id": call_id, "status": "pending"},
            ),
            patch.object(
                hook._state_module, "_replace_pending_request_record"
            ) as replace,
            patch.object(
                hook._state_module, "_append_recent_request"
            ) as append,
        ):
            await self.hook.async_log_success_event(kwargs, None, None, None)
        release.assert_called_once()
        replace.assert_called_once()
        self.assertEqual(replace.call_args.args[0], call_id)
        append.assert_not_called()

    async def test_state_settles_async_video_row_with_final_status(self):
        from young_router.proxy import state as state_module

        state_module._track_recent_request(
            {
                "request_id": "video-req-1",
                "status": "pending",
                "public_model": "wan3.0-video",
                "deployment_id": "dep-1",
            }
        )
        with patch.object(state_module, "_append_recent_request") as append:
            self.assertTrue(
                state_module._settle_async_request(
                    "video-req-1",
                    status="failure",
                    error={"reason": "video_generation_failed"},
                )
            )
            self.assertFalse(
                state_module._settle_async_request("video-req-1", status="success")
            )
        append.assert_called_once()
        record = append.call_args.args[0]
        self.assertEqual(record["request_id"], "video-req-1")
        self.assertEqual(record["status"], "failure")
        self.assertEqual(record["public_model"], "wan3.0-video")
        self.assertEqual(record["error"]["reason"], "video_generation_failed")

    async def test_no_execution_for_history_failed_or_duplicate_calls(self):
        m = self.media
        call = self.call(m.VIDEO)
        with patch.object(m, "generate", new=AsyncMock()) as generate:
            for response in [
                {"status": "completed", "input": [call]},
                {"status": "failed", "output": [call]},
                {"status": "completed", "output": [call, call]},
            ]:
                await m.execute(response, self.auth, self.routes, {})
            generate.assert_not_awaited()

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
                    patch("litellm.proxy.proxy_server.llm_router") as router,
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
                        m, "generate", new=AsyncMock(return_value="RESULT")
                    ) as generate,
                ):
                    router.acompletion = AsyncMock(
                        return_value={
                            "choices": [{"message": {"content": "RESULT"}}]
                        }
                    )
                    req = await m.expose({"messages": []}, kind, self.auth)
                    self.assertIsNone(await m.expose(req, kind, self.auth))
                    args = {"prompt": "sample"}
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
                    out = await m.execute(payload, self.auth, self.routes, {})
                    self.assertIn("RESULT", str(out))

                    async def source(events):
                        for e in events:
                            yield e

                    delivered = [
                        e
                        async for e in m.stream(
                            source(frames), {}, self.auth, self.routes
                        )
                    ]
                    self.assertEqual(str(delivered).count("RESULT"), 1)
                    self.assertNotIn(name, str(delivered))
                    self.assertEqual(generate.await_count, 2)
                    self.assertEqual(
                        json.loads(generate.await_args.args[0]["arguments"]), args
                    )
                    async for _ in m.stream(
                        source(frames[:1]), {}, self.auth, self.routes
                    ):
                        pass
                    self.assertEqual(generate.await_count, 2)
