from __future__ import annotations

import asyncio
import json
import os
import re
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

from .. import api_base as _api_base_module
from .. import generic_tasks as _generic_tasks_module
from ..core.model_contexts import published_reasoning_levels
from . import anthropic_non_stream as _anthropic_non_stream_module
from . import anthropic_sse as _anthropic_sse_module
from . import audio_input as _audio_input_module
from . import codex_fast_tier as _codex_fast_tier_module
from . import codex_contract as _codex_contract_module
from . import context_window as _context_window_module
from . import images_wire_bridge as _images_wire_bridge_module
from . import messages_web_search as _messages_web_search_module
from . import responses_request as _responses_request_module
from . import request_context as _request_context_module
from . import responses_execution as _responses_execution_module
from . import responses_output as _responses_output_module
from . import web_search_native as _web_search_native_module
from . import reasoning as _reasoning_module
from . import reasoning_replay as _reasoning_replay_module
from . import relay_balance as _relay_balance_module
from . import thinking_block_replay as _thinking_block_replay_module
from . import thinking_signature_replay as _thinking_signature_replay_module
from . import routing as _routing_module
from . import streaming as _streaming_module
from . import trace as _trace_module
from ..adapters import dsh_vision_router as _dsh_vision_router_module
from . import proxy_idle as _proxy_idle_module


from .base import (
    Any,
    List,
    Optional,
    _BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY,
    _CURRENT_EXCLUDED_DEPLOYMENT_IDS,
    _CURRENT_SURFACE_TARGET_DEPLOYMENT_ID,
    _CURRENT_SELECTED_DEPLOYMENT,
    _CURRENT_SELECTED_DEPLOYMENT_BOX,
    _CURRENT_VERIFIED_FALLBACK_DEPLOYMENT_IDS,
    _CURRENT_ROUTING_REQUEST_KWARGS,
    _GENERIC_HELPER_PATCH_ATTR,
    _CHAT_DISPATCH_BUDGET_PATCH_ATTR,
    _ORDER_PEER_FAILOVER_PATCH_ATTR,
    _RESPONSES_COMPLETION_STREAM_COMPLETED_PATCH_ATTR,
    _RESPONSES_COMPLETION_STREAM_DEFAULT_DONE_PATCH_ATTR,
    _RESPONSES_COMPLETION_STREAM_PATCH_ATTR,
    _RESPONSES_COMPLETION_STREAM_REASONING_END_PATCH_ATTR,
    _RESPONSES_COMPLETION_STREAM_TRANSFORM_PATCH_ATTR,
    _RESPONSES_CHAT_BRIDGE_REASONING_PATCH_ATTR,
    _RESPONSES_TOOL_SEARCH_BRIDGE_PATCH_ATTR,
    _ROUTING_CONSTRAINT_PATCH_ATTR,
    _RESTORED_REASONING_REPLAY_KEY,
    _SELECTED_DEPLOYMENT_MARKER_PATCH_ATTR,
    _SURFACE_TARGET_DEPLOYMENT_ID_KEY,
    _UPSTREAM_URL_SURFACE_ANTHROPIC,
    _UPSTREAM_URL_SURFACE_KEY,
    _UPSTREAM_URL_SURFACE_OPENAI_CHAT,
    _VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY,
    _install_websocket_frame_limit_patch,
    _install_uvicorn_shutdown_marker_patch,
    _normalize_response_completed_event_usage,
)


_ANTHROPIC_UNVERSIONED_ENDPOINT_PATCH_ATTR = (
    "_young_router_anthropic_unversioned_endpoint_patch"
)
_ANTHROPIC_RESPONSES_TOOL_ARGUMENTS_PATCH_ATTR = (
    "_young_router_anthropic_responses_tool_arguments_patch"
)
# LiteLLM treats these top-level request keys as caller-supplied credentials and
# pins them on whatever deployment it selects next
# (``get_dynamic_litellm_params``); a fallback hop may only present the next
# deployment's own params.
_REQUEST_SCOPED_CREDENTIAL_KEYS = frozenset({"api_key"})
_LATIN1_RESPONSE_HEADERS_PATCH_ATTR = (
    "_young_router_latin1_response_headers_patch"
)
_RESPONSES_COMPLETION_STREAM_OUTPUT_ITEM_PATCH_ATTR = (
    "_young_router_responses_completion_stream_output_item_patch"
)
#: LiteLLM's Chat-to-Responses iterator builds its reasoning item from a delta
#: that carries only ``reasoning_content``, so the ``response.output_item.added``
#: frame it queues states ``id``/``type``/``status`` and no ``summary`` at all,
#: and it never queues the ``response.reasoning_summary_part.added`` frame that
#: opens summary index 0.  A client reads both as what it needs before it can
#: render the thinking: the Codex desktop app drops summary deltas whose item
#: announced no ``summary`` array, so the whole block vanished from a route that
#: had streamed it, and the same frames landed under the answer instead.
#: ``_open_reasoning_summary_items`` restates both beside the item the stock
#: iterator queues.
_RESPONSES_WEBSOCKET_HTTP_BRIDGE_PATCH_ATTR = (
    "_young_router_responses_websocket_http_bridge_patch"
)
_STREAM_CHUNK_RESTAMP_PATCH_ATTR = "_young_router_stream_chunk_restamp_patch"
_RELAY_BALANCE_SELECTION_PATCH_ATTR = "_young_router_relay_balance_selection_patch"
_RUST_DISPATCH_PATCH_ATTR = "_young_router_rust_dispatch_patch"

# Patches that could not be installed in this build, by installer name.  Read by
# whoever needs to know a capability is missing; never a reason to raise.
_PATCH_INSTALL_FAILURES: dict[str, str] = {}


