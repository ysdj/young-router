"""Serve the standalone Images API on a route that only speaks a conversation wire.

A relay can sell an image model on its chat (or Responses) surface while
answering ``/v1/images/*`` with a capability refusal: ``Images API is not
supported for this platform`` (wawapii, 404) or ``images endpoint requires an
image model, got "nano-banana-2.1"`` (sisct2, 400).  An Images client has no way
to ask for the other surface -- it asked for a drawing and that route can make
one -- so the attempt is repeated on the surface the route declares, and the
picture that comes back is handed over in the Images envelope the client reads.

The Images call is therefore the probe: a route that serves it (``grok-imagine``,
``gpt-image-*``) never reaches the second request, and only a *capability*
refusal -- never a timeout, a rate limit or a network failure -- buys one extra
round trip on the same route.

Nothing here routes: the deployment, its key, its address and its attempt are
the ones the walk picked, and a failed bridge raises in the attempt's place so
the ordinary fallback still decides what happens next.
"""

from __future__ import annotations

import asyncio
import base64
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import uuid4

import litellm

from . import request_context as _request_context_module
from . import responses_execution as _responses_execution_module
from . import routing as _routing_module
from . import trace as _trace_module

#: The call ids this module issued for its own conversation requests.  A call
#: id is unique per request, so it says "this is my request" without leaving a
#: mark in anything LiteLLM may copy from one request to the next; the metadata
#: of an inner call does reach the next attempt built from the same deployment.
_INNER_CALL_IDS: "deque[str]" = deque(maxlen=1024)
_INNER_CALL_IDS_SET: set[str] = set()
_INNER_CALL_IDS_LOCK = threading.Lock()

#: Marks the timeout this module raises for its own conversation-wire budget.
#: The walk lets it leave the stalled deployment for a sibling before the
#: group's configured timeout retries replay the same silent wire.
_BRIDGE_TIMEOUT_ATTR = "_young_router_images_bridge_timeout"

#: The refusals that mean "this route cannot answer the Images API", as opposed
#: to "this attempt failed".  A 404/405 on a path the route's own text turns
#: serve is the platform not implementing it; a 400/422 only counts when its
#: text names the Images API or the model's image capability.
_CAPABILITY_REFUSAL_PHRASES = (
    "images api",
    "images endpoint",
    "image model",
    "image generation",
    "image edit",
    "not supported for this platform",
)

#: Magic bytes a relay's input picture may carry; the data URL states the same
#: media type the picture was sent with, so a relay that checks it accepts it.
_IMAGE_MEDIA_TYPES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"RIFF", "image/webp"),
    (b"GIF8", "image/gif"),
)

_DATA_URL = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+")
_IMAGE_URL = re.compile(r"https?://[^\s)\"'<>]+\.(?:png|jpe?g|webp|gif)(?:\?[^\s)\"'<>]*)?")


def _remember_inner_call_id(call_id: str) -> str:
    with _INNER_CALL_IDS_LOCK:
        while len(_INNER_CALL_IDS) >= _INNER_CALL_IDS.maxlen:
            dropped = _INNER_CALL_IDS.popleft()
            _INNER_CALL_IDS_SET.discard(dropped)
        _INNER_CALL_IDS.append(call_id)
        _INNER_CALL_IDS_SET.add(call_id)
    return call_id


def _is_inner_bridge_call(request_kwargs: Optional[dict]) -> bool:
    """True for the conversation call this module made for an Images attempt.

    The call is named by the id this module issued for it, which is the one
    LiteLLM reports on the call's own progress and terminal rows.  A metadata
    mark would not do: an inner call's metadata is copied into the deployment
    the next attempt is built from, so the request after a bridged turn read as
    the bridge's own call and lost its row.
    """

    if not isinstance(request_kwargs, dict):
        return False
    call_id = _routing_module._trace_request_id(request_kwargs)
    if not call_id:
        return False
    with _INNER_CALL_IDS_LOCK:
        return call_id in _INNER_CALL_IDS_SET


def _request_is_images_call(
    request_kwargs: Optional[dict],
    function_name: Any = None,
) -> bool:
    """Whether this attempt is a standalone Images API turn."""

    return _routing_module._request_is_standalone_image_generation(
        request_kwargs,
        function_name,
    )


def _bridge_surface(request_kwargs: Optional[dict]) -> str:
    """The conversation wire this route declares for its own model.

    The Images wire is never the answer here: the attempt reached this module
    because the platform refused it.  A route that declares nothing is served
    over chat, which is the OpenAI-compatible default every relay speaks.
    """

    request_kwargs = request_kwargs or {}
    model_info = _request_context_module._request_model_info(request_kwargs)
    surface = _routing_module._normalized_request_surface(
        _routing_module._request_current_upstream_surface(request_kwargs)
    ) or _routing_module._normalized_request_surface(
        model_info.get(_routing_module._UPSTREAM_URL_SURFACE_KEY)
    )
    if surface == _routing_module._UPSTREAM_URL_SURFACE_OPENAI_RESPONSES:
        return _routing_module._UPSTREAM_URL_SURFACE_OPENAI_RESPONSES
    return _routing_module._UPSTREAM_URL_SURFACE_OPENAI_CHAT


