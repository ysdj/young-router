"""Preserve JSON reference media on OpenAI-compatible video deployments.

LiteLLM's multipart conversion flattens reference arrays into bracketed form
fields. A relay can accept that request but generate without its references.
Keep reference objects and URLs in JSON. Other requests may switch format once
when the deployment explicitly rejects multipart, before creating a task.
"""

import inspect
import json
from functools import wraps

_JSON_REFERENCE_FIELDS = frozenset({
    "first_frame", "last_frame", "image_url", "image_urls", "image_list",
    "reference_images", "reference_image_urls", "video_url", "video_urls",
    "video_list", "reference_videos", "reference_video_urls",
})


def install():
    from litellm.llms.custom_httpx.llm_http_handler import BaseLLMHTTPHandler
    from litellm.llms.openai.videos.transformation import OpenAIVideoConfig

    original = BaseLLMHTTPHandler.async_video_generation_handler
    if getattr(original, "_young_router_video_json", False):
        return
    signature = inspect.signature(original)

    class JSONVideoConfig(OpenAIVideoConfig):
        def use_multipart_form_data(self):
            return False

    @wraps(original)
    async def generate(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        config = bound.arguments["video_generation_provider_config"]
        params = bound.arguments["video_generation_optional_request_params"]
        if (
            type(config) is OpenAIVideoConfig
            and params.get("input_reference") is None
            and any(params.get(field) is not None for field in _JSON_REFERENCE_FIELDS)
        ):
            json.dumps(params)
            bound.arguments["video_generation_provider_config"] = JSONVideoConfig()
            return await original(*bound.args, **bound.kwargs)
        try:
            return await original(*args, **kwargs)
        except Exception as error:
            if getattr(error, "status_code", None) != 400 or not any(
                refusal in str(error).lower()
                for refusal in ("requires json references", "video_json_invalid")
            ):
                raise
            bound = signature.bind(*args, **kwargs)
            config = bound.arguments["video_generation_provider_config"]
            params = bound.arguments["video_generation_optional_request_params"]
            if type(config) is not OpenAIVideoConfig or params.get("input_reference") is not None:
                raise
            # Uploaded bytes cannot be turned into a public reference URL.
            # Keep the original error when the caller supplied binary media.
            try:
                json.dumps(params)
            except (TypeError, ValueError):
                raise error
            from .trace import _route_trace

            _route_trace(
                "video_json_serialization_retry",
                model=bound.arguments["model"],
                status_code=400,
                reason="upstream_requires_json",
            )
            bound.arguments["video_generation_provider_config"] = JSONVideoConfig()
            return await original(*bound.args, **bound.kwargs)

    generate._young_router_video_json = True
    BaseLLMHTTPHandler.async_video_generation_handler = generate
