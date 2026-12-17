"""Bounded, redacted log views owned by the Python Core."""

from __future__ import annotations

import contextlib
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import time
from datetime import datetime, timezone
from collections.abc import Mapping
from typing import Any, cast

from ..log_tabs import LOG_TABS
from ... import runtime_store
from ..persistence import PersistenceError
from ..security import REDACT_TEXT, safe_public
from ...log_rotation import (
    LOG_BACKUP_SEGMENTS_ENV,
    LOG_MAX_BYTES_ENV,
    MIN_LOG_MAX_BYTES,
    append_bounded_log,
)


DOMAIN_NAME = "logs"
MAX_READ_BYTES = 16 * 1024 * 1024
# The local IPC transport caps one JSON message at 4 MiB. Leave headroom for
# the response envelope while still returning the newest useful log rows.
MAX_VIEW_BYTES = 3 * 1024 * 1024
DEFAULT_LINES = 10_000
# A page of the 请求 tab.  Its view is 300 rows, not the whole configured
# window: the gateway's 10 000-line window was 3.2 MB of JSON (257 KB gzipped)
# on every poll that saw one new request, and the first read projected 20 000
# lines to keep 4 700 of them (2026-11-16).  A page is ~600 source lines and
# 17 KB gzipped, so the pane opens and refreshes in the time a scroll takes.
REQUEST_PAGE_ROWS = 300
# A window that stopped polling has closed.  "Load older" widens the 请求 view
# for the window that asked; the next window should open on the first page
# again rather than inherit a depth somebody scrolled to an hour ago (a depth
# the store's ceiling would let grow to the whole 10 000-row limit).
PAGE_IDLE_RESET_SECONDS = 120.0
# A page of online usage. The next pages reveal rows already read without
# issuing another remote query.
ONLINE_USAGE_PAGE_ROWS = 300
# The smallest and largest page a reader may ask a station for.  The station
# caps its own page size, so a large request is answered with what it offers.
ONLINE_USAGE_MIN_PAGE_ROWS = 20
MAX_LINES = 100_000
MAX_FILTER_CHARS = 256
RECOVERY_HEARTBEAT_TTL_SECONDS = 45.0
MENU_ACTIONS = frozenset(
    {
        # Every entry `routes.ts` publishes as a menu route: the hosts build
        # their menu from that list, so a route missing here was emitted,
        # refused as invalid, and silently dropped from the 动作 log.
        "open-general-settings",
        "open-providers-models",
        "open-runtime-settings",
        "open-codex-settings",
        "open-claude-settings",
        "open-relay-accounts",
        "open-data-management",
        "open-logs",
        "toggle-autostart",
        "toggle-codex-model-catalog",
        "service-start",
        "service-stop",
        "service-restart",
        "service-reload",
        "service-health",
        "set-language-system",
        "set-language-en",
        "set-language-zh-Hans",
    }
)
ANSI_CONTROL_SEQUENCE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
SERVICE_TIMESTAMP_PREFIX = re.compile(r"^(?:\[[^]]+\]\s*)+")
# A service row is one detail line; anything longer would be cut in the table
# anyway.  The repeat suffix has to fit inside the same bound.
MAX_TEXT_LOG_CHARS = 512
# One burst of identical console lines is one event: the managed proxy runs
# one LiteLLM worker per configured worker and reports its lifecycle per
# worker, and a client probes one route many times a minute.  The window keeps
# a repeat hours later its own row instead of folding it into an old burst.
SERVICE_REPEAT_WINDOW_SECONDS = 60.0
SERVICE_BANNER_HEADLINE = "litellm: proxy initialized with config"
# Console art, a client address, a worker PID, and LiteLLM's own clock are the
# only parts of a repeated line that differ between copies.
SERVICE_ART = re.compile(r"[█▀▄▌▐░▒▓╔╗╚╝║═╠╣╦╩╬┌┐└┘├┤┬┴┼─]")
SERVICE_BARE_MODEL = re.compile(r"[A-Za-z0-9_.\-]{1,128}")
SERVICE_EVENT_VOLATILE = re.compile(
    r"\d{2}:\d{2}:\d{2}\s+-\s+|\[\d{1,7}\]|\b\d{1,3}(?:\.\d{1,3}){3}:\d{1,5}\b"
)
# Every console line starts with this app's own ``[timestamp]`` marker, so a
# second marker inside a line is the head of the next record: the workers share
# one log and a partial write lets two of them interleave.
SERVICE_EMBEDDED_TIMESTAMP = re.compile(r"\[\d{4}-\d{2}-\d{2}T[^\]]+\]")
LEADING_TIMESTAMP = re.compile(
    r"^\[(?P<bracket>[^\]]+)\]\s*|^(?:Updated\s+)?(?P<iso>\d{4}-\d{2}-\d{2}[T ][^\s]+)\s*"
)
TRACEBACK_START = re.compile(r"Traceback \(most recent call last\):", re.IGNORECASE)
# The fields a trace row states its own moment in.  A row that carries none of
# them takes the moment from the line's leading marker instead.
TRACE_TIMESTAMP_FIELDS = (
    "ts",
    "timestamp",
    "time",
    "created_at",
    "updated_at",
    "checked_at",
    "heartbeat_at",
    "started_at",
)
TRACEBACK_TERMINAL = re.compile(
    r"^(?:[A-Za-z_][\w.]*(?:Error|Exception|Interrupt|Exit)|Error|Exception):\s*",
    re.IGNORECASE,
)


class LogsDomainError(ValueError):
    """A source-safe log operation error."""


def _runtime_root(value: Path | str | None) -> Path:
    if value is not None:
        return Path(value).expanduser()
    configured = os.environ.get("LITELLM_RUNTIME_ROOT", "").strip() or os.environ.get(
        "YOUNG_ROUTER_HOME", ""
    ).strip()
    return Path(configured).expanduser() if configured else Path.home() / ".young-router"


def _safe_scalar(value: object, limit: int = 160) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return REDACT_TEXT(value)[:limit]
    return None


def _public_model_from_route_key(value: object) -> str:
    """Extract the full ``model=`` value up to the next route-key part.

    Route keys join parts with `` / ``.  A model value such as
    ``openai/gpt-5.6-sol`` legitimately contains slashes, so capture up to
    the next `` / name=`` separator instead of stopping at the first ``/``
    (which truncated prefixed models to a bare ``openai``).
    """

    if not isinstance(value, str):
        return ""
    match = re.search(
        r"(?:^|/)\s*model\s*=\s*(.*?)\s*(?=/\s*[A-Za-z_]+\s*=|$)", value
    )
    return match.group(1).strip() if match else ""


def _matches_upstream_model(public_model: object, upstream_model: object) -> bool:
    if not isinstance(public_model, str) or not isinstance(upstream_model, str):
        return False
    public_name = public_model.strip()
    upstream_name = upstream_model.strip()
    if not public_name or not upstream_name:
        return False
    _, separator, unprefixed_name = upstream_name.partition("/")
    return public_name == upstream_name or (
        bool(separator) and public_name == unprefixed_name
    )


def _configured_public_models_from(
    configured: Mapping[str, Mapping[str, str]],
) -> dict[str, str]:
    return {
        deployment_id: deployment["public_model"]
        for deployment_id, deployment in configured.items()
        if deployment["public_model"]
    }


def _normalized_order(value: object) -> str:
    text = _string_record_value(value)
    if not text:
        return ""
    try:
        return repr(float(text))
    except ValueError:
        return ""