def _exception_status(exception: BaseException) -> Optional[int]:
    value = getattr(exception, "status_code", None)
    if value is None:
        response = getattr(exception, "response", None)
        value = getattr(response, "status_code", None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _is_capability_refusal(exception: BaseException) -> bool:
    """Whether this refusal says the route has no Images API for the model."""

    status = _exception_status(exception)
    if status in {404, 405}:
        return True
    if status not in {400, 422}:
        return False
    text = str(exception or "").casefold()
    return any(phrase in text for phrase in _CAPABILITY_REFUSAL_PHRASES)


def _media_type(data: bytes) -> str:
    for magic, media_type in _IMAGE_MEDIA_TYPES:
        if data.startswith(magic):
            return media_type
    return "image/png"


def _image_bytes(value: Any) -> Optional[bytes]:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, tuple):
        for item in reversed(value):
            if isinstance(item, (bytes, bytearray)):
                return bytes(item)
        return None
    reader = getattr(value, "read", None)
    if callable(reader):
        content = reader()
        if isinstance(content, str):
            return content.encode()
        if isinstance(content, (bytes, bytearray)):
            return bytes(content)
    return None


def _data_urls(value: Any) -> list[str]:
    """The input pictures of an Images call as data URLs, in the order given."""

    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    urls: list[str] = []
    for item in items:
        if isinstance(item, str) and item.startswith("data:image/"):
            urls.append(item)
            continue
        data = _image_bytes(item)
        if data:
            urls.append(
                f"data:{_media_type(data)};base64,{base64.b64encode(data).decode()}"
            )
    return urls


def _prompt(call_kwargs: dict) -> str:
    value = call_kwargs.get("prompt")
    return value.strip() if isinstance(value, str) else ""


def _connection(call_kwargs: dict) -> dict:
    """The route's own door: address, key, provider and budget.

    The call gets an id of this module's own so the rows and callbacks it
    raises are recognisable as this transport and not a turn of their own.
    """

    connection: dict[str, Any] = {
        "model": call_kwargs.get("model"),
        "custom_llm_provider": call_kwargs.get("custom_llm_provider") or "openai",
        "litellm_call_id": _remember_inner_call_id(f"young-router-images-{uuid4()}"),
    }
    for key in ("api_base", "api_key", "timeout", "extra_headers", "ssl_verify"):
        value = call_kwargs.get(key)
        if value is not None:
            connection[key] = value
    return connection


def _chat_payload(call_kwargs: dict) -> dict:
    prompt = _prompt(call_kwargs)
    images = _data_urls(call_kwargs.get("image"))
    content: Any = prompt
    if images:
        content = [
            {"type": "text", "text": prompt},
            *({"type": "image_url", "image_url": {"url": url}} for url in images),
        ]
    payload = _connection(call_kwargs)
    payload["messages"] = [{"role": "user", "content": content}]
    return payload


def _bridge_budget_seconds(
    request_kwargs: Optional[dict],
    call_kwargs: dict,
) -> Optional[float]:
    """The time one bridged conversation call may wait for its answer.

    The Images call's own ``timeout`` is the deployment's request budget --
    LiteLLM's default is 6000 s -- so inheriting it lets a silent chat wire
    hold this route, and the siblings behind it, for an hour or more.  The
    bridge is the proxy's extra round trip on the route's other wire, so it
    is bounded by the request's first-event budget and never outlives the
    deployment's own timeout.  ``None`` keeps only the transport bound when
    both budgets were explicitly disabled.
    """

    budget = _routing_module._upstream_dispatch_budget_seconds(request_kwargs)
    existing = call_kwargs.get("timeout")
    own_timeout = (
        float(existing)
        if isinstance(existing, (int, float))
        and not isinstance(existing, bool)
        and existing > 0
        else None
    )
    candidates = [value for value in (budget, own_timeout) if value and value > 0]
    return min(candidates) if candidates else None