def _install_stream_chunk_restamp_patch() -> None:
    """Stamp the client-facing model without flattening a chunk's wire form.

    ``async_data_generator`` writes a delivered chunk as ``f"data: {chunk}"``,
    so a plain dict reaches the client as a Python repr and no SSE JSON frame
    at all.  Young Router's Responses events are a dict subclass whose
    ``__str__`` is that JSON frame.  LiteLLM 1.106.0 stamps the requested
    model onto a dict chunk by rebuilding it as ``{**chunk, "model": ...}``,
    which drops the subclass: every event then arrived unparseable and Codex
    reported ``stream closed before response.completed``.  1.105.1 mutated the
    same object and kept the class.  Keep the class on the copy this version
    makes, so the frame stays parseable for every client of the Responses API.
    """

    try:
        from litellm.proxy import proxy_server as _litellm_proxy_server
    except Exception:
        return

    original_restamp = getattr(
        _litellm_proxy_server,
        "_restamp_streaming_chunk_model",
        None,
    )
    if not callable(original_restamp) or getattr(
        original_restamp,
        _STREAM_CHUNK_RESTAMP_PATCH_ATTR,
        False,
    ):
        return

    def patched_restamp_streaming_chunk_model(
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        chunk = kwargs.get("chunk", args[0] if args else None)
        stamped, model_mismatch_logged = original_restamp(*args, **kwargs)
        if (
            stamped is not chunk
            and isinstance(chunk, dict)
            and type(chunk) is not dict
            and type(stamped) is dict
        ):
            try:
                stamped = type(chunk)(stamped)
            except Exception:
                pass
        return stamped, model_mismatch_logged

    setattr(
        patched_restamp_streaming_chunk_model,
        _STREAM_CHUNK_RESTAMP_PATCH_ATTR,
        True,
    )
    setattr(
        patched_restamp_streaming_chunk_model,
        "_original_restamp_streaming_chunk_model",
        original_restamp,
    )
    _litellm_proxy_server._restamp_streaming_chunk_model = (
        patched_restamp_streaming_chunk_model
    )


_STREAM_CHUNK_BUILDER_DICT_FUNCTION_CALL_PATCH_ATTR = (
    "_young_router_stream_chunk_builder_dict_function_call_patch"
)


def _install_stream_chunk_builder_dict_function_call_patch() -> None:
    """Read a dict-shaped legacy ``function_call`` in the streaming usage builder.

    ``stream_chunk_builder`` assembles the final response from the chunks it
    saw so LiteLLM can price and log the turn.  Its
    ``get_combined_function_call_content`` reads ``function_call.name`` and
    ``.arguments`` as attributes, but the legacy ``function_call`` field
    arrives as a plain dict from OpenAI-compatible relays.  That
    ``AttributeError`` is re-raised as a 500 ("Error building chunks for
    logging/streaming usage calculation") *while the answer is streaming*, so
    a delivered answer is cut at whatever token the logging pass reached.
    Observed live 2026-11-02 on flux-code's Chat stream: ten cuts in an hour,
    every one after visible output.

    The replacement keeps LiteLLM's shape and only reads both spellings.
    """

    try:
        from litellm.litellm_core_utils import streaming_chunk_builder_utils
    except Exception:
        return
    processor = getattr(streaming_chunk_builder_utils, "ChunkProcessor", None)
    original = getattr(processor, "get_combined_function_call_content", None)
    if not callable(original) or getattr(
        original,
        _STREAM_CHUNK_BUILDER_DICT_FUNCTION_CALL_PATCH_ATTR,
        False,
    ):
        return

    def patched_get_combined_function_call_content(
        self: Any,
        function_call_chunks: Any,
    ) -> Any:
        argument_list: list[str] = []
        first = function_call_chunks[0]["choices"][0]["delta"].get("function_call", "")
        name = first.get("name") if isinstance(first, dict) else getattr(first, "name", "")
        for chunk in function_call_chunks:
            for choice in chunk.get("choices") or ():
                function_call = (choice.get("delta") or {}).get("function_call")
                if not function_call:
                    continue
                arguments = (
                    function_call.get("arguments")
                    if isinstance(function_call, dict)
                    else getattr(function_call, "arguments", "")
                )
                argument_list.append(arguments or "")
        return streaming_chunk_builder_utils.FunctionCall(
            name=name or "",
            arguments="".join(argument_list),
        )

    setattr(
        patched_get_combined_function_call_content,
        _STREAM_CHUNK_BUILDER_DICT_FUNCTION_CALL_PATCH_ATTR,
        True,
    )
    setattr(
        patched_get_combined_function_call_content,
        "_original_get_combined_function_call_content",
        original,
    )
    processor.get_combined_function_call_content = (
        patched_get_combined_function_call_content
    )


def _install_responses_websocket_http_bridge_patch() -> None:
    """Serve Responses WebSocket clients through the managed HTTP bridge.

    LiteLLM's native Responses WebSocket mode dials ``wss://<api_base>``
    directly for providers whose config reports native WebSocket support
    (OpenAI, Azure).  Relay deployments expose the OpenAI Responses HTTP
    endpoint on hosts that reject the WebSocket upgrade with 404, so the
    client's WebSocket is closed before ``response.completed`` and Codex
    enters its reconnect loop.  Reporting no native support routes the
    connection through ``ManagedResponsesWebSocketHandler``, which streams
    over the working HTTP endpoint instead.
    """

    try:
        from litellm.llms.base_llm.responses.transformation import (
            BaseResponsesAPIConfig,
        )
    except Exception:
        return

    def patched_supports_native_websocket(self: Any) -> bool:
        return False

    setattr(
        patched_supports_native_websocket,
        _RESPONSES_WEBSOCKET_HTTP_BRIDGE_PATCH_ATTR,
        True,
    )
    BaseResponsesAPIConfig.supports_native_websocket = patched_supports_native_websocket
    for module_name, class_name in (
        ("litellm.llms.openai.responses.transformation", "OpenAIResponsesAPIConfig"),
        ("litellm.llms.azure.responses.transformation", "AzureOpenAIResponsesAPIConfig"),
    ):
        try:
            import importlib

            module = importlib.import_module(module_name)
            provider_config = getattr(module, class_name, None)
        except Exception:
            provider_config = None
        if provider_config is not None:
            provider_config.supports_native_websocket = patched_supports_native_websocket


def _install_latin1_response_headers_patch() -> None:
    try:
        from litellm.proxy.common_request_processing import (
            ProxyBaseLLMRequestProcessing,
        )
    except Exception:
        return

    # LiteLLM's callback capability cache is computed before the application
    # imports this module.  It otherwise decides that our response-header
    # hook is absent and never invokes it.  Recompute the cached capability
    # after registering the hook, without replacing LiteLLM's detector.
    callback_detector = getattr(ProxyBaseLLMRequestProcessing, "_callback_capabilities", None)
    if callable(callback_detector):
        try:
            callback_detector()
        except Exception:
            pass

    original_get_custom_headers = getattr(
        ProxyBaseLLMRequestProcessing,
        "get_custom_headers",
        None,
    )
    if not callable(original_get_custom_headers) or getattr(
        original_get_custom_headers,
        _LATIN1_RESPONSE_HEADERS_PATCH_ATTR,
        False,
    ):
        return

    def patched_get_custom_headers(*args: Any, **kwargs: Any) -> Any:
        headers = original_get_custom_headers(*args, **kwargs)
        if not isinstance(headers, dict):
            return headers
        compatible_headers: dict[Any, Any] = {}
        for key, value in headers.items():
            try:
                str(key).encode("latin-1")
                str(value).encode("latin-1")
            except UnicodeEncodeError:
                continue
            compatible_headers[key] = value
        return compatible_headers

    setattr(
        patched_get_custom_headers,
        _LATIN1_RESPONSE_HEADERS_PATCH_ATTR,
        True,
    )
    setattr(
        patched_get_custom_headers,
        "_original_get_custom_headers",
        original_get_custom_headers,
    )
    ProxyBaseLLMRequestProcessing.get_custom_headers = staticmethod(
        patched_get_custom_headers
    )


_MESSAGES_SSE_PATCH_ATTR = "_young_router_messages_sse_markup_patch"
_NON_STREAM_DISCONNECT_PATCH_ATTR = "_young_router_non_stream_disconnect_patch"


def _settle_abandoned_request(request_data: Any) -> None:
    """Close the progress row an abandoned whole-body turn left behind."""

    if not isinstance(request_data, dict):
        return
    request_id = _routing_module._trace_request_id(request_data)
    if not request_id:
        return
    from . import state as _state_module

    if _state_module._settle_recent_request(request_id, "client_disconnect"):
        _trace_module._request_route_trace(
            "request_log_closed_for_client_disconnect",
            request_data,
        )


def _install_non_stream_client_disconnect_patch() -> None:
    """Stop a bridged whole-body turn when its client has already gone.

    A non-streaming client has its own timeout.  Claude Code's fallback gives
    up after roughly a minute and retries; the bridge, meanwhile, keeps reading
    the upstream stream and holding the turn.  The row stayed ``发送中`` while
    the client was already on its next attempt, and the retries piled up as
    ghosts.  The endpoint has the Starlette ``Request``; this wrapper races the
    work against ``is_disconnected()`` and cancels it (the bridge's inner stream
    included) the moment the client leaves.
    """

    try:
        from litellm.proxy.common_request_processing import (
            ProxyBaseLLMRequestProcessing,
        )
        from starlette.requests import ClientDisconnect
    except Exception:
        return
    original = getattr(
        ProxyBaseLLMRequestProcessing,
        "base_process_llm_request",
        None,
    )
    if not callable(original) or getattr(
        original, _NON_STREAM_DISCONNECT_PATCH_ATTR, False
    ):
        return

    async def patched_base_process_llm_request(
        self: Any,
        request: Any,
        fastapi_response: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        route_type = kwargs.get("route_type")
        data = getattr(self, "data", None)
        if route_type != "anthropic_messages" or not isinstance(data, dict) or data.get(
            "stream"
        ) is True:
            return await original(
                self,
                request,
                fastapi_response,
                *args,
                **kwargs,
            )
        task = asyncio.ensure_future(
            original(self, request, fastapi_response, *args, **kwargs)
        )
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=1.0)
                if done:
                    return task.result()
                try:
                    disconnected = await request.is_disconnected()
                except Exception:
                    disconnected = False
                if not disconnected:
                    continue
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
                _settle_abandoned_request(data)
                raise ClientDisconnect()
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

    setattr(patched_base_process_llm_request, _NON_STREAM_DISCONNECT_PATCH_ATTR, True)
    setattr(
        patched_base_process_llm_request,
        "_original_base_process_llm_request",
        original,
    )
    ProxyBaseLLMRequestProcessing.base_process_llm_request = (
        patched_base_process_llm_request
    )


_LOCAL_RESTART_ANSWER_PATCH_ATTR = "_young_router_local_restart_answer_patch"


def _install_local_restart_answer_patch() -> None:
    """Answer a turn this worker's retirement cut with a retryable stop.

    A rolling restart retires every worker it replaces, and a turn still
    waiting for its first byte is cancelled with the rest.  That cancellation
    is a ``BaseException``, so no error handler below it claims it: Starlette's
    own middleware answered with a bare body-less ``500 Internal Server
    Error`` (live 2026-11-30 03:38:15, on the third attempt of a turn cut by six
    rolling restarts in ninety seconds).  The replacement worker is already
    listening by then, so a resend lands somewhere that can answer it -- which
    is exactly what the sanitized route failure tells the client to do, in the
    wording the streaming path already uses for the same cause.

    Only a cancellation that belongs to this worker's own teardown is turned
    into that stop: a cancellation the client caused by leaving is not a
    failure of the turn and stays a cooperative ``CancelledError``.
    """

    try:
        from litellm.proxy.common_request_processing import (
            ProxyBaseLLMRequestProcessing,
        )
    except Exception:
        return
    original = getattr(
        ProxyBaseLLMRequestProcessing,
        "base_process_llm_request",
        None,
    )
    if not callable(original) or getattr(
        original, _LOCAL_RESTART_ANSWER_PATCH_ATTR, False
    ):
        return

    async def patched_base_process_llm_request(
        self: Any,
        request: Any,
        fastapi_response: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        try:
            return await original(
                self,
                request,
                fastapi_response,
                *args,
                **kwargs,
            )
        except (Exception, asyncio.CancelledError) as exception:
            if _routing_module._is_sanitized_upstream_route_failure_error(exception):
                # An inner layer already answered this turn with its retryable
                # stop; wrapping it again would only stack a second class prefix
                # on the sentence the client reads.
                raise
            if not _routing_module._is_local_shutdown_exception(exception):
                raise
            data = getattr(self, "data", None)
            request_data = data if isinstance(data, dict) else {}
            model = request_data.get("model")
            raise _routing_module._sanitized_upstream_route_exception(
                model if isinstance(model, str) else None,
                exception,
                request_data,
            ) from exception

    setattr(patched_base_process_llm_request, _LOCAL_RESTART_ANSWER_PATCH_ATTR, True)
    setattr(
        patched_base_process_llm_request,
        "_young_router_original_base_process_llm_request",
        original,
    )
    ProxyBaseLLMRequestProcessing.base_process_llm_request = (
        patched_base_process_llm_request
    )


def _install_messages_sse_markup_patch() -> None:
    """Rewrite a Messages body where it is actually sent.

    The post-call streaming hook is not the Messages wire: measured on the
    gateway 2026-11-16, one probe's hook yielded 45 frames while the client
    received 208, so a filter there hides markup only from itself.  The body
    the endpoint returns is the last place the bytes can be changed, and
    ``streaming._yield_native_stream_with_output_limit_continuation`` keeps its
    own filter for the surfaces where the hook *is* the wire.

    Only ``/v1/messages`` bodies with ``stream`` set are wrapped, and only when
    the answer is streamed: a whole-body answer is assembled by
    ``anthropic_non_stream``, which lifts the same markup itself.
    """

    try:
        from litellm.proxy.common_request_processing import (
            ProxyBaseLLMRequestProcessing,
        )
    except Exception:
        return
    original = getattr(
        ProxyBaseLLMRequestProcessing,
        "base_process_llm_request",
        None,
    )
    if not callable(original) or getattr(original, _MESSAGES_SSE_PATCH_ATTR, False):
        return

    def wrap_streaming_response(result: Any, data: Any) -> Any:
        body = getattr(result, "body_iterator", None)
        if body is None or not hasattr(body, "__aiter__"):
            return result
        # A request whose search already ran (``messages_web_search``) carries
        # the exchange its client reads back by block type.  The blocks are
        # published before the route's own, and the rewriter moves every
        # upstream index past them.
        lead_blocks = _messages_web_search_module.marked_blocks(data)
        try:
            result.body_iterator = _anthropic_sse_module.rewrite_messages_sse(
                body,
                lead_blocks=lead_blocks or None,
            )
        except Exception:
            return result
        return result

    async def patched_base_process_llm_request(
        self: Any,
        request: Any,
        fastapi_response: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        result = await original(self, request, fastapi_response, *args, **kwargs)
        if kwargs.get("route_type") != "anthropic_messages":
            return result
        data = getattr(self, "data", None)
        if not isinstance(data, dict) or data.get("stream") is not True:
            return result
        return wrap_streaming_response(result, data)

    setattr(patched_base_process_llm_request, _MESSAGES_SSE_PATCH_ATTR, True)
    setattr(
        patched_base_process_llm_request,
        "_young_router_original_base_process_llm_request",
        original,
    )
    ProxyBaseLLMRequestProcessing.base_process_llm_request = (
        patched_base_process_llm_request
    )


def _install_anthropic_unversioned_endpoint_patch() -> None:
    try:
        from litellm import main as litellm_main
    except Exception:
        return

    original_complete = getattr(litellm_main, "_complete_anthropic", None)
    original_get_secret_bool = getattr(litellm_main, "get_secret_bool", None)
    if (
        not callable(original_complete)
        or not callable(original_get_secret_bool)
        or getattr(original_complete, _ANTHROPIC_UNVERSIONED_ENDPOINT_PATCH_ATTR, False)
    ):
        return

    skip_suffix = ContextVar("young_router_skip_anthropic_url_suffix", default=False)

    def patched_get_secret_bool(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX" and skip_suffix.get():
            return True
        return original_get_secret_bool(name, *args, **kwargs)

    def patched_complete(ctx: Any) -> Any:
        if not _api_base_module.is_unversioned_anthropic_messages_endpoint(
            getattr(ctx, "api_base", None)
        ):
            return original_complete(ctx)
        token = skip_suffix.set(True)
        try:
            return original_complete(ctx)
        finally:
            skip_suffix.reset(token)

    setattr(
        patched_complete,
        _ANTHROPIC_UNVERSIONED_ENDPOINT_PATCH_ATTR,
        True,
    )
    setattr(patched_complete, "_original_complete_anthropic", original_complete)
    litellm_main.get_secret_bool = patched_get_secret_bool
    litellm_main._complete_anthropic = patched_complete


def _enable_anthropic_prompt_caching() -> None:
    """Let LiteLLM mark the stable Claude prefix when the client cannot.

    Anthropic caches nothing unless the request carries ``cache_control``
    breakpoints, and only the native Messages surface can state them: a Codex
    ``/v1/responses`` turn carries no such field, so every turn of a thread
    reached a Claude route as fresh input.  Measured 2026-11-05 against this
    network's ``claude-opus-5-5`` route: the same ~7.4k-token prompt written
    through ``/v1/messages`` created a 7,360-token cache and read it back on
    the next turn, while three identical ``/v1/responses`` turns reported
    ``cache_write_tokens: 0`` and ``cached_tokens: 0`` each -- and the relay's
    own usage log billed all 42,658 input tokens of a Codex turn at full price.

    LiteLLM's switch adds the two breakpoints it documents (the system prompt
    and the trailing turn) to Claude models on an explicit-cache transport,
    and stands down when the request already carries client breakpoints, so a
    client that marks its own -- Pi's ``/v1/messages`` caching -- keeps its TTL
    and its four-block budget untouched.
    """

    try:
        import litellm
    except Exception:
        return
    litellm.enable_anthropic_prompt_caching = True


def _install_anthropic_responses_tool_arguments_patch() -> None:
    """Let a function call state its arguments on the item, not only in deltas.

    LiteLLM's Anthropic-to-Responses bridge opens a ``tool_use`` block from
    ``response.output_item.added`` and forwards arguments only from
    ``response.function_call_arguments.delta``.  The Responses wire also allows
    a function call to state its complete ``arguments`` on the item itself
    (``added`` or ``done``) without ever emitting a delta, and a relay that
    does so is not violating the schema.  Such a call reached Claude as
    ``tool_use`` with ``input: {}``: observed 2026-11-10 through
    ``/v1/messages`` on a Responses-pinned GPT route, where two parallel calls
    in one turn arrived -- one streamed its arguments and stayed intact, the
    other stated only the finished item and arrived empty.  Claude Code's Bash
    tool then answered ``InputValidationError: the required parameter command
    is missing`` on every attempt, and the model retried the same empty call
    until the client gave up and the turn was closed on disconnect.

    The accumulated delta text is the authoritative partial JSON, so this only
    appends the suffix the item states beyond it: a relay that streams a
    truncated call and finishes with the whole one is repaired too, while a
    relay whose deltas already carry the full arguments gets no duplicate
    bytes.  A call whose deltas and item disagree in the middle is left as the
    stream stated it -- reconciling two different JSON documents is not this
    patch's call.
    """

    from litellm.llms.anthropic.messages.responses_adapters.streaming_iterator import (
        AnthropicResponsesStreamWrapper,
    )

    original_process_event = getattr(
        AnthropicResponsesStreamWrapper, "_process_event", None
    )
    if not callable(original_process_event) or getattr(
        original_process_event,
        _ANTHROPIC_RESPONSES_TOOL_ARGUMENTS_PATCH_ATTR,
        False,
    ):
        return

    def _field(source: Any, name: str) -> Any:
        return source.get(name) if isinstance(source, dict) else getattr(source, name, None)

    def _item_id(event: Any, item: Any = None) -> str:
        # The wrapper keys its open block by the item's own id and closes it the
        # same way, so the item is the first answer when the event carries one.
        value = _field(item, "id") if item is not None else None
        if not isinstance(value, str) or not value:
            value = _field(event, "item_id")
        return value if isinstance(value, str) else ""

    def patched_process_event(self: Any, event: Any) -> Any:
        event_type = _field(event, "type")
        streamed = getattr(self, "_young_router_tool_argument_text", None)
        if streamed is None:
            streamed = {}
            setattr(self, "_young_router_tool_argument_text", streamed)

        if event_type == "response.function_call_arguments.delta":
            item_id = _item_id(event)
            delta = _field(event, "delta")
            if item_id and isinstance(delta, str) and delta:
                streamed[item_id] = streamed.get(item_id, "") + delta
        elif event_type == "response.output_item.done":
            item = _field(event, "item")
            if item is not None and _field(item, "type") == "function_call":
                item_id = _item_id(event, item)
                arguments = _field(item, "arguments")
                already = streamed.get(item_id, "") if item_id else ""
                if (
                    item_id
                    and item_id in getattr(self, "_item_id_to_block_index", {})
                    and isinstance(arguments, str)
                    and arguments
                    and arguments != already
                ):
                    suffix = arguments[len(already):] if arguments.startswith(already) else ""
                    if suffix:
                        original_process_event(
                            self,
                            {
                                "type": "response.function_call_arguments.delta",
                                "item_id": item_id,
                                "delta": suffix,
                            },
                        )
                        streamed[item_id] = already + suffix

        return original_process_event(self, event)

    setattr(
        patched_process_event,
        _ANTHROPIC_RESPONSES_TOOL_ARGUMENTS_PATCH_ATTR,
        True,
    )
    setattr(
        patched_process_event,
        "_original_process_event",
        original_process_event,
    )
    AnthropicResponsesStreamWrapper._process_event = patched_process_event


def _browser_compatible_headers_retry_kwargs(
    request_kwargs: dict,
) -> Optional[dict]:
    retry_kwargs = _responses_request_module._with_browser_compatible_headers_retry(request_kwargs)
    if retry_kwargs is None:
        return None
    header_kwargs = _responses_request_module._with_browser_compatible_headers(retry_kwargs)
    return header_kwargs or retry_kwargs


def _browser_compatible_headers_retry_entry(
    model_group: Optional[str],
    exception: Exception,
    request_kwargs: dict,
) -> Optional[dict]:
    model = _responses_execution_module._request_model_group(request_kwargs) or model_group
    if not isinstance(model, str) or not model.strip():
        return None
    entry: dict[str, Any] = {"model": model}
    target_order = request_kwargs.get("_target_order")
    if target_order is None:
        target_order = _responses_execution_module._failed_deployment_order(exception)
    if target_order is not None:
        entry["_target_order"] = target_order
    excluded_ids = sorted(_responses_request_module._request_excluded_deployment_ids(request_kwargs))
    if excluded_ids:
        entry["_excluded_deployment_ids"] = excluded_ids
    return entry


def _trace_codex_fast_tier_injected(request_kwargs: dict) -> None:
    requested_tier = _codex_fast_tier_module._codex_fast_default_service_tier(
        request_kwargs
    )
    if requested_tier is None:
        return
    _trace_module._route_trace(
        "codex_fast_default_service_tier_injected",
        request_id=_routing_module._trace_request_id(request_kwargs),
        session=_routing_module._trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=_routing_module._deployment_id_from_request(request_kwargs),
        route_key=_routing_module._deployment_route_key_from_request(request_kwargs),
        codex_fast_default_injected=True,
        service_tier=requested_tier,
        requested_service_tier=requested_tier,
        source="codex_config_fast_default",
    )



def _request_kwargs_from_positional_call(
    args: tuple,
    kwargs: dict,
    *,
    positional_index: int,
) -> Optional[dict]:
    request_kwargs = kwargs.get("request_kwargs")
    if isinstance(request_kwargs, dict):
        return request_kwargs
    if len(args) > positional_index and isinstance(args[positional_index], dict):
        return args[positional_index]
    return None


def _request_is_external_web_search_internal_call(request_kwargs: Optional[dict]) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    for metadata_key in ("litellm_metadata", "metadata"):
        metadata = request_kwargs.get(metadata_key)
        if not isinstance(metadata, dict):
            continue
        if (
            metadata.get("external_web_search_continuation") is True
            or metadata.get("external_web_search_synthesis") is True
        ):
            return True
    return False


def _request_local_verified_fallback_deployment(
    router: Any,
    model: Any,
    request_kwargs: Optional[dict],
    *,
    verified_ids: set[str],
    target_order: Any,
) -> Optional[dict]:
    if not verified_ids or not isinstance(model, str) or not model.strip():
        return None
    request_kwargs = request_kwargs if isinstance(request_kwargs, dict) else {}
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs,
        "metadata",
    ) or {}
    try:
        configured = _routing_module._router_configured_deployments(
            router,
            model,
            team_id=metadata.get("user_api_key_team_id"),
        )
    except Exception:
        return None

    constraints = request_kwargs.copy()
    if target_order is not None:
        constraints["_target_order"] = target_order
    constraints[_VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY] = sorted(verified_ids)
    candidates = _responses_request_module._with_retry_target_constraints(
        list(configured or []),
        constraints,
    )
    candidates, cooldown_deployments, cooldown_filtered = (
        _routing_module._with_active_deployment_cooldowns(
            candidates,
            request_kwargs=constraints,
        )
    )
    if not candidates:
        return None
    deployment = candidates[0]
    _trace_module._route_trace(
        "request_local_verified_fallback_selected",
        request_id=_routing_module._trace_request_id(request_kwargs),
        session=_routing_module._trace_session_context(request_kwargs),
        model_group=model,
        target_order=target_order,
        verified_deployment_ids=sorted(verified_ids),
        deployment=_routing_module._trace_deployment(deployment),
        cooldown_filtered=cooldown_filtered,
        cooldown_deployments=cooldown_deployments,
        request=_trace_module._trace_request_summary(request_kwargs),
    )
    return deployment


def _request_local_cooling_only_candidate_deployment(
    router: Any,
    model: Any,
    request_kwargs: Optional[dict],
    *,
    target_order: Any,
) -> Optional[dict]:
    """Hand a fresh request the least-cooling route when the pool is all cooling.

    A model group whose every candidate is quarantined has no route at all, so
    LiteLLM answers ``no deployments available`` for a group that is plainly
    configured -- the failure mode the cooldown must never produce.  The route
    whose cooldown ends first is the one that has waited longest, so it is the
    one handed back; the request then either succeeds or fails over through the
    ordinary peer machinery.  A recovery poll or a fallback attempt whose
    peers are all cooling is also served here -- a cooled route is the only
    answer left; the deliberate cooldown wait and the ordered peer chain are
    applied before this point.
    """

    if not isinstance(model, str) or not model.strip():
        return None
    request_kwargs = request_kwargs if isinstance(request_kwargs, dict) else {}
    # This is the last resort for a group with no selectable route left: a
    # recovery poll or a client fallback can only be served by attempting a
    # cooled route, so neither is excluded here.  A hard refusal is the one
    # answer that cannot help them, and with every route cooling it is also
    # the answer that turns an intermittent relay failure into an unavailable
    # model until the timer expires.
    metadata = _request_context_module._request_metadata_dict(
        request_kwargs,
        "metadata",
    ) or {}
    try:
        configured = _routing_module._router_configured_deployments(
            router,
            model,
            team_id=metadata.get("user_api_key_team_id"),
        )
    except Exception:
        return None

    constraints = request_kwargs.copy()
    if target_order is not None:
        constraints["_target_order"] = target_order
    candidates = _responses_request_module._with_retry_target_constraints(
        list(configured or []),
        constraints,
    )
    if not candidates:
        return None
    available, cooldown_deployments, cooldown_filtered = (
        _routing_module._with_active_deployment_cooldowns(
            candidates,
            request_kwargs=constraints,
        )
    )
    if available or not cooldown_filtered:
        return None

    deployment = min(
        candidates,
        key=lambda item: _cooldown_until_for_deployment(item, cooldown_deployments),
    )
    _trace_module._route_trace(
        "request_local_cooling_only_candidate_selected",
        request_id=_routing_module._trace_request_id(request_kwargs),
        session=_routing_module._trace_session_context(request_kwargs),
        model_group=model,
        target_order=target_order,
        deployment=_routing_module._trace_deployment(deployment),
        cooling_pool_size=len(candidates),
        cooldown_deployments=cooldown_deployments,
        request=_trace_module._trace_request_summary(request_kwargs),
    )
    return deployment


def _cooldown_until_for_deployment(
    deployment: dict,
    cooldown_deployments: list[dict[str, Any]],
) -> float:
    """When a deployment's cooldown ends, for choosing the longest-waiting route.

    A deployment matches on more than one key (its id, route, and base URL),
    so the earliest end wins: that is the moment this route becomes eligible
    again.
    """

    until_by_key = {
        str(entry.get("cooldown_key", "")): float(entry.get("cooldown_until") or 0.0)
        for entry in cooldown_deployments
        if isinstance(entry, dict)
    }
    ends = [
        until_by_key[cooldown_key]
        for cooldown_key in _routing_module._deployment_cooldown_filter_keys(deployment)
        if cooldown_key in until_by_key
    ]
    return min(ends) if ends else float("inf")


def _with_integer_order_tiers(model_list: Any) -> Any:
    """The same routes with every ``order`` on the integer tier ladder.

    LiteLLM 1.110 compares integer tiers and drops a fractional order, and a
    dropped order is not neutral: in a group that also states one integer
    order, those routes leave that single route as the only ordered tier, so
    every request is pinned to it.  The distinct orders of one public model are
    therefore ranked the way the old float comparison sorted them, which is
    exact however many decimal places a multiplier carries, and the number the
    user set is preserved on ``model_info.order`` for the editor.
    """

    if not isinstance(model_list, list):
        return model_list
    orders: dict[str, set[float]] = {}
    for entry in model_list:
        if not isinstance(entry, dict):
            continue
        params = entry.get("litellm_params")
        if not isinstance(params, dict):
            continue
        value = params.get("order")
        if isinstance(value, bool) or value is None:
            continue
        try:
            ordered = float(value)
        except (TypeError, ValueError):
            continue
        orders.setdefault(str(entry.get("model_name") or ""), set()).add(ordered)
    # A document this build wrote already states every order as an integer
    # tier.  Re-ranking those integers would compact a ladder the editor and
    # the request's ``_target_order`` already agree on -- a group whose middle
    # tiers are disabled would silently renumber the survivors.  Only a file
    # that still carries a fractional order needs the ladder.
    if not any(
        not value.is_integer()
        for values in orders.values()
        for value in values
    ):
        return model_list
    ranks = {
        (name, value): rank
        for name, values in orders.items()
        for rank, value in enumerate(sorted(values))
    }
    for entry in model_list:
        if not isinstance(entry, dict):
            continue
        params = entry.get("litellm_params")
        if not isinstance(params, dict):
            continue
        value = params.get("order")
        if isinstance(value, bool) or value is None:
            continue
        try:
            ordered = float(value)
        except (TypeError, ValueError):
            continue
        rank = ranks.get((str(entry.get("model_name") or ""), ordered))
        if rank is None or rank == value:
            continue
        info = entry.get("model_info")
        if isinstance(info, dict) and "order" not in info:
            info["order"] = value
        params["order"] = rank
    return model_list


def _install_integer_order_tiers_patch() -> None:
    """Hand LiteLLM the integer tier its selector actually compares.

    LiteLLM reads a deployment's ``order`` as an integer and treats a
    non-integral float as *no order at all*.  This app's relay-multiplier routes
    carry fractional orders (``0.09`` ... ``0.5``), so a group whose only
    integer order was the manual last-resort ``100`` had exactly one ordered
    route and every request was pinned to it -- measured live 2026-11-18: 53 of
    69 requests on the ``order: 100`` line, 16 on the ``order: 0.09`` one, and a
    fresh request with no session at all still landed on the last tier (the
    upstream socket went to the order-100 station).

    The Core writes the hundredths ladder itself, so this is for the file that
    predates that write and for routes added before the next Apply: the same
    number, on the scale the selector reads.
    """

    try:
        from litellm.router import Router
    except Exception:
        return
    original_init = getattr(Router, "__init__", None)
    if original_init is None or getattr(
        original_init, "_young_router_integer_order", False
    ):
        return

    def patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        if "model_list" in kwargs:
            kwargs["model_list"] = _with_integer_order_tiers(kwargs["model_list"])
        elif args and isinstance(args[0], list):
            args = (_with_integer_order_tiers(args[0]),) + tuple(args[1:])
        return original_init(self, *args, **kwargs)

    setattr(patched_init, "_young_router_integer_order", True)
    setattr(patched_init, "_young_router_original", original_init)
    Router.__init__ = patched_init


def _rust_router_subsystem() -> bool:
    """Whether this litellm build ships the Rust routing subsystem.

    The gateway pins its own litellm (1.106.4 has ``rust_bridge`` but no
    ``router_rust``/``router_python_host``), while a developer install may carry
    the newer module layout.  A patch that only exists to correct the Rust
    router must therefore say "not here" instead of raising: on 2026-11-20
    22:19 CST the unconditional import below took the whole gateway down -- 220
    "Application startup failed. Exiting." lines, port 4401 dead, every in-flight
    Codex turn frozen.  Nothing about a missing optional subsystem is worth
    refusing to serve.
    """

    import importlib.util

    return importlib.util.find_spec("litellm.router_rust") is not None


def _install_relay_balance_selection_patch() -> None:
    """Exclude non-positive balances both before tier selection and for direct IDs.

    A free route on the same account is kept: ``filter_deployments`` knows
    which routes the upstream prices at nothing, and the native handle receives
    only the ids it actually excludes.
    """
    if not _rust_router_subsystem():
        return
    from litellm.router_rust.core import RustCore
    try:
        from litellm.rust_bridge._rust import RouterCoreHandle
    except ImportError:  # Before LiteLLM 1.114 the handle lived in _native.
        from litellm.rust_bridge._native import RouterCoreHandle

    original_select = RustCore._answer_select_sync
    original_filter = RustCore._answer_callback_filters
    if getattr(original_select, _RELAY_BALANCE_SELECTION_PATCH_ATTR, False):
        return

    def with_balance_exclusions(original: Any) -> Any:
        @wraps(original)
        def call(self: Any, name: str, request: dict, *args: Any) -> Any:
            # The native call is handed the final routing document. Earlier
            # merges overwrite any exclusions inserted into `_routing_fields`.
            blocked = _relay_balance_module.blocked_deployment_ids(self.deployments)
            if blocked:
                blocked.update(request.get("excluded_ids", ()))
                request = {**request, "excluded_ids": sorted(blocked)}
            return original(self, name, request, *args)

        return call

    for name in ("start", "select", "healthy", "retry_stream", "fallback_stream"):
        setattr(RouterCoreHandle, name, with_balance_exclusions(getattr(RouterCoreHandle, name)))

    def without_excluded_candidates(step: dict) -> dict:
        # Rust applies excluded_ids after choosing the tier. A group whose
        # lowest tier is excluded still needs to be able to select the next.
        if step.get("stage") == "callback_filters" and step.get("excluded_ids"):
            excluded = set(step["excluded_ids"])
            return {
                **step,
                "candidates": [item for item in step["candidates"] if item not in excluded],
            }
        return step

    @wraps(original_select)
    def select_sync(self: Any, step: dict, *args: Any, **kwargs: Any) -> Any:
        return original_select(self, without_excluded_candidates(step), *args, **kwargs)

    @wraps(original_filter)
    async def filter_async(self: Any, step: dict, *args: Any, **kwargs: Any) -> Any:
        return await original_filter(self, without_excluded_candidates(step), *args, **kwargs)

    setattr(select_sync, _RELAY_BALANCE_SELECTION_PATCH_ATTR, True)
    RustCore._answer_select_sync = select_sync
    RustCore._answer_callback_filters = filter_async


def _excluded_deployment_ids_for_selection(
    request_kwargs: Optional[dict],
) -> set[str]:
    """The routes this attempt may not select.

    The request's own exclusions plus the deployment this turn's live head
    hedge is already prefilling.  The hedge runs under its own request id, so
    the walk that asks next cannot see it in ``_excluded_deployment_ids``; a
    turn-keyed reservation is the only thing that keeps one relay account from
    being asked for the same 50 KB prefill twice (live 2026-11-26, see
    ``streaming._LIVE_HEAD_HEDGE_ROUTES``).
    """

    excluded_ids = _responses_request_module._request_excluded_deployment_ids(
        request_kwargs
    )
    excluded_ids |= _streaming_module._live_head_hedge_deployment_ids(request_kwargs)
    return excluded_ids


def _install_routing_constraint_patch() -> None:
    try:
        from litellm.router import Router
    except Exception:
        return

    original_get_all_deployments = getattr(Router, "_get_all_deployments", None)
    if original_get_all_deployments is not None and not getattr(
        original_get_all_deployments,
        _ROUTING_CONSTRAINT_PATCH_ATTR,
        False,
    ):

        def patched_get_all_deployments(self: Any, *args: Any, **kwargs: Any) -> Any:
            deployments = original_get_all_deployments(self, *args, **kwargs)
            if not isinstance(deployments, list):
                return deployments
            constrained = deployments
            excluded_ids = _CURRENT_EXCLUDED_DEPLOYMENT_IDS.get()
            if excluded_ids:
                constrained = [
                    deployment
                    for deployment in constrained
                    if _responses_request_module._deployment_id(deployment) not in excluded_ids
                ]
            verified_ids = _CURRENT_VERIFIED_FALLBACK_DEPLOYMENT_IDS.get()
            if verified_ids:
                constrained = [
                    deployment
                    for deployment in constrained
                    if _responses_request_module._deployment_id(deployment)
                    in verified_ids
                ]
            target_deployment_id = _CURRENT_SURFACE_TARGET_DEPLOYMENT_ID.get()
            if target_deployment_id:
                constrained = [
                    deployment
                    for deployment in constrained
                    if _responses_request_module._deployment_id(deployment)
                    == target_deployment_id
                ]
            constrained, _cooldown_deployments, _cooldown_filtered = (
                _routing_module._with_active_deployment_cooldowns(
                    constrained,
                    request_kwargs=_CURRENT_ROUTING_REQUEST_KWARGS.get(),
                )
            )
            return constrained

        setattr(patched_get_all_deployments, _ROUTING_CONSTRAINT_PATCH_ATTR, True)
        setattr(
            patched_get_all_deployments,
            "_original_get_all_deployments",
            original_get_all_deployments,
        )
        Router._get_all_deployments = patched_get_all_deployments

    original_get_available_deployment = getattr(Router, "get_available_deployment", None)
    if original_get_available_deployment is not None and not getattr(
        original_get_available_deployment,
        _ROUTING_CONSTRAINT_PATCH_ATTR,
        False,
    ):

        def patched_get_available_deployment(self: Any, *args: Any, **kwargs: Any) -> Any:
            request_kwargs = _request_kwargs_from_positional_call(
                args,
                kwargs,
                positional_index=4,
            )
            excluded_ids = _excluded_deployment_ids_for_selection(request_kwargs)
            verified_ids = _responses_request_module._request_verified_fallback_deployment_ids(
                request_kwargs
            )
            target_order = _responses_request_module._request_target_order(request_kwargs)
            excluded_token = _CURRENT_EXCLUDED_DEPLOYMENT_IDS.set(excluded_ids or None)
            verified_token = _CURRENT_VERIFIED_FALLBACK_DEPLOYMENT_IDS.set(
                verified_ids or None
            )
            target_token = _CURRENT_SURFACE_TARGET_DEPLOYMENT_ID.set(
                _routing_module._request_surface_target_deployment_id(request_kwargs)
            )
            request_token = _CURRENT_ROUTING_REQUEST_KWARGS.set(request_kwargs)
            try:
                try:
                    return original_get_available_deployment(self, *args, **kwargs)
                except Exception as exc:
                    if not _routing_module._is_no_deployments_available_error(exc):
                        raise
                    model = kwargs.get("model")
                    if model is None and args:
                        model = args[0]
                    deployment = _request_local_verified_fallback_deployment(
                        self,
                        model,
                        request_kwargs,
                        verified_ids=verified_ids,
                        target_order=target_order,
                    )
                    if deployment is None:
                        deployment = _request_local_cooling_only_candidate_deployment(
                            self,
                            model,
                            request_kwargs,
                            target_order=target_order,
                        )
                    if deployment is None:
                        raise
                    return deployment
            finally:
                if isinstance(request_kwargs, dict):
                    request_kwargs.pop(_VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY, None)
                _CURRENT_ROUTING_REQUEST_KWARGS.reset(request_token)
                _CURRENT_SURFACE_TARGET_DEPLOYMENT_ID.reset(target_token)
                _CURRENT_VERIFIED_FALLBACK_DEPLOYMENT_IDS.reset(verified_token)
                _CURRENT_EXCLUDED_DEPLOYMENT_IDS.reset(excluded_token)

        setattr(patched_get_available_deployment, _ROUTING_CONSTRAINT_PATCH_ATTR, True)
        setattr(
            patched_get_available_deployment,
            "_original_get_available_deployment",
            original_get_available_deployment,
        )
        Router.get_available_deployment = patched_get_available_deployment

    original_async_get_available_deployment = getattr(
        Router,
        "async_get_available_deployment",
        None,
    )
    if original_async_get_available_deployment is None or getattr(
        original_async_get_available_deployment,
        _ROUTING_CONSTRAINT_PATCH_ATTR,
        False,
    ):
        return

    async def patched_async_get_available_deployment(
        self: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        request_kwargs = _request_kwargs_from_positional_call(
            args,
            kwargs,
            positional_index=1,
        )
        excluded_ids = _excluded_deployment_ids_for_selection(request_kwargs)
        verified_ids = _responses_request_module._request_verified_fallback_deployment_ids(
            request_kwargs
        )
        target_order = _responses_request_module._request_target_order(request_kwargs)
        excluded_token = _CURRENT_EXCLUDED_DEPLOYMENT_IDS.set(excluded_ids or None)
        verified_token = _CURRENT_VERIFIED_FALLBACK_DEPLOYMENT_IDS.set(
            verified_ids or None
        )
        target_token = _CURRENT_SURFACE_TARGET_DEPLOYMENT_ID.set(
            _routing_module._request_surface_target_deployment_id(request_kwargs)
        )
        request_token = _CURRENT_ROUTING_REQUEST_KWARGS.set(request_kwargs)
        try:
            try:
                return await original_async_get_available_deployment(
                    self,
                    *args,
                    **kwargs,
                )
            except Exception as exc:
                if not _routing_module._is_no_deployments_available_error(exc):
                    raise
                model = kwargs.get("model")
                if model is None and args:
                    model = args[0]
                deployment = _request_local_verified_fallback_deployment(
                    self,
                    model,
                    request_kwargs,
                    verified_ids=verified_ids,
                    target_order=target_order,
                )
                if deployment is None:
                    deployment = _request_local_cooling_only_candidate_deployment(
                        self,
                        model,
                        request_kwargs,
                        target_order=target_order,
                    )
                if deployment is None:
                    raise
                return deployment
        finally:
            if isinstance(request_kwargs, dict):
                request_kwargs.pop(_VERIFIED_FALLBACK_DEPLOYMENT_IDS_KEY, None)
            _CURRENT_ROUTING_REQUEST_KWARGS.reset(request_token)
            _CURRENT_SURFACE_TARGET_DEPLOYMENT_ID.reset(target_token)
            _CURRENT_VERIFIED_FALLBACK_DEPLOYMENT_IDS.reset(verified_token)
            _CURRENT_EXCLUDED_DEPLOYMENT_IDS.reset(excluded_token)

    setattr(patched_async_get_available_deployment, _ROUTING_CONSTRAINT_PATCH_ATTR, True)
    setattr(
        patched_async_get_available_deployment,
        "_original_async_get_available_deployment",
        original_async_get_available_deployment,
    )
    Router.async_get_available_deployment = patched_async_get_available_deployment


async def _call_deployment_with_reasoning_parameters_compat(
    dispatch: Any,
    kwargs: dict,
) -> Any:
    """Call one deployment, replaying it with a compatible reasoning shape.

    Some OpenAI-chat gateways convert a client reasoning request through their
    own per-model thinking table and refuse a model name they cannot map (a
    relay alias, for example a prefixed spelling of a Gemini model).  A
    Gemini-family upstream still honors the native Google thinking
    configuration, so that replay keeps the client's requested level; every
    other route falls back to the same completion without reasoning fields and
    keeps its provider default thinking behavior.  The successful shape is
    recorded so later requests are normalized before the upstream call.
    """

    stripped_budget_kwargs = _routing_module._without_context_sized_output_budget(kwargs)
    if stripped_budget_kwargs is not None:
        kwargs.clear()
        kwargs.update(stripped_budget_kwargs)
    try:
        return await dispatch(**kwargs)
    except Exception as exc:
        candidates = (
            _reasoning_module._reasoning_parameters_compat_retry_candidates(
                exc,
                kwargs,
            )
        )
        if not candidates:
            raise
        last_exc = exc
        for mode, retry_kwargs in candidates:
            _trace_module._route_trace(
                "reasoning_parameters_compat_retry_start",
                request_id=_routing_module._trace_request_id(retry_kwargs),
                session=_routing_module._trace_session_context(retry_kwargs),
                model_group=_responses_execution_module._request_model_group(
                    retry_kwargs
                ),
                deployment_id=_routing_module._deployment_id_from_request(
                    retry_kwargs
                ),
                route_key=_routing_module._deployment_route_key_from_request(
                    retry_kwargs
                ),
                mode=mode,
                exception=_routing_module._trace_exception(exc),
            )
            # The caller keeps one kwargs dict for the attempt, so each replay
            # must replace its reasoning fields in place rather than shadow
            # them; the candidate kwargs were built from the original request.
            kwargs.clear()
            kwargs.update(retry_kwargs)
            try:
                response = await dispatch(**kwargs)
            except Exception as retry_exc:
                last_exc = retry_exc
                _trace_module._route_trace(
                    "reasoning_parameters_compat_retry_error",
                    request_id=_routing_module._trace_request_id(kwargs),
                    session=_routing_module._trace_session_context(kwargs),
                    model_group=_responses_execution_module._request_model_group(
                        kwargs
                    ),
                    deployment_id=_routing_module._deployment_id_from_request(
                        kwargs
                    ),
                    route_key=_routing_module._deployment_route_key_from_request(
                        kwargs
                    ),
                    mode=mode,
                    original_exception=_routing_module._trace_exception(exc),
                    exception=_routing_module._trace_exception(retry_exc),
                )
                continue
            _routing_module._record_reasoning_parameters_compat(kwargs, mode)
            return response
        # A model that caps the output budget below what the client asked for
        # refuses with the ceiling in the sentence.  The same request with the
        # budget clamped to it is the compatible one, and the ceiling is
        # remembered so later turns clamp before the call.
        cap_retry = _routing_module._output_token_cap_retry_kwargs(last_exc, kwargs)
        if cap_retry is not None:
            cap_kwargs, cap = cap_retry
            _trace_module._route_trace(
                "output_token_cap_retry_start",
                request_id=_routing_module._trace_request_id(cap_kwargs),
                session=_routing_module._trace_session_context(cap_kwargs),
                model_group=_responses_execution_module._request_model_group(cap_kwargs),
                deployment_id=_routing_module._deployment_id_from_request(cap_kwargs),
                route_key=_routing_module._deployment_route_key_from_request(cap_kwargs),
                cap=cap,
                exception=_routing_module._trace_exception(last_exc),
            )
            kwargs.clear()
            kwargs.update(cap_kwargs)
            try:
                response = await dispatch(**kwargs)
            except Exception as retry_exc:
                _trace_module._route_trace(
                    "output_token_cap_retry_error",
                    request_id=_routing_module._trace_request_id(kwargs),
                    session=_routing_module._trace_session_context(kwargs),
                    model_group=_responses_execution_module._request_model_group(kwargs),
                    deployment_id=_routing_module._deployment_id_from_request(kwargs),
                    route_key=_routing_module._deployment_route_key_from_request(kwargs),
                    cap=cap,
                    original_exception=_routing_module._trace_exception(last_exc),
                    exception=_routing_module._trace_exception(retry_exc),
                )
                raise retry_exc
            _routing_module._record_output_token_cap(kwargs, cap)
            return response
        raise last_exc


def _trace_selected_deployment(
    request_kwargs: dict,
    deployment: dict,
    surface: str,
    function_name: Optional[str],
) -> None:
    """Record the route a turn was given, on whichever wire it is served.

    The request log and the UI row built from it key the selected route on this
    event, so a turn whose route needs no surface adaptation has to record it
    too, with no wire named.
    """

    image_request = _routing_module._request_is_standalone_image_generation(
        request_kwargs,
        function_name,
    )
    trace_deployment = deployment
    if image_request and isinstance(deployment.get("model_info"), dict):
        trace_deployment = deployment.copy()
        trace_deployment["model_info"] = {
            key: value
            for key, value in deployment["model_info"].items()
            if key != _UPSTREAM_URL_SURFACE_KEY
        }
    _trace_module._route_trace(
        "selected_deployment",
        request_id=_routing_module._trace_request_id(request_kwargs),
        session=_routing_module._trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        function_name=function_name,
        deployment=_routing_module._trace_deployment(
            trace_deployment,
            surface="" if image_request else surface,
        ),
        request=_trace_module._trace_request_summary(
            request_kwargs,
            call_type=function_name,
            method_name=function_name,
        ),
        target_order=_responses_request_module._request_target_order(request_kwargs),
        excluded_deployment_ids=sorted(
            _responses_request_module._request_excluded_deployment_ids(request_kwargs)
        ),
    )


def _install_selected_deployment_marker_patch() -> None:
    try:
        from litellm.router import Router
    except Exception:
        return

    original_update_kwargs_with_deployment = getattr(
        Router,
        "_update_kwargs_with_deployment",
        None,
    )
    shaping_modules = ()
    if original_update_kwargs_with_deployment is None:
        if not _rust_router_subsystem():
            return
        from litellm.router_rust.invoke import endpoints, prompt_management, shaping

        shaping_modules = (shaping, endpoints, prompt_management)
        original_update_kwargs_with_deployment = shaping.update_kwargs_with_deployment
    if original_update_kwargs_with_deployment is not None and not getattr(
        original_update_kwargs_with_deployment,
        _SELECTED_DEPLOYMENT_MARKER_PATCH_ATTR,
        False,
    ):

        # LiteLLM keeps adding optional switches to this method -- 1.107 added
        # ``splits_stream_timeout`` for the Responses handlers. Whatever this
        # wrapper does not interpret must reach the original: a pinned
        # signature raises ``TypeError`` inside deployment selection, before
        # the route is called, so every request on that handler answers as a
        # terminal route failure with no upstream attempt behind it.
        def patched_update_kwargs_with_deployment(
            self: Any,
            deployment: dict,
            kwargs: dict,
            function_name: Optional[str] = None,
            **upstream_kwargs: Any,
        ) -> None:
            _responses_execution_module._remember_request_model_group_before_deployment_update(kwargs)
            # The route is about to be called, which is the moment its
            # concurrency cap applies: the candidate filter already skipped a
            # full route when a peer was free, so reaching here with a full cap
            # means every candidate of the group is full.  A turn that is turned
            # away here is refused by this proxy with a reason of its own -- it
            # is never retried against the same full pool by a caller that reads
            # the refusal as an upstream rate limit.
            concurrency_cap = _routing_module._model_concurrency_cap(deployment)
            if concurrency_cap > 0 and not _routing_module._claim_deployment_concurrency_slot(
                kwargs,
                deployment,
                concurrency_cap,
            ):
                raise _routing_module._model_concurrency_rejection_exception(
                    kwargs,
                    deployment,
                )
            surface = _routing_module._request_surface_for_deployment(kwargs, deployment)
            # Read the client's replay before the surface adapter rewrites it:
            # ``input`` becomes ``messages`` for a Chat-shaped route, and the
            # answer that comes back then covers the whole restored context.
            restored_reasoning_replay = surface in {
                _UPSTREAM_URL_SURFACE_OPENAI_CHAT,
                _UPSTREAM_URL_SURFACE_ANTHROPIC,
            } and _responses_execution_module._chat_bridge_reasoning_included(kwargs)
            # ``make_call`` receives its kwargs by value, so the surface this
            # attempt was adapted to travels under the request id instead.
            _routing_module._remember_request_adapted_surface(kwargs, surface)
            if not surface:
                _routing_module._remember_selected_deployment(deployment)
                _trace_selected_deployment(kwargs, deployment, surface, function_name)
                force_browser_headers = _responses_request_module._request_forces_browser_compatible_headers(kwargs)
                result = original_update_kwargs_with_deployment(
                    self,
                    deployment,
                    kwargs,
                    function_name=function_name,
                    **upstream_kwargs,
                )
                _routing_module._remember_selected_deployment_for_request(kwargs, deployment)
                if force_browser_headers:
                    kwargs[_BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY] = True
                browser_kwargs = _responses_request_module._with_browser_compatible_headers(kwargs)
                if browser_kwargs is not None:
                    kwargs.clear()
                    kwargs.update(browser_kwargs)
                _routing_module._strip_image_generation_internal_request_keys(
                    kwargs,
                    function_name,
                )
                return result
            deployment_id = _responses_request_module._deployment_id(deployment)
            attempted_surfaces = (
                _routing_module._request_attempted_upstream_surfaces(kwargs)
                if deployment_id
                == _routing_module._request_surface_deployment_id(kwargs)
                else []
            )
            if surface not in attempted_surfaces:
                attempted_surfaces.append(surface)
            _routing_module._set_request_surface_state(
                kwargs,
                surface=surface,
                attempted_surfaces=attempted_surfaces,
                deployment_id=deployment_id,
                target_deployment_id=_routing_module._request_surface_target_deployment_id(kwargs),
            )
            _routing_module._remember_selected_deployment(
                deployment,
                surface=surface,
            )
            force_browser_headers = _responses_request_module._request_forces_browser_compatible_headers(kwargs)
            _trace_selected_deployment(kwargs, deployment, surface, function_name)
            result = original_update_kwargs_with_deployment(
                self,
                deployment,
                kwargs,
                function_name=function_name,
                **upstream_kwargs,
            )
            _routing_module._remember_selected_deployment_for_request(kwargs, deployment)
            _routing_module._apply_surface_adapter_to_request(
                kwargs,
                surface,
                deployment.get("litellm_params", {}).get("model"),
                function_name=function_name,
            )
            if restored_reasoning_replay:
                kwargs[_RESTORED_REASONING_REPLAY_KEY] = True
            if force_browser_headers:
                kwargs[_BROWSER_COMPATIBLE_HEADERS_RETRY_METADATA_KEY] = True

            from .responses_request import _with_browser_compatible_headers

            browser_kwargs = _with_browser_compatible_headers(kwargs)
            if browser_kwargs is not None:
                kwargs.clear()
                kwargs.update(browser_kwargs)
            _routing_module._strip_image_generation_internal_request_keys(
                kwargs,
                function_name,
            )
            return result

        setattr(
            patched_update_kwargs_with_deployment,
            _SELECTED_DEPLOYMENT_MARKER_PATCH_ATTR,
            True,
        )
        setattr(
            patched_update_kwargs_with_deployment,
            "_original_update_kwargs_with_deployment",
            original_update_kwargs_with_deployment,
        )
        if shaping_modules:
            # Both endpoint modules import this function directly. Patch their
            # references together so every active dispatch claims its lease.
            for module in shaping_modules:
                module.update_kwargs_with_deployment = patched_update_kwargs_with_deployment
        else:
            Router._update_kwargs_with_deployment = patched_update_kwargs_with_deployment

    original_make_call = getattr(Router, "make_call", None)
    if original_make_call is None or getattr(
        original_make_call,
        _SELECTED_DEPLOYMENT_MARKER_PATCH_ATTR,
        False,
    ):
        return

    async def patched_make_call(self: Any, original_function: Any, *args: Any, **kwargs: Any) -> Any:
        _routing_module._strip_image_generation_internal_request_keys(
            kwargs,
            getattr(original_function, "__name__", None),
        )
        token = _CURRENT_SELECTED_DEPLOYMENT.set(None)
        try:
            async def dispatch(**payload: Any) -> Any:
                kwargs.clear()
                kwargs.update(payload)
                return await _call_deployment_with_reasoning_parameters_compat(
                    lambda **request: original_make_call(self, original_function, *args, **request),
                    payload,
                )

            def prepare_chat_retry(active: dict) -> Optional[dict]:
                retry = active.copy()
                if not _routing_module._apply_current_selected_deployment_to_request(retry):
                    return None
                deployment_id = _routing_module._deployment_id_from_request(retry)
                if not deployment_id:
                    return None
                # Legacy LiteLLM resolves a model id directly, including in
                # versions whose selector no longer calls _get_all_deployments.
                retry["model"] = deployment_id
                retry[_SURFACE_TARGET_DEPLOYMENT_ID_KEY] = deployment_id
                return retry

            response = await _reasoning_replay_module.call_with_replay_repair(
                lambda: (
                    _codex_contract_module._call_with_tool_choice_compat(
                        dispatch, kwargs, "acompletion", prepare_retry=prepare_chat_retry
                    )
                    if getattr(original_function, "__name__", "") == "_acompletion"
                    else dispatch(**kwargs)
                ),
                kwargs,
            )
            marker = _CURRENT_SELECTED_DEPLOYMENT.get()
            if _routing_module._is_failed_responses_stream_response(response):
                failed_request = getattr(response, "request_data", None)
                if not isinstance(failed_request, dict):
                    failed_request = kwargs
                if marker is not None:
                    _routing_module._apply_selected_deployment_marker_to_request(
                        failed_request,
                        marker,
                    )
                if _routing_module._protocol_fallback_attempt_active(
                    failed_request,
                ):
                    _routing_module._mark_exception_for_deployment_failover(
                        response.exception,
                        failed_request,
                    )
                    raise response.exception
                if marker is not None and _routing_module._is_current_upstream_surface_incompatible_error(
                    response.exception,
                    failed_request,
                ):
                    _routing_module._clear_protocol_fallback_cache_for_request(
                        failed_request,
                        preserve_relaxed_tool_choice=True,
                    )
                    _routing_module._mark_exception_for_upstream_surface_failover(
                        response.exception,
                        failed_request,
                    )
                    raise response.exception
                return response
            if marker is not None:
                # LiteLLM invokes the streaming-iterator hook after make_call
                # returns.  Persist the selected route on the request object
                # before recording fallback success and before the context
                # marker is reset, so an initial stream failure can exclude
                # the route that actually failed and the cache records the
                # protocol that was really selected.
                _routing_module._apply_selected_deployment_marker_to_request(
                    kwargs,
                    marker,
                )
                _routing_module._record_protocol_fallback_success(kwargs)
                response = _routing_module._wrap_response_with_selected_deployment_marker(
                    response,
                    marker,
                )
            else:
                _routing_module._record_protocol_fallback_success(kwargs)
            # The answer a Chat-shaped deployment produces covers the client's
            # whole context, whatever route inside this call converted it: the
            # local bridge, or LiteLLM's own protocol fallback onto the
            # deployment's Chat surface.  The fact travels on the response
            # object because Codex reads it from the streaming HTTP header,
            # which LiteLLM assembles from this very object.
            response = _responses_execution_module._with_restored_reasoning_marker(
                response,
                kwargs,
            )
            return response
        except Exception as exc:
            marker = _CURRENT_SELECTED_DEPLOYMENT.get()
            if marker is not None:
                _routing_module._apply_selected_deployment_marker_to_request(
                    kwargs,
                    marker,
                )
            if (
                marker is not None
                and _routing_module._protocol_fallback_attempt_active(kwargs)
            ):
                _routing_module._mark_exception_for_deployment_failover(exc, kwargs)
            elif marker is not None and _routing_module._is_current_upstream_surface_incompatible_error(
                exc,
                kwargs,
            ):
                _routing_module._clear_protocol_fallback_cache_for_request(
                    kwargs,
                    preserve_relaxed_tool_choice=True,
                )
                _routing_module._mark_exception_for_upstream_surface_failover(
                    exc,
                    kwargs,
                )
            elif (
                marker is not None
                and _routing_module._is_request_scoped_priority_deployment_failover_error(
                    exc,
                    kwargs,
                )
                and not _routing_module._should_retry_with_browser_compatible_headers(exc, marker)
            ):
                _routing_module._mark_exception_for_deployment_failover(exc, marker)
            raise
        finally:
            _CURRENT_SELECTED_DEPLOYMENT.reset(token)

    setattr(patched_make_call, _SELECTED_DEPLOYMENT_MARKER_PATCH_ATTR, True)
    setattr(patched_make_call, "_original_make_call", original_make_call)
    Router.make_call = patched_make_call


def _next_deployment_kwargs(kwargs: dict) -> dict:
    """Hand the next deployment its own credentials, not the failed route's.

    LiteLLM reads a top-level ``api_key`` as a caller-supplied credential and
    pins it on every deployment it selects next (``get_dynamic_litellm_params``).
    The kwargs that reach a fallback still carry the *failed* deployment's
    request-scoped value, so the next hop authenticated with the previous
    route's key: observed as the local worker's token being presented to three
    unrelated stations, each answering HTTP 401 while its own configured key
    was valid, and the turn ending on "upstream auth or balance".  ``api_base``
    stays, because it is the surface adaptation this router applies per
    deployment rather than a credential.
    """

    return {
        key: value
        for key, value in kwargs.items()
        if key not in _REQUEST_SCOPED_CREDENTIAL_KEYS
    }


def _stream_for_a_streaming_client(response: Any, request_kwargs: dict) -> Any:
    """Never hand LiteLLM a buffered Responses object for a streaming request.

    Litellm's stream pipeline wraps whatever the route call returns and calls
    ``__aiter__`` on it; a bridge answer that stayed buffered (observed: a
    web-search round ending on the client's own tool call) crashed that wrapper
    with ``'dict' object has no attribute '__aiter__'``.  The client saw a
    broken stream and re-sent the identical turn, so the thread looked stuck.
    The payload leaves as ordinary Responses SSE instead.
    """

    if request_kwargs.get("stream") is not True:
        return response
    if _responses_output_module._response_is_async_iterable(response):
        return response
    if not isinstance(response, dict):
        return response
    if "output" not in response and "output_text" not in response:
        return response
    # Trace the conversion: without it the only evidence a buffered answer was
    # repaired is the absence of the crash it used to cause.
    _trace_module._route_trace(
        "responses_buffered_answer_streamed_for_client",
        request_id=_routing_module._trace_request_id(request_kwargs),
        session=_routing_module._trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        response_type=type(response).__name__,
        output_items=len(response.get("output") or []),
    )
    return _streaming_module._non_streaming_response_as_stream(
        response,
        request_kwargs,
    )


def _install_order_peer_failover_patch() -> None:
    try:
        from litellm.router import Router
        from litellm.router_utils.fallback_event_handlers import run_async_fallback
    except Exception:
        return

    original_common_utils = getattr(Router, "async_function_with_fallbacks_common_utils", None)
    if original_common_utils is None or getattr(
        original_common_utils,
        _ORDER_PEER_FAILOVER_PATCH_ATTR,
        False,
    ):
        return

    async def patched_common_utils(
        self: Any,
        e: Exception,
        disable_fallbacks: Optional[bool],
        fallbacks: Optional[List],
        context_window_fallbacks: Optional[List],
        content_policy_fallbacks: Optional[List],
        model_group: Optional[str],
        args: tuple,
        kwargs: dict,
        include_fallback_errors: bool = False,
    ) -> Any:
        if _routing_module._is_terminal_prompt_or_policy_error(e):
            _trace_module._route_trace(
                "terminal_error_fallback_suppressed",
                request_id=_routing_module._trace_request_id(kwargs),
                session=_routing_module._trace_session_context(kwargs),
                model_group=_responses_execution_module._request_model_group(kwargs)
                or model_group,
                request=_trace_module._trace_request_summary(kwargs),
                exception=_routing_module._trace_exception(e),
            )
            raise e
        browser_retry_kwargs = None
        if _routing_module._should_retry_with_browser_compatible_headers(e, kwargs):
            browser_retry_kwargs = _browser_compatible_headers_retry_kwargs(kwargs)
        if browser_retry_kwargs is not None and disable_fallbacks is not True:
            browser_retry_entry = _browser_compatible_headers_retry_entry(
                model_group,
                e,
                browser_retry_kwargs,
            )
            if browser_retry_entry is not None:
                peer_kwargs = {
                    "litellm_router": self,
                    "original_exception": e,
                    **_next_deployment_kwargs(browser_retry_kwargs),
                }
                peer_kwargs.setdefault("max_fallbacks", getattr(self, "max_fallbacks", 0))
                peer_kwargs.setdefault("fallback_depth", 0)
                if include_fallback_errors:
                    peer_kwargs["include_fallback_errors"] = True
                peer_kwargs.update(
                    {
                        "fallback_model_group": [browser_retry_entry],
                        "original_model_group": _responses_execution_module._request_model_group(kwargs)
                        or model_group,
                    }
                )
                _trace_module._route_trace(
                    "browser_compatible_headers_retry_start",
                    request_id=_routing_module._trace_request_id(kwargs),
                    session=_routing_module._trace_session_context(kwargs),
                    model_group=_responses_execution_module._request_model_group(kwargs)
                    or model_group,
                    peer_entry=browser_retry_entry,
                    request=_trace_module._trace_request_summary(browser_retry_kwargs),
                    exception=_routing_module._trace_exception(e),
                )
                return await run_async_fallback(*args, **peer_kwargs)
        if _routing_module._is_request_scoped_priority_deployment_failover_error(
            e,
            kwargs,
        ):
            # The attempt that held this route's slot is over.  A concurrency
            # refusal never took one, so releasing is a no-op for it; a real
            # failure frees the slot now instead of waiting for the lease to age
            # out, so the peer this attempt advances to starts from a true count.
            _routing_module._release_request_concurrency_slots(kwargs, deployment_only=True)
            _routing_module._mark_same_deployment_retry_exhausted(e)
            _routing_module._mark_exception_for_deployment_failover(e, kwargs)
        _routing_module._sync_failed_deployment_exclusions(kwargs, e)
        peer_entry = None
        if disable_fallbacks is not True:
            peer_entry = _responses_execution_module._ordered_deployment_fallback_entry(self, e, kwargs)
            if peer_entry is not None:
                peer_kwargs = {
                    "litellm_router": self,
                    "original_exception": e,
                    **_next_deployment_kwargs(kwargs),
                }
                peer_kwargs.setdefault("max_fallbacks", getattr(self, "max_fallbacks", 0))
                peer_kwargs.setdefault("fallback_depth", 0)
                if include_fallback_errors:
                    peer_kwargs["include_fallback_errors"] = True
                peer_kwargs.update(
                    {
                        "fallback_model_group": [peer_entry],
                        "original_model_group": _responses_execution_module._request_model_group(kwargs) or model_group,
                    }
                )
                _trace_module._route_trace(
                    (
                        "same_order_peer_fallback_start"
                        if peer_entry.get("_target_order") == _responses_execution_module._failed_deployment_order(e)
                        else "next_order_fallback_start"
                    ),
                    request_id=_routing_module._trace_request_id(kwargs),
                    session=_routing_module._trace_session_context(kwargs),
                    model_group=_responses_execution_module._request_model_group(kwargs) or model_group,
                    peer_entry=peer_entry,
                    request=_trace_module._trace_request_summary(kwargs),
                    exception=_routing_module._trace_exception(e),
                )
                return await run_async_fallback(*args, **peer_kwargs)

        if (
            peer_entry is None
            and _routing_module._is_upstream_tool_history_rejected_error(e)
        ):
            _routing_module._mark_tool_history_terminal(e)

        if _routing_module._is_request_scoped_priority_deployment_failover_error(
            e,
            kwargs,
        ):
            _trace_module._route_trace(
                "ordered_deployment_fallback_exhausted",
                request_id=_routing_module._trace_request_id(kwargs),
                session=_routing_module._trace_session_context(kwargs),
                model_group=_responses_execution_module._request_model_group(kwargs)
                or model_group,
                target_order=kwargs.get("_target_order"),
                excluded_deployment_ids=kwargs.get("_excluded_deployment_ids"),
                request=_trace_module._trace_request_summary(kwargs),
                exception=_routing_module._trace_exception(e),
            )
            decision_kwargs = _responses_execution_module._request_kwargs_with_model_group(
                model_group,
                kwargs,
            )
            if _routing_module._should_return_route_recovery_stream(
                e,
                decision_kwargs,
                self,
            ):
                _trace_module._route_trace(
                    "route_recovery_stream_returned",
                    request_id=_routing_module._trace_request_id(kwargs),
                    session=_routing_module._trace_session_context(kwargs),
                    model_group=_responses_execution_module._request_model_group(kwargs)
                    or model_group,
                    target_order=kwargs.get("_target_order"),
                    excluded_deployment_ids=kwargs.get("_excluded_deployment_ids"),
                    exception=_routing_module._trace_exception(e),
                )
                recovery_stream_kwargs = decision_kwargs.copy()
                recovery_stream_kwargs["_route_recovery_ignore_local_constraints"] = True
                return _routing_module._route_recovery_stream_response(
                    recovery_stream_kwargs,
                    e,
                )
            if _routing_module._should_sanitize_final_upstream_route_error(e):
                _routing_module._raise_sanitized_upstream_route_failure(
                    _responses_execution_module._request_model_group(kwargs)
                    or model_group,
                    e,
                    kwargs,
                )
            raise e

        _trace_module._route_trace(
            "litellm_model_group_fallback_suppressed",
            request_id=_routing_module._trace_request_id(kwargs),
            session=_routing_module._trace_session_context(kwargs),
            model_group=_responses_execution_module._request_model_group(kwargs) or model_group,
            target_order=kwargs.get("_target_order"),
            excluded_deployment_ids=kwargs.get("_excluded_deployment_ids"),
            request=_trace_module._trace_request_summary(kwargs),
            exception=_routing_module._trace_exception(e),
        )
        # Model identity is part of the request contract.  The Menu handles
        # same-model peer/order failover above; never hand LiteLLM a configured
        # model-group, client, context-window, or content-policy fallback that
        # could silently change the selected model.
        original_args = (
            self,
            e,
            disable_fallbacks,
            [],
            [],
            [],
            model_group,
            args,
            kwargs,
        )
        if include_fallback_errors:
            return await original_common_utils(
                *original_args,
                include_fallback_errors=True,
            )
        return await original_common_utils(*original_args)

    setattr(patched_common_utils, _ORDER_PEER_FAILOVER_PATCH_ATTR, True)
    setattr(patched_common_utils, "_original_common_utils", original_common_utils)
    Router.async_function_with_fallbacks_common_utils = patched_common_utils


def _install_generic_deployment_failover_patch() -> None:
    try:
        from litellm.router import Router
    except Exception:
        return

    original_helper = getattr(Router, "_ageneric_api_call_with_fallbacks_helper", None)
    if original_helper is None or getattr(original_helper, _GENERIC_HELPER_PATCH_ATTR, False):
        return

    async def patched_generic_helper(
        self: Any,
        model: str,
        original_generic_function: Any,
        **kwargs: Any,
    ) -> Any:
        for update_request in (
            _codex_fast_tier_module._with_codex_fast_default_service_tier,
            *_responses_request_module._CODEX_REQUEST_INSTRUCTION_STEPS,
        ):
            updated_kwargs = update_request(kwargs)
            if updated_kwargs is not None:
                kwargs = updated_kwargs
                if update_request is _codex_fast_tier_module._with_codex_fast_default_service_tier:
                    _trace_codex_fast_tier_injected(kwargs)
        target_order = kwargs.get("_target_order")
        excluded_deployment_ids = kwargs.get("_excluded_deployment_ids")
        external_web_search_internal = _request_is_external_web_search_internal_call(kwargs)
        retry_delay_seconds = _routing_module._stream_route_exhaustion_retry_delay_seconds()
        retry_attempt = 0
        _trace_module._route_trace(
            "generic_fallback_helper_start",
            request_id=_routing_module._trace_request_id(kwargs),
            session=_routing_module._trace_session_context(kwargs),
            model_group=model,
            target_order=target_order,
            excluded_deployment_ids=excluded_deployment_ids,
            request=_trace_module._trace_request_summary(
                kwargs,
                method_name=_trace_module._trace_function_name(original_generic_function),
            ),
        )
        wrapped_original_function = (
            _responses_execution_module._wrap_generic_function_for_deployment_failover(
                original_generic_function,
                outer_request_kwargs=kwargs,
            )
        )
        # A whole-body Messages turn can outlive a relay edge's silent-connection
        # ceiling while the same turn streamed would not (live 2026-11-11: the
        # client's fallback after one mid-stream frame error replayed a 655k-byte
        # request nine times into a ~2-minute 524/502 wall).  Ask the route with
        # ``stream: true`` and rebuild the message the client asked for; a route
        # that fails mid-stream raises here and the turn parks it like any other
        # route failure.
        wrapped_original_function = (
            _anthropic_non_stream_module.wrap_deployment_function(
                wrapped_original_function,
                method_name=_trace_module._trace_function_name(
                    original_generic_function
                ),
                client_streaming=kwargs.get("stream") is True,
            )
        )
        # A replayed ``thinking`` signature verifies only on the account that
        # issued it, and the station reports that refusal as its own 5xx
        # envelope, so the bytes meet the same wall on every attempt until they
        # are rewritten (2026-11-13: one Claude Code thread retried a 924,938-
        # token history nine times).  The repair is learned from the session and
        # the route, never applied speculatively: a signature that verifies is
        # proof the route is the right one for that history.
        wrapped_original_function = (
            _thinking_signature_replay_module.wrap_deployment_function(
                wrapped_original_function
            )
        )
        # A route in thinking mode refuses a history whose tool turns carry no
        # thinking block, and a thread served by more than one route always has
        # some: the other route answered through a wire without that block.
        # Live 2026-11-19 one Claude Code session had 92 assistant turns, 85
        # with thinking, and every replay of it was refused in under two
        # seconds until the missing blocks were restored.  Outside the
        # signature repair: that one rewrites signatures, this one adds blocks.
        wrapped_original_function = (
            _thinking_block_replay_module.wrap_deployment_function(
                wrapped_original_function
            )
        )
        while True:
            try:
                # One hop's dispatch: the await that ends when the upstream has
                # answered with a response object.  Streaming attempts bound it
                # with the request's first-event budget, because no stream
                # watchdog times that phase and the wait ends when the upstream
                # writes the response head -- after its prefill, not after the
                # handshake.  A whole-body call is left alone: its helper
                # returns only after the answer is complete, and a dispatch
                # budget there would cut legitimate long answers.
                dispatch = original_helper(
                    self,
                    model,
                    wrapped_original_function,
                    **kwargs,
                )
                if kwargs.get("stream") is True:
                    # The head is where this gateway's heavy replays spend
                    # their silence, so the hedge has to race the dispatch and
                    # not the first frame.
                    response = await _streaming_module._await_upstream_dispatch_with_head_hedge(
                        dispatch,
                        kwargs,
                    )
                else:
                    response = await dispatch
                if _context_window_module.request_was_shrunk():
                    # This payload reached the deployment only because a size
                    # refusal was answered with a shorter one.  Remembering it
                    # lets the next turn start inside the real ceiling instead
                    # of paying for the same discovery again.
                    _context_window_module.record_accepted_size(kwargs, model=model)
                if getattr(
                    response,
                    "_young_router_terminal_failed_stream",
                    False,
                ) is True:
                    # A terminal response.failed stream is the answer for this
                    # request. Treating the async iterable as a successful
                    # answer sends its refusal again as a new prompt.
                    return response
                response = _stream_for_a_streaming_client(response, kwargs)
                marker = _routing_module._selected_deployment_marker_from_response(
                    response
                )
                if marker is None:
                    marker = _routing_module._selected_deployment_marker_from_box()
                    response = _routing_module._wrap_response_with_selected_deployment_marker(
                        response, marker
                    )
                _routing_module._merge_request_routing_state_into_selected_deployment_marker(
                    marker,
                    kwargs,
                )
                return response
            except Exception as exc:
                # LiteLLM's generic helper catches the upstream 400 after its
                # callback has already returned.  Classify the exact
                # structured-compaction capability failure before any retry,
                # cooldown, peer selection, or route-recovery decision.  The
                # selected-deployment marker may be the only source of the
                # route's api_base/model_info after the callback rebuilt its
                # kwargs, so restore it first.
                _routing_module._apply_current_selected_deployment_to_request(kwargs)
                _routing_module._mark_real_compaction_failure_capability_unsupported(
                    kwargs,
                    exc,
                )
                _routing_module._mark_no_deployments_for_order_exhaustion(exc, kwargs)
                browser_retry_kwargs = None
                if _routing_module._should_retry_with_browser_compatible_headers(exc, kwargs):
                    browser_retry_kwargs = _browser_compatible_headers_retry_kwargs(kwargs)
                if browser_retry_kwargs is not None:
                    kwargs = browser_retry_kwargs
                    target_order = kwargs.get("_target_order")
                    excluded_deployment_ids = kwargs.get("_excluded_deployment_ids")
                    retry_attempt = 0
                    _trace_module._route_trace(
                        "browser_compatible_headers_retry_start",
                        request_id=_routing_module._trace_request_id(kwargs),
                        session=_routing_module._trace_session_context(kwargs),
                        model_group=model,
                        target_order=target_order,
                        excluded_deployment_ids=excluded_deployment_ids,
                        request=_trace_module._trace_request_summary(
                            kwargs,
                            method_name=_trace_module._trace_function_name(original_generic_function),
                        ),
                        exception=_routing_module._trace_exception(exc),
                    )
                    continue
                if _routing_module._is_request_scoped_priority_deployment_failover_error(
                    exc,
                    kwargs,
                ):
                    _routing_module._mark_exception_for_deployment_failover(exc, kwargs)
                _trace_module._route_trace(
                    "generic_fallback_helper_error",
                    request_id=_routing_module._trace_request_id(kwargs),
                    session=_routing_module._trace_session_context(kwargs),
                    model_group=model,
                    target_order=target_order,
                    excluded_deployment_ids=excluded_deployment_ids,
                    retry_attempt=retry_attempt,
                    request=_trace_module._trace_request_summary(
                        kwargs,
                        method_name=_trace_module._trace_function_name(original_generic_function),
                    ),
                    exception=_routing_module._trace_exception(exc),
                )
                # The generic router callback may have rebuilt kwargs from the
                # raw deployment and dropped model_info.  Reapply the selected
                # deployment marker before deciding whether this was a
                # text-only model; otherwise a vision-capable deployment could
                # be rewritten solely because its callback omitted metadata.
                _routing_module._apply_current_selected_deployment_to_request(kwargs)
                if _dsh_vision_router_module.should_attempt_dsh_vision_router(exc, kwargs):
                    _trace_module._route_trace(
                        "dsh_vision_router_fallback_start",
                        request_id=_routing_module._trace_request_id(kwargs),
                        session=_routing_module._trace_session_context(kwargs),
                        model_group=model,
                        request=_trace_module._trace_request_summary(
                            kwargs,
                            method_name=_trace_module._trace_function_name(original_generic_function),
                        ),
                        exception=_routing_module._trace_exception(exc),
                    )
                    try:
                        routed_kwargs = await _dsh_vision_router_module.dsh_vision_router_request_kwargs(kwargs)
                        if routed_kwargs is None:
                            raise RuntimeError("dsh-vision-router could not extract image references")
                        routed_kwargs.pop("model", None)
                        kwargs = routed_kwargs
                        target_order = kwargs.get("_target_order")
                        excluded_deployment_ids = kwargs.get("_excluded_deployment_ids")
                        retry_attempt = 0
                        _trace_module._route_trace(
                            "dsh_vision_router_fallback_retry_start",
                            request_id=_routing_module._trace_request_id(kwargs),
                            session=_routing_module._trace_session_context(kwargs),
                            model_group=model,
                            target_order=target_order,
                            excluded_deployment_ids=excluded_deployment_ids,
                            request=_trace_module._trace_request_summary(
                                kwargs,
                                method_name=_trace_module._trace_function_name(original_generic_function),
                            ),
                        )
                        continue
                    except Exception as router_exc:
                        _trace_module._route_trace(
                            "dsh_vision_router_fallback_error",
                            request_id=_routing_module._trace_request_id(kwargs),
                            session=_routing_module._trace_session_context(kwargs),
                            model_group=model,
                            original_exception=_routing_module._trace_exception(exc),
                            exception=_routing_module._trace_exception(router_exc),
                        )
                _responses_execution_module._restore_routing_constraints(
                    kwargs,
                    target_order=target_order,
                    excluded_deployment_ids=kwargs.get("_excluded_deployment_ids"),
                )
                # The proxy's own web-search call keeps none: its caller is the
                # turn that asked for the search, which has its own way on.
                # The per-failure budget replaced a per-call one and lost this
                # zero with it.
                retry_budget = (
                    0
                    if external_web_search_internal
                    else _routing_module._same_deployment_retry_budget(exc)
                )
                if (
                    retry_attempt < retry_budget
                    and _routing_module._should_retry_final_upstream_route_error(exc, kwargs)
                ):
                    retry_attempt += 1
                    await _routing_module._sleep_before_final_route_retry(
                        model,
                        exc,
                        kwargs,
                        attempt=retry_attempt,
                        max_retries=retry_budget,
                        configured_delay_seconds=retry_delay_seconds,
                    )
                    if (
                        _routing_module._is_forced_tool_choice_unsupported_error(
                            exc, kwargs
                        )
                        and _routing_module._can_relax_tool_choice(kwargs)
                    ):
                        _routing_module._mark_protocol_fallback_relax_tool_choice(
                            kwargs
                        )
                    # This attempt goes back to the route that failed, so that
                    # route must not still be excluded by the failover marking
                    # that ran moments ago.
                    _routing_module._allow_the_failed_deployment_again(exc, kwargs)
                    _responses_execution_module._restore_routing_constraints(
                        kwargs,
                        target_order=target_order,
                        excluded_deployment_ids=kwargs.get("_excluded_deployment_ids")
                        or excluded_deployment_ids,
                    )
                    continue
                # The explicit retry loop has now consumed the selected
                # route's budget (including the default zero extra attempts).
                # Do this before asking for an ordered peer/next-hop entry.
                _routing_module._mark_same_deployment_retry_exhausted(exc)
                _routing_module._sync_failed_deployment_exclusions(
                    kwargs,
                    exc,
                    deployment_id=_responses_execution_module._failed_deployment_id(exc),
                )
                decision_kwargs = _responses_execution_module._request_kwargs_with_model_group(model, kwargs)
                order_fallback_entry = None
                if not external_web_search_internal:
                    order_fallback_entry = _responses_execution_module._ordered_deployment_fallback_entry(
                        self,
                        exc,
                        decision_kwargs,
                    )
                if order_fallback_entry is not None:
                    for _credential_key in _REQUEST_SCOPED_CREDENTIAL_KEYS:
                        kwargs.pop(_credential_key, None)
                    kwargs.update(
                        {
                            key: value
                            for key, value in order_fallback_entry.items()
                            if key != "model"
                        }
                    )
                    target_order = kwargs.get("_target_order")
                    excluded_deployment_ids = kwargs.get("_excluded_deployment_ids")
                    _trace_module._route_trace(
                        "final_order_fallback_retry_start",
                        request_id=_routing_module._trace_request_id(kwargs),
                        session=_routing_module._trace_session_context(kwargs),
                        model_group=model,
                        target_order=target_order,
                        excluded_deployment_ids=excluded_deployment_ids,
                        peer_entry=order_fallback_entry,
                        request=_trace_module._trace_request_summary(
                            kwargs,
                            method_name=_trace_module._trace_function_name(original_generic_function),
                        ),
                        exception=_routing_module._trace_exception(exc),
                    )
                    continue
                if (
                    _routing_module._is_upstream_tool_history_rejected_error(exc)
                ):
                    _routing_module._mark_tool_history_terminal(exc)
                if (
                    not external_web_search_internal
                    and _routing_module._should_return_route_recovery_stream(exc, decision_kwargs, self)
                ):
                    _trace_module._route_trace(
                        "route_recovery_stream_returned",
                        request_id=_routing_module._trace_request_id(kwargs),
                        session=_routing_module._trace_session_context(kwargs),
                        model_group=model,
                        target_order=target_order,
                        excluded_deployment_ids=kwargs.get("_excluded_deployment_ids"),
                        exception=_routing_module._trace_exception(exc),
                    )
                    recovery_stream_kwargs = _responses_execution_module._request_kwargs_with_model_group(model, kwargs)
                    recovery_stream_kwargs = recovery_stream_kwargs.copy()
                    recovery_stream_kwargs[
                        "_route_recovery_ignore_local_constraints"
                    ] = True
                    return _routing_module._route_recovery_stream_response(recovery_stream_kwargs, exc)
                if (
                    _routing_module._is_route_recovery_poll_payload(decision_kwargs)
                    and _routing_module._is_route_recovery_poll_error(exc)
                ):
                    _trace_module._route_trace(
                        "route_recovery_poll_error_propagated",
                        request_id=_routing_module._trace_request_id(kwargs),
                        session=_routing_module._trace_session_context(kwargs),
                        model_group=model,
                        target_order=target_order,
                        excluded_deployment_ids=kwargs.get("_excluded_deployment_ids"),
                        exception=_routing_module._trace_exception(exc),
                    )
                    raise
                if _routing_module._should_return_failed_responses_stream(exc, kwargs):
                    _trace_module._route_trace(
                        "responses_failed_stream_returned",
                        request_id=_routing_module._trace_request_id(kwargs),
                        session=_routing_module._trace_session_context(kwargs),
                        model_group=model,
                        target_order=target_order,
                        excluded_deployment_ids=kwargs.get("_excluded_deployment_ids"),
                        exception=_routing_module._trace_exception(exc),
                    )
                    failed_stream_kwargs = _responses_execution_module._request_kwargs_with_model_group(model, kwargs)
                    failed_stream_kwargs["original_generic_function"] = wrapped_original_function
                    return _routing_module._failed_responses_stream_response(failed_stream_kwargs, exc)
                if (
                    kwargs.get("stream") is True
                    and "input" in kwargs
                    and _routing_module._recovery_max_seconds_for_request(kwargs) <= 0
                    and _routing_module._is_route_recovery_poll_error(exc)
                ):
                    failed_stream_kwargs = _responses_execution_module._request_kwargs_with_model_group(model, kwargs)
                    failed_stream_kwargs["original_generic_function"] = wrapped_original_function
                    return _routing_module._failed_responses_stream_response(failed_stream_kwargs, exc)
                if _routing_module._should_sanitize_final_upstream_route_error(exc):
                    _routing_module._raise_sanitized_upstream_route_failure(model, exc, kwargs)
                raise

    setattr(patched_generic_helper, _GENERIC_HELPER_PATCH_ATTR, True)
    setattr(patched_generic_helper, "_original_helper", original_helper)
    Router._ageneric_api_call_with_fallbacks_helper = patched_generic_helper


def _install_chat_dispatch_budget_patch() -> None:
    """Give the chat-completions hop the same dispatch budget.

    ``acompletion`` does not go through ``_ageneric_api_call_with_fallbacks_helper``:
    its chain is ``async_function_with_fallbacks`` → ``async_function_with_retries``
    → ``make_call`` → ``_acompletion``.  Measured 2026-11-15 with a real Router
    and an upstream that accepts the connection and then says nothing: the
    Responses hop was cut by the dispatch budget, the chat hop was not, and it
    hung for the whole 45 s the probe allowed.  The chat wire is not a side
    path here -- it is what the Responses→Chat bridge sends, and it is what a
    plain ``/v1/chat/completions`` client of this gateway sends.

    ``make_call`` is the per-deployment dispatch: it returns the response object
    (for a streaming call, once the head has arrived) and nothing above it in
    the chain touches a socket.
    """

    try:
        from litellm.router import Router
    except Exception:
        return

    original_make_call = getattr(Router, "make_call", None)
    if original_make_call is None or getattr(
        original_make_call, _CHAT_DISPATCH_BUDGET_PATCH_ATTR, False
    ):
        return

    async def patched_make_call(self: Any, original_function: Any, *args: Any, **kwargs: Any) -> Any:
        dispatch = original_make_call(self, original_function, *args, **kwargs)
        if kwargs.get("stream") is not True:
            return await dispatch
        # A chat relay that buffers its answer writes no response head until it
        # has prefilled -- measured 2026-11-20: 504 s and one 13.69 s against
        # the live wawapii routes -- so the head is exactly where the silence
        # is and where a sibling has to be raced, the same way the generic
        # helper already races it for Responses.
        return await _streaming_module._await_upstream_dispatch_with_head_hedge(
            dispatch, kwargs
        )

    setattr(patched_make_call, _CHAT_DISPATCH_BUDGET_PATCH_ATTR, True)
    setattr(patched_make_call, "_original_make_call", original_make_call)
    Router.make_call = patched_make_call


#: The host ops whose failed attempt settles its own request row.  The routed
#: wires get their dispatch wrapped below; the Images wires do not (their
#: provider call must keep the body the client sent), but they share the walk's
#: rule that one request's logging object reports one failure, so every hop
#: after the first ends with nobody else writing its terminal row.
_SETTLE_ONLY_DISPATCH_OPS = frozenset(_routing_module._IMAGE_GENERATION_CALL_TYPES)


def _close_failed_dispatch_attempt(
    op: str,
    request: Any,
    marker: Any,
    previous_marker: Any,
    exception: Any,
) -> bool:
    """Write the terminal row of a hop LiteLLM's failure callbacks will not.

    A failure raises to the walk, which decides the retry or the fallback; the
    attempt is over either way, and its progress row must say how it ended.
    LiteLLM's logging object writes only the first failure of a request, so
    every hop after that one closes here -- the chat wire's 429 and the Images
    wire's 404 alike.  ``marker`` is the selected-deployment marker the hop's
    pre-call hook pinned its row on, which is what joins the row even though
    the next hop's kwargs carry a different call id.

    A hop that published no row (the marker is the one this attempt inherited)
    has nothing to close.  Only the chat wire's refusal is charged to its route
    here; an Images refusal is classified by the handlers that see it, and a
    deterministic "Images API is not supported" is not the route's health.
    """

    if marker is previous_marker or not isinstance(exception, Exception):
        return False
    failed_request = dict(request) if isinstance(request, dict) else {}
    if op == "acompletion":
        # A chat refusal that reached the driver directly was charged to no
        # route: a relay answering 429/403 for its exhausted accounts was then
        # re-selected for the whole recovery window (live 2026-11-28
        # 02:54-03:01: nine 429s, 6.5 min to the first frame).  The marker is
        # this attempt's own row, so the charge names the route that refused.
        # It stands even when the attempt published no row to close.
        _routing_module._mark_exception_for_deployment_failover(
            exception, failed_request
        )
    request_id = _routing_module._pending_request_log_id_from_marker(marker)
    if not request_id:
        return False
    return _routing_module._settle_failed_attempt(
        failed_request,
        exception,
        event="request_log_closed_for_dispatch_failure",
        request_id=request_id,
    )


def _close_cancelled_dispatch_attempt(
    op: str,
    request: Any,
    marker: Any,
    previous_marker: Any,
    cancellation: Any,
) -> bool:
    """Close the attempt row a cancelled dispatch left in flight.

    A cancelled hop writes no terminal row: the provider call never returns,
    LiteLLM's failure callback is not run for it, and the retry that follows
    publishes a row of its own -- so the row that was open when the worker
    retired said 发送中 until the viewer's stale window expired (live 2026-11-30
    03:38:15: a turn cut by a rolling restart kept 发送中 while the client was
    shown HTTP 500).  The cancellation is what ended the attempt, and the
    reason names which side ended it: this worker's own retirement, the head
    race this router cancelled the loser of, or the reader closing the turn.
    A graceful retirement is a rolling worker handover, not a service restart --
    the service keeps serving and only this worker is replaced -- so it is
    named ``worker_reload``; the boot sweep keeps the ``service_restart`` words
    for a process a real restart replaced.  A race loser was cancelled by the
    router because a sibling produced the head, and the turn went on to be
    answered there: naming it a client stop told the log a person pressed stop
    on two delivered turns, and the cooldown those losses earned then read as a
    punishment for the stop (live 2026-12-11 05:43 on the gateway).

    Only an attempt that published a row (its marker is not the one this hop
    inherited) has one to close.
    """

    if marker is previous_marker:
        return False
    request_id = _routing_module._pending_request_log_id_from_marker(marker)
    if not request_id:
        return False
    local_restart = _routing_module._is_local_shutdown_exception(cancellation)
    cancelled_request = dict(request) if isinstance(request, dict) else {}
    # The race marks the tasks it cancels (``_young_router_hedge_lost``); a
    # cancellation for any other reason is the reader's or this worker's.
    hedge_lost = not local_restart and bool(
        getattr(asyncio.current_task(), "_young_router_hedge_lost", False)
    )
    from . import state as _state_module

    if hedge_lost:
        return _state_module._settle_hedge_request(request_id)
    reason = "worker_reload" if local_restart else "client_disconnect"
    if not _state_module._settle_recent_request(request_id, reason):
        return False
    _trace_module._request_route_trace(
        "request_log_closed_for_cancelled_dispatch",
        cancelled_request,
        reason=reason,
        call_type=op,
    )
    return True


def _install_rust_dispatch_patch() -> None:
    """Bound the provider await and race full routed Responses attempts.

    The Rust driver bypasses the Python generic helper and make_call. Put the
    deadline on its provider invocation and race outside the driver so the
    winner owns its stream, routing metadata, and outcome callbacks.
    """
    if not _rust_router_subsystem():
        # Same reason as above: the pinned gateway build routes in Python, so
        # the driver this patch rewrites is not installed at all.
        return
    from litellm.responses.streaming_iterator import BaseResponsesAPIStreamingIterator
    from litellm.router_python_host import PythonHost
    from litellm.router_rust import core as rust_router
    from litellm.router_rust.core import RustCore, _Driver
    from litellm.types.llms.openai import ResponseCompletedEvent
    from litellm.types.router import RouterRateLimitError

    original_drive = RustCore._drive
    if getattr(original_drive, _RUST_DISPATCH_PATCH_ATTR, False):
        return
    original_attempt = _Driver._routed_attempt
    original_invoke = PythonHost.invoke
    original_open_stream = rust_router.open_attempt_stream
    attempt_scope = ContextVar("young_router_rust_dispatch_scope", default=None)
    routed_ops = {"acompletion", "aresponses", "anthropic_messages"}
    images_ops = _SETTLE_ONLY_DISPATCH_OPS - routed_ops

    @wraps(original_open_stream)
    async def open_attempt_stream(
        attempt: Any,
        response: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        try:
            # Forward the whole upstream signature. LiteLLM 1.114 added the
            # ``first_output`` deadline after ``response``; versions before it
            # call this hook with two arguments. The wrapper must not pin the
            # arity, or every routed stream fails before reaching the provider.
            stream = await original_open_stream(attempt, response, *args, **kwargs)
        except asyncio.CancelledError:
            # The Chat driver may still be reading the first chunk after the
            # HTTP head. The race has no stream result it can close yet.
            await _streaming_module._close_async_iterator_safely(response)
            raise
        if (
            attempt.op != "aresponses"
            or stream is response
            or not isinstance(response, BaseResponsesAPIStreamingIterator)
        ):
            return stream
        close = stream.aclose

        async def close_responses_stream() -> None:
            # Young Router stops reading at the terminal event. LiteLLM's
            # deferred report otherwise runs only on an additional EOF read.
            terminal = stream.completed_response
            if isinstance(terminal, ResponseCompletedEvent):
                usage = terminal.response.usage
                attempt.report_success((usage.total_tokens or 0) if usage else 0, terminal)
            try:
                await close()
            finally:
                if not stream.yielded_first_chunk:
                    # Closing a generator before its first read skips its
                    # finally block; the losing hedge still owns a connection.
                    await _streaming_module._close_async_iterator_safely(response)

        stream.aclose = close_responses_stream
        return stream

    @wraps(original_attempt)
    async def routed_attempt(
        self: Any, step: dict, attempt: Any, *args: Any, **kwargs: Any
    ) -> Any:
        op = self._plan.host_op
        if op not in routed_ops and op not in images_ops:
            return await original_attempt(self, step, attempt, *args, **kwargs)
        selected_box = _CURRENT_SELECTED_DEPLOYMENT_BOX.get()
        if not isinstance(selected_box, dict):
            selected_box = {}
        previous_marker = selected_box.get("marker")
        box_token = _CURRENT_SELECTED_DEPLOYMENT_BOX.set(selected_box)
        marker_token = _CURRENT_SELECTED_DEPLOYMENT.set(None)
        scope_token = attempt_scope.set((op, self._request))
        try:
            outcome = await original_attempt(self, step, attempt, *args, **kwargs)
            if outcome.get("ok") is False:
                # The driver's next attempt can overwrite this progress entry,
                # and LiteLLM's shared logging object reports only the first
                # failure, so every later refused hop is closed here.
                _close_failed_dispatch_attempt(
                    op,
                    self._request,
                    selected_box.get("marker"),
                    previous_marker,
                    self.last_error,
                )
                if (
                    op == "aresponses"
                    and isinstance(self.last_error, Exception)
                    and _audio_input_module.has_audio(self._request)
                    and _routing_module._is_audio_input_unsupported_error(self.last_error, self._request)
                    and (deployment_id := step.get("deployment_id"))
                    and outcome.get("outside_deployment") is not True
                ):
                    _audio_input_module.remember_refusal(deployment_id, self._request)
                    outcome = {**outcome, "failed_deployment_id": deployment_id, "num_retries": 0}
                route_refusal = None
                if op in images_ops:
                    if _images_wire_bridge_module._is_bridge_timeout(self.last_error):
                        # The bridge spent this route's whole first-event budget
                        # without an answer.  Let the walk ask the sibling
                        # deployments before the group's TimeoutErrorRetries
                        # replays the same silent conversation wire: the walk
                        # reads the class names in this outcome as the retry
                        # policy's decision input, so the timeout name leaves
                        # the decision list while the exception, its row and
                        # the caller's final error keep the timeout class and
                        # sentence they already carry.
                        outcome = {
                            **outcome,
                            "kind": "APIError",
                            "classes": [
                                name
                                for name in (outcome.get("classes") or ())
                                if name != "Timeout"
                            ],
                            "num_retries": 0,
                        }
                    # An Images refusal is the route's own safety verdict on the
                    # picture it just generated.  LiteLLM reads the class name
                    # in this outcome as the walk's decision: with
                    # ``ContentPolicyViolationError`` in it, the group ends at
                    # the route that refused, and the healthy siblings of the
                    # same order are never asked (live 2026-12-09 07:05: one
                    # relay's content-policy 400 ended the turn while
                    # ``flux-code`` stood healthy).  Hand the walk the refusal
                    # as the route-scoped 400 it is; the exception, its row and
                    # the message the caller finally gets stay untouched.
                    route_refusal = (
                        _routing_module._images_route_refusal_walk_classification(
                            self.last_error,
                            outcome,
                            self._request,
                            op,
                        )
                    )
                if route_refusal is not None:
                    _trace_module._request_route_trace(
                        "images_route_refusal_failover_allowed",
                        self._request,
                        call_type=op,
                        exception=_routing_module._trace_exception(self.last_error),
                        walk_kind=route_refusal.get("kind"),
                        failed_deployment_id=outcome.get("failed_deployment_id"),
                    )
                    return {**outcome, **route_refusal}
            return outcome
        except asyncio.CancelledError as cancellation:
            # LiteLLM releases its own reservation in `_routed_attempt`.
            # Young Router's lease belongs to this deployment and turn.
            cancelled_request = dict(self._request)
            if _routing_module._apply_current_selected_deployment_to_request(cancelled_request):
                _routing_module._release_request_concurrency_slots(
                    cancelled_request, deployment_only=True
                )
            _close_cancelled_dispatch_attempt(
                op,
                cancelled_request,
                selected_box.get("marker"),
                previous_marker,
                cancellation,
            )
            raise
        finally:
            attempt_scope.reset(scope_token)
            _CURRENT_SELECTED_DEPLOYMENT.reset(marker_token)
            _CURRENT_SELECTED_DEPLOYMENT_BOX.reset(box_token)

    @wraps(original_invoke)
    def invoke(self: Any, op: str) -> Any:
        endpoint = original_invoke(self, op)
        # Video calls use dotted host names and have no chat dispatch scope.
        if op in {"videos.avideo_generation", "videos.avideo_status", "videos.avideo_content"}:
            @wraps(endpoint)
            async def video_endpoint(**kwargs: Any) -> Any:
                if _generic_tasks_module.tasks_url(kwargs.get("api_base")):
                    from .task_media import dispatch

                    return await dispatch(op.removeprefix("videos."), **kwargs)
                return await endpoint(**kwargs)

            return video_endpoint
        scope = attempt_scope.get()
        if scope is None or scope[0] != op:
            return endpoint

        @wraps(endpoint)
        async def bounded_endpoint(**kwargs: Any) -> Any:
            request = {**scope[1], **kwargs, "call_type": op}
            if op in images_ops:
                if op in {"aimage_generation", "aimage_edit"} and _generic_tasks_module.tasks_url(kwargs.get("api_base")):
                    from .task_media import dispatch as dispatch_media

                    return await dispatch_media(op, **kwargs)
                # An Images request keeps exactly the body its handler built:
                # that handler serialises every field it is given.  The route
                # may answer it over its own conversation wire instead, which
                # the bridge decides from the refusal it gets.
                return await _images_wire_bridge_module.wrap_deployment_function(
                    endpoint,
                    request_kwargs=request,
                    function_name=op,
                )(**kwargs)
            _routing_module._apply_current_selected_deployment_to_request(request)
            if op == "aresponses":
                # A routed replay has no original HTTP path. Use the Rust
                # endpoint's operation for the tool and history adapters too.
                kwargs["call_type"] = op

            async def dispatch(**payload: Any) -> Any:
                if op == "aresponses":
                    payload.pop("call_type", None)  # Internal routing context, not a provider argument.
                pending = endpoint(**payload)
                if payload.get("stream") is True:
                    return await _streaming_module._await_upstream_dispatch(pending, request)
                return await pending

            provider_call = dispatch
            if op in {"aresponses", "anthropic_messages"}:
                provider_call = _responses_execution_module._wrap_generic_function_for_deployment_failover(
                    dispatch, outer_request_kwargs=request
                )
            if op == "anthropic_messages":
                provider_call = _anthropic_non_stream_module.wrap_deployment_function(
                    provider_call, method_name=op, client_streaming=kwargs.get("stream") is True
                )
                provider_call = _thinking_signature_replay_module.wrap_deployment_function(provider_call)
                provider_call = _thinking_block_replay_module.wrap_deployment_function(provider_call)

            _routing_module._apply_current_selected_deployment_to_request(kwargs)
            async def compatible_call(**payload: Any) -> Any:
                return await _call_deployment_with_reasoning_parameters_compat(provider_call, payload)

            if op == "acompletion":
                response = await _reasoning_replay_module.call_with_replay_repair(
                    lambda: _codex_contract_module._call_with_tool_choice_compat(
                        compatible_call, kwargs, op
                    ),
                    kwargs,
                )
            else:
                response = await compatible_call(**kwargs)
            if op == "aresponses":
                response = _stream_for_a_streaming_client(response, request)
            return response

        return bounded_endpoint

    @wraps(original_drive)
    async def drive(self: Any, plan: Any, request: dict, *args: Any, **kwargs: Any) -> Any:
        if plan.host_op not in routed_ops:
            return await original_drive(self, plan, request, *args, **kwargs)
        selected_box = _CURRENT_SELECTED_DEPLOYMENT_BOX.get()
        if not isinstance(selected_box, dict):
            selected_box = {}
        box_token = _CURRENT_SELECTED_DEPLOYMENT_BOX.set(selected_box)
        marker_token = _CURRENT_SELECTED_DEPLOYMENT.set(None)
        audio_turn = plan.host_op == "aresponses" and _audio_input_module.has_audio(request)
        audio_token = (
            _audio_input_module.refusals.set(set())
            if audio_turn and _audio_input_module.refusals.get() is None
            else None
        )
        try:
            _streaming_module._head_hedge_request_names(request)
            dispatch = original_drive(self, plan, request, *args, **kwargs)
            routed_request = {**request, "call_type": plan.host_op}
            try:
                if plan.host_op in {"aresponses", "acompletion"} and request.get("stream") is True:
                    response = await _streaming_module._await_upstream_dispatch_with_head_hedge(
                        dispatch, routed_request, per_attempt_budget=True
                    )
                else:
                    response = await dispatch
            except Exception as exc:
                audio_refused = audio_turn and _routing_module._is_audio_input_unsupported_error(exc, request)
                if audio_turn and (
                    audio_refused
                    or _routing_module._is_no_deployments_available_error(exc)
                ):
                    if audio_refused:
                        failed_id = _responses_execution_module._failed_deployment_id(exc)
                        if failed_id is None:
                            failed_id = _routing_module._deployment_id_from_request(routed_request)
                        if failed_id:
                            _audio_input_module.remember_refusal(failed_id, request)
                            _audio_input_module.remember_refusal(failed_id, routed_request)
                    if _audio_input_module.all_routes_refused(request):
                        _trace_module._request_route_trace(
                            "audio_input_unavailable", routed_request,
                            model_group=request.get("model"),
                        )
                        return _audio_input_module.unavailable_response(routed_request)
                # The driver has already exhausted its retries and peers. Only
                # the client-facing dispatch owns recovery; an internal round
                # or losing hedge must report its failure to its caller.
                if (
                    _streaming_module._is_head_hedge_attempt(routed_request)
                    or _responses_request_module._request_already_attempted_streaming_error_fallback(routed_request)
                    or _request_is_external_web_search_internal_call(routed_request)
                    or not _routing_module._should_return_route_recovery_stream(exc, routed_request)
                ):
                    raise
                routed_request["_route_recovery_ignore_local_constraints"] = True
                if isinstance(exc, RouterRateLimitError):
                    # A fresh request can hit only the shared cooldown, with
                    # no connect exception left in this worker's call stack.
                    wait = _streaming_module._route_recovery_poll_cooldown_wait(
                        routed_request, ignore_constraints=True,
                    )
                    if wait and any(
                        row.get("network_failure") is True
                        for row in wait["cooldown_deployments"]
                    ):
                        setattr(exc, _routing_module._NETWORK_CONNECTIVITY_MARKER_ATTR, True)
                # ``_should_return_route_recovery_stream`` is the authority on
                # whether this stop may be waited out, and it already said yes.
                # Re-raising every stop it did not call a *network* failure is
                # what answered a pool in which every route was cooling with
                # LiteLLM's own ``RouterRateLimitError`` -- HTTP 429 "no
                # deployments available ... try again in 45 seconds" -- so the
                # client retried on its own schedule and its five retries all
                # met the same park (live 2026-12-10 13:26-13:29, deepseek-v4.1
                # -flash: one route parked after a 402, its sibling still in
                # cooldown, five 429s and "exceeded retry limit, last status: 429
                # Too Many Requests").  The poll below waits out the earliest
                # cooldown, reopens the whole pool and serves the turn on the
                # connection the client already holds; a connectivity outage
                # keeps its unbounded wait through the marker set above.
                _trace_module._request_route_trace(
                    "route_recovery_stream_returned", routed_request,
                    exception=_routing_module._trace_exception(exc),
                )
                return _routing_module._route_recovery_stream_response(routed_request, exc)
            marker = _routing_module._selected_deployment_marker_from_response(response)
            if marker is None:
                marker = selected_box.get("marker")
                if isinstance(marker, dict) and hasattr(response, "__aiter__"):
                    # Preserve LiteLLM's stream type and its billing/headers.
                    # A bare async generator cannot hold attributes.
                    try:
                        response._young_router_selected_deployment_marker = marker
                    except AttributeError:
                        response = _routing_module._wrap_response_with_selected_deployment_marker(response, marker)
            return response
        finally:
            if audio_token is not None:
                _audio_input_module.refusals.reset(audio_token)
            _CURRENT_SELECTED_DEPLOYMENT.reset(marker_token)
            _CURRENT_SELECTED_DEPLOYMENT_BOX.reset(box_token)

    setattr(drive, _RUST_DISPATCH_PATCH_ATTR, True)
    _Driver._routed_attempt = routed_attempt
    PythonHost.invoke = invoke
    rust_router.open_attempt_stream = open_attempt_stream
    RustCore._drive = drive


def _install_image_generation_header_params_patch() -> None:
    """Keep HTTP header options out of the Images request body.

    LiteLLM's ``get_optional_params_image_gen`` copies every unknown kwarg of
    an OpenAI-compatible Images call into ``extra_body``.  The browser-header
    step adds ``extra_headers`` to those kwargs, so a relay received the same
    mapping twice: once as actual request headers and once as a JSON body
    field ``"extra_headers": {...}``.  A strict validator answers the second
    copy with 400 (live 2026-12-21 02:21 on 888api's Images API: ``请求含该型号未支持的字段``
    while the identical request without the field returns the picture).

    LiteLLM already withholds its own request-only parameters from that body;
    the two header containers belong there too -- they are request options of
    the SDK, never image-generation fields.
    """

    try:
        import litellm.utils as litellm_utils
    except Exception:
        return
    current = getattr(litellm_utils, "LITELLM_ONLY_PARAMS", None)
    if not isinstance(current, frozenset):
        return
    header_params = frozenset({"extra_headers", "headers"})
    if header_params <= current:
        return
    litellm_utils.LITELLM_ONLY_PARAMS = current | header_params


def _install_same_deployment_retry_policy_patch() -> None:
    """Keep LiteLLM's own retry loop aligned with the Menu's next-hop budget."""
    try:
        from litellm.router import Router
    except Exception:
        return

    original_update_kwargs = getattr(Router, "_update_kwargs_before_fallbacks", None)
    if original_update_kwargs is not None and not getattr(
        original_update_kwargs,
        "_young_router_same_deployment_retry_policy_patch",
        False,
    ):

        def patched_update_kwargs(
            self: Any,
            model: str,
            kwargs: dict,
            metadata_variable_name: Optional[str] = "metadata",
        ) -> Any:
            result = original_update_kwargs(
                self,
                model,
                kwargs,
                metadata_variable_name=metadata_variable_name,
            )
            # LiteLLM's per-router retry policy must not consume attempts
            # invisibly. The Menu's explicit loop owns this budget.
            kwargs["num_retries"] = 0
            return result

        setattr(
            patched_update_kwargs,
            "_young_router_same_deployment_retry_policy_patch",
            True,
        )
        setattr(patched_update_kwargs, "_original_update_kwargs", original_update_kwargs)
        Router._update_kwargs_before_fallbacks = patched_update_kwargs

    original_retry_policy = getattr(Router, "get_num_retries_from_retry_policy", None)
    if original_retry_policy is not None and not getattr(
        original_retry_policy,
        "_young_router_same_deployment_retry_policy_patch",
        False,
    ):

        def patched_retry_policy(
            self: Any,
            exception: Exception,
            model_group: Optional[str] = None,
        ) -> int:
            return 0

        setattr(
            patched_retry_policy,
            "_young_router_same_deployment_retry_policy_patch",
            True,
        )
        setattr(patched_retry_policy, "_original_retry_policy", original_retry_policy)
        Router.get_num_retries_from_retry_policy = patched_retry_policy


_MANAGED_WS_KEEPALIVE_PATCH_ATTR = "_young_router_managed_ws_keepalive_patch"


def _install_managed_responses_websocket_keepalive_patch() -> None:
    """Heartbeat the managed Responses WebSocket bridge during silent waits.

    ``ManagedResponsesWebSocketHandler`` serves providers without a native
    WebSocket endpoint by streaming ``litellm.aresponses`` over the client
    WebSocket.  That call bypasses the proxy streaming pipeline, so the
    downstream keepalive heartbeat never runs on this transport: while the
    upstream first event is delayed (a heavy replay prefix can take several
    minutes), nothing reaches the client and Codex fires its per-provider
    ``stream_idle_timeout_ms`` (default ~300s), reporting ``stream
    disconnected before completion: idle timeout waiting for websocket`` and
    replaying the whole turn.  Wrap the inner stream with the proxy heartbeat
    so every silent interval emits one ``response.metadata`` keepalive event
    per configured interval, exactly like the HTTP/SSE transport.
    """

    try:
        from litellm.responses.streaming_iterator import (
            ManagedResponsesWebSocketHandler,
        )
    except Exception:
        return

    original = ManagedResponsesWebSocketHandler._stream_and_forward
    if getattr(original, _MANAGED_WS_KEEPALIVE_PATCH_ATTR, False):
        return

    async def patched_stream_and_forward(self, model, call_kwargs):
        import litellm as litellm_module

        keepalive_request_data = {"model": model, "stream": True}
        for key in ("input", "instructions"):
            value = call_kwargs.get(key)
            if value is not None:
                keepalive_request_data[key] = value
        interval = _routing_module._stream_keepalive_interval_seconds_for_request(
            keepalive_request_data
        )
        stream_response = await litellm_module.aresponses(model=model, **call_kwargs)
        if interval <= 0:
            delivered = stream_response
        else:
            delivered = _streaming_module._yield_downstream_keepalive_stream(
                stream_response,
                keepalive_request_data,
            )
        completed_event = None
        async for chunk in delivered:
            if chunk is None:
                continue
            chunk_type = getattr(chunk, "type", None) or (
                chunk.get("type") if isinstance(chunk, dict) else None
            )
            serialized = self._serialize_chunk(chunk)
            if serialized is None:
                continue
            if chunk_type == "response.completed" and completed_event is None:
                try:
                    completed_event = json.loads(serialized)
                except Exception:
                    pass
            try:
                await self.websocket.send_text(serialized)
            except Exception:
                return completed_event
        return completed_event

    setattr(
        patched_stream_and_forward,
        _MANAGED_WS_KEEPALIVE_PATCH_ATTR,
        True,
    )
    setattr(patched_stream_and_forward, "_original_stream_and_forward", original)
    ManagedResponsesWebSocketHandler._stream_and_forward = patched_stream_and_forward


def _is_pending_reasoning_item_event(event: Any) -> bool:
    """Whether this queued iterator frame announces or closes a reasoning item."""

    if _web_search_native_module._response_item_get(event, "type") not in (
        "response.output_item.added",
        "response.output_item.done",
    ):
        return False
    item = _web_search_native_module._response_item_get(event, "item")
    return (
        _web_search_native_module._response_item_get(item, "type") == "reasoning"
    )


def _reasoning_summary_part_added_event(item_id: Any, output_index: Any) -> Any:
    """The frame that opens summary index 0 on a reasoning item."""

    event: dict[str, Any] = {
        "type": "response.reasoning_summary_part.added",
        "item_id": item_id,
        "output_index": output_index,
        "summary_index": 0,
        "part": {"type": "summary_text", "text": ""},
    }
    return _streaming_module._json_stream_event(event)


def _set_item_field(item: Any, key: str, value: Any) -> None:
    if isinstance(item, dict):
        item[key] = value
        return
    setattr(item, key, value)


def _chunk_reasoning_fragment(chunk: Any) -> str:
    choices = _web_search_native_module._response_item_get(chunk, "choices")
    if not isinstance(choices, (list, tuple)) or not choices:
        return ""
    delta = _web_search_native_module._response_item_get(choices[0], "delta")
    fragment = _web_search_native_module._response_item_get(delta, "reasoning_content")
    return fragment if isinstance(fragment, str) else ""


def _chunk_closes_reasoning_without_an_answer(chunk: Any) -> bool:
    """Whether this Chat frame would end the thinking while saying nothing.

    LiteLLM ends a reasoning phase on the first frame that carries ``content``,
    ``function_call`` or ``tool_calls``, and it says so by queueing the
    summary's ``done`` frames and its item's ``done`` ahead of that frame.  Two
    shapes carry nothing the reader can see and still close the block:

    * a whitespace-only ``content`` delta -- the blank line a thinking model
      writes as it leaves its thinking (a DeepSeek route streams one before
      its answer);
    * the retired, content-free ``function_call`` mirror a Chat shim repeats
      on every frame of every turn.

    A model that goes back to thinking after one of those then has its
    remaining deltas arrive for an item the client already finished, and Codex
    renders a summary delta it has no open item for **inside the answer**:
    observed live 2026-11-04 on a ``deepseek-v4.1-flash`` turn, two paragraphs
    of English planning landed in the middle of a Chinese answer, and the
    client stored them as that message's text.  Nothing had been delivered yet
    at that point, so the frame is not the answer and may not end the phase.
    """

    get = _web_search_native_module._response_item_get
    choices = get(chunk, "choices")
    if not isinstance(choices, (list, tuple)) or not choices:
        return False
    choice = choices[0]
    # A terminal frame ends the phase whatever it carries: the turn is over.
    if get(choice, "finish_reason") is not None:
        return False
    if get(chunk, "usage") is not None:
        return False
    delta = get(choice, "delta")
    if delta is None:
        return False
    if get(delta, "tool_calls"):
        return False
    content = get(delta, "content")
    if isinstance(content, str) and content.strip():
        return False
    legacy = get(delta, "function_call")
    if legacy is not None:
        name = get(legacy, "name")
        arguments = get(legacy, "arguments")
        if (isinstance(name, str) and name.strip()) or (
            isinstance(arguments, str) and arguments.strip()
        ):
            return False
    reasoning = get(delta, "reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip():
        # Thinking is the phase itself, not what ends it.
        return False
    return True


def _pending_content_part_done_text(pending: list[Any], queued_from: int) -> Any:
    for event in pending[queued_from:]:
        if _web_search_native_module._response_item_get(event, "type") != "response.content_part.done":
            continue
        part = _web_search_native_module._response_item_get(event, "part")
        if _web_search_native_module._response_item_get(part, "type") != "reasoning_text":
            continue
        text = _web_search_native_module._response_item_get(part, "text")
        if isinstance(text, str) and text:
            return text
    return None


def _reasoning_summary_text_event(item_id: Any, output_index: Any, kind: str, text: str) -> Any:
    event: dict[str, Any] = {
        "type": f"response.reasoning_summary_text.{kind}",
        "item_id": item_id,
        "output_index": output_index,
        "summary_index": 0,
    }
    if kind == "delta":
        event["delta"] = text
    else:
        event["text"] = text
    return _streaming_module._json_stream_event(event)


def _reasoning_summary_part_done_event(item_id: Any, output_index: Any, text: str) -> Any:
    event: dict[str, Any] = {
        "type": "response.reasoning_summary_part.done",
        "item_id": item_id,
        "output_index": output_index,
        "summary_index": 0,
        "part": {"type": "summary_text", "text": text},
    }
    return _streaming_module._json_stream_event(event)


def _apply_reasoning_summary_to_output(output: Any, texts: Any) -> None:
    if not isinstance(output, (list, tuple)) or not isinstance(texts, dict):
        return
    for item in output:
        if _web_search_native_module._response_item_get(item, "type") != "reasoning":
            continue
        item_id = _web_search_native_module._response_item_get(item, "id")
        text = texts.get(item_id)
        if isinstance(text, str) and text:
            _set_item_field(item, "summary", [{"type": "summary_text", "text": text}])


def _apply_reasoning_summary_to_response(iterator: Any, response: Any) -> None:
    output = _web_search_native_module._response_item_get(response, "output")
    texts = getattr(iterator, "_young_router_reasoning_summary_text", None)
    _apply_reasoning_summary_to_output(output, texts)


class ReasoningSummaryDelivery:
    """Deliver one readable reasoning stream per item, in the client's summary channel.

    A relay's empty summary part or a delta containing only a space is not
    evidence of a readable summary. Wait for text before choosing the channel.
    Native summary frames keep their indexes; raw chunks are mirrored as they
    arrive. Once the client has seen text, sending the other channel too would
    repeat it or change the summary it has already displayed.
    """

    def __init__(self, request_data: dict) -> None:
        self.allowed = _web_search_native_module._public_reasoning_is_allowed(request_data)
        self.pending_summary: dict[str, list[Any]] = {}
        self.pending_raw: dict[str, str] = {}
        self.native: set[str] = set()
        self.texts: dict[str, str] = {}
        self.closed: set[str] = set()

    def _close(self, item_id: Any, output_index: Any) -> list[Any]:
        if item_id not in self.texts or item_id in self.closed:
            return []
        self.closed.add(item_id)
        text = self.texts[item_id]
        return [
            _reasoning_summary_text_event(item_id, output_index, "done", text),
            _reasoning_summary_part_done_event(item_id, output_index, text),
        ]

    def _finish_item(self, item: Any) -> None:
        get = _web_search_native_module._response_item_get
        if get(item, "type") != "reasoning":
            return
        item_id = get(item, "id")
        if item_id in self.texts:
            _apply_reasoning_summary_to_output([item], self.texts)
            return
        summary = get(item, "summary")
        if summary and any(str(get(part, "text") or "").strip() for part in summary):
            return
        # Some streams supply readable raw text only in the finished item.
        # Keep it on the summary the UI reads; there was no live delta to send.
        raw_parts = [
            {"type": "summary_text", "text": get(part, "text")}
            for part in get(item, "content") or []
            if get(part, "type") == "reasoning_text"
            and isinstance(get(part, "text"), str) and get(part, "text").strip()
        ]
        _set_item_field(item, "summary", raw_parts if item_id not in self.native else [])

    def feed(self, chunk: Any) -> list[Any]:
        get = _web_search_native_module._response_item_get
        kind = get(chunk, "type")
        item_id = get(chunk, "item_id")
        output_index = get(chunk, "output_index")

        if kind == "response.reasoning_text.delta":
            if (
                not self.allowed or not isinstance(item_id, str)
                or item_id in self.native or item_id in self.closed
            ):
                return []
            text = get(chunk, "delta")
            if not isinstance(text, str) or not text:
                return []
            opening = []
            if item_id not in self.texts:
                text = self.pending_raw.pop(item_id, "") + text
                if not text.strip():
                    self.pending_raw[item_id] = text
                    return []
                self.pending_summary.pop(item_id, None)
                opening.append(_reasoning_summary_part_added_event(item_id, output_index))
            self.texts[item_id] = self.texts.get(item_id, "") + text
            return [*opening, _reasoning_summary_text_event(item_id, output_index, "delta", text)]

        if isinstance(kind, str) and kind.startswith("response.reasoning_summary_"):
            if not self.allowed:
                return []
            if not isinstance(item_id, str) or item_id in self.native:
                return [chunk]
            if item_id in self.texts:
                return []
            text = get(chunk, "delta") if kind.endswith(".delta") else (
                get(get(chunk, "part"), "text") if "_part." in kind else get(chunk, "text")
            )
            if isinstance(text, str) and text.strip():
                self.native.add(item_id)
                self.pending_raw.pop(item_id, None)
                return [*self.pending_summary.pop(item_id, []), chunk]
            self.pending_summary.setdefault(item_id, []).append(chunk)
            return []

        if kind in ("response.output_item.added", "response.output_item.done"):
            item = get(chunk, "item")
            if get(item, "type") == "reasoning":
                if kind == "response.output_item.added":
                    if get(item, "summary") is None:
                        _set_item_field(item, "summary", [])
                elif self.allowed:
                    item_id = get(item, "id")
                    self.pending_summary.pop(item_id, None)
                    self.pending_raw.pop(item_id, None)
                    self._finish_item(item)
                    return [*self._close(item_id, output_index), chunk]

        if kind in ("response.completed", "response.incomplete") and self.allowed:
            for item in get(get(chunk, "response"), "output") or []:
                self._finish_item(item)
        return [chunk]


def _open_reasoning_summary_items(
    iterator: Any,
    pending: list[Any],
    queued_from: int,
    chunk: Any,
) -> None:
    """Give a reasoning item both the summary frames and the summary text.

    LiteLLM's Chat-to-Responses iterator builds a reasoning item from a delta
    that carries only ``reasoning_content``: it queues the item and a
    ``reasoning_text`` content part, but no ``reasoning_summary_part`` and no
    summary deltas.  Its item ``summary`` is now an empty array rather than
    absent, so restating the array is not enough -- a client that renders
    thinking from ``reasoning_summary_text`` (the Pi does) still sees nothing.
    Emit the summary frames and mirror the text into the item's ``summary`` as
    well, so both the live block and the completed item carry it.  The raw
    ``reasoning_text`` content part stays where LiteLLM put it.
    """

    fragment = _chunk_reasoning_fragment(chunk)
    done_text = _pending_content_part_done_text(pending, queued_from)
    opening: list[Any] = []

    texts = getattr(iterator, "_young_router_reasoning_summary_text", None)
    if not isinstance(texts, dict):
        texts = {}
        setattr(iterator, "_young_router_reasoning_summary_text", texts)
    opened = getattr(iterator, "_young_router_reasoning_summary_open", None)
    if not isinstance(opened, set):
        opened = set()
        setattr(iterator, "_young_router_reasoning_summary_open", opened)
    finished = getattr(iterator, "_young_router_reasoning_summary_done", None)
    if not isinstance(finished, set):
        finished = set()
        setattr(iterator, "_young_router_reasoning_summary_done", finished)

    fragment_added = False
    for event in list(pending[queued_from:]):
        if not _is_pending_reasoning_item_event(event):
            continue
        item = _web_search_native_module._response_item_get(event, "item")
        item_id = _web_search_native_module._response_item_get(item, "id")
        output_index = _web_search_native_module._response_item_get(event, "output_index")
        if item_id is None:
            continue

        if _web_search_native_module._response_item_get(item, "summary") is None:
            _set_item_field(item, "summary", [])

        text = texts.get(item_id, "")
        if item_id not in opened:
            opening.append(_reasoning_summary_part_added_event(item_id, output_index))
            opened.add(item_id)
        if fragment and not fragment_added:
            # The stock iterator answers this same chunk with its own summary
            # delta; restating the fragment here delivered the block's first
            # fragment twice (live 2026-11-04, the thinking opened on "WeWe
            # need answer Chinese").  Only the accumulated text is kept, for
            # the item this block completes with.
            text += fragment
            texts[item_id] = text
            fragment_added = True
        if done_text is not None and item_id not in finished:
            text = done_text or text
            opening.append(
                _reasoning_summary_text_event(item_id, output_index, "done", text)
            )
            opening.append(
                _reasoning_summary_part_done_event(item_id, output_index, text)
            )
            _set_item_field(item, "summary", [{"type": "summary_text", "text": text}])
            texts[item_id] = text
            finished.add(item_id)
        elif _web_search_native_module._response_item_get(event, "type") == "response.output_item.done" and text:
            _set_item_field(item, "summary", [{"type": "summary_text", "text": text}])

    setattr(iterator, "_young_router_reasoning_summary_text", texts)
    setattr(iterator, "_young_router_reasoning_summary_open", opened)
    setattr(iterator, "_young_router_reasoning_summary_done", finished)
    if opening:
        # The iterator stamps every queued event with model_copy before
        # delivery. Keep its queue typed, while delivery-only events retain
        # the JSON mapping representation used by the proxy.
        from litellm.types.llms.openai import BaseResponsesStreamEvent

        pending.extend(BaseResponsesStreamEvent(**event) for event in opening)


def _install_responses_completion_stream_patch() -> None:
    try:
        from litellm.responses.litellm_completion_transformation.streaming_iterator import (
            LiteLLMCompletionStreamingIterator,
        )
    except Exception:
        return

    original_init = getattr(LiteLLMCompletionStreamingIterator, "__init__", None)
    if original_init is None or getattr(
        original_init,
        _RESPONSES_COMPLETION_STREAM_PATCH_ATTR,
        False,
    ):
        return

    def patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        if not hasattr(self, "completed_response"):
            self.completed_response = None
        if not hasattr(self, "_young_router_reasoning_summary_text"):
            self._young_router_reasoning_summary_text = {}
        if not hasattr(self, "_young_router_reasoning_summary_open"):
            self._young_router_reasoning_summary_open = set()
        if not hasattr(self, "_young_router_reasoning_summary_done"):
            self._young_router_reasoning_summary_done = set()

    setattr(patched_init, _RESPONSES_COMPLETION_STREAM_PATCH_ATTR, True)
    setattr(patched_init, "_original_init", original_init)
    LiteLLMCompletionStreamingIterator.__init__ = patched_init

    original_ensure_output_item_for_chunk = getattr(
        LiteLLMCompletionStreamingIterator,
        "_ensure_output_item_for_chunk",
        None,
    )
    if callable(original_ensure_output_item_for_chunk) and not getattr(
        original_ensure_output_item_for_chunk,
        _RESPONSES_COMPLETION_STREAM_OUTPUT_ITEM_PATCH_ATTR,
        False,
    ):

        def patched_ensure_output_item_for_chunk(self: Any, chunk: Any) -> Any:
            # A completed provider search is released before this chunk is
            # allowed to start the answer: the text can only have been written
            # afterwards, and the client renders in emission order.
            _responses_output_module._release_completed_web_search_events(
                self
            )
            # Do not let a role-only Chat chunk create an empty Responses
            # message.  Wait for text, reasoning, annotations, or a tool
            # payload; tool IDs and ordering remain owned by LiteLLM.
            if not _responses_output_module._chat_completion_chunk_has_output_payload(
                chunk
            ):
                return None
            # A frame that would only close the thinking does not begin the
            # answer either: opening the message item on it announced an empty
            # answer ahead of the thinking that was still streaming.
            if (
                getattr(self, "_reasoning_active", False)
                and _chunk_closes_reasoning_without_an_answer(chunk)
            ):
                return None
            pending = getattr(self, "_pending_response_events", None)
            queued_before = len(pending) if isinstance(pending, list) else 0
            result = original_ensure_output_item_for_chunk(self, chunk)
            if isinstance(pending, list):
                _open_reasoning_summary_items(self, pending, queued_before, chunk)
            return result

        setattr(
            patched_ensure_output_item_for_chunk,
            _RESPONSES_COMPLETION_STREAM_OUTPUT_ITEM_PATCH_ATTR,
            True,
        )
        setattr(
            patched_ensure_output_item_for_chunk,
            "_original_ensure_output_item_for_chunk",
            original_ensure_output_item_for_chunk,
        )
        LiteLLMCompletionStreamingIterator._ensure_output_item_for_chunk = (
            patched_ensure_output_item_for_chunk
        )

    original_is_reasoning_end = getattr(
        LiteLLMCompletionStreamingIterator,
        "_is_reasoning_end",
        None,
    )
    if callable(original_is_reasoning_end) and not getattr(
        original_is_reasoning_end,
        _RESPONSES_COMPLETION_STREAM_REASONING_END_PATCH_ATTR,
        False,
    ):

        def patched_is_reasoning_end(self: Any, chunk: Any) -> Any:
            # LiteLLM closes the thinking on any frame that carries content, a
            # legacy ``function_call`` or a tool call.  A blank line and the
            # content-free mirror carry neither a call nor a word, and the
            # model that wrote them goes on thinking: closing the block there
            # strands the rest of its summary on a finished item, which the
            # client renders inside the answer (see
            # ``_chunk_closes_reasoning_without_an_answer``).
            if _chunk_closes_reasoning_without_an_answer(chunk):
                return False
            return original_is_reasoning_end(self, chunk)

        setattr(
            patched_is_reasoning_end,
            _RESPONSES_COMPLETION_STREAM_REASONING_END_PATCH_ATTR,
            True,
        )
        setattr(
            patched_is_reasoning_end,
            "_original_is_reasoning_end",
            original_is_reasoning_end,
        )
        LiteLLMCompletionStreamingIterator._is_reasoning_end = (
            patched_is_reasoning_end
        )

    original_transform_chunk = getattr(
        LiteLLMCompletionStreamingIterator,
        "_transform_chat_completion_chunk_to_response_api_chunk",
        None,
    )
    if callable(original_transform_chunk) and not getattr(
        original_transform_chunk,
        _RESPONSES_COMPLETION_STREAM_TRANSFORM_PATCH_ATTR,
        False,
    ):

        def patched_transform_chat_completion_chunk(
            self: Any,
            chunk: Any,
        ) -> Any:
            # The frame that only carries the answer's blank line is held back
            # with its phase: nothing was delivered before it, so its text
            # cannot be the start of a word, and delivering it would open the
            # answer over a thinking block that is still streaming.
            if (
                getattr(self, "_reasoning_active", False)
                and _chunk_closes_reasoning_without_an_answer(chunk)
            ):
                return None
            # Once the summary's terminal frames are out, the client's thinking
            # block is finished and it has no item to append a late delta to --
            # Codex renders one under the answer instead.  Thinking that comes
            # back after its block closed has no ordered place, so it is not
            # delivered rather than shown as prose.
            if (
                getattr(self, "_reasoning_done_emitted", False)
                and _chunk_reasoning_fragment(chunk)
            ):
                return None
            return original_transform_chunk(self, chunk)

        setattr(
            patched_transform_chat_completion_chunk,
            _RESPONSES_COMPLETION_STREAM_TRANSFORM_PATCH_ATTR,
            True,
        )
        setattr(
            patched_transform_chat_completion_chunk,
            "_original_transform_chat_completion_chunk_to_response_api_chunk",
            original_transform_chunk,
        )
        LiteLLMCompletionStreamingIterator._transform_chat_completion_chunk_to_response_api_chunk = (
            patched_transform_chat_completion_chunk
        )

    original_return_default_done_events = getattr(
        LiteLLMCompletionStreamingIterator,
        "return_default_done_events",
        None,
    )
    if original_return_default_done_events is not None and not getattr(
        original_return_default_done_events,
        _RESPONSES_COMPLETION_STREAM_DEFAULT_DONE_PATCH_ATTR,
        False,
    ):

        def patched_return_default_done_events(
            self: Any,
            litellm_complete_object: Any,
        ) -> Any:
            if _responses_output_module._streaming_completion_should_skip_empty_message_events(
                litellm_complete_object
            ):
                self.sent_output_text_done_event = True
                self.sent_output_content_part_done_event = True
                self.sent_output_item_done_event = True
                return None
            return original_return_default_done_events(
                self,
                litellm_complete_object,
            )

        setattr(
            patched_return_default_done_events,
            _RESPONSES_COMPLETION_STREAM_DEFAULT_DONE_PATCH_ATTR,
            True,
        )
        setattr(
            patched_return_default_done_events,
            "_original_return_default_done_events",
            original_return_default_done_events,
        )
        LiteLLMCompletionStreamingIterator.return_default_done_events = (
            patched_return_default_done_events
        )

    # LiteLLM renamed this emitter to ``_emit_terminal_response_event`` (it
    # can now answer an incomplete terminal event too): 1.104 still called the
    # old name, 1.106 only has the new one. Patch whichever name the installed
    # release carries: a patch that silently stops applying leaves the managed
    # WebSocket transport's completed event unnormalized, because that
    # transport bypasses the SSE pipeline that normalizes usage.
    def _patch_completed_event_emitter(attribute_name: str) -> None:
        original_emit_completed_event = getattr(
            LiteLLMCompletionStreamingIterator,
            attribute_name,
            None,
        )
        if original_emit_completed_event is None or getattr(
            original_emit_completed_event,
            _RESPONSES_COMPLETION_STREAM_COMPLETED_PATCH_ATTR,
            False,
        ):
            return

        def patched_emit_completed_event(
            self: Any,
            litellm_model_response: Any,
        ) -> Any:
            response_completed_event = original_emit_completed_event(
                self,
                litellm_model_response,
            )
            response = _web_search_native_module._response_item_get(response_completed_event, "response")
            if response is not None:
                _apply_reasoning_summary_to_response(self, response)
                _responses_output_module._strip_empty_message_items_when_structured_output_present(response)
            _normalize_response_completed_event_usage(response_completed_event)
            return response_completed_event

        setattr(
            patched_emit_completed_event,
            _RESPONSES_COMPLETION_STREAM_COMPLETED_PATCH_ATTR,
            True,
        )
        setattr(
            patched_emit_completed_event,
            "_original_emit_completed_event",
            original_emit_completed_event,
        )
        setattr(
            LiteLLMCompletionStreamingIterator,
            attribute_name,
            patched_emit_completed_event,
        )

    _patch_completed_event_emitter("_emit_response_completed_event")
    _patch_completed_event_emitter("_emit_terminal_response_event")

def _chat_bridge_reasoning_replay_repaired_messages(
    litellm_completion_request: Any,
) -> list[str]:
    """Give a thinking upstream the replay contract LiteLLM left unsatisfied.

    A DeepSeek thinking upstream refuses the whole request with HTTP 400 ``the
    `reasoning_content` in the thinking mode must be passed back to the API``
    whenever an assistant message that carries ``tool_calls`` has no
    ``reasoning_content`` field at all.  The field being *empty* answers;
    being absent does not.  Measured side by side on api.deepseek.com, one
    history, one tool result: with the field the turn answers, without it the
    same bytes are refused.

    On the Responses surface the client's own replay satisfies that contract,
    because the ``reasoning`` item is forwarded as-is.  Across the chat bridge
    it cannot: ``transform_responses_api_input_to_messages`` turns a reasoning
    item into the assistant's ``reasoning_content`` only when it finds plaintext
    in ``content`` or ``summary``, and drops the item outright when the payload
    is only ``encrypted_content`` -- which is exactly the shape a Codex client
    sends.  So the bridged assistant message reaches the upstream with the
    field missing and a route that answers this conversation natively refuses
    it here.

    The repair adds the field and nothing else: an *empty* ``reasoning_content``
    states exactly as much as an opaque blob did to a provider that cannot
    decode it.  No thinking is invented, no content is moved, and a turn that
    already carries the field is left alone.  Only assistant messages with tool
    calls are touched, because that is the shape the contract names.

    The same transform has a second, broader hole that does not involve tool
    calls at all: a reasoning item *with* a visible summary becomes its own
    ``{"role": "assistant", "content": None, "reasoning_content": <summary>}``
    message, and DeepSeek refuses the whole request with HTTP 400 ``Invalid
    assistant message: content or tool_calls must be set``.  A Codex replay
    carries such an item after every thinking step, so this is the common case
    and not an edge one -- measured live 2026-11-04/05 on api.deepseek.com, 318
    refusals of exactly this shape, each one costing a full replay upload before
    the group's sibling route answered it.  Measured side by side on the same
    history: ``content: null`` is refused, ``content: ""`` is answered.  So the
    repair writes the empty string and nothing else -- an empty content states
    exactly as little as ``null`` did, no text moves between fields, and a
    message that already has content or tool calls is left alone.

    Returns the tool-call ids it repaired, for the trace.
    """

    messages = (
        litellm_completion_request.get("messages")
        if isinstance(litellm_completion_request, dict)
        else None
    )
    if not isinstance(messages, list):
        return []
    messages = _chat_bridge_empty_assistant_replayed_messages(messages)
    if isinstance(litellm_completion_request, dict):
        litellm_completion_request["messages"] = messages
    repaired: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") != "assistant":
            continue
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            continue
        if "reasoning_content" in message:
            continue
        message["reasoning_content"] = ""
        for call in tool_calls:
            if isinstance(call, dict):
                call_id = call.get("id")
                if isinstance(call_id, str) and call_id.strip():
                    repaired.append(call_id.strip())
    return repaired


def _chat_bridge_empty_assistant_replayed_messages(
    messages: list[Any],
) -> list[Any]:
    """Keep a bridged assistant message from being rejected as empty.

    LiteLLM emits ``content: None`` for a reasoning item once it has moved that
    item's payload into ``reasoning_content``, and a thinking upstream refuses
    the message as having neither content nor tool calls.  The empty string is
    the same absence stated in the shape the validator accepts; this writes it
    only where the message would otherwise be refused.
    """

    repaired: list[Any] = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "assistant":
            content = message.get("content")
            tool_calls = message.get("tool_calls")
            if content is None and not (
                isinstance(tool_calls, list) and tool_calls
            ):
                repaired.append(dict(message, content=""))
                continue
        repaired.append(message)
    return repaired


def _install_responses_chat_bridge_reasoning_replay_patch() -> None:
    """Repair the bridged replay before a thinking upstream judges it."""

    try:
        from litellm.responses.litellm_completion_transformation.transformation import (
            LiteLLMCompletionResponsesConfig,
        )
    except Exception:
        return

    original_transform = getattr(
        LiteLLMCompletionResponsesConfig,
        "transform_responses_api_request_to_chat_completion_request",
        None,
    )
    if original_transform is None or getattr(
        original_transform,
        _RESPONSES_CHAT_BRIDGE_REASONING_PATCH_ATTR,
        False,
    ):
        return

    def patched_transform_responses_api_request_to_chat_completion_request(
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        litellm_completion_request = original_transform(*args, **kwargs)
        repaired = _chat_bridge_reasoning_replay_repaired_messages(
            litellm_completion_request
        )
        if repaired:
            _trace_module._route_trace(
                "responses_chat_bridge_reasoning_replay_repaired",
                model_group=kwargs.get("model"),
                repaired_tool_call_count=len(repaired),
                repaired_tool_call_ids=repaired[:20],
            )
        return litellm_completion_request

    setattr(
        patched_transform_responses_api_request_to_chat_completion_request,
        _RESPONSES_CHAT_BRIDGE_REASONING_PATCH_ATTR,
        True,
    )
    setattr(
        patched_transform_responses_api_request_to_chat_completion_request,
        "_original_transform_responses_api_request_to_chat_completion_request",
        original_transform,
    )
    LiteLLMCompletionResponsesConfig.transform_responses_api_request_to_chat_completion_request = staticmethod(
        patched_transform_responses_api_request_to_chat_completion_request
    )


_RESPONSES_BRIDGE_CACHE_USAGE_PATCH_ATTR = "_young_router_bridge_cache_usage_patch"


def _bridge_usage_with_provider_cache_hits(usage: Any) -> bool:
    """Carry a provider's own cache-hit count across the chat bridge.

    LiteLLM builds ``input_tokens_details.cached_tokens`` from
    ``prompt_tokens_details.cached_tokens``, and a DeepSeek-shaped response
    leaves that field at zero while reporting the same fact as
    ``prompt_cache_hit_tokens`` / ``cache_read_input_tokens``.  A bridged
    ``/v1/responses`` request therefore told Codex the cache was cold on every
    step of a thread whose prefix the upstream had in fact reused -- and Codex
    reads that number for both its turn meter and its compaction decision, so a
    false zero is not harmless.  Measured on a real replay: the upstream
    answered ``prompt_cache_hit_tokens: 16000`` of 16224 and the client was told
    ``cached_tokens: 0``.

    Only a missing number is filled in: an OpenAI-shaped usage is already
    correct and is left untouched.  Returns whether a count was filled in.
    """

    details = getattr(usage, "prompt_tokens_details", None)
    if isinstance(usage, dict):
        details = usage.get("prompt_tokens_details")
    reported = 0
    if isinstance(details, dict):
        reported = int(details.get("cached_tokens") or 0)
    else:
        reported = int(getattr(details, "cached_tokens", 0) or 0)
    if reported:
        return False

    hit = 0
    for key in ("prompt_cache_hit_tokens", "cache_read_input_tokens"):
        if isinstance(usage, dict):
            hit = int(usage.get(key) or 0)
        else:
            hit = int(getattr(usage, key, 0) or 0)
        if hit:
            break
    if not hit:
        return False

    input_tokens = 0
    if isinstance(usage, dict):
        input_tokens = int(usage.get("prompt_tokens") or 0)
    else:
        input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    if input_tokens:
        hit = min(hit, input_tokens)

    try:
        from litellm.types.utils import PromptTokensDetailsWrapper

        details = PromptTokensDetailsWrapper(cached_tokens=hit)
        if isinstance(usage, dict):
            usage["prompt_tokens_details"] = details
        else:
            usage.prompt_tokens_details = details
    except Exception:
        return False
    return True


_USAGE_CACHE_READ_NO_OVERWRITE_ATTR = "_young_router_usage_cache_read_no_overwrite"


def _install_usage_cache_read_no_overwrite_patch() -> None:
    """Stop a relay's zero from erasing a real cache count.

    LiteLLM's ``Usage`` builds ``prompt_tokens_details.cached_tokens`` from the
    OpenAI-shaped field and then applies its Anthropic mapping, which assigns
    ``cache_read_input_tokens`` on top.  This app's DeepSeek route answers both
    keys on the same frame -- the real count in ``prompt_tokens_details`` and a
    literal ``0`` in ``cache_read_input_tokens`` -- so that assignment overwrote
    a correct 29,824 with a zero before anything downstream could read it.

    Measured, same body each time: straight to the upstream ``cached=29824``;
    through the proxy it reached Codex as ``cached_tokens: 0``; and
    ``_responses_usage_for_codex`` saw only zeroes, so no later repair could
    recover the count.  That zero is not harmless -- Codex's turn meter and its
    compaction both read this number.

    The two keys count the same quantity (input tokens served from cache), so a
    larger value can only be a more complete report.  This rewrites the last
    assignment to keep the larger one, and does nothing when the OpenAI-shaped
    field is absent or smaller.
    """

    try:
        from litellm.types.utils import Usage
    except Exception:
        return
    original_init = getattr(Usage, "__init__", None)
    if original_init is None or getattr(original_init, _USAGE_CACHE_READ_NO_OVERWRITE_ATTR, False):
        return

    # Read the OpenAI-shaped count the base model already validated, before the
    # Anthropic assignment in ``Usage.__init__`` runs.
    def patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        details = kwargs.get("prompt_tokens_details")
        read = kwargs.get("cache_read_input_tokens")
        keep = None
        if isinstance(details, dict):
            keep = details.get("cached_tokens")
        elif details is not None:
            keep = getattr(details, "cached_tokens", None)
        original_init(self, *args, **kwargs)
        if (
            isinstance(keep, int)
            and not isinstance(keep, bool)
            and isinstance(read, int)
            and not isinstance(read, bool)
            and keep > read
        ):
            current = getattr(self, "prompt_tokens_details", None)
            if current is not None:
                try:
                    current.cached_tokens = keep
                except Exception:
                    pass
            try:
                self.cache_read_input_tokens = keep
            except Exception:
                pass

    setattr(patched_init, _USAGE_CACHE_READ_NO_OVERWRITE_ATTR, True)
    setattr(patched_init, "_original_usage_init", original_init)
    Usage.__init__ = patched_init


def _install_responses_bridge_cache_usage_patch() -> None:
    """Give the bridged Responses shape the cache count the upstream sent.

    The repair runs on the chat response *before* LiteLLM reads its usage, so the
    number it copies into ``input_tokens_details`` is the one the provider
    reported.  Both the non-streaming transform and the streaming iterator reach
    LiteLLM's conversion through this one method.
    """

    try:
        from litellm.responses.litellm_completion_transformation.transformation import (
            LiteLLMCompletionResponsesConfig,
        )
    except Exception:
        return

    original = getattr(
        LiteLLMCompletionResponsesConfig,
        "transform_chat_completion_response_to_responses_api_response",
        None,
    )
    if original is None or getattr(original, _RESPONSES_BRIDGE_CACHE_USAGE_PATCH_ATTR, False):
        return

    def patched_transform_chat_completion_response_to_responses_api_response(
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        chat_response = (
            args[0]
            if args
            else kwargs.get("chat_completion_response")
        )
        usage = getattr(chat_response, "usage", None) if chat_response is not None else None
        details = getattr(usage, "prompt_tokens_details", None)
        cached_tokens_before = getattr(details, "cached_tokens", None) if details else None
        repaired = _bridge_usage_with_provider_cache_hits(usage)
        try:
            _trace_module._route_trace(
                "responses_bridge_cache_usage",
                provider_cache_hit=getattr(usage, "prompt_cache_hit_tokens", None),
                cached_tokens_before=cached_tokens_before,
                repaired=repaired,
            )
        except Exception:
            pass
        return original(*args, **kwargs)

    setattr(
        patched_transform_chat_completion_response_to_responses_api_response,
        _RESPONSES_BRIDGE_CACHE_USAGE_PATCH_ATTR,
        True,
    )
    setattr(
        patched_transform_chat_completion_response_to_responses_api_response,
        "_original_transform_response",
        original,
    )
    LiteLLMCompletionResponsesConfig.transform_chat_completion_response_to_responses_api_response = staticmethod(
        patched_transform_chat_completion_response_to_responses_api_response
    )


def _install_responses_tool_search_bridge_patch() -> None:
    try:
        from litellm.responses.litellm_completion_transformation.transformation import (
            LiteLLMCompletionResponsesConfig,
        )
    except Exception:
        LiteLLMCompletionResponsesConfig = None  # type: ignore

    if LiteLLMCompletionResponsesConfig is not None:
        original_transform_response = getattr(
            LiteLLMCompletionResponsesConfig,
            "transform_chat_completion_response_to_responses_api_response",
            None,
        )
        if original_transform_response is not None and not getattr(
            original_transform_response,
            _RESPONSES_TOOL_SEARCH_BRIDGE_PATCH_ATTR,
            False,
        ):

            def patched_transform_chat_completion_response_to_responses_api_response(
                *args: Any,
                **kwargs: Any,
            ) -> Any:
                response = original_transform_response(*args, **kwargs)
                request_input = args[0] if len(args) > 0 else kwargs.get("request_input")
                responses_api_request = (
                    args[1] if len(args) > 1 else kwargs.get("responses_api_request")
                )
                return _responses_output_module._normalize_response_tool_search_output(
                    response,
                    _responses_output_module._responses_namespace_tool_map(
                        request_input,
                        responses_api_request,
                    ),
                    _responses_output_module._responses_custom_tool_names(
                        request_input,
                        responses_api_request,
                    ),
                )

            setattr(
                patched_transform_chat_completion_response_to_responses_api_response,
                _RESPONSES_TOOL_SEARCH_BRIDGE_PATCH_ATTR,
                True,
            )
            setattr(
                patched_transform_chat_completion_response_to_responses_api_response,
                "_original_transform",
                original_transform_response,
            )
            LiteLLMCompletionResponsesConfig.transform_chat_completion_response_to_responses_api_response = staticmethod(
                patched_transform_chat_completion_response_to_responses_api_response
            )

    try:
        from litellm.responses.litellm_completion_transformation.streaming_iterator import (
            LiteLLMCompletionStreamingIterator,
        )
    except Exception:
        return

    original_queue_delta = getattr(
        LiteLLMCompletionStreamingIterator,
        "_queue_tool_call_delta_events",
        None,
    )
    if original_queue_delta is not None and not getattr(
        original_queue_delta,
        _RESPONSES_TOOL_SEARCH_BRIDGE_PATCH_ATTR,
        False,
    ):

        def patched_queue_tool_call_delta_events(
            self: Any,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            result = original_queue_delta(self, *args, **kwargs)
            _responses_output_module._normalize_pending_tool_search_events(self)
            return result

        setattr(
            patched_queue_tool_call_delta_events,
            _RESPONSES_TOOL_SEARCH_BRIDGE_PATCH_ATTR,
            True,
        )
        setattr(
            patched_queue_tool_call_delta_events,
            "_original_queue_delta",
            original_queue_delta,
        )
        LiteLLMCompletionStreamingIterator._queue_tool_call_delta_events = (
            patched_queue_tool_call_delta_events
        )

    original_queue_final = getattr(
        LiteLLMCompletionStreamingIterator,
        "_queue_final_tool_call_done_events",
        None,
    )
    if original_queue_final is not None and not getattr(
        original_queue_final,
        _RESPONSES_TOOL_SEARCH_BRIDGE_PATCH_ATTR,
        False,
    ):

        def patched_queue_final_tool_call_done_events(
            self: Any,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            result = original_queue_final(self, *args, **kwargs)
            _responses_output_module._normalize_pending_tool_search_events(self)
            return result

        setattr(
            patched_queue_final_tool_call_done_events,
            _RESPONSES_TOOL_SEARCH_BRIDGE_PATCH_ATTR,
            True,
        )
        setattr(
            patched_queue_final_tool_call_done_events,
            "_original_queue_final",
            original_queue_final,
        )
        LiteLLMCompletionStreamingIterator._queue_final_tool_call_done_events = (
            patched_queue_final_tool_call_done_events
        )

    # A native search is collected into provider fields and only emitted when
    # the stream ends, while the answer text streams as it arrives.  Arrival
    # order then reads answer-first, search-below-it.  The client renders in
    # emission order, so the completed search is released at the point the
    # answer starts.  See ``_release_completed_web_search_events``.
    original_queue_message = getattr(
        LiteLLMCompletionStreamingIterator,
        "_queue_message_item_added_events",
        None,
    )
    if original_queue_message is not None and not getattr(
        original_queue_message,
        _RESPONSES_TOOL_SEARCH_BRIDGE_PATCH_ATTR,
        False,
    ):

        def patched_queue_message_item_added_events(
            self: Any,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            # Before the answer's own item is queued: the search has to reach
            # the client first, because it is what the answer was written from.
            _responses_output_module._release_completed_web_search_events(
                self
            )
            return original_queue_message(self, *args, **kwargs)

        setattr(
            patched_queue_message_item_added_events,
            _RESPONSES_TOOL_SEARCH_BRIDGE_PATCH_ATTR,
            True,
        )
        setattr(
            patched_queue_message_item_added_events,
            "_original_queue_message",
            original_queue_message,
        )
        LiteLLMCompletionStreamingIterator._queue_message_item_added_events = (
            patched_queue_message_item_added_events
        )


_MODEL_LISTING_EFFORTS_PATCH_ATTR = (
    "_young_router_model_listing_efforts_patch"
)
_PRE_CALL_TOKEN_COUNT_PATCH_ATTR = "_young_router_pre_call_token_count_patch"
_ROUTER_MODEL_INFO_CONTEXT_PATCH_ATTR = (
    "_young_router_router_model_info_context_patch"
)


def _install_router_model_info_context_patch() -> None:
    """Use the route registry's window when LiteLLM only has a cost-map guess.

    Rust router pre-call checks call ``_core_get_router_model_info`` before any
    provider request.  For a deployment without an explicit
    ``model_info.max_input_tokens`` LiteLLM fills that response from its cost
    map; Claude Opus 5.6 is currently listed there as 200K while this gateway's
    shared context registry records the route at 1M.  The narrower inferred
    value makes a long Messages request lose every candidate locally and the
    router turns that into a misleading 429.  Widen only an inferred value;
    an operator-supplied per-deployment cap remains authoritative.
    """

    try:
        from litellm.router import Router
    except Exception:
        return

    original = getattr(Router, "_core_get_router_model_info", None)
    if not callable(original) or getattr(
        original, _ROUTER_MODEL_INFO_CONTEXT_PATCH_ATTR, False
    ):
        return

    def patched_router_model_info(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = original(self, *args, **kwargs)
        if not isinstance(result, dict):
            return result

        deployment = kwargs.get("deployment")
        received_model_name = kwargs.get("received_model_name")
        if deployment is None and args:
            deployment = args[0]
        if received_model_name is None and len(args) > 1:
            received_model_name = args[1]
        if not isinstance(deployment, dict) or not isinstance(
            received_model_name, str
        ) or not received_model_name.strip():
            return result

        model_info = deployment.get("model_info")
        if isinstance(model_info, dict) and model_info.get("max_input_tokens") is not None:
            return result

        try:
            context = _reasoning_module._reasoning_registry().record_for(
                received_model_name.strip()
            )
            window = int(context.context_window)
            current = result.get("max_input_tokens")
            current_window = int(current) if isinstance(current, int) else 0
        except Exception:
            return result
        if window <= current_window or window <= 0:
            return result
        widened = dict(result)
        widened["max_input_tokens"] = window
        return widened

    setattr(patched_router_model_info, _ROUTER_MODEL_INFO_CONTEXT_PATCH_ATTR, True)
    setattr(
        patched_router_model_info,
        "_original_router_model_info",
        original,
    )
    Router._core_get_router_model_info = patched_router_model_info


def _install_pre_call_token_count_patch() -> None:
    """Count a replayed Responses body the way its upstream reads it.

    LiteLLM's ``enable_pre_call_checks`` refuses a request before any route is
    contacted when the token count it computes exceeds the route's
    ``max_input_tokens``.  On the Responses surface that count normalizes every
    input item into a chat message, and a ``reasoning`` item is normalized to
    one whose ``content`` is its ``summary`` text -- words the client never
    sends (it replays an opaque id) and the upstream never receives.  A thread
    whose real prompt was 400k tokens was charged 1,004,863 against a
    1,000,000 window for exactly that text, so a conversation with obvious
    headroom ended as ``context_length_exceeded`` before a route was tried.

    The estimate is the whole decision here, so it is taken over the same items
    the upstream will read: a summary-only reasoning item counts by identity, a
    signed one keeps everything it carries (a signed prefix is re-sent
    byte-for-byte, and pretending otherwise would undercount a real body), and
    one that carries visible ``content`` keeps that too.  ``input`` is not
    mutated; this wrapper only replaces the value it counts.
    """

    try:
        from litellm.router import Router
    except Exception:
        return

    original_count = getattr(Router, "_count_pre_call_check_tokens", None)
    if original_count is None or getattr(
        original_count, _PRE_CALL_TOKEN_COUNT_PATCH_ATTR, False
    ):
        return

    def patched_count_pre_call_check_tokens(
        self: Any,
        messages: Optional[Any],
        input: Optional[Any],
        request_kwargs: Optional[Any] = None,
        **count_kwargs: Any,
    ) -> int:
        # ``messages`` is already a chat shape: nothing here needs reading.
        if messages is None and isinstance(input, list):
            input = _responses_request_module._without_replayed_reasoning_summary_text(
                input
            )
        # Every keyword LiteLLM adds to this call belongs to the count, not to
        # this wrapper: the router learned to pass ``tokenizer_model`` and the
        # fixed signature above turned each request into
        # ``failed to count tokens ... unexpected keyword argument`` -- a
        # logged error with the whole context-window pre-check skipped, so an
        # oversized replay was then refused by the route instead of here.
        # Forwarding everything keeps the wrapper transparent as the signature
        # of the function it replaces grows.
        return original_count(
            self,
            messages=messages,
            input=input,
            request_kwargs=request_kwargs,
            **count_kwargs,
        )

    setattr(
        patched_count_pre_call_check_tokens, _PRE_CALL_TOKEN_COUNT_PATCH_ATTR, True
    )
    setattr(
        patched_count_pre_call_check_tokens,
        "_original_count_pre_call_check_tokens",
        original_count,
    )
    Router._count_pre_call_check_tokens = patched_count_pre_call_check_tokens


def _install_model_listing_efforts_patch() -> None:
    """Publish each route's reasoning levels on the model listing.

    Pi's model discovery reads ``supported_efforts`` from an
    OpenAI-compatible ``/v1/models`` entry to build a model's
    ``thinkingLevelMap``: a level the array omits is recorded as an explicit
    ``null``, which is how Pi says "this model does not offer it".  A route
    that only reports ``reasoning: true`` therefore loses ``xhigh``/``max`` in
    Pi even when the connection in front of it accepts both, and the user has
    to hand-write the map.  Codex reads the same response but ignores this
    extra key, and its own catalog already carries the levels.

    ``create_model_info_response`` is the one builder behind the listing and
    the single-model lookup, and ``proxy_server`` imports it inside the
    endpoint that calls it rather than at module scope, so replacing the
    ``litellm.proxy.utils`` attribute reaches every listing caller without
    forking the endpoint.  The added key carries only levels the route's own
    deployments all accept -- the same common surface the request path clamps
    against -- so the listing cannot advertise a level this proxy would then
    refuse to map.
    """

    try:
        from litellm.proxy import utils as litellm_proxy_utils
    except Exception:
        return

    original = getattr(litellm_proxy_utils, "create_model_info_response", None)
    if not callable(original) or getattr(
        original, _MODEL_LISTING_EFFORTS_PATCH_ATTR, False
    ):
        return

    def patched_create_model_info_response(*args: Any, **kwargs: Any) -> Any:
        response = original(*args, **kwargs)
        if not isinstance(response, dict):
            return response
        name = response.get("id")
        if isinstance(name, str) and name.strip():
            try:
                registry = _reasoning_module._reasoning_registry()
                context = registry.record_for(name)
                if context.context_window > 0:
                    response["context_window"] = context.context_window
                    response["max_context_window"] = context.max_context_window
                    response["effective_context_window_percent"] = context.effective_context_window_percent
                from ..core.model_catalog import route_serves_only_generation

                if route_serves_only_generation(name, registry=registry):
                    response["conversation"] = False
                else:
                    response.update(_reasoning_module.published_input_capabilities(name, registry=registry))
                    capability = registry.catalog_reasoning_for(name)
                    response[_reasoning_module._MODEL_LISTING_EFFORTS_KEY] = published_reasoning_levels(
                        capability.supported_levels, pi_spelling=True
                    )
                    if capability.default_level:
                        response["default_reasoning_level"] = capability.default_level
            except Exception:
                pass
        return response

    setattr(patched_create_model_info_response, _MODEL_LISTING_EFFORTS_PATCH_ATTR, True)
    setattr(
        patched_create_model_info_response,
        "_original_create_model_info_response",
        original,
    )
    litellm_proxy_utils.create_model_info_response = patched_create_model_info_response


_CODEX_CATALOG_REASONING_PATCH_ATTR = "_young_router_codex_catalog_reasoning_patch"


def _install_codex_catalog_reasoning_patch() -> None:
    """State each route's own ladder in the catalog Codex translates for itself.

    A Codex on a machine without this app discovers models by itself, from
    ``<provider base_url>/models?client_version=``, and LiteLLM answers that
    with a Codex catalog: a model Codex's own catalog names keeps Codex's
    entry, anything else is translated from its model group.  A translated
    entry's levels are the group's ``supported_reasoning_efforts``, which
    LiteLLM resolves through its cost map -- and that map knows none of the
    relay names this router serves (``gpt-6.3-astra``, ``grok-4.7``,
    ``glm-5.4``), so those entries were published with an empty level list and
    no default.  The picker then offered exactly one level ("中") for a route
    whose entry on ``/codex/models`` states six.

    The ladder is stated once, by ``catalog_reasoning_for``: the same answer
    the listing already publishes to Pi as ``supported_efforts``.  This
    wrapper reads that answer for the entries Codex had no row for, and keeps
    LiteLLM's translation of everything else -- including its per-release
    level filter (a Codex older than 0.138.0 cannot parse a custom level) and
    the description it writes beside each level.  The client's delegation mode
    (``ultra``) stays in the entries Codex itself ships: it is not a provider
    effort this route states, and a translated level's description truthfully
    says the wire effort it sends.

    A route that serves only image or video generation is not a model Codex
    can drive, and the translated entry has no way to say so: its ``mode`` is
    absent for a name the cost map does not know, so it reached the picker as
    a chat model.  ``codex_can_drive`` is where this listing decides that, and
    it answers from the same resolver the other pickers use.
    """

    try:
        from litellm.proxy.common_utils import codex_model_catalog
        from litellm.proxy.common_utils.codex_model_translation import codex_reasoning_levels
        from litellm.proxy.common_utils.codex_version import codex_version_at_least
        from ..core.model_catalog import (
            PERSISTENT_EFFORT,
            PERSISTENT_TURN_BUDGET_FIELD,
            apply_codex_persistent_preset,
            codex_persistent_mode_for,
        )
    except Exception:
        return

    original_entry = getattr(codex_model_catalog, "codex_fallback_entry", None)
    if not callable(original_entry) or getattr(
        original_entry, _CODEX_CATALOG_REASONING_PATCH_ATTR, False
    ):
        return

    def patched_codex_fallback_entry(*args: Any, **kwargs: Any) -> Any:
        entry = original_entry(*args, **kwargs)
        slug = kwargs.get("slug")
        if not isinstance(slug, str) or not slug.strip():
            return entry
        try:
            capability = _reasoning_module._reasoning_registry().catalog_reasoning_for(slug)
            declared = published_reasoning_levels(capability.supported_levels)
            if not declared:
                return entry
            levels, translated_default = codex_reasoning_levels(
                declared, kwargs.get("client_version")
            )
            if not levels:
                return entry
            stated = capability.default_level
            default = (
                stated
                if isinstance(stated, str) and any(level.effort == stated for level in levels)
                else translated_default
            )
            return entry.model_copy(
                update={
                    "supported_reasoning_levels": levels,
                    "default_reasoning_level": default,
                }
            )
        except Exception:
            return entry

    setattr(patched_codex_fallback_entry, _CODEX_CATALOG_REASONING_PATCH_ATTR, True)
    setattr(patched_codex_fallback_entry, "_original_codex_fallback_entry", original_entry)
    codex_model_catalog.codex_fallback_entry = patched_codex_fallback_entry

    original_entry_for_row = codex_model_catalog._entry

    def patched_entry_for_row(index, row, stock, served, instructions, alias_defaults, client_version):
        entry = original_entry_for_row(index, row, stock, served, instructions, alias_defaults, client_version)

        def native_profile(slug: str) -> dict[str, Any] | None:
            candidate = stock.get(slug)
            if candidate is None or not any(
                level.effort == PERSISTENT_EFFORT for level in candidate.supported_reasoning_levels
            ):
                return None
            if not codex_model_catalog._readable_by(candidate, client_version):
                return None
            return candidate.model_dump(mode="json", exclude_unset=True)

        # Before 0.154, the client didn't map Persistent to the Responses mode.
        mode = (
            codex_persistent_mode_for(row.id, _reasoning_module._reasoning_registry(), native_profile)
            if codex_version_at_least(client_version, "0.154.0") else None
        )
        if mode is None and not any(
            level.effort == PERSISTENT_EFFORT for level in entry.supported_reasoning_levels
        ):
            return entry
        preset, budget = mode if mode is not None else (None, None)
        model = entry.model_dump(mode="json", exclude_unset=isinstance(entry, codex_model_catalog.CodexStockModel))
        apply_codex_persistent_preset(model, preset)
        messages = model.get("model_messages")
        if isinstance(messages, dict):
            messages.pop(PERSISTENT_TURN_BUDGET_FIELD, None)
        if budget is not None:
            model["model_messages"] = {**(messages or {}), PERSISTENT_TURN_BUDGET_FIELD: budget}
        # The fallback entry's schema drops extra fields. The stock entry keeps
        # model_messages and the other catalog fields understood by the client.
        return codex_model_catalog.CodexStockModel.model_validate(model)

    codex_model_catalog._entry = patched_entry_for_row

    original_can_drive = getattr(codex_model_catalog, "_codex_can_drive", None)
    if not callable(original_can_drive) or getattr(
        original_can_drive, _CODEX_CATALOG_REASONING_PATCH_ATTR, False
    ):
        return

    def patched_codex_can_drive(model_id: str, mode: str | None) -> bool:
        if not original_can_drive(model_id, mode):
            return False
        try:
            from ..model_list_filter import agent_model_list_filter_enabled

            if not agent_model_list_filter_enabled():
                return True
            from ..core.model_catalog import route_serves_only_generation

            return not route_serves_only_generation(model_id)
        except Exception:
            # The listing's own mode remains the filter when the resolver
            # cannot be built: an unreadable cache is not evidence that a
            # route is a generator.
            return True

    setattr(patched_codex_can_drive, _CODEX_CATALOG_REASONING_PATCH_ATTR, True)
    setattr(patched_codex_can_drive, "_original_codex_can_drive", original_can_drive)
    codex_model_catalog._codex_can_drive = patched_codex_can_drive


#: A ``chatgpt/`` deployment names the account it answers with this scheme in
#: its ``api_key``.  LiteLLM's ChatGPT adapter resolves one token directory from
#: the process environment at construction, so a proxy process could serve
#: exactly one ChatGPT account: every other account was dropped as
#: unauthenticated ("ignoring and continuing with other deployments").  The
#: reference below is not a secret; it is the account's private directory, whose
#: ``auth.json`` the adapter already knows how to read and refresh.
_CHATGPT_AUTH_SCHEME = "young-router-auth:"
_CHATGPT_ACCOUNT_ENV = "YOUNG_ROUTER_PROVIDER_AUTH_ROOT"
_CHATGPT_ACCOUNT_REF_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"


def _chatgpt_account_authenticator(api_key: object):
    """The account an ``api_key`` reference names, or None for a plain key."""

    if not isinstance(api_key, str) or not api_key.startswith(_CHATGPT_AUTH_SCHEME):
        return None
    ref = api_key[len(_CHATGPT_AUTH_SCHEME) :].strip()
    if not re.fullmatch(_CHATGPT_ACCOUNT_REF_PATTERN, ref):
        return None
    root = str(os.environ.get(_CHATGPT_ACCOUNT_ENV, "") or "").strip()
    if not root:
        return None
    auth_file = Path(root) / "chatgpt" / ref / "auth.json"
    if not auth_file.is_file():
        return None
    from litellm.llms.chatgpt.authenticator import Authenticator

    # Configured directly, exactly as the Core's own login worker does: the
    # adapter's paths are per instance, so no process environment is involved.
    auth = Authenticator.__new__(Authenticator)
    auth.token_dir = str(auth_file.parent)
    auth.auth_file = str(auth_file)
    return auth


def _install_chatgpt_account_credential_patch() -> None:
    """Let each ``chatgpt/`` deployment resolve its own account.

    A route's ``api_key`` carries the account reference; the adapter reads that
    account's ``auth.json`` instead of one directory shared by the whole
    process.  Everything above stays LiteLLM's: the token exchange, the refresh
    on expiry, the request shape, and the streaming.  A deployment without the
    reference keeps the adapter's own behaviour.
    """

    try:
        from litellm.llms.chatgpt.chat.transformation import ChatGPTConfig
        from litellm.llms.chatgpt.common_utils import ensure_chatgpt_session_id, get_chatgpt_default_headers
        from litellm.llms.openai.openai import OpenAIConfig
    except Exception:  # pragma: no cover - an adapter that moved is reported by the caller
        return
    if getattr(ChatGPTConfig, "_young_router_account_credentials", False):
        return

    original_info = ChatGPTConfig._get_openai_compatible_provider_info
    original_validate = ChatGPTConfig.validate_environment

    def account_credentials(self, model, api_base, api_key, custom_llm_provider):
        bound = _chatgpt_account_authenticator(api_key)
        if bound is None:
            return original_info(self, model, api_base, api_key, custom_llm_provider)
        return bound.get_api_base(), bound.get_access_token(), custom_llm_provider

    def account_headers(
        self,
        headers,
        model,
        messages,
        optional_params,
        litellm_params,
        api_key=None,
        api_base=None,
    ):
        bound = _chatgpt_account_authenticator(api_key)
        if bound is None:
            return original_validate(
                self,
                headers,
                model,
                messages,
                optional_params,
                litellm_params,
                api_key,
                api_base,
            )
        validated = OpenAIConfig.validate_environment(
            self,
            headers,
            model,
            messages,
            optional_params,
            litellm_params,
            api_key,
            api_base,
        )
        default_headers = get_chatgpt_default_headers(
            api_key or "",
            bound.get_account_id(),
            ensure_chatgpt_session_id(litellm_params),
        )
        return {**default_headers, **validated}

    setattr(account_credentials, "_original_get_openai_compatible_provider_info", original_info)
    setattr(account_headers, "_original_validate_environment", original_validate)
    ChatGPTConfig._get_openai_compatible_provider_info = account_credentials
    ChatGPTConfig.validate_environment = account_headers
    setattr(ChatGPTConfig, "_young_router_account_credentials", True)


_OPENAI_RESPONSES_FAKE_STREAM_PATCH_ATTR = (
    "_young_router_openai_responses_fake_stream_patch"
)


def _install_openai_responses_fake_stream_patch() -> None:
    """Keep a registered relay's own SSE instead of LiteLLM's fake stream.

    ``OpenAIResponsesAPIConfig.should_fake_stream`` asks
    ``supports_native_streaming``, which calls ``get_llm_provider`` and raises
    for a relay model whose bare id carries no provider.  The adapter passes no
    provider for such a call, so an unknown custom model is declared
    non-streaming and LiteLLM runs the request without ``stream`` and slices the
    completed body into events: the reader waits through the whole thinking
    phase and receives every summary delta at once.  A model this app already
    registered with ``supports_native_streaming`` is answered from that entry
    here, before the provider-inference failure can fake the stream.
    """

    try:
        import litellm

        from litellm.llms.openai.responses.transformation import (
            OpenAIResponsesAPIConfig,
        )
    except Exception:
        return

    original = getattr(OpenAIResponsesAPIConfig, "should_fake_stream", None)
    if not callable(original) or getattr(
        original, _OPENAI_RESPONSES_FAKE_STREAM_PATCH_ATTR, False
    ):
        return

    def patched_should_fake_stream(
        self: Any,
        model: Any = None,
        stream: Any = None,
        custom_llm_provider: Any = None,
    ) -> Any:
        if stream is True and isinstance(model, str):
            name = model.rsplit("/", 1)[-1]
            entry = getattr(litellm, "model_cost", {}).get(name)
            if (
                isinstance(entry, dict)
                and entry.get("supports_native_streaming") is True
            ):
                _trace_module._request_route_trace(
                    "openai_responses_fake_stream",
                    {},
                    model=model,
                    provider=custom_llm_provider,
                    fake=False,
                    source="registered-native-streaming",
                )
                return False
        fake = original(
            self,
            model=model,
            stream=stream,
            custom_llm_provider=custom_llm_provider,
        )
        _trace_module._request_route_trace(
            "openai_responses_fake_stream",
            {},
            model=model,
            provider=custom_llm_provider,
            fake=bool(fake),
            source="litellm",
        )
        return fake

    setattr(
        patched_should_fake_stream,
        _OPENAI_RESPONSES_FAKE_STREAM_PATCH_ATTR,
        True,
    )
    setattr(patched_should_fake_stream, "_young_router_original", original)
    OpenAIResponsesAPIConfig.should_fake_stream = patched_should_fake_stream


def _install_one(name: str, install: Any) -> None:
    """Apply one patch, recording rather than raising when it cannot load.

    ``_PATCH_INSTALL_FAILURES`` is what a reader can consult afterwards: a
    capability this build cannot patch is worth naming, but it is not worth an
    outage.  Live 2026-11-20: the relay-balance installer imported
    ``litellm.router_rust``, which the pinned gateway litellm does not ship, so
    the exception escaped ``install_all`` -- "Application startup failed.
    Exiting." 220 times and port 4401 never answered again.
    """

    try:
        install()
    except Exception as exc:  # pragma: no cover - driven through install_all
        _PATCH_INSTALL_FAILURES[name] = repr(exc)
        try:
            import logging

            logging.getLogger("young_router.patches").warning(
                "patch %s not installed: %s", name, exc
            )
        except Exception:
            pass


def install_all() -> None:
    from .video_json import install as install_video_json

    _install_one('install_video_json', install_video_json)
    from .video_status import install as install_video_status

    _install_one('install_video_status', install_video_status)
    _install_one('_install_latin1_response_headers_patch', lambda: _install_latin1_response_headers_patch())
    _install_one('_install_anthropic_unversioned_endpoint_patch', lambda: _install_anthropic_unversioned_endpoint_patch())
    _install_one('_install_non_stream_client_disconnect_patch', lambda: _install_non_stream_client_disconnect_patch())
    # DeepSeek answers a tool request with its own markup; on ``/v1/messages``
    # the client's bytes are written after the post-call hook has had its say,
    # so the rewrite has to sit on the body the endpoint returns.
    _install_one('_install_messages_sse_markup_patch', lambda: _install_messages_sse_markup_patch())
    # Anthropic caches only what the request marks, and a Responses turn has no
    # place to mark it: without this every Codex thread pays full input price.
    _install_one('_enable_anthropic_prompt_caching', lambda: _enable_anthropic_prompt_caching())
    # A Responses function call may state its arguments on the item instead of
    # streaming deltas; without this the Messages bridge sends ``input: {}``.
    _install_one('_install_anthropic_responses_tool_arguments_patch', lambda: _install_anthropic_responses_tool_arguments_patch())
    _install_one('_install_model_listing_efforts_patch', lambda: _install_model_listing_efforts_patch())
    # A Codex with no copy of this app discovers from ``/v1/models?client_version=``;
    # that translation knows no relay name, so the route's own ladder has to be
    # stated for it too.
    _install_one('_install_codex_catalog_reasoning_patch', lambda: _install_codex_catalog_reasoning_patch())
    # Claude Desktop's picker discovers from /v1/models; the view is installed
    # beside the listing patch so both listing branches publish it.
    def _install_claude_desktop_listing() -> None:
        from . import claude_desktop_listing as _claude_desktop_listing

        _claude_desktop_listing.install_patch()

    # Antigravity's catalog is another envelope over the same authenticated
    # listing.  The POSIX launcher registers it in ``proxy.gateway``; Windows
    # starts LiteLLM's own app, so the startup patch installs the same view
    # here.  ``register`` is idempotent, and a host that already served it
    # through ``gateway`` is not wired twice.
    def _install_antigravity_catalog() -> None:
        from . import antigravity as _antigravity

        # A stub or a host without the LiteLLM app has nothing to wrap; the
        # POSIX launcher registers the view itself, so this is not a failure.
        try:
            from litellm.proxy.proxy_server import app
        except (ImportError, AttributeError):
            return
        _antigravity.register(app)

    _install_one("install_patch", _install_claude_desktop_listing)
    _install_one("install_antigravity_catalog", _install_antigravity_catalog)
    _install_one('_install_chatgpt_account_credential_patch', lambda: _install_chatgpt_account_credential_patch())
    _install_one('_install_pre_call_token_count_patch', lambda: _install_pre_call_token_count_patch())
    _install_one('_install_router_model_info_context_patch', lambda: _install_router_model_info_context_patch())
    _install_one('_install_integer_order_tiers_patch', lambda: _install_integer_order_tiers_patch())
    _install_one('_install_relay_balance_selection_patch', lambda: _install_relay_balance_selection_patch())
    _install_one('_install_routing_constraint_patch', lambda: _install_routing_constraint_patch())
    _install_one('_install_selected_deployment_marker_patch', lambda: _install_selected_deployment_marker_patch())
    _install_one('_install_order_peer_failover_patch', lambda: _install_order_peer_failover_patch())
    _install_one('_install_generic_deployment_failover_patch', lambda: _install_generic_deployment_failover_patch())
    _install_one('_install_chat_dispatch_budget_patch', lambda: _install_chat_dispatch_budget_patch())
    _install_one('_install_rust_dispatch_patch', lambda: _install_rust_dispatch_patch())
    _install_one('_install_image_generation_header_params_patch', lambda: _install_image_generation_header_params_patch())
    _install_one('_install_same_deployment_retry_policy_patch', lambda: _install_same_deployment_retry_policy_patch())
    _install_one('_install_responses_websocket_http_bridge_patch', lambda: _install_responses_websocket_http_bridge_patch())
    _install_one('_install_stream_chunk_restamp_patch', lambda: _install_stream_chunk_restamp_patch())
    _install_one('_install_stream_chunk_builder_dict_function_call_patch', lambda: _install_stream_chunk_builder_dict_function_call_patch())
    _install_one('_install_websocket_frame_limit_patch', lambda: _install_websocket_frame_limit_patch())
    # A stream this process truncates while it is being replaced is not
    # upstream evidence, so the teardown is marked wherever uvicorn is run.
    _install_one('_install_uvicorn_shutdown_marker_patch', lambda: _install_uvicorn_shutdown_marker_patch())
    _install_one('_install_managed_responses_websocket_keepalive_patch', lambda: _install_managed_responses_websocket_keepalive_patch())
    _install_one('_install_responses_completion_stream_patch', lambda: _install_responses_completion_stream_patch())
    _install_one('_install_openai_responses_fake_stream_patch', lambda: _install_openai_responses_fake_stream_patch())
    _install_one('_install_responses_tool_search_bridge_patch', lambda: _install_responses_tool_search_bridge_patch())
    # The bridged replay is repaired here, before a thinking upstream judges it:
    # the client's reasoning item does not survive the Responses-to-Chat
    # transformation when its payload is only ``encrypted_content``.
    _install_one('_install_usage_cache_read_no_overwrite_patch', lambda: _install_usage_cache_read_no_overwrite_patch())
    _install_one('_install_responses_bridge_cache_usage_patch', lambda: _install_responses_bridge_cache_usage_patch())
    _install_one('_install_responses_chat_bridge_reasoning_replay_patch', lambda: _install_responses_chat_bridge_reasoning_replay_patch())
    # The managed proxy's idle loops are not part of request handling, but every
    # worker and the supervisor run them, so they are installed with the rest.
    _install_one('install_proxy_idle_patches', lambda: _proxy_idle_module.install_proxy_idle_patches())
    # Installed last: it must wrap the other wrappers of the same entry point so
    # a retirement cancels into this answer instead of the bare 500 Starlette
    # builds for a ``BaseException``.
    _install_one('_install_local_restart_answer_patch', lambda: _install_local_restart_answer_patch())
