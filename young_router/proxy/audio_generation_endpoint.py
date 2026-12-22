"""Serve asynchronous audio generation for configured audio-only routes.

The upstream contract has three calls: create a billed task, poll its status,
and download the completed result. The gateway maps the public model name to
the selected deployment, keeps upstream credentials private, and wraps each
task id so polling can find the same deployment without another model lookup.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import quote, urljoin, urlsplit
from uuid import uuid4

import httpx

from . import audio_generation as audios

AUDIO_PATHS = ("/v1/audio/generations", "/audio/generations")
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_AUDIO_BYTES = 128 * 1024 * 1024
MAX_REDIRECTS = 5
TASK_ID_PREFIX = "aud_"
_REGISTERED_ATTR = "_young_router_audio_generation_registered"
_ROUTES_REGISTERED_ATTR = "_young_router_audio_routes_registered"


@dataclass(frozen=True, slots=True)
class ResponseResult:
    status: int
    body: bytes
    content_type: str = "application/json"
    headers: Mapping[str, str] | None = None


def _json_result(
    status: int,
    payload: Mapping[str, object],
    headers: Mapping[str, str] | None = None,
) -> ResponseResult:
    return ResponseResult(
        status,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        headers=headers,
    )


def _error_result(
    status: int,
    message: str,
    *,
    code: str,
    type_: str = "invalid_request_error",
    param: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> ResponseResult:
    return _json_result(
        status,
        {
            "type": "error",
            "error": {
                "type": type_,
                "message": message,
                "param": param,
                "code": code,
            },
        },
        headers,
    )


def encode_task_id(deployment_id: str, model: str, upstream_task_id: str) -> str:
    """Pack the deployment, public model and upstream task id into one id."""

    payload = {
        "v": 1,
        "d": deployment_id,
        "m": model,
        "i": upstream_task_id,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return TASK_ID_PREFIX + encoded


def decode_task_id(task_id: str) -> dict[str, str] | None:
    """Decode a gateway audio id, rejecting malformed or unsupported shapes."""

    if not isinstance(task_id, str) or not task_id.startswith(TASK_ID_PREFIX):
        return None
    encoded = task_id.removeprefix(TASK_ID_PREFIX)
    if not encoded or "=" in encoded:
        return None
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return None
    values = {key: payload.get(key) for key in ("d", "m", "i")}
    if not all(isinstance(value, str) and value for value in values.values()):
        return None
    return values


def _field(value: object, name: str, default: object = None) -> object:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _router_registry(router: object) -> object | None:
    registry = getattr(router, "registry", None)
    return registry() if callable(registry) else None


def _deployments_for_model(router: object, model: str) -> list[object]:
    registry = _router_registry(router)
    deployments = getattr(registry, "deployments", None) if registry is not None else None
    if not callable(deployments):
        return []
    entries = deployments(model_name=model)
    if entries is None:
        return []
    if isinstance(entries, Mapping):
        return [entries]
    return list(entries)


def _deployment_by_id(router: object, deployment_id: str) -> object | None:
    registry = _router_registry(router)
    lookup = getattr(registry, "deployment", None) if registry is not None else None
    return lookup(deployment_id) if callable(lookup) else None


def _deployment_parts(deployment: object) -> dict[str, object]:
    params = _field(deployment, "litellm_params", {}) or {}
    model_info = _field(deployment, "model_info", {}) or {}
    extra_headers = _field(params, "extra_headers", None)
    return {
        "deployment_id": str(_field(model_info, "id", "") or ""),
        "model_name": str(_field(deployment, "model_name", "") or ""),
        "api_base": str(_field(params, "api_base", "") or "").rstrip("/"),
        "api_key": _field(params, "api_key", None),
        "model": str(_field(params, "model", "") or ""),
        "extra_headers": (
            {str(key): str(value) for key, value in extra_headers.items()}
            if isinstance(extra_headers, Mapping)
            else {}
        ),
    }


def _upstream_model(model: str) -> str:
    return model.split("/", 1)[-1] if "/" in model else model


_SEED_AUDIO_MODE_SUFFIXES = {
    "voice_video": "-Video",
    "voice_text": "-Text",
    "voice_translation": "-Translation",
}


def _mode_upstream_model(model: str, mode: object) -> str:
    """Route SeedAudio modes to the matching upstream model variant."""

    if not isinstance(mode, str):
        return model
    suffix = _SEED_AUDIO_MODE_SUFFIXES.get(mode.strip())
    if suffix is None or "seedaudio" not in model.lower():
        return model
    for current in _SEED_AUDIO_MODE_SUFFIXES.values():
        if model.endswith(current):
            return model[: -len(current)] + suffix
    return model


async def _resolved_api_key(
    raw_api_key: object,
    *,
    model: str,
    api_base: str,
) -> str:
    if isinstance(raw_api_key, str):
        if raw_api_key.startswith("os.environ/"):
            variable = raw_api_key.removeprefix("os.environ/").strip()
            return os.environ.get(variable, "") if variable else ""
        return raw_api_key
    if raw_api_key is None:
        return ""
    from litellm.utils import acredential_updates

    updates = await acredential_updates(
        {"api_key": raw_api_key, "model": model, "api_base": api_base}
    )
    return str(updates.get("api_key") or "")


async def _request_params(deployment: object) -> tuple[dict[str, object] | None, ResponseResult | None]:
    parts = _deployment_parts(deployment)
    api_base = str(parts["api_base"])
    model = str(parts["model"])
    api_key = await _resolved_api_key(parts["api_key"], model=model, api_base=api_base)
    if not parts["deployment_id"]:
        return None, _error_result(
            502,
            "The selected audio route has no deployment id.",
            code="audio_route_misconfigured",
            type_="server_error",
        )
    if not api_base or not api_key or not model:
        return None, _error_result(
            502,
            "The selected audio route is missing an upstream base URL, model, or credential.",
            code="audio_route_misconfigured",
            type_="server_error",
        )
    return {**parts, "api_key": api_key}, None


def _headers(params: Mapping[str, object], *, json_body: bool) -> dict[str, str]:
    headers = {"authorization": f"Bearer {params['api_key']}"}
    if json_body:
        headers["content-type"] = "application/json"
    extra = params.get("extra_headers")
    if isinstance(extra, Mapping):
        headers.update({str(key): str(value) for key, value in extra.items()})
    return headers


def _upstream_json(response: object) -> dict[str, object] | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _upstream_error(response: object, *, fallback_message: str) -> ResponseResult:
    status = int(response.status_code)
    payload = _upstream_json(response)
    if payload is not None and ("error" in payload or "detail" in payload):
        return _json_result(status, payload)
    text = getattr(response, "text", "") or fallback_message
    return _error_result(
        status,
        str(text)[:2000],
        code="audio_upstream_error",
        type_="invalid_request_error" if 400 <= status < 500 else "upstream_error",
    )


def _exception_text(exc: Exception) -> str:
    return str(getattr(exc, "message", None) or exc or type(exc).__name__)[:2000]


async def _authorize_model(model: str, router: object, auth: object) -> ResponseResult | None:
    from litellm.proxy._types import ProxyException
    from litellm.proxy.openai_files_endpoints.common_utils import authorize_model_for_key

    try:
        await authorize_model_for_key(model, router, auth)
    except ProxyException as exc:
        status = int(getattr(exc, "code", None) or 403)
        return _error_result(
            status,
            _exception_text(exc),
            code="model_access_denied",
            param="model",
        )
    return None


async def _pick_deployment(
    router: object,
    model: str,
) -> tuple[object | None, ResponseResult | None]:
    request_kwargs = {
        "model": model,
        "litellm_call_id": f"audio-{uuid4().hex}",
        "metadata": {"request_kind": "audio_generation"},
    }
    try:
        deployment = await router.async_get_available_deployment(
            model=model,
            request_kwargs=request_kwargs,
        )
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        if not isinstance(status, int) or not 400 <= status < 600:
            raise
        return None, _error_result(
            status,
            _exception_text(exc),
            code="audio_route_unavailable",
            type_="service_unavailable" if status >= 500 else "invalid_request_error",
        )
    return deployment, None


def _public_result_url(public_base_url: str, task_id: str) -> str:
    return f"{public_base_url.rstrip('/')}/v1/audio/generations/{quote(task_id, safe='')}/content"


async def _upstream_response(
    client: object,
    method: str,
    url: str,
    *,
    params: Mapping[str, object],
    context: str,
    json_body: Mapping[str, object] | None = None,
) -> tuple[object | None, int, ResponseResult | None]:
    try:
        request_kwargs = {"headers": _headers(params, json_body=json_body is not None)}
        if json_body is not None:
            request_kwargs["json"] = dict(json_body)
        response = await client.request(method, url, **request_kwargs)
    except httpx.TimeoutException:
        if context == "create":
            message = (
                "Audio task creation timed out. The provider may still have accepted it; "
                "do not submit a duplicate without checking the existing task or billing state."
            )
            code = "audio_create_timeout"
        else:
            message = "The audio provider timed out; re-query the same task id."
            code = "audio_upstream_timeout"
        return None, 504, _error_result(504, message, code=code, type_="upstream_error")
    except httpx.RequestError as exc:
        message = f"The audio provider could not be reached: {type(exc).__name__}"
        if context == "create":
            message += (
                ". The POST may still have reached the provider; do not submit a duplicate "
                "without checking task or billing state."
            )
        return (
            None,
            502,
            _error_result(
                502,
                message,
                code="audio_upstream_unreachable",
                type_="upstream_error",
            ),
        )
    if response.status_code >= 400:
        return (
            None,
            response.status_code,
            _upstream_error(response, fallback_message=f"Upstream HTTP {response.status_code}"),
        )
    if context == "content":
        return response, response.status_code, None
    payload = _upstream_json(response)
    if payload is None:
        return (
            None,
            502,
            _error_result(
                502,
                "The audio provider returned a non-JSON response.",
                code="audio_upstream_invalid_response",
                type_="upstream_error",
            ),
        )
    return payload, response.status_code, None


async def create_audio(
    request_body: Mapping[str, object],
    *,
    router: object,
    auth: object,
    client: object,
    public_base_url: str,
) -> ResponseResult:
    model = request_body.get("model")
    if not isinstance(model, str) or not model.strip():
        return _error_result(400, "`model` is required.", code="missing_model", param="model")
    model = model.strip()
    prompt = request_body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return _error_result(400, "`prompt` must be a non-empty string.", code="missing_prompt", param="prompt")
    auth_error = await _authorize_model(model, router, auth)
    if auth_error is not None:
        return auth_error
    if model not in audios._audio_generation_models():
        return _error_result(
            400,
            f"Model {model!r} is not a configured audio-generation route.",
            code="not_audio_generation_model",
            param="model",
        )
    deployment, error = await _pick_deployment(router, model)
    if error is not None:
        return error
    params, error = await _request_params(deployment)
    if error is not None:
        return error
    assert params is not None
    upstream = str(params["model"])
    url = f"{params['api_base']}/audio/generations"
    upstream_model = _mode_upstream_model(
        _upstream_model(upstream), request_body.get("mode")
    )
    upstream_body = {**request_body, "model": upstream_model}
    payload, status, error = await _upstream_response(
        client,
        "POST",
        url,
        params=params,
        context="create",
        json_body=upstream_body,
    )
    if error is not None:
        return error
    assert payload is not None
    task_id = payload.get("id")
    if not isinstance(task_id, str) or not task_id:
        return _error_result(
            502,
            "The audio provider returned no task id.",
            code="audio_upstream_invalid_response",
            type_="upstream_error",
        )
    public_id = encode_task_id(str(params["deployment_id"]), model, task_id)
    public_payload = {**payload, "id": public_id}
    if "result_url" in public_payload:
        public_payload["result_url"] = _public_result_url(public_base_url, public_id)
    return _json_result(status, public_payload)


async def _task_request_context(
    task_id: str,
    *,
    router: object,
    auth: object,
) -> tuple[dict[str, str] | None, dict[str, object] | None, ResponseResult | None]:
    decoded = decode_task_id(task_id)
    if decoded is None:
        return None, None, _error_result(
            400,
            "Invalid audio task id.",
            code="invalid_audio_task_id",
            param="task_id",
        )
    auth_error = await _authorize_model(decoded["m"], router, auth)
    if auth_error is not None:
        return None, None, auth_error
    deployment = _deployment_by_id(router, decoded["d"])
    if deployment is None or _deployment_parts(deployment)["model_name"] != decoded["m"]:
        return None, None, _error_result(
            404,
            "Audio task not found.",
            code="audio_task_not_found",
            param="task_id",
        )
    params, error = await _request_params(deployment)
    if error is not None:
        return None, None, error
    return decoded, params, None


async def get_audio_status(
    task_id: str,
    *,
    router: object,
    auth: object,
    client: object,
    public_base_url: str,
) -> ResponseResult:
    decoded, params, error = await _task_request_context(task_id, router=router, auth=auth)
    if error is not None:
        return error
    assert decoded is not None and params is not None
    url = f"{params['api_base']}/audio/generations/{quote(decoded['i'], safe='')}"
    payload, status, error = await _upstream_response(
        client,
        "GET",
        url,
        params=params,
        context="status",
    )
    if error is not None:
        return error
    assert payload is not None
    public_payload = {**payload, "id": task_id}
    if public_payload.get("status") == "completed" or "result_url" in public_payload:
        public_payload["result_url"] = _public_result_url(public_base_url, task_id)
    return _json_result(status, public_payload)


def _origin(url: str) -> tuple[str, str]:
    parsed = urlsplit(url)
    return parsed.scheme.lower(), parsed.netloc.lower()


def _safe_media_url(url: str, base_url: str) -> str | None:
    resolved = urljoin(base_url, url)
    parsed = urlsplit(resolved)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    if parsed.scheme.lower() == "http" and _origin(resolved) != _origin(base_url):
        return None
    return resolved


async def download_audio(
    task_id: str,
    *,
    router: object,
    auth: object,
    client: object,
) -> ResponseResult:
    decoded, params, error = await _task_request_context(task_id, router=router, auth=auth)
    if error is not None:
        return error
    assert decoded is not None and params is not None
    status_url = f"{params['api_base']}/audio/generations/{quote(decoded['i'], safe='')}"
    status_payload, _status, error = await _upstream_response(
        client,
        "GET",
        status_url,
        params=params,
        context="status",
    )
    if error is not None:
        return error
    assert status_payload is not None
    status = status_payload.get("status")
    if status != "completed":
        if status == "failed":
            task_error = status_payload.get("error")
            message = (
                task_error.get("message")
                if isinstance(task_error, Mapping)
                else str(task_error or "Audio generation failed.")
            )
            return _error_result(
                409,
                str(message),
                code="audio_task_failed",
                type_="invalid_request_error",
            )
        return _error_result(
            409,
            f"Audio task is not complete yet (status: {status or 'unknown'}). Poll the status endpoint again.",
            code="audio_not_ready",
            headers={"retry-after": "5"},
        )
    result_url = status_payload.get("result_url")
    if not isinstance(result_url, str) or not result_url:
        return _error_result(
            502,
            "Completed audio task has no result_url.",
            code="audio_upstream_invalid_response",
            type_="upstream_error",
        )
    base_url = f"{params['api_base']}/"
    current = _safe_media_url(result_url, base_url)
    if current is None:
        return _error_result(
            502,
            "The provider returned an unsafe audio download URL.",
            code="audio_download_url_invalid",
            type_="upstream_error",
        )
    base_origin = _origin(base_url)
    response = None
    for _ in range(MAX_REDIRECTS + 1):
        same_origin = _origin(current) == base_origin
        request_headers = (
            _headers(params, json_body=False)
            if same_origin
            else {"accept": "*/*"}
        )
        try:
            response = await client.request("GET", current, headers=request_headers)
        except httpx.RequestError as exc:
            return _error_result(
                502,
                f"Audio download failed: {type(exc).__name__}",
                code="audio_download_failed",
                type_="upstream_error",
            )
        location = response.headers.get("location")
        if response.status_code not in {301, 302, 303, 307, 308} or not location:
            break
        current = _safe_media_url(location, current)
        if current is None:
            return _error_result(
                502,
                "The provider redirected the audio download to an unsafe URL.",
                code="audio_download_url_invalid",
                type_="upstream_error",
            )
    assert response is not None
    if response.status_code >= 400:
        return _upstream_error(response, fallback_message=f"Audio download HTTP {response.status_code}")
    content_type = str(response.headers.get("content-type") or "application/octet-stream")
    if content_type.lower().startswith("application/json"):
        return _upstream_error(response, fallback_message="Audio download failed")
    length = response.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_AUDIO_BYTES:
        return _error_result(
            502,
            "The audio result exceeds the 128 MiB limit.",
            code="audio_result_too_large",
            type_="upstream_error",
        )
    content = response.content
    if not content:
        return _error_result(
            502,
            "The audio provider returned an empty file.",
            code="audio_result_empty",
            type_="upstream_error",
        )
    if len(content) > MAX_AUDIO_BYTES:
        return _error_result(
            502,
            "The audio result exceeds the 128 MiB limit.",
            code="audio_result_too_large",
            type_="upstream_error",
        )
    headers = {"cache-control": "private, max-age=0"}
    disposition = response.headers.get("content-disposition")
    if disposition:
        headers["content-disposition"] = disposition
    return ResponseResult(200, content, content_type, headers)


async def _read_json_request(request: object) -> tuple[dict[str, object] | None, ResponseResult | None]:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        chunks.append(chunk)
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None, _error_result(
                413,
                "Request body exceeds the 2 MiB limit.",
                code="request_too_large",
            )
    try:
        payload = json.loads(b"".join(chunks).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, _error_result(400, "Request body must be valid JSON.", code="invalid_json")
    if not isinstance(payload, dict):
        return None, _error_result(400, "Request body must be a JSON object.", code="invalid_json")
    return payload, None


def _response_for(result: ResponseResult, response_cls: object, json_response_cls: object) -> object:
    headers = dict(result.headers or {})
    if result.content_type == "application/json":
        return json_response_cls(
            json.loads(result.body.decode("utf-8")),
            status_code=result.status,
            headers=headers,
        )
    return response_cls(
        content=result.body,
        status_code=result.status,
        media_type=result.content_type,
        headers=headers,
    )


def _register_openai_routes() -> None:
    if getattr(_register_openai_routes, _ROUTES_REGISTERED_ATTR, False):
        return
    try:
        from litellm.proxy._types import LiteLLMRoutes
    except Exception:
        return
    routes = LiteLLMRoutes.openai_routes.value
    for path in (
        "/audio/generations",
        "/v1/audio/generations",
        "/audio/generations/{task_id}",
        "/v1/audio/generations/{task_id}",
        "/audio/generations/{task_id}/content",
        "/v1/audio/generations/{task_id}/content",
    ):
        if path not in routes:
            routes.append(path)
    setattr(_register_openai_routes, _ROUTES_REGISTERED_ATTR, True)


def register(app: object) -> None:
    """Register the audio generation, status and content routes on the proxy app."""

    if getattr(app, _REGISTERED_ATTR, False):
        return
    from fastapi import Depends, Request
    from fastapi.responses import JSONResponse, Response
    from litellm.proxy import proxy_server

    async def create_handler(
        request: Request,
        user_api_key_dict: object = Depends(proxy_server.user_api_key_auth),
    ) -> JSONResponse:
        payload, error = await _read_json_request(request)
        if error is not None:
            return _response_for(error, Response, JSONResponse)
        assert payload is not None
        async with httpx.AsyncClient(timeout=120, trust_env=False, follow_redirects=False) as client:
            result = await create_audio(
                payload,
                router=getattr(proxy_server, "llm_router", None),
                auth=user_api_key_dict,
                client=client,
                public_base_url=str(request.base_url),
            )
        return _response_for(result, Response, JSONResponse)

    async def status_handler(
        task_id: str,
        request: Request,
        user_api_key_dict: object = Depends(proxy_server.user_api_key_auth),
    ) -> JSONResponse:
        async with httpx.AsyncClient(timeout=60, trust_env=False, follow_redirects=False) as client:
            result = await get_audio_status(
                task_id,
                router=getattr(proxy_server, "llm_router", None),
                auth=user_api_key_dict,
                client=client,
                public_base_url=str(request.base_url),
            )
        return _response_for(result, Response, JSONResponse)

    async def content_handler(
        task_id: str,
        request: Request,
        user_api_key_dict: object = Depends(proxy_server.user_api_key_auth),
    ) -> Response:
        async with httpx.AsyncClient(timeout=600, trust_env=False, follow_redirects=False) as client:
            result = await download_audio(
                task_id,
                router=getattr(proxy_server, "llm_router", None),
                auth=user_api_key_dict,
                client=client,
            )
        return _response_for(result, Response, JSONResponse)

    create_handler.__annotations__ = {
        "request": Request,
        "user_api_key_dict": proxy_server.UserAPIKeyAuth,
        "return": JSONResponse,
    }
    status_handler.__annotations__ = {
        "task_id": str,
        "request": Request,
        "user_api_key_dict": proxy_server.UserAPIKeyAuth,
        "return": JSONResponse,
    }
    content_handler.__annotations__ = {
        "task_id": str,
        "request": Request,
        "user_api_key_dict": proxy_server.UserAPIKeyAuth,
        "return": Response,
    }
    for prefix in AUDIO_PATHS:
        app.add_api_route(prefix, create_handler, methods=["POST"], include_in_schema=False)
        app.add_api_route(f"{prefix}/{{task_id}}", status_handler, methods=["GET"], include_in_schema=False)
        app.add_api_route(f"{prefix}/{{task_id}}/content", content_handler, methods=["GET"], include_in_schema=False)
    _register_openai_routes()
    setattr(app, _REGISTERED_ATTR, True)