def _bridge_timeout_failure(
    surface: str,
    model: Any,
    seconds: float,
) -> Exception:
    """The upstream-timeout shape the fallback walk already knows.

    One bridge that ran out of its budget has spent the route's turn: the exit
    marker lets the Rust dispatch patch hand the walk a ``num_retries=0``
    outcome without the timeout class name, so the group's
    ``TimeoutErrorRetries`` asks the sibling deployments before replaying this
    same stalled route.
    """

    failure = litellm.Timeout(
        message=(
            f"the {surface} wire did not answer the Images bridge within {seconds:g}s"
        ),
        model=str(model) if model is not None else None,
        llm_provider="openai",
        exception_status_code=504,
        num_retries=0,
    )
    try:
        setattr(failure, _BRIDGE_TIMEOUT_ATTR, True)
    except Exception:
        pass
    return failure


def _is_bridge_timeout(exception: Any) -> bool:
    return bool(getattr(exception, _BRIDGE_TIMEOUT_ATTR, False))


def _responses_payload(call_kwargs: dict) -> dict:
    prompt = _prompt(call_kwargs)
    content: list[dict[str, Any]] = [{"type": "input_text", "text": prompt}]
    content.extend(
        {"type": "input_image", "image_url": url}
        for url in _data_urls(call_kwargs.get("image"))
    )
    payload = _connection(call_kwargs)
    payload["input"] = [{"role": "user", "content": content}]
    payload["tools"] = [{"type": "image_generation"}]
    payload["tool_choice"] = {"type": "image_generation"}
    return payload


def _plain(value: Any) -> Any:
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return dump()
        except Exception:
            return None
    return value


def _b64_from_url(url: Any) -> Optional[str]:
    if not isinstance(url, str):
        return None
    text = url.strip()
    if text.startswith("data:image/") and ";base64," in text:
        return text.split(";base64,", 1)[1].strip()
    return None


def _url_from_part(value: Any) -> Optional[str]:
    nested = value.get("image_url") if isinstance(value, dict) else None
    url = nested.get("url") if isinstance(nested, dict) else nested
    if isinstance(url, str) and url.strip():
        return url.strip()
    return None


def _image_urls_from_chat(answer: Any) -> list[str]:
    """Every picture a chat answer carried, as data URLs or URLs."""

    answer = _plain(answer)
    if not isinstance(answer, dict):
        return []
    choices = answer.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return []
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return []
    urls: list[str] = []
    images = message.get("images")
    for item in images if isinstance(images, list) else []:
        item = _plain(item)
        url = item.strip() if isinstance(item, str) else _url_from_part(item)
        if url:
            urls.append(url)
    content = message.get("content")
    texts: list[str] = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            part = _plain(part)
            if not isinstance(part, dict):
                continue
            url = _url_from_part(part)
            if url:
                urls.append(url)
            elif isinstance(part.get("text"), str):
                texts.append(part["text"])
    for text in texts:
        urls.extend(match for match in _DATA_URL.findall(text))
        urls.extend(match for match in _IMAGE_URL.findall(text))
    return urls


def _image_urls_from_responses(answer: Any) -> list[str]:
    """Every picture a Responses answer carried, as data URLs or URLs."""

    answer = _plain(answer)
    if not isinstance(answer, dict):
        return []
    urls: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item)
            return
        if not isinstance(value, dict):
            return
        item_type = str(value.get("type") or "")
        if item_type == "image_generation_call":
            for key in ("result", "b64_json", "base64"):
                b64 = value.get(key)
                if isinstance(b64, str) and b64.strip():
                    urls.append(f"data:image/png;base64,{b64.strip()}")
                    return
            url = _url_from_part(value)
            if url is None and isinstance(value.get("url"), str):
                url = value["url"].strip() or None
            if url:
                urls.append(url)
            return
        if item_type == "output_image":
            url = _url_from_part(value)
            if url:
                urls.append(url)
            return
        walk(value.get("content"))

    walk(answer.get("output"))
    if not urls:
        urls.extend(_DATA_URL.findall(str(answer.get("output_text") or "")))
    return urls


def _answer_text(answer: Any) -> str:
    answer = _plain(answer)
    if not isinstance(answer, dict):
        return ""
    choices = answer.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            return content.strip()
    for key in ("output_text", "error"):
        value = answer.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _images_from_answer(surface: str, answer: Any) -> list[str]:
    if surface == _routing_module._UPSTREAM_URL_SURFACE_OPENAI_RESPONSES:
        return _image_urls_from_responses(answer)
    return _image_urls_from_chat(answer)


def _image_response(urls: list[str]) -> Any:
    """The Images envelope a client of ``/v1/images/*`` reads."""

    from litellm.types.utils import ImageObject, ImageResponse

    data = []
    for url in urls:
        b64 = _b64_from_url(url)
        data.append(ImageObject(b64_json=b64) if b64 else ImageObject(url=url))
    return ImageResponse(created=int(time.time()), data=data)