def _request_route_identity(record: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """Route identity every request row carries, independent of its id."""

    route_key = record.get("route_key")
    provider = _string_record_value(record.get("provider")) or _route_key_value(
        route_key, "provider"
    )
    upstream_model = _string_record_value(
        record.get("upstream_model")
    ) or _route_key_value(route_key, "upstream")
    api_key_name = _string_record_value(record.get("api_key_name")) or _route_key_value(
        route_key, "key"
    )
    return (
        provider.casefold(),
        _upstream_model_name(upstream_model),
        api_key_name,
        _normalized_order(_route_key_value(route_key, "order")),
    )


def _configured_route_public_models_from(
    configured: Mapping[str, Mapping[str, str]],
) -> tuple[dict[tuple[str, str, str, str], str], dict[tuple[str, str, str], str]]:
    """Index configured public names by the route a request actually used.

    LiteLLM replaces a deployment id with a per-call hash for client-side
    credential and dynamic routes, so the id alone cannot always resolve the
    configured public model.  The route identity -- provider, upstream model,
    key name, order -- survives that rewrite.  The second index drops the order
    for rows whose recorded order differs from the staged default, and routes
    that map to more than one configured public name stay unresolved instead of
    guessing.
    """

    by_route: dict[tuple[str, str, str, str], str] = {}
    by_route_without_order: dict[tuple[str, str, str], str] = {}
    ambiguous_routes: set[tuple[str, str, str, str]] = set()
    ambiguous_route_prefixes: set[tuple[str, str, str]] = set()
    for deployment in configured.values():
        public_model = deployment.get("public_model", "")
        provider = deployment.get("provider", "")
        upstream_model = deployment.get("upstream_model", "")
        if not (public_model and provider and upstream_model):
            continue
        route_prefix = (provider.casefold(), upstream_model, deployment.get("api_key_name", ""))
        route = (*route_prefix, _normalized_order(deployment.get("order")))
        known = by_route.get(route)
        if known is not None and known != public_model:
            ambiguous_routes.add(route)
        else:
            by_route[route] = public_model
        known_prefix = by_route_without_order.get(route_prefix)
        if known_prefix is not None and known_prefix != public_model:
            ambiguous_route_prefixes.add(route_prefix)
        else:
            by_route_without_order[route_prefix] = public_model
    for route in ambiguous_routes:
        by_route.pop(route, None)
    for route_prefix in ambiguous_route_prefixes:
        by_route_without_order.pop(route_prefix, None)
    return by_route, by_route_without_order


def _configured_route_public_model(
    configured_route_models: object,
    record: Mapping[str, Any],
) -> str:
    """Resolve a public model from the route identity of one request row."""

    if not (
        isinstance(configured_route_models, tuple)
        and len(configured_route_models) == 2
    ):
        return ""
    by_route, by_route_without_order = configured_route_models
    if not isinstance(by_route, Mapping) or not isinstance(by_route_without_order, Mapping):
        return ""
    provider, upstream_model, api_key_name, order = _request_route_identity(record)
    return (
        by_route.get((provider, upstream_model, api_key_name, order))
        or by_route_without_order.get((provider, upstream_model, api_key_name))
        or ""
    )


def _string_record_value(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _mapping_value(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _route_key_value(value: object, name: str) -> str:
    if not isinstance(value, str):
        return ""
    match = re.search(rf"(?:^|/)\s*{re.escape(name)}\s*=\s*(.*?)\s*(?=/\s*[A-Za-z_]+\s*=|$)", value)
    return match.group(1).strip() if match else ""


def _upstream_model_name(value: object) -> str:
    model = _string_record_value(value)
    return model.partition("/")[2] or model


_CONFIGURATION_CACHE_LOCK = threading.Lock()
_CONFIGURATION_CACHE: dict[str, tuple[tuple[object, ...], dict[str, dict[str, str]]]] = {}


def _configuration_signature(config_path: Path) -> tuple[object, ...]:
    """Cheap identity for one configuration file revision."""

    try:
        details = config_path.stat()
    except OSError:
        return (str(config_path), None, None, None, None)
    return (
        str(config_path),
        details.st_dev,
        details.st_ino,
        details.st_mtime_ns,
        details.st_size,
    )


def _configured_deployments(config_path: Path) -> dict[str, dict[str, str]]:
    """Configured deployment metadata for the request and route projections.

    Every log refresh needs this index, and re-parsing the staged YAML
    document on each append cost more than projecting the rows themselves, so
    one revision is parsed once and reused until the file changes.  The
    returned mapping is shared: callers only ever read it.
    """

    signature = _configuration_signature(config_path)
    key = str(config_path)
    with _CONFIGURATION_CACHE_LOCK:
        cached = _CONFIGURATION_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
    configured = _load_configured_deployments(config_path)
    with _CONFIGURATION_CACHE_LOCK:
        _CONFIGURATION_CACHE[key] = (signature, configured)
    return configured


def _load_configured_deployments(config_path: Path) -> dict[str, dict[str, str]]:
    from ...config import load as config_load

    try:
        document = config_load.config_document_from_path(config_path)
        payload = config_load.load_config_document(document)
    except (OSError, TypeError, ValueError):
        return {}

    configured: dict[str, dict[str, str]] = {}
    providers = payload.get("providers")
    if not isinstance(providers, list):
        return configured
    for provider in providers:
        if not isinstance(provider, Mapping):
            continue
        provider_name = _string_record_value(provider.get("name"))
        models = provider.get("models")
        if not isinstance(models, list):
            continue
        for model in models:
            if not isinstance(model, Mapping):
                continue
            deployment_id = _string_record_value(model.get("deployment_id"))
            if not deployment_id:
                continue
            configured[deployment_id] = {
                "public_model": _string_record_value(model.get("model_name")),
                "upstream_model": _upstream_model_name(model.get("litellm_model")),
                "provider": _string_record_value(model.get("provider")) or provider_name,
                "api_key_name": _string_record_value(model.get("api_key_name")),
                "order": _string_record_value(model.get("order"))
                or _string_record_value(model.get("effective_order")),
            }
    return configured


def _trace_value(value: object, limit: int = 160) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return REDACT_TEXT(value)[:limit]
    if isinstance(value, Mapping):
        entries = (
            (key, _trace_value(item, limit=80)) for key, item in value.items()
        )
        return ", ".join(f"{key}={text}" for key, text in entries if text)[:limit]
    if isinstance(value, list):
        return ", ".join(
            item for item in (_trace_value(item, limit=80) for item in value) if item
        )[:limit]
    return ""


def _trace_count(value: object) -> int | None:
    return len(value) if isinstance(value, list) else None


def _trace_bool(value: object) -> str:
    return str(value).lower() if isinstance(value, bool) else ""


def _trace_detail_parts(*parts: tuple[str, object, str]) -> str:
    details: list[str] = []
    for name, value, suffix in parts:
        text = _trace_value(value)
        if text:
            details.append(f"{name}={text}{suffix}")
    return " · ".join(details)


def _trace_reason(raw: Mapping[str, Any], exception: Mapping[str, Any]) -> str:
    return _string_record_value(
        exception.get("reason")
        or raw.get("invalid_reason")
        or raw.get("preemptive_reason")
        or raw.get("reason")
    )


_HEDGE_TRACE_STATUSES = {"head_hedge_lost": "not_used", "head_hedge_abandoned": "interrupted"}


def _trace_detail(raw: Mapping[str, Any]) -> str:
    event = _string_record_value(raw.get("event"))
    request = _mapping_value(raw.get("request"))
    interface = _mapping_value(request.get("interface"))
    deployment = _mapping_value(raw.get("deployment"))
    exception = _mapping_value(raw.get("exception") or raw.get("error"))
    reason = _trace_reason(raw, exception)
    excluded = _trace_count(raw.get("excluded_deployment_ids"))

    if event == "filter_deployments":
        return _trace_detail_parts(
            ("candidates", _trace_count(raw.get("after_constraints")), ""),
            ("selected", _trace_count(raw.get("selected_candidates")), ""),
            ("excluded", excluded, ""),
        )

    if event == "deployment_failover_marked":
        if reason in _HEDGE_TRACE_STATUSES:
            return _trace_detail_parts(("reason", reason, ""))
        return _trace_detail_parts(
            (
                "failed_order",
                exception.get("failed_deployment_order") or raw.get("deployment_order"),
                "",
            ),
            ("reason", reason, ""),
        )

    if event == "selected_deployment":
        selected_order = deployment.get("order")
        if selected_order is None:
            selected_order = raw.get("target_order")
        return _trace_detail_parts(
            ("order", selected_order, ""),
            (
                "protocol",
                interface.get("effective_upstream_surface")
                or interface.get("client_surface")
                or interface.get("requested_endpoint"),
                "",
            ),
            ("stream", _trace_bool(interface.get("stream")), ""),
        )

    if event == "deployment_success":
        served_order = raw.get("order")
        if served_order is None:
            served_order = deployment.get("order")
        return _trace_detail_parts(
            ("order", served_order, ""),
        )

    if event in {
        "same_deployment_protocol_fallback_available",
        "protocol_fallback_cache_hit",
        "protocol_fallback_success",
        "protocol_fallback_cache_cleared",
    }:
        return _trace_detail_parts(
            ("from_protocol", raw.get("failed_surface") or raw.get("from_surface"), ""),
            ("fallback_protocol", raw.get("fallback_surface"), ""),
            ("ttl", raw.get("ttl_seconds"), "s"),
            ("remaining", raw.get("remaining_seconds"), "s"),
        )

    if event == "generic_fallback_helper_start":
        return _trace_detail_parts(
            (
                "protocol",
                interface.get("effective_upstream_surface")
                or interface.get("client_surface")
                or interface.get("requested_endpoint"),
                "",
            ),
            ("stream", _trace_bool(interface.get("stream")), ""),
            ("order", raw.get("target_order"), ""),
            ("excluded", excluded, ""),
        )

    if event == "browser_compatible_headers_retry_start":
        return _trace_detail_parts(
            ("order", raw.get("target_order"), ""),
            ("excluded", excluded, ""),
        )

    if event == "generic_fallback_helper_error":
        return _trace_detail_parts(
            ("retry", raw.get("retry_attempt"), ""),
            ("order", raw.get("target_order"), ""),
            ("excluded", excluded, ""),
            ("reason", reason, ""),
        )

    if event in {
        "dsh_vision_router_fallback_start",
        "dsh_vision_router_fallback_retry_start",
        "dsh_vision_router_fallback_error",
    }:
        return _trace_detail_parts(
            ("order", raw.get("target_order"), ""),
            ("excluded", excluded, ""),
            ("reason", reason, ""),
        )

    if event == "fallback_deployment_cooldown_filter":
        return _trace_detail_parts(
            ("cooling", _trace_count(raw.get("cooldown_deployments")), ""),
            ("all_cooled", _trace_bool(raw.get("cooldown_all_candidates")), ""),
        )

    if event.startswith("model_concurrency_queue"):
        # This router's own queue, not an upstream event: the row says how long
        # the turn waited for a slot of this installation's cap, and whether the
        # wait produced one.  The saturation list is a count for the same reason
        # every other deployment list is: the rows are in the trace payload, and
        # what a reader needs from the detail column is how many routes were
        # full.
        return _trace_detail_parts(
            ("waited", raw.get("waited_seconds") or raw.get("wait_seconds"), "s"),
            ("served", _trace_bool(raw.get("served")), ""),
            ("cooling", _trace_count(raw.get("saturated")), ""),
        )

    if event == "next_order_fallback_available":
        return _trace_detail_parts(
            ("failed_order", raw.get("failed_order"), ""),
            ("next_order", raw.get("target_order"), ""),
            ("candidates", _trace_count(raw.get("candidates")), ""),
            ("excluded", excluded, ""),
        )

    if event == "final_order_fallback_retry_start":
        return _trace_detail_parts(
            ("next_order", raw.get("target_order"), ""),
            ("excluded", excluded, ""),
            ("reason", reason, ""),
        )

    if event.startswith("external_web_search_bridge_chat_tool_"):
        return _trace_detail_parts(
            ("phase", raw.get("phase"), ""),
            ("reason", reason, ""),
        )

    if event == "external_web_search_bridge_actions_executed":
        return _trace_detail_parts(
            ("round", raw.get("round"), ""),
            ("actions", _trace_count(raw.get("actions")), ""),
            ("sources", raw.get("source_url_count"), ""),
            ("evidence", raw.get("evidence_chars"), ""),
        )

    if event == "external_web_search_bridge_continuation_start":
        return _trace_detail_parts(
            ("round", raw.get("round"), ""),
            ("queries", _trace_count(raw.get("queries")), ""),
            ("evidence", raw.get("evidence_chars"), ""),
            ("continuation_evidence", raw.get("continuation_evidence_chars"), ""),
            ("input", raw.get("continuation_input_chars"), ""),
            ("output_limit", raw.get("continuation_max_output_tokens"), ""),
        )

    if event == "external_web_search_bridge_continuation_done":
        return _trace_detail_parts(
            ("round", raw.get("round"), ""),
            ("queries", _trace_count(raw.get("queries")), ""),
            ("next_actions", _trace_count(raw.get("next_actions")), ""),
            ("next_queries", _trace_count(raw.get("next_queries")), ""),
        )

    if event == "external_web_search_bridge_continuation_error":
        return _trace_detail_parts(
            ("round", raw.get("round"), ""),
            ("queries", _trace_count(raw.get("queries")), ""),
            ("reason", reason, ""),
        )

    if event == "external_web_search_bridge_empty_continuation_synthesis":
        return _trace_detail_parts(
            ("round", raw.get("round"), ""),
            ("queries", _trace_count(raw.get("queries")), ""),
        )

    if event in {
        "external_web_search_bridge_synthesis_start",
        "external_web_search_bridge_synthesis_done",
        "external_web_search_bridge_synthesis_error",
        "external_web_search_bridge_final_invalid",
    }:
        return _trace_detail_parts(
            ("queries", _trace_count(raw.get("queries")), ""),
            ("sources", raw.get("source_url_count"), ""),
            ("reason", reason, ""),
        )

    if event in {
        "external_web_search_bridge_synthesis_chat_start",
        "external_web_search_bridge_synthesis_chat_done",
    }:
        return _trace_detail_parts(("phase", "synthesis", ""))

    if event.startswith("external_web_search_bridge_"):
        return _trace_detail_parts(
            ("phase", raw.get("phase"), ""),
            ("round", raw.get("round"), ""),
            ("queries", _trace_count(raw.get("queries")), ""),
            ("sources", raw.get("source_url_count"), ""),
            ("retry", raw.get("retry_attempt"), ""),
            ("max_retries", raw.get("max_retries"), ""),
            ("retry_delay", raw.get("retry_delay_seconds"), "s"),
            ("reason", reason, ""),
        )

    if event.startswith("responses_chat_bridge_preemptive"):
        return _trace_detail_parts(("reason", reason, ""))

    if event == "responses_chat_bridge_reasoning_replay_repaired":
        # A local repair, named as one: the request was rewritten before any
        # upstream judged it, so the row must not read as a route event.
        return _trace_detail_parts(
            ("calls", _trace_count(raw.get("repaired_tool_call_ids")), ""),
        )

    if event.startswith("responses_tool_adapter"):
        # This event's ``reason`` is why the client's tools were rewritten into
        # function tools, not why an upstream failed.  It used to fall through to
        # the generic ``reason=`` branch, where an unmapped token rendered as
        # 上游异常: a reader was told the upstream had errored by a record that
        # describes a local adaptation that had not been sent anywhere yet.
        return _trace_detail_parts(("bridge", reason or "function_tools", ""))

    if event == "deployment_cooldown_started":
        return _trace_detail_parts(
            ("cooldown", raw.get("cooldown_remaining_seconds") or raw.get("cooldown_seconds"), "s"),
            ("failures", raw.get("failures"), ""),
            ("threshold", raw.get("failure_threshold"), ""),
            ("reason", reason, ""),
        )

    if event == "stream_start_timeout":
        return _trace_detail_parts(
            ("timeout", raw.get("start_seconds"), "s"),
            ("buffered", raw.get("buffered_chunks"), ""),
            ("saw_chunk", _trace_bool(raw.get("saw_chunk")), ""),
        )

    return _trace_detail_parts(
        ("round", raw.get("round"), ""),
        ("order", raw.get("target_order"), ""),
        ("service_tier", raw.get("service_tier"), ""),
        ("cooldown", raw.get("cooldown_remaining_seconds"), "s"),
        ("reason", reason, ""),
    )


def _whole_seconds(value: object) -> int | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds):
        return None
    return max(0, math.ceil(seconds))


def _recovery_cooldown_seconds(raw: Mapping[str, Any], *, now: float | None = None) -> int | None:
    cooldown_until = _timestamp_number(raw.get("cooldown_until"))
    if cooldown_until is not None:
        return _whole_seconds(cooldown_until - (time.time() if now is None else now))
    return _whole_seconds(raw.get("cooldown_remaining_seconds"))


def _recovery_detail(raw: Mapping[str, Any], *, now: float | None = None) -> str:
    details: list[str] = []
    for value, key, suffix in (
        (_trace_value(raw.get("attempt")), "attempt", ""),
        (_trace_value(_whole_seconds(raw.get("attempt_timeout_seconds"))), "timeout", "s"),
        (_trace_value(_recovery_cooldown_seconds(raw, now=now)), "cooldown", "s"),
        (_trace_value(_whole_seconds(raw.get("poll_interval_seconds"))), "retry", "s"),
    ):
        if value:
            details.append(f"{key}={value}{suffix}")
    diagnostic = _mapping_value(raw.get("diagnostic"))
    reason = _string_record_value(diagnostic.get("kind"))
    if reason:
        details.append(f"reason={reason}")
    return " · ".join(details)


def _recovery_candidate(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    candidates = raw.get("cooldown_deployments")
    if not isinstance(candidates, list):
        return {}
    model_group = _string_record_value(raw.get("model_group"))
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        if _public_model_from_route_key(candidate.get("route_key")) == model_group:
            return candidate
    return next(
        (candidate for candidate in candidates if isinstance(candidate, Mapping)),
        {},
    )


def _safe_recovery_record(
    raw: Mapping[str, Any],
    configured_deployments: Mapping[str, Mapping[str, str]],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    request = _mapping_value(raw.get("request"))
    exception = _mapping_value(raw.get("exception") or raw.get("error"))
    route_key = (
        raw.get("route_key")
        or request.get("route_key")
        or exception.get("failed_deployment_route_key")
        or exception.get("failed_route_key")
    )
    candidate = _recovery_candidate(raw) if not route_key else {}
    if not route_key:
        route_key = candidate.get("route_key")
    deployment_id = _string_record_value(
        raw.get("deployment_id")
        or request.get("deployment_id")
        or exception.get("failed_deployment_id")
        or candidate.get("id")
    )
    configured = configured_deployments.get(deployment_id, {})
    route_public_model = _public_model_from_route_key(route_key)
    route_upstream_model = _route_key_value(route_key, "upstream")
    public_model = (
        # The configured public model is authoritative for a known
        # deployment.  Route keys can carry a prefixed litellm model
        # (``openai/gpt-5.6-sol``) whose bare form is the public name.
        configured.get("public_model", "")
        or route_public_model
        or _string_record_value(raw.get("public_model"))
        or _string_record_value(raw.get("model_group"))
        or _string_record_value(request.get("public_model"))
        or _string_record_value(request.get("model_group"))
    )
    upstream_model = _upstream_model_name(
        route_upstream_model
        or configured.get("upstream_model", "")
        or candidate.get("model")
        or raw.get("upstream_model")
        or request.get("upstream_model")
        or exception.get("upstream_model")
    )
    provider = (
        _route_key_value(route_key, "provider")
        or configured.get("provider", "")
        or _string_record_value(candidate.get("provider"))
        or _string_record_value(raw.get("provider"))
        or _string_record_value(request.get("provider"))
        or _string_record_value(exception.get("provider"))
    )
    api_key_name = (
        _route_key_value(route_key, "key")
        or configured.get("api_key_name", "")
        or _string_record_value(candidate.get("api_key_name"))
        or _string_record_value(raw.get("api_key_name"))
        or _string_record_value(request.get("api_key_name"))
    )
    timestamp = next(
        (
            raw.get(key)
            for key in (
                "ts",
                "timestamp",
                "time",
                "created_at",
                "updated_at",
                "checked_at",
                "heartbeat_at",
                "started_at",
            )
            if raw.get(key) not in (None, "")
        ),
        None,
    )
    result: dict[str, Any] = {
        "timestamp": _safe_scalar(timestamp),
        "public_model": _safe_scalar(public_model),
        "upstream_model": _safe_scalar(upstream_model),
        "provider": _safe_scalar(provider),
        "api_key_name": _safe_scalar(api_key_name),
        "status": _safe_scalar(raw.get("status")),
        "detail": _safe_scalar(_recovery_detail(raw, now=now), limit=260),
    }
    return {key: value for key, value in result.items() if value not in (None, "")}


def _safe_cooldown_record(
    raw: Mapping[str, Any],
    configured_deployments: Mapping[str, Mapping[str, str]],
    *,
    remaining_seconds: float,
    now: float,
) -> dict[str, Any]:
    """Project one live deployment cooldown into the recovery log schema."""
    timestamp = raw.get("last_failure_at") or raw.get("updated_at") or raw.get("cooldown_until")
    projected = _safe_recovery_record(
        {
            **dict(raw),
            "status": "cooldown",
            "timestamp": timestamp,
            "cooldown_remaining_seconds": _whole_seconds(remaining_seconds),
        },
        configured_deployments,
        now=now,
    )
    failures = raw.get("failures")
    try:
        failure_count = int(failures or 0)
    except (TypeError, ValueError):
        failure_count = 0
    details = [value for value in (projected.get("detail"), f"failures={failure_count}" if failure_count > 0 else "") if value]
    if details:
        projected["detail"] = " · ".join(details)
    return projected


def _safe_route_identity(
    route_key: object,
    *,
    deployment_id: object = "",
    public_model: object = "",
    upstream_model: object = "",
    provider: object = "",
    order: object = None,
    surface: object = None,
    protocol_mode: object = None,
    configured_public_models: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    route_public_model = _public_model_from_route_key(route_key)
    deployment_text = _string_record_value(deployment_id)
    configured_public_model = (
        configured_public_models.get(deployment_text)
        if configured_public_models and deployment_text
        else ""
    )
    result = {
        "deployment_id": _safe_scalar(deployment_text),
        "public_model": _safe_scalar(
            configured_public_model or route_public_model or _string_record_value(public_model)
        ),
        "upstream_model": _safe_scalar(
            _upstream_model_name(_route_key_value(route_key, "upstream") or upstream_model)
        ),
        "provider": _safe_scalar(_route_key_value(route_key, "provider") or provider),
        "order": _safe_scalar(_route_key_value(route_key, "order") or order),
        # The wire this attempt actually left on -- read only from a field an
        # attempt wrote after adapting (``surface``), never from the route's
        # declared ``upstream_url_surface``.  The declaration is the backup
        # protocol, not the wire: a ``fallback`` route that answers natively on
        # /v1/responses still declares ``openai/chat``.  Treating the
        # declaration as the wire made the same route appear twice in one
        # request (once with a protocol, once without) and told the reader the
        # request had gone out as a chat call when it had not.
        "surface": _safe_scalar(surface),
        "protocol_mode": _safe_scalar(protocol_mode),
    }
    return {key: value for key, value in result.items() if value not in (None, "")}


def _safe_route_candidates(
    raw: Mapping[str, Any],
    *,
    configured_public_models: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for field in (
        "candidates",
        "after_constraints",
        "selected_candidates",
        "cooldown_deployments",
    ):
        values = raw.get(field)
        if not isinstance(values, list):
            continue
        for value in values:
            if not isinstance(value, Mapping):
                continue
            route_key = value.get("route_key")
            identity = _safe_route_identity(
                route_key,
                deployment_id=value.get("id") or value.get("deployment_id"),
                public_model=value.get("public_model") or value.get("model_group"),
                upstream_model=value.get("model") or value.get("upstream_model"),
                provider=value.get("provider"),
                order=value.get("order"),
                configured_public_models=configured_public_models,
            )
            identity_key = json.dumps(identity, ensure_ascii=False, sort_keys=True)
            if not identity or identity_key in seen:
                continue
            seen.add(identity_key)
            candidates.append(identity)
            if len(candidates) >= 24:
                return candidates
    return candidates


def _safe_route_trace_record(
    raw: Mapping[str, Any],
    configured_public_models: Mapping[str, str] | None = None,
    configured_route_models: object = None,
) -> dict[str, Any]:
    request = _mapping_value(raw.get("request"))
    deployment = _mapping_value(raw.get("deployment"))
    peer_entry = _mapping_value(raw.get("peer_entry"))
    exception = _mapping_value(raw.get("exception") or raw.get("error"))
    selected_route_key = (
        raw.get("route_key")
        or deployment.get("route_key")
        or request.get("route_key")
        or peer_entry.get("route_key")
    )
    selected_deployment_id = (
        raw.get("deployment_id")
        or deployment.get("id")
        or request.get("deployment_id")
        or peer_entry.get("id")
    )
    failed_route_key = (
        exception.get("failed_deployment_route_key")
        or exception.get("failed_route_key")
        or raw.get("failed_route_key")
    )
    failed_deployment_id = (
        exception.get("failed_deployment_id")
        or raw.get("failed_deployment_id")
    )
    route_key = selected_route_key or failed_route_key
    deployment_id = selected_deployment_id or failed_deployment_id
    route_public_model = _public_model_from_route_key(route_key)
    public_model = (
        route_public_model
        or _string_record_value(raw.get("public_model"))
        or _string_record_value(raw.get("model_group"))
        or _string_record_value(request.get("model_group"))
    )
    configured_public_model = (
        configured_public_models.get(deployment_id.strip())
        if configured_public_models
        and isinstance(deployment_id, str)
        and deployment_id.strip()
        else None
    )
    upstream_model = _upstream_model_name(
        _route_key_value(route_key, "upstream")
        or raw.get("upstream_model")
        or deployment.get("model")
        or request.get("upstream_model")
        or exception.get("upstream_model")
    )
    provider = (
        _route_key_value(route_key, "provider")
        or _string_record_value(raw.get("provider"))
        or _string_record_value(deployment.get("provider"))
        or _string_record_value(request.get("provider"))
        or _string_record_value(exception.get("provider"))
    )
    if configured_public_model is None and configured_route_models:
        configured_public_model = (
            _configured_route_public_model(
                configured_route_models,
                {
                    "provider": provider,
                    "upstream_model": upstream_model,
                    "api_key_name": _route_key_value(route_key, "key")
                    or _string_record_value(raw.get("api_key_name"))
                    or _string_record_value(deployment.get("api_key_name"))
                    or _string_record_value(request.get("api_key_name")),
                    "route_key": route_key,
                },
            )
            or None
        )
    if configured_public_model and (
        not route_public_model
        or _matches_upstream_model(
            route_public_model, _route_key_value(route_key, "upstream")
        )
    ):
        public_model = configured_public_model
    status = _string_record_value(raw.get("status") or raw.get("result"))
    reason = _trace_reason(raw, exception)
    if reason in _HEDGE_TRACE_STATUSES:
        status = _HEDGE_TRACE_STATUSES[reason]
    elif not status and (raw.get("exception") is not None or raw.get("error") is not None):
        status = "error"
    timestamp = next(
        (
            raw.get(key)
            for key in (
                "ts",
                "timestamp",
                "time",
                "created_at",
                "updated_at",
                "checked_at",
                "heartbeat_at",
                "started_at",
            )
            if raw.get(key) not in (None, "")
        ),
        None,
    )
    result: dict[str, Any] = {
        "timestamp": _safe_scalar(timestamp),
        "event": _safe_scalar(raw.get("event")),
        "public_model": _safe_scalar(public_model),
        "upstream_model": _safe_scalar(upstream_model),
        "provider": _safe_scalar(provider),
        "status": _safe_scalar(status),
        "detail": _safe_scalar(_trace_detail(raw), limit=260),
    }
    session = _mapping_value(raw.get("session"))
    request_id = raw.get("request_id") or request.get("request_id")
    session_id = raw.get("session_id") or session.get("id")
    deployment_order = raw.get("deployment_order")
    if deployment_order is None:
        deployment_order = deployment.get("order")
    if deployment_order is None:
        deployment_order = peer_entry.get("order")
    route_identity = (
        _safe_route_identity(
            selected_route_key,
            deployment_id=selected_deployment_id,
            public_model=public_model,
            upstream_model=upstream_model or peer_entry.get("model"),
            provider=provider or peer_entry.get("provider"),
            order=deployment_order,
            # Only the attempt's own ``surface`` (the wire it was dispatched
            # on) is evidence about the wire.  Falling back to the route's
            # declaration here is what made a fallback-mode route that served
            # Responses read as a chat call: ``upstream_url_surface`` names the
            # backup protocol, not what was sent.
            surface=deployment.get("surface")
            or peer_entry.get("surface"),
            protocol_mode=(
                deployment.get("upstream_protocol_mode")
                or peer_entry.get("upstream_protocol_mode")
                or request.get("upstream_protocol_mode")
            ),
            configured_public_models=configured_public_models,
        )
        if selected_route_key or selected_deployment_id or deployment or peer_entry
        else {}
    )
    failed_identity = (
        _safe_route_identity(
            failed_route_key,
            deployment_id=failed_deployment_id,
            public_model=public_model,
            upstream_model=exception.get("upstream_model"),
            provider=exception.get("provider"),
            order=exception.get("failed_deployment_order"),
            # The wire the failed attempt was actually on.  It is the one field
            # that separates "the route refused the Responses wire" from "the
            # route refused after we had already bridged to chat".
            surface=exception.get("failed_deployment_surface"),
            configured_public_models=configured_public_models,
        )
        if failed_route_key or failed_deployment_id
        else {}
    )
    safe_fields = {
        "request_id": _safe_scalar(request_id),
        "session_id": _safe_scalar(session_id),
        "deployment_id": _safe_scalar(deployment_id),
        "deployment_order": _safe_scalar(deployment_order),
        "target_order": _safe_scalar(raw.get("target_order")),
        "route": route_identity,
        "failed_route": failed_identity,
        "candidate_routes": _safe_route_candidates(
            raw,
            configured_public_models=configured_public_models,
        ),
    }
    result.update({key: value for key, value in safe_fields.items() if value not in (None, "", {}, [])})
    return {key: value for key, value in result.items() if value not in (None, "")}


# What LiteLLM's call type says about the wire the client used.  It is the
# entry point this proxy was invoked through, so it names the client's door
# outright.
_CALL_TYPE_CLIENT_SURFACES = {
    "messages": "messages",
    "amessages": "messages",
    "anthropic": "messages",
    "anthropic_messages": "messages",
    "responses": "responses",
    "aresponses": "responses",
    "response": "responses",
    "completion": "chat",
    "acompletion": "chat",
    "chat_completion": "chat",
    "achat_completion": "chat",
}


def _restate_client_surface_from_call_type(record: dict[str, Any]) -> None:
    """Correct one recorded client wire against the row's own call type.

    A runtime that inferred the client's wire from the body's shape reported
    Chat for every Anthropic ``messages`` body and for every Responses turn
    whose body an adapter had already rewritten, so rows written before
    2026-11-06 carry ``chat`` beside a call type that names another wire.  The
    call type is in the same row and names the entry point, so the column is
    restated from it instead of from that guess.  Only that contradiction is
    touched: a row whose surface and call type agree, or that carries no call
    type at all, is left exactly as recorded.
    """

    recorded = _string_record_value(record.get("client_surface")).casefold()
    if recorded != "chat":
        return
    named = _CALL_TYPE_CLIENT_SURFACES.get(
        _string_record_value(record.get("call_type")).casefold()
    )
    if named and named != "chat":
        record["client_surface"] = named


def _reported_wait_seconds(value: object) -> int | float | None:
    # Upstream queue hints can be fractional. A missing wait is distinct from zero.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 <= value < math.inf else None


def _safe_request_record(
    raw: Mapping[str, Any],
    configured_public_models: Mapping[str, str] | None = None,
    configured_route_models: object = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in (
        "ts",
        "timestamp",
        "time",
        "created_at",
        "updated_at",
        "checked_at",
        "heartbeat_at",
        "started_at",
        "request_id",
        "status",
        "model_group",
        "public_model",
        "provider",
        "api_key_name",
        "upstream_model",
        # The wire the client called in on and the wire the request left on.
        # Both are the proxy's own vocabulary (``responses`` / ``chat`` /
        # ``messages`` / ``image_generation``) and the pane names the protocol;
        # a row recorded before these fields existed simply carries none.
        "client_surface",
        "upstream_surface",
        # The mode the client asked for (``stream: true`` / ``false``).  The wire
        # pair says how the turn travelled; this says whether it was answered as
        # one live stream or one whole body, which is the shape a relay's
        # silent-connection ceiling can kill and the shape a client falls back to
        # after a stream fails.  A row written before the record carried it has
        # no key, and the pane leaves the cell empty rather than guessing.
        "stream",
        # Kept so the client's wire can be restated from it when a row was
        # written by a runtime that guessed that wire from the body's shape.
        "call_type",
        "duration_ms",
        "time_to_first_token_ms",
        "route_key",
        "routing_state",
        # The hop's identity.  Not a column: it is what keeps one turn's failed
        # attempt and the retry that replaced it two rows instead of one (see
        # ``_request_projection_key``).
        "deployment_id",
        "attempt_call_id",
        "attempt_outcome",
        "hedge_target",
        "internal_attempt",
        "dispatch_mode",
    ):
        if key in raw:
            result[key] = _safe_scalar(raw[key])
    hedge_parent = raw.get("hedge_parent")
    if isinstance(hedge_parent, Mapping):
        result["hedge_parent"] = {
            key: _safe_scalar(hedge_parent.get(key))
            for key in ("request_id", "deployment_id")
        }
    for key in ("has_image_input", "has_image_generation_tool"):
        if isinstance(raw.get(key), bool):
            result[key] = raw[key]
    queue = raw.get("queue_wait")
    if isinstance(queue, Mapping) and queue.get("reason") == "upstream-queued":
        result["queue_wait"] = {"reason": "upstream-queued"}
        if (delay := _reported_wait_seconds(queue.get("retry_after_seconds"))) is not None:
            result["queue_wait"]["retry_after_seconds"] = delay
    _restate_client_surface_from_call_type(result)
    route_public_model = _public_model_from_route_key(result.get("route_key"))
    if route_public_model:
        result["public_model"] = route_public_model
    route_upstream_model = _route_key_value(result.get("route_key"), "upstream")
    if route_upstream_model:
        result["upstream_model"] = _safe_scalar(route_upstream_model)
    route_provider = _route_key_value(result.get("route_key"), "provider")
    if route_provider:
        result["provider"] = _safe_scalar(route_provider)
    route_api_key_name = _route_key_value(result.get("route_key"), "key")
    if route_api_key_name:
        result["api_key_name"] = _safe_scalar(route_api_key_name)
    if (
        result.get("routing_state") in (None, "")
        and not _string_record_value(result.get("route_key"))
        and not _string_record_value(result.get("provider"))
        and _string_record_value(result.get("status")) in {"failure", "failed", "error", "stuck"}
    ):
        result["routing_state"] = "unselected"
    deployment_id = raw.get("deployment_id")
    configured_public_model = (
        configured_public_models.get(deployment_id.strip())
        if configured_public_models
        and isinstance(deployment_id, str)
        and deployment_id.strip()
        else None
    )
    if configured_public_model is None and configured_route_models:
        # A dynamic id (client-side credentials, rebuilt fallback kwargs) is
        # not in the configuration; the route identity still is.
        configured_public_model = (
            _configured_route_public_model(configured_route_models, result) or None
        )
    if configured_public_model and (
        not route_public_model
        or _matches_upstream_model(
            route_public_model,
            result.get("upstream_model"),
        )
    ):
        result["public_model"] = _safe_scalar(configured_public_model)
    usage = raw.get("usage")
    if isinstance(usage, Mapping):
        # Relays report either input/output or prompt/completion pairs.  Keep
        # both spellings under one canonical pair so the UI can always show
        # sent/received tokens.
        #
        # The cache counts are projected the same way, because the request
        # table's 缓存命中 column names how much of that input the upstream
        # served from a cached prefix.  One quantity has several spellings and
        # a relay zeroes the ones it does not mean, so a larger value is the
        # more complete report; a row written before these keys existed simply
        # has no cache count, which the column draws as an empty cell.
        projected_usage: dict[str, Any] = {}
        for raw_key, projected_key in (
            ("input_tokens", "input_tokens"),
            ("prompt_tokens", "input_tokens"),
            ("output_tokens", "output_tokens"),
            ("completion_tokens", "output_tokens"),
            ("total_tokens", "total_tokens"),
            ("cache_read_tokens", "cache_read_tokens"),
            ("cache_hit_tokens", "cache_read_tokens"),
            ("cached_tokens", "cache_read_tokens"),
            ("cache_write_tokens", "cache_write_tokens"),
        ):
            value = usage.get(raw_key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if projected_key in projected_usage and projected_usage[projected_key] >= value:
                    continue
                projected_usage[projected_key] = value
        result["usage"] = projected_usage
    error = raw.get("error")
    if isinstance(error, Mapping):
        projected_error = {
            key: value
            for key in (
                "status_code",
                "code",
                "type",
                "reason",
                "failed_deployment_id",
                "failed_route_key",
                "failed_deployment_order",
            )
            if (value := _safe_scalar(error.get(key), limit=260)) not in (None, "")
        }
        if error.get("local") is True:
            projected_error["local"] = True
        if (delay := _reported_wait_seconds(error.get("retry_after_seconds"))) is not None:
            projected_error["retry_after_seconds"] = delay
        result["error"] = projected_error or {"reason": "request-failed"}
    elif error not in (None, ""):
        result["error"] = {"reason": "request-failed"}
    aborted = raw.get("aborted")
    if isinstance(aborted, Mapping):
        # Keep the runtime's own reason for a closed attempt (client
        # disconnect, service restart) instead of showing a bare status.
        projected_aborted = {
            key: value
            for key in ("reason", "settled_at")
            if (value := _safe_scalar(aborted.get(key), limit=160)) not in (None, "")
        }
        if projected_aborted:
            result["aborted"] = projected_aborted
    late_callback = raw.get("late_callback")
    if isinstance(late_callback, Mapping):
        projected_late_callback = {
            key: value
            for key in ("status", "ts", "attempt_call_id")
            if (value := _safe_scalar(late_callback.get(key), limit=180)) not in (None, "")
        }
        if projected_late_callback:
            result["late_callback"] = projected_late_callback
    return result


_REQUEST_PENDING_STATUSES = frozenset({"pending", "sending"})
# A request attempt that stops progressing without a terminal callback (client
# disconnect, failover teardown, worker exit) must not stay "sending" forever.
# The runtime closes those rows itself; this window is the viewer's fallback for
# rows written by an earlier runtime or by a process that died mid-flight.
_REQUEST_PROGRESS_STATUSES = _REQUEST_PENDING_STATUSES | {"stream"}
REQUEST_STALE_SECONDS_KEY = "YOUNG_ROUTER_LOG_REQUEST_STALE_SECONDS"
DEFAULT_REQUEST_STALE_SECONDS = 900.0
MAX_REQUEST_STALE_SECONDS = 86400.0


def _request_stale_seconds_value(value: object) -> float:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_REQUEST_STALE_SECONDS
    if not math.isfinite(parsed) or parsed <= 0:
        return 0.0
    return min(parsed, MAX_REQUEST_STALE_SECONDS)


def _close_stale_request_record(
    record: dict[str, Any],
    *,
    stale_seconds: float,
    now: float,
) -> dict[str, Any]:
    """Project an unfinished row that stopped progressing as interrupted."""

    if stale_seconds <= 0:
        return record
    if _request_record_status(record) not in _REQUEST_PROGRESS_STATUSES:
        return record
    observed = _timestamp_number(
        record.get("ts")
        or record.get("timestamp")
        or record.get("started_at")
        or record.get("updated_at")
    )
    if observed is None or now - observed < stale_seconds:
        return record
    settled = dict(record)
    settled["status"] = "aborted"
    settled["aborted"] = {"reason": "stale"}
    return settled


def _request_projection_key(record: Mapping[str, Any]) -> str:
    """The attempt a row belongs to: one turn, one route.

    A turn keeps one request id across every hop it takes, and each hop is a
    different answer about a different route.  Collapsing by request id alone
    kept only the last hop of a failover: the failed attempt vanished under the
    retry's ``pending`` row, so the request log reported 成功 or, for the retry
    that also failed, an 已中断 row for a turn whose recorded failure named the
    upstream.  The deployment is the hop's identity, so progress rows of one
    attempt still replace each other while a fallback keeps its own row.
    """

    request_id = _string_record_value(record.get("request_id"))
    if not request_id:
        return ""
    deployment_id = _string_record_value(record.get("deployment_id"))
    return f"{request_id}\x1f{deployment_id}" if deployment_id else request_id


def _request_record_status(record: Mapping[str, Any]) -> str:
    return _string_record_value(record.get("status")).casefold()


def _collapse_request_records(records: list[object]) -> list[object]:
    """Keep one row per attempt while its progress reaches a terminal state.

    One client turn takes one or more routes, and each route is its own answer
    about its own deployment; the request log states them separately so a
    failover keeps both its refusal and the route that served the turn.
    """
    projected: dict[str, tuple[int, dict[str, Any]]] = {}
    standalone: list[tuple[int, dict[str, Any]]] = []
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            continue
        value = dict(record)
        request_id = _request_projection_key(value)
        if not request_id:
            standalone.append((index, value))
            continue
        existing = projected.get(request_id)
        incoming_status = _request_record_status(value)
        # A new pending row starts a retry. A late callback alone cannot
        # reopen a closed attempt or change its failure into a success.
        if existing is not None and incoming_status not in _REQUEST_PENDING_STATUSES:
            previous = existing[1]
            previous_status = _request_record_status(previous)
            if incoming_status == "stream" and previous_status not in _REQUEST_PROGRESS_STATUSES:
                continue
            if previous_status in {"failure", "failed", "error", "stuck", "aborted"} and incoming_status in {"success", "succeeded"}:
                previous["late_callback"] = {
                    key: value[key] for key in ("status", "ts", "attempt_call_id")
                    if value.get(key) not in (None, "")
                }
                continue
            # A stream/terminal callback can arrive with rebuilt kwargs. Keep
            # the dispatch recorded at the start of this attempt.
            for key in ("internal_attempt", "dispatch_mode", "hedge_parent", "attempt_call_id"):
                if key in previous:
                    value.setdefault(key, previous[key])
            previous_outcome = previous.get("attempt_outcome")
            if incoming_status in {"success", "succeeded"}:
                if previous_outcome == "fallback_in_flight":
                    value["attempt_outcome"] = "fallback_winner"
                elif previous_outcome == "hedge_in_flight":
                    value["attempt_outcome"] = "hedge_winner"
            elif incoming_status == "stream" and previous_outcome:
                value.setdefault("attempt_outcome", previous_outcome)
        projected[request_id] = (existing[0] if existing else index, value)
    result = list(projected.values()) + standalone
    return [record for _index, record in sorted(result, key=lambda x: x[0])]


def _mark_parallel_request_attempts(records: list[object]) -> None:
    by_key: dict[str, dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        # Older abort records copied the live flags from the pending row.
        # The viewer can also have closed an abandoned row as stale just now.
        if _request_record_status(record) not in _REQUEST_PROGRESS_STATUSES:
            record.pop("queue_wait", None)
            if record.get("attempt_outcome") in ("hedge_in_flight", "fallback_in_flight"):
                record.pop("attempt_outcome")
        if key := _request_projection_key(record):
            by_key[key] = record

    # The original route remains identifiable after completion. Only a pair
    # with two live attempts can still be running in parallel.
    for record in records:
        if not isinstance(record, dict):
            continue
        parent = record.get("hedge_parent")
        if not isinstance(parent, dict):
            continue
        primary = by_key.get(_request_projection_key(parent))
        if primary is None or primary is record:
            continue
        primary["hedge_target"] = True
        if (
            _request_record_status(primary) in _REQUEST_PROGRESS_STATUSES
            and _request_record_status(record) in _REQUEST_PROGRESS_STATUSES
        ):
            primary["parallel_attempt_active"] = True
            record["parallel_attempt_active"] = True


# The words each mode is stated as, keyed by value of the record's own
# ``stream`` flag: the requests tab draws them as its 模式 cell (流式 / 非流式),
# and a route trace writes the same fact into its detail parts
# (``stream=true``).  A request row carries the client's boolean and nothing
# else, so a filter typed from the column matched no row at all -- 2026-11-12,
# the column had just been added.
#
# This cannot be a searched-for substring of some derived text: 非流式 contains
# 流式 and Non-streaming contains Streaming, so a substring would either answer
# "nothing" or answer both rows.  The word is therefore compared whole against
# the mode the row itself recorded, and only the row's own mode matches.
_REQUEST_MODE_WORDS: dict[bool, frozenset[str]] = {
    True: frozenset({"流式", "streaming"}),
    False: frozenset({"非流式", "non-streaming"}),
}


def _mode_named_by_filter(needle: str) -> bool | None:
    """The mode a filter word names, or ``None`` when it names none."""

    for stream, words in _REQUEST_MODE_WORDS.items():
        if needle in words:
            return stream
    return None


def _record_matches_filter(record: object, needle: str, *, tab: str) -> bool:
    """Whether one row answers the tab's filter text.

    The filter reads the row's own fields; it also reads the mode, whose words
    travel only in the pane -- as this tab's 模式 cell, or as a route trace's
    own ``stream=true`` detail part.
    """

    if needle in json.dumps(record, ensure_ascii=False, sort_keys=True).casefold():
        return True
    if not isinstance(record, Mapping):
        return False
    mode = _mode_named_by_filter(needle)
    if mode is None:
        return False
    if tab == "requests":
        stream = record.get("stream")
        return isinstance(stream, bool) and stream is mode
    if tab == "route-trace":
        detail = record.get("detail")
        return isinstance(detail, str) and f"stream={'true' if mode else 'false'}" in detail
    return False


def _is_service_noise(line: str) -> bool:
    message = SERVICE_TIMESTAMP_PREFIX.sub("", line).strip()
    if not message:
        return True
    lowered = message.casefold()
    if (
        "github.com/berriai/litellm/issues/new" in lowered
        or lowered.startswith("thank you for using litellm")
        or lowered.startswith("give feedback / get help")
        or lowered.startswith(SERVICE_BANNER_HEADLINE)
    ):
        return True
    if message.startswith("#") and message.endswith("#"):
        return True
    if re.fullmatch(r"[#_|/\\=+* .:-]+", message):
        return True
    # The startup banner draws itself in block characters before it lists the
    # configured models.
    if SERVICE_ART.search(message):
        return True
    # LiteLLM prints configured model identifiers as bare banner lines, with a
    # provider prefix or as the configured name alone. Real service events
    # carry a severity, PID, timestamp, or explanatory text.
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+", message):
        return True
    if SERVICE_BARE_MODEL.fullmatch(message):
        return True
    return False


def _epoch_seconds(value: object) -> float | None:
    """One comparable instant from a seconds or milliseconds epoch.

    The online-usage reader resolves a station's own timestamps to Unix
    seconds; a range that arrives in milliseconds (JavaScript's
    ``Date.getTime()``) has to be brought to the same scale before it is
    compared, or every row falls outside it.
    """

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number / 1000 if abs(number) >= 100_000_000_000 else number


def _timestamp_number(value: object) -> float | None:
    """Return a comparable timestamp without making log parsing strict."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if not math.isfinite(number):
            return None
        return number / 1000 if abs(number) >= 100_000_000_000 else number
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    # A station can return a date without a time. It still contains hyphens,
    # but it names a calendar instant rather than a Unix-second count.
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        number = float(text)
        if not math.isfinite(number):
            return None
        return number / 1000 if abs(number) >= 100_000_000_000 else number
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        # Relay calendars are local to this app's user. Interpreting a bare
        # midnight as UTC would move the start of the day by eight hours here.
        parsed = parsed.astimezone()
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def active_recovery_states(value: object, *, now: float | None = None) -> list[Mapping[str, Any]]:
    """Return route-recovery entries that still have a live heartbeat."""
    if not isinstance(value, Mapping):
        return []
    current = time.time() if now is None else now
    active: list[Mapping[str, Any]] = []
    for state in value.values():
        if not isinstance(state, Mapping):
            continue
        heartbeat = next(
            (
                parsed
                for key in (
                    "heartbeat_at",
                    "updated_at",
                    "timestamp",
                    "time",
                    "ts",
                    "created_at",
                    "checked_at",
                    "started_at",
                )
                if (parsed := _timestamp_number(state.get(key))) is not None
            ),
            None,
        )
        if heartbeat is None or current - heartbeat > RECOVERY_HEARTBEAT_TTL_SECONDS:
            continue
        active.append(state)
    return active


def active_cooldown_states(
    value: object,
    *,
    now: float | None = None,
) -> list[tuple[str, Mapping[str, Any]]]:
    """Return deployment cooldown entries whose expiry is still in the future."""
    if not isinstance(value, Mapping):
        return []
    current = time.time() if now is None else now
    active: list[tuple[str, Mapping[str, Any]]] = []
    for key, state in value.items():
        if not isinstance(state, Mapping):
            continue
        try:
            cooldown_until = float(state.get("cooldown_until") or 0)
        except (TypeError, ValueError):
            continue
        if cooldown_until > current:
            active.append((str(key), state))
    return active


def _leading_timestamp(line: str) -> str:
    match = LEADING_TIMESTAMP.match(line.strip())
    if not match:
        return ""
    candidate = match.group("bracket") or match.group("iso") or ""
    return candidate if _timestamp_number(candidate) is not None else ""


def _record_timestamp(record: object) -> float | None:
    if isinstance(record, Mapping):
        for key in (
            "ts",
            "timestamp",
            "time",
            "created_at",
            "updated_at",
            "checked_at",
            "heartbeat_at",
            "started_at",
        ):
            value = _timestamp_number(record.get(key))
            if value is not None:
                return value
        return None
    if isinstance(record, str):
        return _timestamp_number(_leading_timestamp(record))
    return None


def _sort_records_by_time(records: list[object]) -> list[object]:
    """Keep every view chronological while preserving source order for ties."""
    decorated = [(_record_timestamp(record), index, record) for index, record in enumerate(records)]
    decorated.sort(
        key=lambda item: (
            item[0] is None,
            item[0] if item[0] is not None else 0.0,
            item[1],
        )
    )
    return [record for _timestamp, _index, record in decorated]


def _service_continuation(line: str) -> str:
    """Remove a repeated timestamp from a traceback continuation line."""
    match = LEADING_TIMESTAMP.match(line.strip())
    if not match:
        return line.strip()
    start = match.end()
    return line[start:].strip()


def _looks_like_traceback_continuation(line: str) -> bool:
    payload = _service_continuation(line)
    return bool(
        re.match(
            r"^(?:File \"|self\.|raise\b|return\b|if\b|elif\b|else\b|for\b|while\b|try\b|except\b|finally\b|[\^~]+$)",
            payload.strip(),
            re.IGNORECASE,
        )
    )


def _service_payload_without_level(line: str) -> str:
    payload = SERVICE_TIMESTAMP_PREFIX.sub("", line).strip()
    return re.sub(
        r"^(?:\[[A-Z]+\]|(?:DEBUG|INFO|WARNING|ERROR|CRITICAL):)\s*",
        "",
        payload,
        flags=re.IGNORECASE,
    ).strip()


def _service_event_identity(line: str) -> str:
    """The parts of a console line that make it the event the reader sees.

    One worker's copy of a line differs from another's only by its PID, by the
    client address uvicorn logs beside it, and by the clock LiteLLM prints at
    the head of its own records.  Two lines that share an identity are copies
    of one event, not two events.
    """

    payload = SERVICE_TIMESTAMP_PREFIX.sub("", line).strip()
    return SERVICE_EVENT_VOLATILE.sub("#", payload)


def _service_repeat_row(line: str, count: int) -> str:
    """One row for a repeated event, bounded like any other service row."""

    if count <= 1:
        return line
    suffix = f" (×{count})"
    return f"{line[: MAX_TEXT_LOG_CHARS - len(suffix)]}{suffix}"


def _collapse_service_repeats(lines: list[str]) -> list[str]:
    """Fold one burst of identical service lines into one row.

    A sixteen-worker proxy reports its uvicorn lifecycle once per worker, so a
    single start wrote sixteen copies of every line, and a client that probes
    the endpoint repeats one access line many times a minute. Each burst is
    one event, and the count is what shows whether every worker arrived, so
    the row states it instead of the copies.  Workers write concurrently, so
    their copies interleave with each other's: a burst is every line with the
    same identity inside the window, wherever it sits, and the row stays at
    the burst's first line.
    """

    collapsed: list[str] = []
    bursts: dict[str, int] = {}
    counts: list[int] = []
    stamps: list[float | None] = []

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        identity = _service_event_identity(line)
        moment = _record_timestamp(line)
        index = bursts.get(identity)
        if index is not None:
            last = stamps[index]
            if moment is None or last is None or abs(moment - last) <= SERVICE_REPEAT_WINDOW_SECONDS:
                counts[index] += 1
                if moment is not None:
                    stamps[index] = moment
                continue
        bursts[identity] = len(collapsed)
        collapsed.append(line)
        counts.append(1)
        stamps.append(moment)
    return [
        _service_repeat_row(line, count)
        for line, count in zip(collapsed, counts)
    ]


def _split_merged_service_lines(lines: list[str]) -> list[str]:
    """Restore records that two proxy workers wrote into one line.

    The workers share one log file and a partial write lets their output
    interleave, so one console line can carry the head of the next record
    glued to its tail.  Both records keep their own timestamp marker; split
    there so each is projected (or dropped) as the line it was.
    """

    expanded: list[str] = []
    for raw in lines:
        # A route-trace record is one JSON document whose preview may quote a
        # timestamp of its own; it is dropped whole, never split.
        if "litellm_route_trace" in raw:
            expanded.append(raw)
            continue
        stripped = raw.strip()
        match = SERVICE_TIMESTAMP_PREFIX.match(stripped)
        if match is None:
            expanded.append(raw)
            continue
        payload = stripped[match.end() :]
        if SERVICE_EMBEDDED_TIMESTAMP.search(payload) is None:
            expanded.append(raw)
            continue
        prefix = stripped[: match.end()].strip()
        parts = SERVICE_EMBEDDED_TIMESTAMP.split(payload)
        markers = SERVICE_EMBEDDED_TIMESTAMP.findall(payload)
        for index, part in enumerate(parts):
            part = part.strip()
            if not part:
                continue
            # A split on the marker drops it, so each later part is headed by
            # the marker that introduced it; using the first record's stamp for
            # all of them dated every glued tail at the first event's time.
            head = prefix if index == 0 else markers[index - 1]
            expanded.append(f"{head} {part}")
    return expanded


def _group_service_lines(lines: list[str]) -> list[str]:
    """Collapse one logical service event (including traceback lines) to one row."""
    grouped: list[str] = []
    current: list[str] = []
    current_timestamp = ""
    in_traceback = False

    def flush() -> None:
        nonlocal current, current_timestamp, in_traceback
        if current:
            grouped.append(" | ".join(part for part in current if part))
        current = []
        current_timestamp = ""
        in_traceback = False

    for raw in _split_merged_service_lines(lines):
        plain = ANSI_CONTROL_SEQUENCE.sub("", raw).strip()
        # These two cheap checks have to stay ahead of ``REDACT_TEXT``, which
        # runs several regexes over every line: the blanks, the startup
        # banner, and the route-trace records are most of a service log, and
        # the trace records alone are the bulk of its bytes.
        if not plain or "litellm_route_trace" in plain or _is_service_noise(plain):
            continue
        line = REDACT_TEXT(plain)
        timestamp = _leading_timestamp(line)
        same_timestamp = bool(
            current
            and timestamp
            and current_timestamp
            and timestamp == current_timestamp
        )
        payload = _service_continuation(line) if same_timestamp else line
        payload_without_prefix = _service_payload_without_level(payload)
        continuation = bool(current) and in_traceback and (
            not timestamp
            or same_timestamp
            or _looks_like_traceback_continuation(payload_without_prefix)
        )
        if continuation:
            current.append(payload)
            if in_traceback and TRACEBACK_TERMINAL.match(payload_without_prefix):
                in_traceback = False
            continue
        flush()
        current = [line]
        current_timestamp = timestamp
        in_traceback = bool(TRACEBACK_START.search(payload_without_prefix))
    flush()
    return grouped


# Outcomes that say "the station was not read", as opposed to "the station
# answered".  Only the latter may replace the rows on screen.
_TRANSIENT_USAGE_REASONS = frozenset(
    {
        "Online usage logs are unavailable.",
        "unsupported",
        "unavailable",
    }
)


def _unpack_reader_answer(answered: object) -> tuple[list[Any], str, int, int]:
    """Split a reader's answer into rows, a reason, and the station's total.

    A reader may answer with rows alone, with rows and the reason it has none,
    or with those plus the station's own row count.  A plain string is still
    accepted as a row, so a reader that only states one sentence produces
    something.
    """

    if isinstance(answered, tuple):
        values = answered[0] if answered else []
        reason = answered[1] if len(answered) > 1 else ""
        total = answered[2] if len(answered) > 2 and isinstance(answered[2], int) else 0
        applied = answered[3] if len(answered) > 3 and isinstance(answered[3], int) else 0
        rows = list(values) if isinstance(values, (list, tuple)) else [values]
        return rows, str(reason or ""), max(0, total), max(0, applied)
    if isinstance(answered, (list, tuple)):
        return list(answered), "", 0, 0
    if answered is None:
        return [], "", 0, 0
    return [answered], "", 0, 0


def _call_reader_refresh(
    refresh: object,
    source_id: str | None,
    *,
    page: int,
    rows_per_page: int,
) -> object:
    """Ask a usage reader for one page, tolerating a reader without paging.

    A reader that predates paging answers rows only, so the page request is
    retried in its own terms rather than failing: the pane then shows the rows
    that reader can produce and states its own page count.
    """

    try:
        return refresh(source_id, page=page, rows_per_page=rows_per_page)  # type: ignore[operator]
    except TypeError:
        return refresh(source_id)  # type: ignore[operator]


@contextlib.contextmanager
def _no_io_gate():
    """The gate a domain built on its own has: the lane is not its to lend."""

    yield


class LogsDomain:
    name = DOMAIN_NAME

    def __init__(
        self,
        runtime_root: Path | str | None = None,
        *,
        config_path: Path | str | None = None,
        online_usage_reader: object | None = None,
        relay_accounts: object | None = None,
        runtime_settings_path: Path | str | None = None,
        maximum_lines: int = DEFAULT_LINES,
        maximum_read_bytes: int = MAX_READ_BYTES,
    ) -> None:
        self.root = _runtime_root(runtime_root)
        # The store lends this domain's write lane out for the one call that
        # talks to a station (see ``CoreStore._release_lane_for_io``).  A
        # domain built on its own has no lane to lend.
        self._io_gate = _no_io_gate
        self.config_path = Path(config_path).expanduser() if config_path else self.root / "config.yaml"
        self._online_usage_reader = online_usage_reader
        # The relay-account store owns the durable login material, so a refresh
        # token the station rotates during a usage read is kept there.  It is
        # optional: a domain built without it still reads usage.
        self._relay_accounts = relay_accounts
        if runtime_settings_path is None:
            from ._shared import _default_runtime_settings_path

            self.runtime_settings_path = _default_runtime_settings_path()
        else:
            self.runtime_settings_path = Path(runtime_settings_path).expanduser()
        self._runtime_settings_signature: tuple[int, int] | None = None
        self._runtime_line_limit = max(1, min(int(maximum_lines), MAX_LINES))
        self._request_stale_seconds = DEFAULT_REQUEST_STALE_SECONDS
        # The Core writes the menu-action log itself, so it does not inherit
        # the configured runtime settings through the proxy environment.
        # Cache the values here and pass them to the rotation writer.
        self._runtime_log_max_bytes: int | None = None
        self._runtime_log_backup_segments: int | None = None
        self._online_usage_records: list[dict[str, Any]] = []
        # The relay the held page came from: a page is only kept across a failed
        # read of that same relay, never shown under another one.
        self._online_usage_records_source = ""
        # Inclusive relay timestamps in the user's selected range.
        self._online_usage_since: float | None = None
        self._online_usage_until: float | None = None
        self._online_usage_refreshed = False
        self._online_usage_revision = 0
        # The dropdown's selection, and the list it selects from. Both are
        # owned here rather than by the pane so a window that reconnects to a
        # replaced Core still names the relay its rows came from.
        # Why the last read answered no rows, so the pane can say it instead of
        # letting an empty table speak for a relay that never reported usage.
        self._online_usage_reason = ""
        # Which page of the relay's ledger this view shows, and how many rows a
        # page holds.  The station owns the history (a busy account reports tens
        # of thousands of rows) so the view carries one page at a time: reading
        # the whole history before drawing anything took 28 s on a real account
        # and left the tab spinning, and the station is the only side that can
        # say where a page begins.
        self._online_usage_page = 1
        # The size the reader chose, and the size each relay actually applies —
        # a feed that caps its own page answered 100 rows for a request of 300.
        # They are kept per relay because one station's cap is not another's: a
        # single shared value let a 100-row feed drag every other relay down to
        # 100 rows a page.
        self._online_usage_page_rows = ONLINE_USAGE_PAGE_ROWS
        self._online_usage_applied_rows: dict[str, int] = {}
        self._online_usage_total = 0
        self._online_usage_sources: list[dict[str, str]] = []
        # The cursors of both documents the choices are read from.  ``-1`` is
        # "nothing read yet", so the first view still pays for the walk.
        self._online_usage_sources_revision: object = -1
        self._online_usage_source_id = ""
        # Only the latest requested source may replace the view. A slower
        # answer for an earlier source ends that request, never this one.
        self._online_usage_generation = 0
        runtime = self.root / ".litellm-runtime"
        self._recovery_path = Path(
            os.environ.get("YOUNG_ROUTER_ROUTE_RECOVERY_STATE_FILE", runtime / "route-recovery-state.json")
        ).expanduser()
        self._cooldowns_path = Path(
            os.environ.get("YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FILE", runtime / "deployment-cooldowns.json")
        ).expanduser()
        self.maximum_lines = max(1, min(int(maximum_lines), MAX_LINES))
        self.maximum_read_bytes = max(4096, min(int(maximum_read_bytes), MAX_READ_BYTES))
        self.revision = 0
        self._paused: set[str] = set()
        self._cleared: set[str] = set()
        self._clear_cursors: dict[str, tuple[object, ...]] = {}
        self._filters: dict[str, str] = {}
        self._limits: dict[str, int] = {}
        self._source_signatures: dict[str, tuple[object, ...]] = {}
        self._view_revisions: dict[str, int] = {tab: 0 for tab in LOG_TABS}
        self._tabs: dict[str, dict[str, Any]] = {
            tab: self._empty_tab(tab) for tab in LOG_TABS
        }
        # The request log is appended many times per turn while its tab polls
        # once a second.  Reparse and reproject only what an append added, and
        # keep the already projected window for the lines before it.
        self._request_tail_lock = threading.Lock()
        self._request_tail: dict[str, Any] = {}
        # How many rows an "older" request asked the 请求 tab to hold.  It
        # starts at one page and grows by a page per load; clearing the tab,
        # setting a new limit, or reopening the pane after a pause puts it back
        # to one page.
        self._page_rows: dict[str, int] = {}
        self._last_view_at: dict[str, float] = {}
        # 路由跟踪 reads the service log, which is appended to many times a
        # second while the tab polls every five seconds.  Keep the rows the
        # last poll projected and read only the bytes appended since, so a poll
        # is the size of what arrived instead of the size of the log.
        self._trace_tail_lock = threading.Lock()
        self._trace_tail: dict[str, Any] = {}

    def _public_station_record(self, record: dict[str, Any] | None) -> dict[str, Any] | None:
        """One station row, sanitized as ``log_view`` publishes a view.

        The built-in tabs build every row they store from their own fields,
        and every string in it has already been through ``REDACT_TEXT`` (the
        request/route-trace/recovery projectors run each value through
        ``_safe_scalar``, the text tabs redact each line), so those rows are
        already what a window may see.  A relay's usage row is the one record
        this domain copies from a remote answer: its key names and values are
        the station's, so it takes the full envelope rule here, once per read,
        instead of leaving that walk to every poll.
        """

        if record is None:
            return None
        sanitized = safe_public(record)
        return sanitized if isinstance(sanitized, dict) else None

    def _project_request_line(
        self,
        line: str,
        configured_public_models: Mapping[str, str],
        configured_route_models: object,
    ) -> dict[str, Any] | None:
        if not line.strip():
            return None
        try:
            parsed = json.loads(line)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(parsed, Mapping):
            return None
        return _safe_request_record(
            parsed,
            configured_public_models,
            configured_route_models,
        )

    def _project_request_rows(
        self,
        rows: "list[tuple[int, str]] | list[str]",
        configured_public_models: Mapping[str, str],
        configured_route_models: object,
    ) -> list[tuple[int, dict[str, Any]]]:
        """Project (seq, line) rows, keeping each record's own sequence.

        The sequence is what "older" and "newer" are named by, so the tail
        keeps it beside the record: a record the projection drops (an
        unreadable line) would otherwise leave the window's edge pointing at a
        row it no longer holds, and the next page would be read from the wrong
        place.
        """

        projected: list[tuple[int, dict[str, Any]]] = []
        for index, row in enumerate(rows):
            line, seq = (row[1], row[0]) if isinstance(row, tuple) else (row, index)
            record = self._project_request_line(line, configured_public_models, configured_route_models)
            if record is not None:
                projected.append((seq, record))
        return projected

    def _requests_records(
        self,
        path: Path,
        configured_public_models: Mapping[str, str],
        configured_route_models: object,
    ) -> list[dict[str, Any]]:
        """Project the newest request records, reusing the parsed tail.

        The proxy appends these rows to one log the store owns, so "what is
        new" is a sequence number rather than a file offset: the tab reads the
        rows after the one it last projected, keeps the projection it already
        built for the rows before them, and drops what falls out of the pane's
        window.  A row the tab cannot read is skipped, not a failure.

        The window is a page, not the whole configured limit: the pane opens on
        the newest ``REQUEST_PAGE_ROWS`` rows and asks for older ones as the
        reader scrolls.  A page of 300 rows is about 600 source lines and 17 KB
        gzipped, where the 10 000-line window was 3.2 MB / 257 KB on every poll
        that saw one new request (gateway, 2026-11-16).  "Load older" moves the
        *start* of the window back, so the rows already projected are kept and
        only the page that was asked for is read and projected.
        """

        line_limit = self._line_limit("requests")
        page_rows = self._page_rows_for("requests")
        # Requests arrive as two-plus rows per attempt (the start and its
        # terminal state), so a window of rows needs about twice the lines.
        window = max(page_rows * 2, 400)
        signature = _configuration_signature(self.config_path)
        latest = runtime_store.latest_record_seq(path)
        cleared = self._clear_cursors.get("requests") if "requests" in self._cleared else None
        cleared_seq = int(cleared[1]) if isinstance(cleared, tuple) and cleared[:1] == ("records",) and isinstance(cleared[1], int) else 0

        with self._request_tail_lock:
            cache = self._request_tail
            cached_seq = cache.get("seq")
            cached_page_rows = cache.get("page_rows")
            cached_oldest = cache.get("oldest_seq")
            usable = (
                cache.get("signature") == signature
                # A window built for a larger page holds rows this one no
                # longer shows, and one built for a smaller page never read the
                # rows a larger page would; only growth is incremental.
                and isinstance(cached_page_rows, int)
                and cached_page_rows <= page_rows
                and isinstance(cached_oldest, int)
                and cache.get("cleared") == cleared_seq
                and isinstance(cached_seq, int)
                and cleared_seq <= cached_seq <= latest
            )
            if usable:
                entries = list(cache.get("entries") or [])
                oldest_seq = cached_oldest
                if page_rows > cached_page_rows and (not cleared_seq or oldest_seq > cleared_seq):
                    # "Load older": only the page the reader asked for is read,
                    # and it is projected once and prepended.
                    older = runtime_store.record_rows_before(
                        path,
                        oldest_seq,
                        limit=max(window - len(entries), 1),
                    )
                    if older:
                        entries[:0] = self._project_request_rows(
                            older, configured_public_models, configured_route_models
                        )
                if latest > cached_seq:
                    entries.extend(
                        self._project_request_rows(
                            runtime_store.record_rows_after(
                                path, cached_seq, limit=max(latest - cached_seq, window)
                            ),
                            configured_public_models,
                            configured_route_models,
                        )
                    )
                entries = entries[-window:]
                # The window's own edge, after the trim: a row pushed out of the
                # window must not stay the place "older" is read from.
                oldest_seq = entries[0][0] if entries else (cleared_seq or 0)
                self._request_tail = {
                    "seq": latest,
                    "signature": signature,
                    "page_rows": page_rows,
                    "cleared": cleared_seq,
                    "oldest_seq": oldest_seq,
                    "entries": entries,
                }
                return [record for _seq, record in entries]
        # No usable projection: build the newest page from the store.  Line
        # limit is still the ceiling a reader may load up to, so a page never
        # asks for more than the tab is configured to show.
        page_rows = min(page_rows, line_limit)
        window = max(page_rows * 2, 400)
        rows = (
            runtime_store.record_rows_after(path, cleared_seq, limit=window)
            if cleared_seq
            else runtime_store.read_record_rows(path, limit=window)
        )
        entries = self._project_request_rows(rows, configured_public_models, configured_route_models)[-window:]
        oldest_seq = entries[0][0] if entries else (cleared_seq or 0)
        with self._request_tail_lock:
            self._request_tail = {
                "seq": latest,
                "signature": signature,
                "page_rows": page_rows,
                "cleared": cleared_seq,
                "oldest_seq": oldest_seq,
                "entries": entries,
            }
        return [record for _seq, record in entries]

    def _page_rows_for(self, tab: str) -> int:
        """How many rows this tab shows: one page until the reader asks for more."""

        limit = self._line_limit(tab)
        return max(1, min(limit, self._page_rows.get(tab, REQUEST_PAGE_ROWS)))

    def _has_older_requests(self, path: Path) -> bool:
        """Whether the store holds a request older than the loaded window."""

        cleared = self._clear_cursors.get("requests") if "requests" in self._cleared else None
        cleared_seq = int(cleared[1]) if isinstance(cleared, tuple) and cleared[:1] == ("records",) and isinstance(cleared[1], int) else 0
        with self._request_tail_lock:
            oldest = self._request_tail.get("oldest_seq")
        if not isinstance(oldest, int) or oldest <= cleared_seq:
            return False
        return runtime_store.has_records_before(path, oldest)

    def _empty_tab(self, tab: str) -> dict[str, Any]:
        value: dict[str, Any] = {
            "tab": tab,
            "available": False,
            "paused": tab in self._paused,
            "line_count": 0,
            "records": [],
            "filter": self._filters.get(tab, ""),
            "limit": self._line_limit(tab),
        }
        if tab == "online-usage":
            value["sources"] = self._online_usage_source_list()
        # A fresh domain starts with an empty view, and the source choices
        # belong to that first answer too; otherwise the pane would only show
        # a relay after someone left and re-entered the tab.
        return value

    def _online_usage_reader_instance(self) -> object:
        reader = self._online_usage_reader
        if reader is None:
            from ..operations import OnlineUsageReader

            reader = OnlineUsageReader(self.config_path, self._relay_accounts)
        return reader

    def _relay_accounts_document_path(self) -> Path:
        """Where the relay panes keep the stations and logins beside this config."""

        try:
            from ...webdav.core import relay_accounts_path

            return relay_accounts_path(self.config_path)
        except Exception:
            return self.config_path.parent / "relay-accounts.json"

    def _online_usage_source_cursor(self) -> tuple[tuple[object, ...], ...]:
        """The documents the dropdown's choices are derived from.

        The choices come from the configuration *and* from the relay panes' own
        account document: a station, its type and its logins live there, and on a
        host that receives them by WebDAV pull the configuration itself never
        changes at all.  Caching against the configuration alone left the
        dropdown listing the relays the Core started with, so a relay whose
        station record arrived later stayed missing — the tab showed the other
        relays and never this one.
        """

        return (
            self._file_cursor(self.config_path),
            self._file_cursor(self._relay_accounts_document_path()),
        )

    def _online_usage_source_list(self) -> list[dict[str, str]]:
        """The dropdown's choices, re-read once their source documents change.

        The list costs a config parse and a credential walk, and the pane asks
        for it on every poll, so it is cached against both documents' cursors
        instead of being rebuilt per view.  Both, because a station and its
        logins live in the relay panes' own account document, and on a host that
        receives them by WebDAV pull the configuration never changes at all:
        keyed on the configuration alone — or answering from the cache because it
        already held something — the dropdown kept offering the relays the Core
        started with, and a relay linked afterwards was simply absent.
        """

        cursor = self._online_usage_source_cursor()
        if cursor == self._online_usage_sources_revision:
            return self._online_usage_sources
        self._online_usage_sources_revision = cursor
        try:
            sources = self._online_usage_reader_instance().sources()
        except Exception:
            self._online_usage_sources_revision = -1
            sources = []
        self._online_usage_sources = [
            {"id": str(item.get("id", "")), "label": str(item.get("label", ""))}
            for item in sources
            if isinstance(item, Mapping) and str(item.get("id", ""))
        ]
        return self._online_usage_sources

    def _refresh_runtime_settings(self) -> None:
        """Reload cached Runtime Settings values when their file changes."""

        try:
            details = self.runtime_settings_path.stat()
            signature = (details.st_mtime_ns, details.st_size)
        except OSError:
            signature = (-1, -1)
        if signature == self._runtime_settings_signature:
            return
        self._runtime_settings_signature = signature
        try:
            from ..runtime_settings_io import load_specs, read_settings_file

            values = read_settings_file(self.runtime_settings_path, load_specs())
            configured = int(values.get("YOUNG_ROUTER_LOG_VIEW_LIMIT", DEFAULT_LINES))
            self._runtime_line_limit = max(1, min(configured, MAX_LINES))
            self._request_stale_seconds = _request_stale_seconds_value(
                values.get(REQUEST_STALE_SECONDS_KEY, DEFAULT_REQUEST_STALE_SECONDS)
            )
            # ``read_settings_file`` reports an ``mb`` kind in megabytes.
            megabytes = float(values.get(LOG_MAX_BYTES_ENV, "") or "")
            self._runtime_log_max_bytes = max(MIN_LOG_MAX_BYTES, round(megabytes * 1024 * 1024))
            raw_segments = str(values.get(LOG_BACKUP_SEGMENTS_ENV, "") or "").strip()
            self._runtime_log_backup_segments = int(raw_segments) if raw_segments else None
        except (OSError, TypeError, ValueError):
            self._runtime_line_limit = self.maximum_lines
            self._request_stale_seconds = DEFAULT_REQUEST_STALE_SECONDS
            self._runtime_log_max_bytes = None
            self._runtime_log_backup_segments = None

    def _line_limit(self, tab: str) -> int:
        self._refresh_runtime_settings()
        return self._limits.get(tab, self._runtime_line_limit)

    def _path(self, tab: str) -> Path | None:
        names = {
            "requests": "recent-requests.jsonl",
            "service": "server.log",
            "actions": "actions.log",
            "route-trace": "server.log",
        }
        if tab == "recovery":
            return self._recovery_path
        name = names.get(tab)
        return self.root / name if name else None

    @staticmethod
    def _file_cursor(path: Path) -> tuple[object, ...]:
        try:
            details = path.lstat()
        except OSError:
            return (None, None, 0, 0)
        if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
            return (None, None, 0, 0)
        return (details.st_dev, details.st_ino, details.st_mtime_ns, details.st_size)

    def _source_cursor(self, tab: str) -> tuple[object, ...]:
        if tab == "online-usage":
            return ("online", self._online_usage_revision, len(self._online_usage_records))
        if tab == "recovery":
            # The documents live in the store, so their cursor is the number it
            # moves on every commit -- not a file's inode, mtime and size.
            return (
                "state",
                runtime_store.document_version(self._recovery_path),
                runtime_store.document_version(self._cooldowns_path),
            )
        path = self._path(tab)
        if path is None:
            return ("none",)
        if tab == "requests":
            return ("records", runtime_store.latest_record_seq(path), runtime_store.record_count(path))
        try:
            details = path.lstat()
        except OSError:
            return ("file", None, None, 0, 0)
        if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
            return ("file", None, None, 0, 0)
        return (
            "file",
            details.st_dev,
            details.st_ino,
            details.st_mtime_ns,
            details.st_size,
        )

    def _read_lines(
        self,
        path: Path,
        *,
        complete_document: bool = False,
        line_limit: int | None = None,
        all_lines: bool = False,
    ) -> list[str]:
        try:
            details = path.lstat()
        except FileNotFoundError:
            return []
        except OSError:
            raise LogsDomainError("Log source is unavailable") from None
        if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
            raise LogsDomainError("Log source is unavailable")
        try:
            with path.open("rb") as handle:
                if details.st_size > self.maximum_read_bytes:
                    if complete_document:
                        return []
                    handle.seek(-self.maximum_read_bytes, os.SEEK_END)
                    handle.readline()
                data = handle.read(self.maximum_read_bytes)
        except OSError:
            raise LogsDomainError("Log source is unavailable") from None
        lines = data.decode("utf-8", errors="replace").splitlines()
        if complete_document or all_lines:
            return lines
        if line_limit is None:
            self._refresh_runtime_settings()
            line_limit = self._runtime_line_limit
        return lines[-line_limit:]

    def _read_current_and_previous_lines(self, path: Path) -> list[str]:
        """Read the bounded current and immediately previous log segments.

        The proxy keeps the previous segment at ``.1`` when it rotates the
        service log. Allocate the shared read budget newest-first, then return
        the segments in chronological file order.
        """
        remaining = self.maximum_read_bytes
        segments: list[list[str]] = []
        for source in (path, path.with_name(f"{path.name}.1")):
            if remaining <= 0:
                break
            try:
                details = source.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                raise LogsDomainError("Log source is unavailable") from None
            if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
                raise LogsDomainError("Log source is unavailable")
            read_bytes = min(details.st_size, remaining)
            if read_bytes == 0:
                segments.append([])
                continue
            try:
                with source.open("rb") as handle:
                    start = details.st_size - read_bytes
                    if start > 0:
                        handle.seek(start - 1)
                        if handle.read(1) != b"\n":
                            handle.readline()
                    data = handle.read(read_bytes)
            except OSError:
                raise LogsDomainError("Log source is unavailable") from None
            segments.append(data.decode("utf-8", errors="replace").splitlines())
            remaining -= read_bytes
        return [line for segment in reversed(segments) for line in segment]

    def _read_lines_since(
        self,
        path: Path,
        offset: int,
        *,
        line_limit: int | None = None,
    ) -> list[str]:
        try:
            details = path.lstat()
        except FileNotFoundError:
            return []
        except OSError:
            raise LogsDomainError("Log source is unavailable") from None
        if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
            raise LogsDomainError("Log source is unavailable")
        if offset >= details.st_size:
            return []
        try:
            with path.open("rb") as handle:
                start = offset
                if details.st_size - offset > self.maximum_read_bytes:
                    start = details.st_size - self.maximum_read_bytes
                if start > 0:
                    handle.seek(start - 1)
                    if handle.read(1) != b"\n":
                        handle.readline()
                data = handle.read(self.maximum_read_bytes)
        except OSError:
            raise LogsDomainError("Log source is unavailable") from None
        lines = data.decode("utf-8", errors="replace").splitlines()
        return lines if line_limit is None else lines[-line_limit:]

    def _lines_for_cleared_file(
        self,
        tab: str,
        path: Path,
        *,
        line_limit: int | None = None,
        all_lines: bool = False,
    ) -> list[str]:
        cursor = self._clear_cursors.get(tab)
        if not cursor or cursor[0] != "file":
            return self._read_lines(path, line_limit=line_limit, all_lines=all_lines)
        current = self._source_cursor(tab)
        if current[0] != "file":
            return []
        same_file = current[1:3] == cursor[1:3]
        current_mtime = current[3]
        current_size = current[4]
        baseline_mtime = cursor[3]
        baseline_size = cursor[4]
        if not same_file or current_size < baseline_size:
            return self._read_lines(path, line_limit=line_limit, all_lines=all_lines)
        if current_size == baseline_size and current_mtime == baseline_mtime:
            return []
        if current_size == baseline_size:
            return self._read_lines(path, line_limit=line_limit, all_lines=all_lines)
        return self._read_lines_since(
            path,
            baseline_size,
            line_limit=None if all_lines else line_limit,
        )

    def _discard_clear(self, tab: str) -> None:
        self._cleared.discard(tab)
        self._clear_cursors.pop(tab, None)

    def _clear_recovery_and_cooldowns(self) -> None:
        """Clear recovery and deployment cooldown state without other caches."""

        def clear_collection(path: Path, key: str) -> None:
            # The same write transaction every worker uses: clearing is one
            # update of the one document, not a second writer's file dance.
            def clear(payload: dict[str, Any]) -> None:
                payload["schema_version"] = 1
                payload[key] = {}

            runtime_store.update_document(path, clear)

        try:
            clear_collection(self._recovery_path, "recoveries")
            clear_collection(self._cooldowns_path, "cooldowns")
        except (OSError, PersistenceError) as exc:
            raise LogsDomainError("Recovery and cooldown state could not be cleared") from exc

    def _record_menu_action(self, value: object) -> None:
        action = value if isinstance(value, str) else ""
        if action.startswith("open-logs?tab="):
            tab = action.partition("=")[2]
            valid = tab in LOG_TABS
        else:
            valid = action in MENU_ACTIONS
        if not valid:
            raise LogsDomainError("Menu action is invalid")
        path = self._path("actions")
        if path is None:
            raise LogsDomainError("Log source is unavailable")
        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        line = f"[{stamp}] [INFO] {action}\n".encode("utf-8")
        try:
            self._refresh_runtime_settings()
            append_bounded_log(
                str(path),
                line,
                maximum_bytes=self._runtime_log_max_bytes,
                backup_segments=self._runtime_log_backup_segments,
            )
        except OSError:
            raise LogsDomainError("Log source is unavailable") from None

    def _online_usage_matching(self) -> list[object]:
        """Every row the chosen relay reported, newest last."""

        records: list[object] = list(self._online_usage_records)
        cursor = self._clear_cursors.get("online-usage") if "online-usage" in self._cleared else None
        if cursor and cursor[0] == "online":
            current = self._source_cursor("online-usage")
            if current[0] == "online" and current[1] == cursor[1] and current[2] >= cursor[2]:
                records = records[int(cursor[2]) :]
        if self._online_usage_since is not None or self._online_usage_until is not None:
            records = [
                record for record in records
                if (moment := _record_timestamp(record)) is not None
                and (self._online_usage_since is None or moment >= self._online_usage_since)
                and (self._online_usage_until is None or moment <= self._online_usage_until)
            ]
        needle = self._filters.get("online-usage", "").casefold()
        if needle:
            records = [record for record in records if needle in str(record).casefold()]
        return _sort_records_by_time(records)

    def _route_trace_records(
        self,
        lines: list[str],
        configured_deployments: Mapping[str, Mapping[str, str]],
    ) -> list[dict[str, Any]]:
        """Project the trace rows among ``lines`` (other service output ignored)."""

        configured_public_models = _configured_public_models_from(configured_deployments)
        configured_route_models = _configured_route_public_models_from(configured_deployments)
        records: list[dict[str, Any]] = []
        for line in lines:
            if "litellm_route_trace" not in line:
                continue
            try:
                parsed: object = json.loads(line.split("litellm_route_trace ", 1)[-1])
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(parsed, Mapping):
                continue
            if not any(parsed.get(key) not in (None, "") for key in TRACE_TIMESTAMP_FIELDS):
                timestamp = _leading_timestamp(line)
                if timestamp:
                    parsed = {**parsed, "timestamp": timestamp}
            # Every string in the row has passed ``REDACT_TEXT`` here (via
            # ``_safe_scalar``), so the tab stores what a window may see and
            # ``log_view`` does not walk the rows again.
            record = _safe_route_trace_record(
                parsed,
                configured_public_models,
                configured_route_models,
            )
            if record:
                records.append(record)
        return records

    def _read_appended_lines(self, path: Path, offset: int) -> tuple[list[str], int]:
        """The complete lines written after ``offset``, and the offset past them.

        A writer can be halfway through a row when this runs, so only the bytes
        up to the last newline are returned and claimed; the rest is read by the
        next poll as part of the row it belongs to.  Reading the fragment now
        would drop that row: the line would never be complete on any later
        read.
        """

        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                data = handle.read(self.maximum_read_bytes)
        except FileNotFoundError:
            return [], offset
        except OSError:
            raise LogsDomainError("Log source is unavailable") from None
        end = data.rfind(b"\n") + 1
        if end == 0:
            # One line longer than the whole read budget could never be parsed
            # as a row here; step past it so the next poll is not stuck on it.
            return [], offset + (len(data) if len(data) >= self.maximum_read_bytes else 0)
        return data[:end].decode("utf-8", errors="replace").splitlines(), offset + end

    def _route_trace_view(self, path: Path) -> tuple[bool, list[object]]:
        """The 路由跟踪 tab, reading only what the service log appended.

        ``server.log`` takes many appends a second while this tab polls every
        five, and every trace row is projected from a whole-document read in
        the older shape: 16 MB of bytes, split, filtered, parsed and redacted
        again for rows that had not moved.  The rows a previous poll already
        projected are kept here, and a poll reads the bytes written since the
        last complete line it saw.  A rotation (another inode) or a clear is a
        rebuild, because that is when the segments the tab shows change.
        """

        tab = "route-trace"
        line_limit = self._line_limit(tab)
        configured_deployments = _configured_deployments(self.config_path)
        cursor = self._file_cursor(path)
        cleared = tab in self._cleared
        # The rows depend on the configuration (it names the public model), on
        # the limit the pane asks for, and on where a clear started; a tail
        # built under another of those is not this view's window.
        key = (
            str(path),
            line_limit,
            _configuration_signature(self.config_path),
            self._clear_cursors.get(tab) if cleared else None,
        )
        if cleared:
            with self._trace_tail_lock:
                self._trace_tail = {}
        else:
            with self._trace_tail_lock:
                tail = self._trace_tail
                reusable = (
                    tail.get("key") == key
                    and cursor[1] is not None
                    and tail.get("inode") == cursor[:2]
                    and isinstance(tail.get("offset"), int)
                    and isinstance(cursor[3], int)
                    and tail["offset"] <= cursor[3]
                )
                if reusable:
                    offset = cast(int, tail["offset"])
                    records = list(tail["records"])
                    if cursor[3] > offset:
                        lines, offset = self._read_appended_lines(path, offset)
                        records.extend(self._route_trace_records(lines, configured_deployments))
                        records = records[-line_limit:]
                        self._trace_tail = {
                            "key": key,
                            "inode": cursor[:2],
                            "offset": offset,
                            "records": records,
                        }
                    return self._finish_route_trace(records, path, line_limit)
        # A first read, a read after rotation, or a cleared tab: project the
        # retained segments.  Filtering across both of them keeps an old trace
        # from disappearing as soon as enough ordinary service output is
        # written.
        lines = (
            self._lines_for_cleared_file(tab, path, all_lines=True)
            if cleared
            else self._read_current_and_previous_lines(path)
        )
        records = self._route_trace_records(lines, configured_deployments)[-line_limit:]
        with self._trace_tail_lock:
            self._trace_tail = {
                "key": key,
                "inode": cursor[:2],
                "offset": cursor[3] if isinstance(cursor[3], int) else 0,
                "records": records,
            }
        return self._finish_route_trace(records, path, line_limit)

    def _finish_route_trace(
        self,
        records: list[object],
        path: Path,
        line_limit: int,
    ) -> tuple[bool, list[object]]:
        """Apply this view's filter and window to the rows the tail holds."""

        needle = self._filters.get("route-trace", "").casefold()
        if needle:
            records = [
                record
                for record in records
                if _record_matches_filter(record, needle, tab="route-trace")
            ]
        available = path.exists() or path.with_name(f"{path.name}.1").exists()
        return available, _sort_records_by_time(records)[-line_limit:]

    def _records(self, tab: str) -> tuple[bool, list[object]]:
        if tab == "online-usage":
            # The rows held here are exactly one page, read from the station at
            # the position the pager names.  The station owns the history, so it
            # is the side that decides how much usage exists; `total` travels
            # beside the page and is never inferred from what was read.
            records = self._online_usage_matching()
            return self._online_usage_refreshed, records
        path = self._path(tab)
        if path is None:
            return False, []
        if tab == "requests":
            # Cleared or not: ``_requests_records`` is the reader that knows the
            # clear cursor is a store sequence.  Sending a cleared tab to the
            # file reader below read a file the proxy no longer appends to, so
            # the tab stayed empty for every request that arrived afterwards.
            configured_deployments = _configured_deployments(self.config_path)
            records = self._requests_records(
                path,
                _configured_public_models_from(configured_deployments),
                _configured_route_public_models_from(configured_deployments),
            )
            records = _collapse_request_records(records)
            self._refresh_runtime_settings()
            stale_seconds = self._request_stale_seconds
            if stale_seconds > 0:
                now = time.time()
                records = [
                    _close_stale_request_record(
                        record,
                        stale_seconds=stale_seconds,
                        now=now,
                    )
                    for record in records
                ]
            _mark_parallel_request_attempts(records)
            needle = self._filters.get(tab, "").casefold()
            if needle:
                records = [
                    record
                    for record in records
                    if _record_matches_filter(record, needle, tab=tab)
                ]
            return runtime_store.has_records(path), _sort_records_by_time(records)[-self._page_rows_for(tab) :]
        if tab == "recovery":
            source_cursor = self._source_cursor(tab)
            clear_cursor = self._clear_cursors.get(tab)
            if tab in self._cleared and clear_cursor == source_cursor:
                return self._recovery_present(), []
            recovery_payload = runtime_store.read_document(self._recovery_path)
            cooldown_payload = runtime_store.read_document(self._cooldowns_path)
            configured_deployments = _configured_deployments(self.config_path)
            now = time.time()
            records: list[object] = []
            recoveries = recovery_payload.get("recoveries") if isinstance(recovery_payload, Mapping) else None
            for value in active_recovery_states(recoveries, now=now):
                projected = _safe_recovery_record(value, configured_deployments, now=now)
                if projected:
                    records.append(projected)
            cooldowns = cooldown_payload.get("cooldowns") if isinstance(cooldown_payload, Mapping) else None
            for _, value in active_cooldown_states(cooldowns, now=now):
                remaining = max(0.0, float(value.get("cooldown_until") or 0) - now)
                projected = _safe_cooldown_record(
                    value,
                    configured_deployments,
                    remaining_seconds=remaining,
                    now=now,
                )
                if projected:
                    records.append(projected)
            needle = self._filters.get(tab, "").casefold()
            if needle:
                records = [
                    record
                    for record in records
                    if needle in json.dumps(record, ensure_ascii=False, sort_keys=True).casefold()
                ]
            return (
                self._recovery_present(),
                _sort_records_by_time(records)[-self._line_limit(tab) :],
            )
        if tab == "route-trace":
            return self._route_trace_view(path)
        line_limit = (
            min(MAX_LINES, self._line_limit(tab) * 4)
            if tab == "service"
            else self._line_limit(tab)
        )
        lines = (
            self._lines_for_cleared_file(tab, path, line_limit=line_limit)
            if tab in self._cleared
            else self._read_lines(path, line_limit=line_limit)
        )
        if tab == "service":
            # ``_group_service_lines`` already drops the route trace, the
            # startup banner, and the console noise; the repeats left behind
            # are the per-worker copies of one event.
            lines = _collapse_service_repeats(_group_service_lines(lines))
        records: list[object] = []
        for line in lines:
            if not line.strip():
                continue
            if tab == "service":
                # ``_group_service_lines`` already stripped the ANSI sequences
                # and redacted each row, so the same regex work is not spent a
                # second time across up to four line limits of rows.
                records.append(line[:MAX_TEXT_LOG_CHARS])
            else:
                records.append(
                    REDACT_TEXT(ANSI_CONTROL_SEQUENCE.sub("", line))[:MAX_TEXT_LOG_CHARS]
                )
        needle = self._filters.get(tab, "").casefold()
        if needle:
            records = [
                record
                for record in records
                if _record_matches_filter(record, needle, tab=tab)
            ]
        return path.exists(), _sort_records_by_time(records)[-self._line_limit(tab) :]

    def _source_signature(self, tab: str) -> tuple[object, ...]:
        if tab == "recovery":
            source: tuple[object, ...] = (*self._source_cursor(tab), int(time.time()))
            return (
                *source,
                self._filters.get(tab, ""),
                self._line_limit(tab),
                tab in self._cleared,
            )
        path = self._path(tab)
        if path is None:
            source = self._source_cursor(tab)[1:]
        elif tab == "requests":
            # The log lives in the store; a sequence that moves is the change,
            # and it is what the tab's own view is rebuilt from.
            source = ("records", runtime_store.latest_record_seq(path), runtime_store.record_count(path))
        elif tab == "route-trace":
            source = (
                self._file_cursor(path.with_name(f"{path.name}.1")),
                self._file_cursor(path),
            )
        else:
            try:
                details = path.stat()
                source = (details.st_mtime_ns, details.st_size)
            except OSError:
                source = (-1, -1)
        return (
            *source,
            self._online_usage_source_cursor() if tab == "online-usage" else None,
            self._filters.get(tab, ""),
            self._line_limit(tab),
            # "Load older" widens the 请求 window: same source, another view.
            self._page_rows_for(tab) if tab == "requests" else None,
            tab in self._cleared,
        )

    def _refresh(self, tab: str, *, force: bool = False) -> None:
        if tab in self._paused:
            previous = dict(self._tabs[tab])
            previous["paused"] = True
            previous["filter"] = self._filters.get(tab, "")
            if tab in self._cleared:
                previous["records"] = []
                previous["line_count"] = 0
            self._store_tab(tab, self._fit_view_records(previous))
            return
        signature = self._source_signature(tab)
        if not force and self._source_signatures.get(tab) == signature:
            return
        available, records = self._records(tab)
        value: dict[str, Any] = {
            "tab": tab,
            "available": available,
            "paused": tab in self._paused,
            "filter": self._filters.get(tab, ""),
            "limit": self._line_limit(tab),
        }
        if tab == "online-usage":
            # The tab's own dropdown is part of its view: the pane renders the
            # choices and the chosen one from the same snapshot its rows came
            # from, so a refresh can never label rows with another relay.
            value["sources"] = self._online_usage_source_list()
            value["source_id"] = self._online_usage_source_id
            value["reason"] = self._online_usage_reason
            total = self._online_usage_total
            rows_per_page = max(
                1,
                self._online_usage_applied_rows.get(
                    self._online_usage_source_id, self._online_usage_page_rows
                ),
            )
            # A client-side filter (the tab's text filter, or a range a reader
            # applied locally) narrows what this page holds, so the visible
            # count is what the pager can honestly describe.
            if (self._filters.get("online-usage") or self._online_usage_since is not None
                    or self._online_usage_until is not None):
                total = len(records)
            # The pager needs the whole picture from Core: the page's rows can be
            # trimmed by the IPC byte cap, so a UI calculation from line count
            # would not agree with the page the station actually answered.
            page_count = max(1, (total + rows_per_page - 1) // rows_per_page) if total else 1
            page = max(1, min(self._online_usage_page, page_count))
            value["total"] = total
            value["page"] = page
            value["page_count"] = page_count
            # How many rows a page holds, so the pane can offer its own choices
            # and state what the next page will carry.
            value["page_rows"] = rows_per_page
            # The pane needs to know a next page exists before it offers to
            # fetch one, so the count of rows after this page travels with it.
            value["remaining"] = max(0, total - page * rows_per_page)
        elif tab == "requests":
            # The pane draws its own page size and offers "load older" only
            # while the store holds a row before the window it shows.
            value["page_rows"] = self._page_rows_for(tab)
            path = self._path(tab)
            value["has_older"] = path is not None and self._has_older_requests(path)
        # Fit the records to the IPC result only after the pager describes the
        # rows held by Core: byte-cap trimming must not make an existing next
        # page look absent.
        value["line_count"] = len(records)
        value["records"] = records
        fitted = self._fit_view_records(value)
        self._store_tab(tab, fitted)
        self._source_signatures[tab] = signature

    def _store_tab(self, tab: str, value: dict[str, Any]) -> None:
        if self._tabs.get(tab) == value:
            return
        self._tabs[tab] = value
        self._view_revisions[tab] += 1

    @staticmethod
    def _fit_view_records(value: dict[str, Any]) -> dict[str, Any]:
        records = value.get("records")
        if not isinstance(records, list) or not records:
            return value
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) <= MAX_VIEW_BYTES:
            return value
        metadata = dict(value)
        metadata["records"] = []
        metadata_size = len(json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        budget = max(0, MAX_VIEW_BYTES - metadata_size - 2)
        selected: list[object] = []
        used = 0
        for record in reversed(records):
            record_size = len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            extra = record_size + (1 if selected else 0)
            if used + extra > budget:
                break
            selected.append(record)
            used += extra
        metadata["records"] = list(reversed(selected))
        metadata["line_count"] = len(metadata["records"])
        return metadata

    def snapshot(self) -> dict[str, Any]:
        return {
            "domain": self.name,
            "revision": self.revision,
            "tabs": {
                tab: {
                    key: value
                    for key, value in self._tabs[tab].items()
                    if key != "records"
                }
                for tab in LOG_TABS
            },
        }

    def draft_state(self) -> object:
        return {}

    def view(self, tab: str, known_revision: int | None = None) -> dict[str, Any]:
        if tab not in LOG_TABS:
            raise LogsDomainError("Log tab is invalid")
        now = time.monotonic()
        last = self._last_view_at.get(tab)
        self._last_view_at[tab] = now
        if last is not None and now - last > PAGE_IDLE_RESET_SECONDS and self._page_rows.pop(tab, None):
            # This window is new: it opens on the first page, not on the depth
            # the window that closed had scrolled to.
            self._source_signatures.pop(tab, None)
        self._refresh(tab)
        revision = self._view_revisions[tab]
        changed = known_revision != revision
        return {
            "changed": changed,
            "revision": revision,
            "log": {
                key: value
                for key, value in self._tabs[tab].items()
                if not key.startswith("_")
            } if changed else None,
        }

    def _effective_page_rows(self) -> int:
        """The page size to ask this relay for: the chosen one, capped by its own.

        A feed that answered 100 rows for a request of 300 keeps that size until
        the reader chooses another, so paging stays in the units the feed really
        produces.  The cap is remembered per relay, because it is a property of
        the station and not of the pane.
        """

        applied = self._online_usage_applied_rows.get(self._online_usage_source_id)
        if applied and applied < self._online_usage_page_rows:
            return applied
        return self._online_usage_page_rows

    def _recovery_present(self) -> bool:
        """Whether either document exists -- the tab states it read nothing."""

        return runtime_store.has_document(self._recovery_path) or runtime_store.has_document(self._cooldowns_path)

    def bind_io_gate(self, gate: object) -> None:
        """Take the store's gate for the station reads this domain makes."""

        if callable(gate):
            self._io_gate = gate  # type: ignore[assignment]

    def _read_online_usage_page(self, tab: str) -> bool:
        """Read the page the pager names from the chosen relay.

        One read, one page.  The station owns the history, so the only honest
        way to move through it is to ask it for the next page; re-slicing rows
        already held could never reach a page a previous refresh did not happen
        to fetch.

        Returns False when the answer belongs to a source the user has since
        replaced: a slower read must never overwrite the newer choice.
        """

        self._online_usage_generation += 1
        generation = self._online_usage_generation
        source_id = self._online_usage_source_id
        self._online_usage_reason = ""
        try:
            reader = self._online_usage_reader_instance()
            refresh = getattr(reader, "refresh", None)
            if not source_id:
                # Nothing is selected, so there is no relay to read.
                values, reason, station_total, applied_rows = [], "", 0, 0
            elif not callable(refresh):
                values, reason, station_total, applied_rows = [], "Online usage logs are unavailable.", 0, 0
            else:
                # One station page, and the only read in this domain that can
                # take as long as a station's own budget: the log tab's polls
                # take this domain's lane to re-derive their view, so the lane
                # is given back for the duration of the read and retaken to
                # apply its answer.
                with self._io_gate():
                    answered = _call_reader_refresh(
                        refresh,
                        source_id,
                        page=max(1, self._online_usage_page),
                        rows_per_page=self._effective_page_rows(),
                    )
                if generation != self._online_usage_generation:
                    # This answer belongs to a source the user has since
                    # replaced, so it neither becomes a row nor ends the wait
                    # for the newer source.
                    return False
                values, reason, station_total, applied_rows = _unpack_reader_answer(answered)
                self._online_usage_total = max(0, station_total) or len(values)
                if applied_rows > 0 and source_id:
                    # The feed capped its own page, so the pager counts pages of
                    # what it really returns: a 38 890-row account whose feed
                    # answers 100 rows a page has 389 pages, not 130.
                    self._online_usage_applied_rows[source_id] = applied_rows
            # A station's row is the one record this domain does not build from
            # its own fields, so it is sanitized here, once per read: the same
            # rule ``log_view`` applies to an envelope, which is why the view it
            # answers does not have to walk these rows again.
            answered_rows = [
                self._public_station_record(dict(value))
                if isinstance(value, Mapping)
                else {"detail": REDACT_TEXT(str(value))[:512]}
                for value in values
                if (isinstance(value, Mapping) and value)
                or (isinstance(value, str) and value.strip())
            ]
            answered_rows = [row for row in answered_rows if row][-self._line_limit(tab) :]
            # A station that could not be read is not a station with no history:
            # keeping the last good page is what stops one failed poll from
            # blanking a table that was already on screen.  Only that relay's
            # own page can be kept, because these rows are labelled with the
            # relay whose read answers next.
            transient = not answered_rows and reason in _TRANSIENT_USAGE_REASONS
            if not (
                transient
                and self._online_usage_records
                and self._online_usage_records_source == source_id
            ):
                self._online_usage_records = answered_rows
                self._online_usage_records_source = source_id
            self._online_usage_reason = str(reason)[:512]
        except Exception:
            if generation != self._online_usage_generation:
                return False
            # A read that failed is not a station that answered nothing, so the
            # rows already on screen stay: clearing them turned one slow or
            # dropped poll into a table that went blank a while after it had
            # filled, with nothing to act on.  A page from another relay is not
            # this relay's answer, so it goes with the total that described it.
            if self._online_usage_records_source != source_id:
                self._online_usage_records = []
                self._online_usage_records_source = source_id
                self._online_usage_total = 0
            self._online_usage_reason = "Online usage logs are unavailable."
            self._online_usage_refreshed = True
            self._online_usage_revision += 1
            return True
        self._online_usage_refreshed = True
        self._online_usage_revision += 1
        return True

    def dispatch(self, action: str, payload: object | None = None) -> dict[str, Any]:
        data = dict(payload) if isinstance(payload, Mapping) else {}
        tab = data.get("tab")
        if tab not in LOG_TABS:
            raise LogsDomainError("Log tab is invalid")
        operation = action.removeprefix("logs.").replace("-", "_")
        if operation == "set_time_range":
            if tab != "online-usage":
                raise LogsDomainError("Log tab is invalid")
            since = data.get("since")
            until = data.get("until")
            if any(
                value is not None
                and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value))
                for value in (since, until)
            ) or (since is not None and until is not None and since > until):
                raise LogsDomainError("Log time range is invalid")
            # The range is compared with the parsed row timestamps, which are
            # Unix seconds.  A caller that hands over a millisecond epoch (the
            # only thing JavaScript's Date.getTime() answers) would otherwise
            # filter every row out: the range started some fifty thousand years
            # ahead of the data.
            self._online_usage_since = _epoch_seconds(since)
            self._online_usage_until = _epoch_seconds(until)
            # A new range is a new result set, so it starts at its first page.
            self._online_usage_page = 1
            self._discard_clear(tab)
            self._source_signatures.pop(tab, None)
            # Page one of that result set is read here, as a page turn does:
            # the rows on screen are still those of the page the pager named
            # before, under a pager that now claims the first one.
            self._read_online_usage_page(str(tab))
            self.revision += 1
            self._refresh(tab, force=True)
            return self.snapshot()
        # A view action changes what the tab *shows*, not which rows it is built
        # from: the filter, the pause state and the clear cursor are applied
        # after the window is projected, and the window's own key already names
        # the limit, the cleared cursor and the configuration revision.  This
        # used to drop the projection on every action aimed at the requests tab,
        # so each keystroke in the 筛选 field re-read and re-projected up to
        # twenty thousand rows -- 4-7 s of Core time on the gateway
        # (2026-11-16), i.e. the filtered table arrived long after it was typed.
        if operation == "record_menu_action":
            if tab != "actions":
                raise LogsDomainError("Log tab is invalid")
            self._record_menu_action(data.get("menu_action"))
        elif operation == "pause":
            self._paused.add(str(tab))
        elif operation == "resume":
            self._paused.discard(str(tab))
            self._discard_clear(str(tab))
        elif operation == "clear":
            # Clear only the view. Core never deletes diagnostic files without
            # a separate, explicit destructive operation.
            self._cleared.add(str(tab))
            self._clear_cursors[str(tab)] = self._source_cursor(str(tab))
            # A cleared tab starts at the newest page again: the rows the
            # reader had loaded are gone, so its depth is not this view's.
            self._page_rows.pop(str(tab), None)
        elif operation == "clear_recovery_and_cooldowns":
            if tab != "recovery":
                raise LogsDomainError("Log tab is invalid")
            self._clear_recovery_and_cooldowns()
            self._discard_clear("recovery")
        elif operation in {"set_filter", "filter"}:
            value = data.get("filter", data.get("query", ""))
            # The bound is the same 256 the IPC contract states: a filter is
            # text, and counting its bytes refused a filter the schema had just
            # accepted (86 CJK characters) with a message the pane could not
            # translate.
            if not isinstance(value, str) or len(value) > MAX_FILTER_CHARS:
                raise LogsDomainError("Log filter is invalid")
            self._filters[str(tab)] = value.strip()
            self._discard_clear(str(tab))
        elif operation in {"set_limit", "limit"}:
            value = data.get("limit")
            if type(value) is not int or not 1 <= value <= MAX_LINES:
                raise LogsDomainError("Log line limit is invalid")
            self._limits[str(tab)] = value
            self._discard_clear(str(tab))
            # A new ceiling opens on one page of it, not on the depth the old
            # limit had grown to.
            self._page_rows.pop(str(tab), None)
        elif operation in {"load_older", "older"}:
            if tab != "requests":
                raise LogsDomainError("Log tab is invalid")
            # One more page of the store's history, and only that page: the
            # tail keeps what it already projected and prepends the older rows
            # the store hands back.  The pane scrolls to a page, not a shuffle:
            # re-reading the whole window here is what the page model replaces.
            self._page_rows[str(tab)] = min(
                self._line_limit(str(tab)),
                self._page_rows_for(str(tab)) + REQUEST_PAGE_ROWS,
            )
            self._source_signatures.pop(str(tab), None)
            self.revision += 1
            self._refresh(str(tab), force=True)
            return self.snapshot()
        elif operation in {
            "load_more",
            "online_usage_more",
            "next_page",
            "previous_page",
            "first_page",
            "last_page",
            "goto_page",
            "set_page_rows",
        }:
            if tab != "online-usage":
                raise LogsDomainError("Log tab is invalid")
            # Every one of these is a page *request*: the station owns the
            # history, so moving the pager means reading that page from it.
            # Holding the rows locally and re-slicing them would only ever reach
            # the pages one refresh happened to read, which is what made a
            # 48 000-row account show a few hundred rows and no way past them.
            # 末页 counts in the units this relay actually returns, not in the
            # size the reader asked for: 38 890 rows at 100 a page is 389 pages.
            rows_per_page = self._effective_page_rows()
            if operation == "set_page_rows":
                requested_rows = data.get("rows_per_page", data.get("limit"))
                if (
                    type(requested_rows) is not int
                    or not ONLINE_USAGE_MIN_PAGE_ROWS <= requested_rows <= MAX_LINES
                ):
                    raise LogsDomainError("Log page size is invalid")
                rows_per_page = requested_rows
                self._online_usage_page_rows = requested_rows
                self._online_usage_applied_rows.pop(self._online_usage_source_id, "")
                # The same rows now fall on different pages, so the pager
                # restarts at the first one rather than landing mid-history.
                self._online_usage_page = 1
            else:
                current = max(1, self._online_usage_page)
                if operation in {"load_more", "online_usage_more", "next_page"}:
                    current += 1
                elif operation == "previous_page":
                    current = max(1, current - 1)
                elif operation == "first_page":
                    current = 1
                elif operation == "last_page":
                    total = max(0, self._online_usage_total)
                    current = max(1, (total + rows_per_page - 1) // rows_per_page)
                elif operation == "goto_page":
                    requested_page = data.get("page")
                    if type(requested_page) is not int or requested_page < 1:
                        raise LogsDomainError("Log page is invalid")
                    current = requested_page
                self._online_usage_page = current
            self._discard_clear(str(tab))
            self._source_signatures.pop(tab, None)
            # The page the pager now names is a page of the station's history,
            # so it is read here: the rows on screen would otherwise still be
            # the previous page's, under a pager that claims otherwise.
            self._read_online_usage_page(str(tab))
            self.revision += 1
            self._refresh(str(tab), force=True)
            return self.snapshot()
        elif operation in {"refresh", "reload", "refresh_online_usage"}:
            self._discard_clear(str(tab))
            if tab == "online-usage":
                # A refresh may name the relay whose rows it wants. An absent
                # scope keeps the current selection, so the pane's idle poll
                # never re-reads a relay the user did not choose.
                requested = data.get("source", data.get("source_id"))
                source_id = self._online_usage_source_id
                if isinstance(requested, str):
                    source_id = requested.strip()[:64]
                if source_id != self._online_usage_source_id:
                    self._online_usage_page = 1
                    self._online_usage_total = 0
                self._online_usage_source_id = source_id
                if not self._read_online_usage_page(str(tab)):
                    # A newer source replaced this read while it was in flight.
                    return self.snapshot()
        else:
            raise LogsDomainError("Log action is unavailable")
        self.revision += 1
        self._refresh(str(tab), force=True)
        return self.snapshot()

    def validate(self, payload: object | None = None) -> dict[str, Any]:
        return {"valid": True, "errors": []}

    def apply(self, payload: object | None = None) -> dict[str, Any]:
        return {"applied": True, **self.snapshot()}

    def reload(self) -> dict[str, Any]:
        self._cleared.clear()
        self._clear_cursors.clear()
        self._source_signatures.clear()
        with self._request_tail_lock:
            self._request_tail = {}
        with self._trace_tail_lock:
            self._trace_tail = {}
        self._page_rows.clear()
        self._last_view_at.clear()
        self._view_revisions = {
            tab: self._view_revisions.get(tab, 0) + 1 for tab in LOG_TABS
        }
        self._tabs = {tab: self._empty_tab(tab) for tab in LOG_TABS}
        self.revision += 1
        return self.snapshot()


__all__ = ["DOMAIN_NAME", "LOG_TABS", "LogsDomain", "LogsDomainError"]
