from __future__ import annotations

from unittest.mock import patch

from hook_test_utils import HookTestCase, load_hook_module


class ImageGenerationGuidanceTests(HookTestCase):
    @staticmethod
    def _registry(image_models: tuple[str, ...] = ("image-model",)):
        class Registry:
            def public_names(self):
                return ["chat-model", *image_models]

            def route_model_ids(self, name):
                return ["provider/image-backend"] if name in image_models else ["provider/chat-backend"]

            def states_image_generation(self, model_ids):
                return any("image" in model_id for model_id in model_ids)

        return Registry()

    def test_responses_requests_get_idempotent_images_api_instructions(self) -> None:
        hooks, _ = load_hook_module()
        image_generation = hooks._image_generation_module
        original = {
            "call_type": "aresponses",
            "instructions": "Keep the answer concise.",
            "input": "Draw a blue bird.",
        }

        with patch.object(
            image_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(),
        ):
            updated = image_generation._image_generation_with_guidance(original, "aresponses")
            repeated = image_generation._image_generation_with_guidance(updated, "aresponses")

        self.assertIsNone(repeated)
        self.assertEqual("Keep the answer concise.", original["instructions"])
        self.assertIn("POST on the same gateway at /v1/images/generations", updated["instructions"])
        self.assertIn("POST on the same gateway at /v1/images/edits", updated["instructions"])
        self.assertIn("multipart/form-data", updated["instructions"])
        self.assertIn("image=@<path to the existing image file>", updated["instructions"])
        self.assertIn("do not use /v1/images/generations for edits", updated["instructions"].lower())
        self.assertNotIn("Young Router", updated["instructions"])
        self.assertIn("GET /v1/models", updated["instructions"])
        self.assertEqual("Draw a blue bird.", updated["input"])

    def test_chat_and_messages_requests_keep_their_original_content(self) -> None:
        hooks, _ = load_hook_module()
        image_generation = hooks._image_generation_module
        chat = {
            "call_type": "acompletion",
            "messages": [{"role": "user", "content": "Draw a blue bird."}],
        }
        messages = {
            "call_type": "amessages",
            "system": [{"type": "text", "text": "Be concise."}],
            "messages": [{"role": "user", "content": "Draw a blue bird."}],
        }

        with patch.object(
            image_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(),
        ):
            updated_chat = image_generation._image_generation_with_guidance(chat, "acompletion")
            updated_messages = image_generation._image_generation_with_guidance(messages, "amessages")

        self.assertEqual("user", chat["messages"][0]["role"])
        self.assertEqual("system", updated_chat["messages"][0]["role"])
        self.assertIn("/v1/images/generations", updated_chat["messages"][0]["content"])
        self.assertEqual(1, len(messages["system"]))
        self.assertEqual("Be concise.", updated_messages["system"][0]["text"])
        self.assertIn("/v1/images/generations", updated_messages["system"][1]["text"])

    def test_guidance_is_absent_without_an_image_route_or_on_images_requests(self) -> None:
        hooks, _ = load_hook_module()
        image_generation = hooks._image_generation_module

        with patch.object(
            image_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(image_models=()),
        ):
            self.assertIsNone(
                image_generation._image_generation_with_guidance(
                    {"call_type": "aresponses", "input": "Hello"},
                    "aresponses",
                )
            )

        self.assertIsNone(
            image_generation._image_generation_with_guidance(
                {"call_type": "aimage_generation", "prompt": "A blue bird"},
                "aimage_generation",
            )
        )

    def test_runtime_switch_defaults_on_and_can_disable_guidance(self) -> None:
        from young_router.core.runtime_settings_schema import (
            IMAGE_GENERATION_GUIDANCE_ENABLED_KEY,
            RUNTIME_SETTINGS_SCHEMA,
        )

        hooks, _ = load_hook_module()
        image_generation = hooks._image_generation_module
        setting = next(
            row for row in RUNTIME_SETTINGS_SCHEMA
            if row["key"] == IMAGE_GENERATION_GUIDANCE_ENABLED_KEY
        )
        self.assertEqual("1", setting["default"])
        self.assertTrue(image_generation._image_generation_guidance_enabled())

        self.set_env(IMAGE_GENERATION_GUIDANCE_ENABLED_KEY, "0")
        with patch.object(
            image_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(),
        ):
            self.assertIsNone(
                image_generation._image_generation_with_guidance(
                    {"call_type": "aresponses", "input": "Hello"},
                    "aresponses",
                )
            )

    def test_all_tool_routes_refused_keeps_the_images_api_fallback_method(self) -> None:
        hooks, _ = load_hook_module()
        image_generation = hooks._image_generation_module
        error = RuntimeError("unsupported tool type image_generation")
        error.status_code = 422

        with patch.object(
            image_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(),
        ):
            hooks._routing_module._mark_image_generation_all_deployments_unsupported(error)
            message = str(error)
            event = hooks._streaming_module._synthesized_failed_response_event(
                {"model": "chat-model"}, error
            )

        self.assertIn("POST on the same gateway at /v1/images/generations", message)
        self.assertIn("POST on the same gateway at /v1/images/edits", message)
        self.assertIn("GET /v1/models", message)
        self.assertIn("/v1/images/generations", event["response"]["error"]["message"])

    def test_later_no_deployments_error_keeps_the_exhausted_tool_verdict(self) -> None:
        hooks, _ = load_hook_module()
        image_generation = hooks._image_generation_module
        request = {
            "model": "chat-model",
            "request_id": "image-tool-turn",
            "tools": [{"type": "image_generation"}],
        }
        refusal = RuntimeError("unsupported tool type image_generation")
        refusal.status_code = 422
        later = RuntimeError("no deployments available")
        later.status_code = 429

        with patch.object(
            image_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(),
        ):
            hooks._routing_module._mark_image_generation_all_deployments_unsupported(
                refusal, request
            )
            event = hooks._streaming_module._synthesized_failed_response_event(
                request, later
            )

        self.assertIn("/v1/images/generations", event["response"]["error"]["message"])

    async def test_pre_call_hook_adds_guidance_to_the_forwarded_turn(self) -> None:
        hooks, _ = load_hook_module()
        image_generation = hooks._image_generation_module
        request = {
            "call_type": "aresponses",
            "model": "chat-model",
            "input": "Draw a blue bird.",
        }

        with patch.object(
            image_generation._reasoning_module,
            "_reasoning_registry",
            return_value=self._registry(),
        ):
            updated = await hooks.YoungRouterHook().async_pre_call_hook(
                None,
                None,
                request,
                "aresponses",
            )

        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertIn("/v1/images/generations", updated["instructions"])
        self.assertEqual("Draw a blue bird.", updated["input"])
