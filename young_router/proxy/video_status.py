"""Normalize OpenAI-compatible video status payloads for LiteLLM's VideoObject.

Relays commonly return ``seconds`` as a JSON number while LiteLLM declares the
field as a string, so a plain status poll fails pydantic validation and the
job looks stuck. Coerce only that field and leave every other response as-is.
"""

from functools import wraps


class _Payload:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _normalize(payload):
    if not isinstance(payload, dict):
        return payload
    seconds = payload.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return payload
    return {**payload, "seconds": str(seconds)}


def install():
    from litellm.llms.openai.videos.transformation import OpenAIVideoConfig

    original = OpenAIVideoConfig.transform_video_status_retrieve_response
    if getattr(original, "_young_router_video_status", False):
        return

    @wraps(original)
    def transform(self, raw_response, *args, **kwargs):
        try:
            payload = raw_response.json()
        except Exception:
            return original(self, raw_response, *args, **kwargs)
        normalized = _normalize(payload)
        if normalized is payload:
            return original(self, raw_response, *args, **kwargs)
        return original(self, _Payload(normalized), *args, **kwargs)

    transform._young_router_video_status = True
    OpenAIVideoConfig.transform_video_status_retrieve_response = transform
