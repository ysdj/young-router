from __future__ import annotations

from unittest.mock import patch

from hook_test_utils import HookTestCase, load_hook_module


class VideoGenerationGuidanceTests(HookTestCase):
    @staticmethod
    def _registry(video_models: tuple[str, ...] = ("video-model",)):
        class Registry:
            def public_names(self):
                return ["chat-model", *video_models]

            def route_model_ids(self, name):
                return ["provider/video-backend"] if name in video_models else ["provider/chat-backend"]

            def states_video_generation(self, model_ids):
                return any("video" in model_id for model_id in model_ids)

        return Registry()

    def test_responses_requests_get_idempotent_videos_api_instructions(self) -> None:
        hooks, _ = load_hook_module()
        video_generation = hooks._video_generation_module
        original = {
            "call_type": "aresponses",
            "instructions": "Keep the answer concise.",
            "input": "Make a video of a blue bird.",
        }

        with patch.object(
            video_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(),
        ):
            updated = video_generation._video_generation_with_guidance(original, "aresponses")
            repeated = video_generation._video_generation_with_guidance(updated, "aresponses")

        self.assertIsNone(repeated)
        self.assertEqual("Keep the answer concise.", original["instructions"])
        self.assertIn("POST on the same gateway at /v1/videos", updated["instructions"])
        self.assertIn("GET on the same gateway at /v1/videos/{id}", updated["instructions"])
        self.assertIn("/v1/videos/{id}/content", updated["instructions"])
        self.assertIn("GET /v1/models", updated["instructions"])
        self.assertIn("Video generation is available", updated["instructions"])
        self.assertNotIn("Young Router", updated["instructions"])
        self.assertEqual("Make a video of a blue bird.", updated["input"])

    def test_chat_and_messages_requests_keep_their_original_content(self) -> None:
        hooks, _ = load_hook_module()
        video_generation = hooks._video_generation_module
        chat = {
            "call_type": "acompletion",
            "messages": [{"role": "user", "content": "Make a video of a blue bird."}],
        }
        messages = {
            "call_type": "amessages",
            "system": [{"type": "text", "text": "Be concise."}],
            "messages": [{"role": "user", "content": "Make a video of a blue bird."}],
        }

        with patch.object(
            video_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(),
        ):
            updated_chat = video_generation._video_generation_with_guidance(chat, "acompletion")
            updated_messages = video_generation._video_generation_with_guidance(messages, "amessages")

        self.assertEqual("user", chat["messages"][0]["role"])
        self.assertEqual("system", updated_chat["messages"][0]["role"])
        self.assertIn("/v1/videos", updated_chat["messages"][0]["content"])
        self.assertEqual(1, len(messages["system"]))
        self.assertEqual("Be concise.", updated_messages["system"][0]["text"])
        self.assertIn("/v1/videos", updated_messages["system"][1]["text"])

    def test_guidance_is_absent_without_a_video_route_or_on_video_requests(self) -> None:
        hooks, _ = load_hook_module()
        video_generation = hooks._video_generation_module

        with patch.object(
            video_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(video_models=()),
        ):
            self.assertIsNone(
                video_generation._video_generation_with_guidance(
                    {"call_type": "aresponses", "input": "Hello"},
                    "aresponses",
                )
            )

        self.assertIsNone(
            video_generation._video_generation_with_guidance(
                {"call_type": "avideo_generation", "prompt": "A blue bird"},
                "avideo_generation",
            )
        )
        with patch.object(
            video_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(),
        ):
            self.assertIsNone(
                video_generation._video_generation_with_guidance(
                    {
                        "call_type": "aresponses",
                        "instructions": "Keep it short.",
                        "proxy_server_request": {"path": "/v1/videos/task_1/content"},
                    },
                    "aresponses",
                )
            )

    def test_runtime_switch_defaults_on_and_can_disable_guidance(self) -> None:
        from young_router.core.runtime_settings_schema import (
            RUNTIME_SETTINGS_SCHEMA,
            VIDEO_GENERATION_GUIDANCE_ENABLED_KEY,
        )

        hooks, _ = load_hook_module()
        video_generation = hooks._video_generation_module
        setting = next(
            row for row in RUNTIME_SETTINGS_SCHEMA
            if row["key"] == VIDEO_GENERATION_GUIDANCE_ENABLED_KEY
        )
        self.assertEqual("1", setting["default"])
        self.assertTrue(video_generation._video_generation_guidance_enabled())

        self.set_env(VIDEO_GENERATION_GUIDANCE_ENABLED_KEY, "0")
        with patch.object(
            video_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(),
        ):
            self.assertIsNone(
                video_generation._video_generation_with_guidance(
                    {"call_type": "aresponses", "input": "Hello"},
                    "aresponses",
                )
            )

    def test_image_and_video_guidance_coexist_on_one_request(self) -> None:
        hooks, _ = load_hook_module()
        image_generation = hooks._image_generation_module
        video_generation = hooks._video_generation_module

        class Registry:
            def public_names(self):
                return ["chat-model", "image-model", "video-model"]

            def route_model_ids(self, name):
                return [f"provider/{name}"]

            def states_image_generation(self, model_ids):
                return any("image" in model_id for model_id in model_ids)

            def states_video_generation(self, model_ids):
                return any("video" in model_id for model_id in model_ids)

        request = {"call_type": "aresponses", "instructions": "Be concise.", "input": "Hi"}
        with patch.object(
            image_generation._reasoning_module,
            "_reasoning_registry",
            return_value=Registry(),
        ), patch.object(
            video_generation._reasoning_module,
            "_reasoning_registry",
            return_value=Registry(),
        ):
            with_image = image_generation._image_generation_with_guidance(request, "aresponses")
            with_both = video_generation._video_generation_with_guidance(with_image, "aresponses")

        self.assertIn("Image generation is available", with_both["instructions"])
        self.assertIn("Video generation is available", with_both["instructions"])
        self.assertIn("Be concise.", with_both["instructions"])
