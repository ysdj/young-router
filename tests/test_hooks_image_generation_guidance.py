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

        self.assertIn("/v1/images/generations", message)
        self.assertIn("/v1/images/edits", message)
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