def _write_bridged_success_row(request_kwargs: dict, response: Any) -> None:
    """Close this attempt's row as the picture it answered with.

    The refused Images call already ran the attempt's failure callback -- that
    is what a refusal *is* -- so LiteLLM logs no success for the answer the
    bridge returns: left alone, the row told the person the drawing failed
    while the client had it.  The bridge's answer is the attempt's ending, so it
    is written here, joined to the row the attempt's pre-call hook published
    (the request id LiteLLM hands its terminal callbacks is not the attempt's).
    """

    if not isinstance(request_kwargs, dict):
        return
    request_id = _routing_module._pending_request_log_id_from_marker(
        _routing_module._selected_deployment_marker_from_box()
    ) or _routing_module._trace_request_id(request_kwargs)
    if not request_id:
        return
    from . import state as _state_module

    record = _routing_module._request_log_record(
        "success",
        request_kwargs,
        response,
        None,
        datetime.now(timezone.utc),
    )
    record["request_id"] = request_id
    _state_module._append_recent_request(record)


async def _call_bridge_surface(surface: str, call_kwargs: dict) -> Any:
    if surface == _routing_module._UPSTREAM_URL_SURFACE_OPENAI_RESPONSES:
        return await litellm.aresponses(**_responses_payload(call_kwargs))
    return await litellm.acompletion(**_chat_payload(call_kwargs))


def wrap_deployment_function(
    original: Any,
    *,
    request_kwargs: Optional[dict],
    function_name: Any = None,
) -> Any:
    """Wrap one deployment's Images call with the route's conversation wire.

    The wrapper is installed per attempt: ``original`` is the provider call the
    walk picked, so a bridge that fails raises in that attempt's place and the
    ordinary fallback still owns the next route.  A route that answers the
    Images API never reaches the bridge -- the first call is also the probe.
    """

    if not _request_is_images_call(request_kwargs, function_name):
        return original

    async def bridged(**call_kwargs: Any) -> Any:
        refusal: Optional[BaseException] = None
        try:
            return await original(**call_kwargs)
        except Exception as error:
            if not _is_capability_refusal(error):
                raise
            refusal = error
        surface = _bridge_surface(request_kwargs)
        model = call_kwargs.get("model")
        _trace_module._request_route_trace(
            "images_wire_bridge_start",
            request_kwargs or {},
            model_group=_responses_execution_module._request_model_group(
                request_kwargs
            ),
            bridge_surface=surface,
            exception=_routing_module._trace_exception(refusal),
        )
        budget_seconds = _bridge_budget_seconds(request_kwargs, call_kwargs)
        timeout_context = (
            asyncio.timeout(budget_seconds) if budget_seconds is not None else None
        )
        try:
            if timeout_context is None:
                answer = await _call_bridge_surface(surface, call_kwargs)
            else:
                async with timeout_context:
                    answer = await _call_bridge_surface(surface, call_kwargs)
        except TimeoutError as bridge_failure:
            if timeout_context is not None and timeout_context.expired():
                bridge_failure = _bridge_timeout_failure(
                    surface,
                    model,
                    float(budget_seconds),
                )
            _trace_module._request_route_trace(
                "images_wire_bridge_failed",
                request_kwargs or {},
                model_group=_responses_execution_module._request_model_group(
                    request_kwargs
                ),
                bridge_surface=surface,
                exception=_routing_module._trace_exception(bridge_failure),
            )
            raise bridge_failure from refusal
        except Exception as bridge_failure:
            _trace_module._request_route_trace(
                "images_wire_bridge_failed",
                request_kwargs or {},
                model_group=_responses_execution_module._request_model_group(
                    request_kwargs
                ),
                bridge_surface=surface,
                exception=_routing_module._trace_exception(bridge_failure),
            )
            raise
        urls = _images_from_answer(surface, answer)
        if not urls:
            text = _answer_text(answer)
            _trace_module._request_route_trace(
                "images_wire_bridge_without_image",
                request_kwargs or {},
                model_group=_responses_execution_module._request_model_group(
                    request_kwargs
                ),
                bridge_surface=surface,
                answer_text=text[:200],
            )
            raise litellm.exceptions.BadRequestError(
                message=(
                    f"the {surface} wire answered no image for model {model}"
                    + (f": {text[:200]}" if text else "")
                ),
                model=str(model),
                llm_provider="openai",
            ) from refusal
        _trace_module._request_route_trace(
            "images_wire_bridge_served",
            request_kwargs or {},
            model_group=_responses_execution_module._request_model_group(
                request_kwargs
            ),
            bridge_surface=surface,
            images=len(urls),
        )
        response = _image_response(urls)
        _write_bridged_success_row(request_kwargs, response)
        return response

    bridged.__name__ = getattr(original, "__name__", "images_wire_bridge")
    bridged.__qualname__ = getattr(original, "__qualname__", bridged.__name__)
    return bridged
