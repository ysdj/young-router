from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
from typing import Any

from ..core.model_contexts import (
    ModelContextRegistry,
    REASONING_LEVELS,
    ReasoningCapability,
    default_context_cache_path,
    legacy_context_cache_paths,
    published_reasoning_levels,
)
from . import request_context as _request_context_module


_registry_state: tuple[tuple[str, str, str, int | None], ModelContextRegistry] | None = None


def _runtime_root() -> Path:
    configured = os.environ.get("LITELLM_RUNTIME_ROOT", "").strip() or os.environ.get(
        "YOUNG_ROUTER_HOME", ""
    ).strip()
    return Path(configured).expanduser() if configured else Path.home() / ".young-router"


def _runtime_config_path() -> Path:
    from ..config_paths import provider_config_path

    return provider_config_path(_runtime_root())


def _runtime_settings_path() -> Path:
    configured = os.environ.get("YOUNG_ROUTER_RUNTIME_SETTINGS_FILE", "").strip()
    return Path(configured).expanduser() if configured else _runtime_root() / "runtime-settings.env"


def _codex_home() -> Path:
    configured_home = os.environ.get("CODEX_HOME", "").strip()
    return Path(configured_home).expanduser() if configured_home else Path.home() / ".codex"


def _reasoning_cache_path() -> Path:
    return default_context_cache_path(_runtime_root())


def _cache_mtime_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def _reasoning_registry() -> ModelContextRegistry:
    global _registry_state

    runtime_config = _runtime_config_path()
    runtime_settings = _runtime_settings_path()
    cache = _reasoning_cache_path()
    key = (
        str(runtime_config),
        str(runtime_settings),
        str(cache),
        _cache_mtime_ns(cache),
    )
    if _registry_state is not None and _registry_state[0] == key:
        return _registry_state[1]
    registry = ModelContextRegistry(
        runtime_config_path=runtime_config,
        runtime_settings_path=runtime_settings,
        cache_path=cache,
        legacy_cache_paths=legacy_context_cache_paths(_codex_home()),
        refresh_enabled=False,
    )
    _registry_state = (key, registry)
    return registry


# Pi's own discovery reads exactly this array (``supported_efforts``) from an
# OpenAI-compatible ``/v1/models`` entry to decide which thinking levels a
# custom endpoint offers: a level the array omits becomes an explicit ``null``
# in the model's ``thinkingLevelMap``, which is Pi's way of saying "not
# supported". The spelling is Pi's, not LiteLLM's.
_MODEL_LISTING_EFFORTS_KEY = "supported_efforts"


def published_input_capabilities(
    name: str, *, registry: ModelContextRegistry | None = None,
) -> dict[str, Any]:
    """Both discovery formats publish the same Pi inputs and vision flag."""

    try:
        vision = (registry or _reasoning_registry()).vision_for(name)
    except Exception:
        return {}
    if not isinstance(vision, bool):
        return {}
    return {
        "input_modalities": ["text", "image"] if vision else ["text"],
        "supports_vision": vision,
    }


#: Distinguishes "this record says nothing about the level" (leave it to the
#: provider) from "this record states the level as unsupported" (``None``).
_UNSTATED_LEVEL = object()


def _canonical_reasoning_level(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().casefold()
    if normalized == "off":
        normalized = "none"
    return normalized if normalized in REASONING_LEVELS else None


#: Client spellings that state *no* effort tier, rather than a tier this
#: router cannot map.  Codex's persistent mode (a catalog preset, see
#: ``core.codex_persistent``) sends ``reasoning.effort = "disabled"`` with
#: ``reasoning.context = "all_turns"``: the client is not choosing a tier, so
#: the route's own default is what answers the turn.  No upstream ladder has
#: such a step -- tken answers ``invalid requested reasoning effort:
#: ``***.effort has invalid value "disabled"`` with a 502 -- and the refusal is
#: deterministic, so forwarding the spelling verbatim parked a healthy route
#: on every turn (live 2026-12-14: 428 refusals, then ``no deployments
#: available`` for the whole group).  ``persistent`` is the preset's own name,
#: kept here so a client that sends it literally is read the same way.
_UNSPECIFIED_REASONING_EFFORTS = frozenset({"disabled", "persistent"})


def _is_unspecified_reasoning_effort(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.strip().casefold() in _UNSPECIFIED_REASONING_EFFORTS
    )


def _without_unspecified_reasoning_effort(
    value: Any,
    *,
    in_reasoning: bool = False,
    dropped: list[str] | None = None,
) -> tuple[Any, bool]:
    """Remove an effort field that names no tier, keeping everything else.

    ``reasoning.summary`` and ``reasoning.context`` are the client's own
    statement about how the thinking is shown and replayed, so they stay; only
    the tier field goes, and a ``reasoning``/``output_config`` container that
    held nothing else goes with it rather than reaching an upstream as ``{}``.
    """

    if not isinstance(value, dict):
        return value, False

    changed = False
    updated: dict[Any, Any] = {}
    for key, item in value.items():
        if key == "reasoning_effort" or (in_reasoning and key == "effort"):
            if _is_unspecified_reasoning_effort(item):
                changed = True
                if dropped is not None and isinstance(item, str):
                    dropped.append(item)
                continue
            updated[key] = item
            continue
        if key in {"reasoning", "output_config"} and isinstance(item, dict):
            nested, nested_changed = _without_unspecified_reasoning_effort(
                item,
                in_reasoning=True,
                dropped=dropped,
            )
            changed = changed or nested_changed
            if nested_changed and isinstance(nested, dict) and not nested:
                continue
            updated[key] = nested
            continue
        if key in {"extra_body", "litellm_params"} and isinstance(item, dict):
            nested, nested_changed = _without_unspecified_reasoning_effort(
                item,
                dropped=dropped,
            )
            changed = changed or nested_changed
            updated[key] = nested
            continue
        updated[key] = item
    return (updated if changed else value), changed


def _clamp_reasoning_level(
    requested: str,
    supported_levels: tuple[str, ...],
) -> str | None:
    if requested in supported_levels:
        return requested
    requested_index = REASONING_LEVELS.index(requested)
    # Prefer the closest supported step. Equal distances go to the higher one.
    index = min(
        (index for index, level in enumerate(REASONING_LEVELS) if level in supported_levels),
        key=lambda index: (abs(index - requested_index), -index),
        default=None,
    )
    return REASONING_LEVELS[index] if index is not None else None


def _served_reasoning_levels(capability: ReasoningCapability) -> tuple[str, ...]:
    """The levels this route actually maps, not the ladder it advertises.

    ``supported_levels`` is the generic ladder a client may offer; a pi.dev
    record's ``thinking_level_map`` is the per-route truth, and a level it
    states as ``null`` is one the provider cannot take.  A client is free to ask
    for a tier in the advertised ladder (Claude Desktop's Effort control offers
    ``low`` through ``max`` for every model it lists), so the route's own answer
    is what a requested tier has to be reconciled against.
    """

    mapping = capability.thinking_level_map
    if not mapping:
        return capability.supported_levels
    served = tuple(
        level
        for level in capability.supported_levels
        if mapping.get(level, _UNSTATED_LEVEL) is not None
    )
    return served or capability.supported_levels


def _mapped_reasoning_effort(
    value: object,
    capability: ReasoningCapability,
) -> object:
    requested = _canonical_reasoning_level(value)
    if requested is None:
        return value
    selected = _clamp_reasoning_level(requested, _served_reasoning_levels(capability))
    if selected is None:
        return value
    mapping = capability.thinking_level_map
    if mapping is not None and selected in mapping:
        mapped = mapping[selected]
        if mapped is not None:
            return mapped
    return selected


def _map_reasoning_fields(
    value: Any,
    capability: ReasoningCapability,
    *,
    in_reasoning: bool = False,
) -> tuple[Any, bool]:
    if not isinstance(value, dict):
        mapped = _mapped_reasoning_effort(value, capability) if in_reasoning else value
        return mapped, mapped != value

    changed = False
    updated: dict[Any, Any] = {}
    for key, item in value.items():
        if key == "reasoning_effort":
            mapped = _mapped_reasoning_effort(item, capability)
            updated[key] = mapped
            changed = changed or mapped != item
            continue
        if key == "reasoning" and isinstance(item, dict):
            mapped, item_changed = _map_reasoning_fields(
                item,
                capability,
                in_reasoning=True,
            )
            updated[key] = mapped
            changed = changed or item_changed
            continue
        if in_reasoning and key == "effort":
            mapped = _mapped_reasoning_effort(item, capability)
            updated[key] = mapped
            changed = changed or mapped != item
            continue
        if key == "output_config" and isinstance(item, dict):
            # Claude Desktop and Claude Code on the Messages wire state depth as
            # ``output_config.effort`` rather than ``reasoning_effort``, so a
            # ladder the route does not serve has to be reconciled here or the
            # tier reaches the upstream as the client typed it.
            mapped_config, config_changed = _map_reasoning_fields(
                item,
                capability,
                in_reasoning=True,
            )
            updated[key] = mapped_config
            changed = changed or config_changed
            continue
        if key in {"extra_body", "litellm_params"} and isinstance(item, dict):
            mapped, item_changed = _map_reasoning_fields(item, capability)
            updated[key] = mapped
            changed = changed or item_changed
            continue
        updated[key] = item
    return (updated if changed else value), changed


def _provider_names(request_kwargs: Mapping[str, Any]) -> list[str]:
    litellm_params = request_kwargs.get("litellm_params")
    litellm_params = litellm_params if isinstance(litellm_params, Mapping) else {}
    model_info = _request_context_module._request_model_info(dict(request_kwargs))
    result: list[str] = []
    for value in (
        litellm_params.get("custom_llm_provider"),
        request_kwargs.get("custom_llm_provider"),
        model_info.get("provider"),
    ):
        if not isinstance(value, str):
            continue
        provider = value.strip().casefold()
        if provider and provider not in result:
            result.append(provider)
    return result


def _deployment_model_ids(request_kwargs: Mapping[str, Any]) -> list[str]:
    litellm_params = request_kwargs.get("litellm_params")
    litellm_params = litellm_params if isinstance(litellm_params, Mapping) else {}
    model_info = _request_context_module._request_model_info(dict(request_kwargs))
    providers = _provider_names(request_kwargs)
    result: list[str] = []
    for value in (
        litellm_params.get("model"),
        model_info.get("model"),
        request_kwargs.get("model"),
    ):
        if not isinstance(value, str) or not value.strip():
            continue
        model_id = value.strip()
        candidates = [
            f"{provider}/{model_id}"
            for provider in providers
            if not model_id.casefold().startswith(f"{provider}/")
        ] + [model_id]
        for candidate in candidates:
            if candidate not in result:
                result.append(candidate)
    return result


def _reasoning_capability_for_request(
    request_kwargs: Mapping[str, Any],
    registry: ModelContextRegistry,
) -> ReasoningCapability | None:
    models = _deployment_model_ids(request_kwargs)
    for resolve in (registry.reasoning_for_model_id, registry.reasoning_for_wire_model_id):
        for model_id in models:
            capability = resolve(model_id)
            if capability is not None:
                return capability
    group = _request_context_module._request_model_group(dict(request_kwargs))
    return registry.reasoning_for_wire_model_id(group) if group else None


def _with_model_reasoning_mapping(request_kwargs: dict) -> dict | None:
    # An effort spelling that names no tier is normalized whether or not this
    # route has a reasoning record: the record says which tiers a route serves,
    # and "no tier" is not one of them.
    dropped: list[str] = []
    normalized, normalized_changed = _without_unspecified_reasoning_effort(
        request_kwargs,
        dropped=dropped,
    )
    if normalized_changed:
        _trace_unspecified_reasoning_effort_normalized(request_kwargs, dropped)
    capability = _reasoning_capability_for_request(request_kwargs, _reasoning_registry())
    if capability is None:
        return normalized if normalized_changed and isinstance(normalized, dict) else None
    mapped, changed = _map_reasoning_fields(normalized, capability)
    if changed and isinstance(mapped, dict):
        return mapped
    return normalized if normalized_changed and isinstance(normalized, dict) else None


def _trace_unspecified_reasoning_effort_normalized(
    request_kwargs: dict,
    dropped: list[str],
) -> None:
    from . import trace as _trace_module

    try:
        _trace_module._request_route_trace(
            "reasoning_unspecified_effort_normalized",
            request_kwargs,
            dropped_efforts=dropped,
        )
    except Exception:
        pass


def _without_reasoning_parameters(value: Any) -> Any:
    """Return the same request with every client reasoning parameter removed.

    A route that cannot translate a client reasoning request does not need one:
    the model keeps its provider default thinking behavior while the client's
    ``reasoning``/``reasoning_effort`` fields and the Messages wire's
    ``output_config.effort`` are the only part of the request the upstream
    rejected. Return the original object when there is nothing to remove, so
    callers can treat identity as "no change".
    """

    if not isinstance(value, dict):
        return value

    changed = False
    updated: dict[Any, Any] = {}
    for key, item in value.items():
        if key in {"reasoning_effort", "reasoning"}:
            changed = True
            continue
        if key == "output_config" and isinstance(item, dict):
            # Claude clients on the Messages wire state depth as
            # ``output_config.effort``; the rest of the config is not reasoning
            # and has to survive the strip.
            if "effort" not in item:
                updated[key] = item
                continue
            changed = True
            remaining = {k: v for k, v in item.items() if k != "effort"}
            if remaining:
                updated[key] = remaining
            continue
        if key in {"extra_body", "litellm_params"} and isinstance(item, dict):
            stripped = _without_reasoning_parameters(item)
            if stripped is not item:
                changed = True
                updated[key] = stripped
                continue
        updated[key] = item
    return (updated if changed else value)


def _request_has_reasoning_parameters(request_kwargs: Any) -> bool:
    if not isinstance(request_kwargs, dict):
        return False
    return _without_reasoning_parameters(request_kwargs) is not request_kwargs


# Google's OpenAI-compatible surface takes the native thinking configuration
# under an ``extra_body.google`` namespace, and Gemini 3 relays that cannot map
# an aliased model through their own OpenAI reasoning table still honor it.
_GOOGLE_THINKING_CONFIG_MODE = "google_thinking_level"
_REASONING_STRIP_MODE = "strip"
_GOOGLE_THINKING_LEVELS = ("minimal", "low", "medium", "high", "xhigh")


def _request_reasoning_level(request_kwargs: Any) -> str | None:
    """Return the client's canonical reasoning level from any request shape."""

    if not isinstance(request_kwargs, dict):
        return None
    level = _canonical_reasoning_level(request_kwargs.get("reasoning_effort"))
    if level is not None:
        return level
    reasoning = request_kwargs.get("reasoning")
    if isinstance(reasoning, dict):
        level = _canonical_reasoning_level(reasoning.get("effort"))
        if level is not None:
            return level
    output_config = request_kwargs.get("output_config")
    if isinstance(output_config, dict):
        level = _canonical_reasoning_level(output_config.get("effort"))
        if level is not None:
            return level
    for container_key in ("extra_body", "litellm_params"):
        container = request_kwargs.get(container_key)
        if not isinstance(container, dict):
            continue
        level = _canonical_reasoning_level(container.get("reasoning_effort"))
        if level is not None:
            return level
        nested = container.get("reasoning")
        if isinstance(nested, dict):
            level = _canonical_reasoning_level(nested.get("effort"))
            if level is not None:
                return level
        nested_config = container.get("output_config")
        if isinstance(nested_config, dict):
            level = _canonical_reasoning_level(nested_config.get("effort"))
            if level is not None:
                return level
    return None


def _with_google_thinking_level(request_kwargs: dict) -> dict | None:
    """Translate the client's reasoning level into the native Google shape.

    The rejected OpenAI fields are removed in the same pass.  A client that
    already chose a native thinking configuration keeps it untouched.

    Relays built on the OpenAI-SDK convention merge a literal ``extra_body``
    field themselves, while litellm flattens its own ``extra_body`` kwarg into
    top-level body fields.  Nesting the Google namespace once inside that kwarg
    is what makes the gateway actually see the thinking configuration; a
    top-level ``google`` key is ignored there.
    """

    if not isinstance(request_kwargs, dict):
        return None
    level = _request_reasoning_level(request_kwargs)
    if level is None:
        return None
    capability = _reasoning_capability_for_request(request_kwargs, _reasoning_registry())
    if capability is None:
        supported = _GOOGLE_THINKING_LEVELS[:-1]
    else:
        supported = tuple(level for level in _served_reasoning_levels(capability) if level in _GOOGLE_THINKING_LEVELS)
    thinking_level = _clamp_reasoning_level(level, supported)
    if thinking_level is None:
        return None
    stripped = _without_reasoning_parameters(request_kwargs)
    if not isinstance(stripped, dict):
        return None
    updated = dict(stripped)
    extra_body = updated.get("extra_body")
    extra_body = dict(extra_body) if isinstance(extra_body, dict) else {}
    gateway_body = extra_body.get("extra_body")
    gateway_body = dict(gateway_body) if isinstance(gateway_body, dict) else {}
    google = gateway_body.get("google")
    google = dict(google) if isinstance(google, dict) else {}
    thinking_config = google.get("thinking_config")
    thinking_config = (
        dict(thinking_config) if isinstance(thinking_config, dict) else {}
    )
    if any(
        key in thinking_config for key in ("thinking_level", "thinking_budget")
    ):
        return None
    thinking_config["thinking_level"] = thinking_level
    google["thinking_config"] = thinking_config
    gateway_body["google"] = google
    extra_body["extra_body"] = gateway_body
    updated["extra_body"] = extra_body
    return updated


def _with_model_reasoning_parameter_support(request_kwargs: dict) -> dict | None:
    """Normalize client reasoning fields for a route learned to refuse them."""

    from . import routing as _routing_module

    if not _request_has_reasoning_parameters(request_kwargs):
        return None
    state = _routing_module._reasoning_parameters_compat_cached(request_kwargs)
    if not isinstance(state, dict):
        return None
    mode = state.get("mode")
    applied: dict | None = None
    if mode == _GOOGLE_THINKING_CONFIG_MODE:
        applied = _with_google_thinking_level(request_kwargs)
    if applied is None:
        applied = _without_reasoning_parameters(request_kwargs)
        mode = _REASONING_STRIP_MODE
    if not isinstance(applied, dict) or applied is request_kwargs:
        return None
    _routing_module._trace_reasoning_parameters_compat_applied(
        applied,
        mode=mode,
    )
    return applied


def _mark_reasoning_parameters_compat_retry(retry_kwargs: dict) -> dict:
    metadata = _request_context_module._request_metadata_dict(
        retry_kwargs, "litellm_metadata"
    )
    retry_metadata = dict(metadata) if metadata else {}
    retry_metadata[
        _routing_module_ref()._REASONING_PARAMETERS_COMPAT_RETRY_METADATA_KEY
    ] = True
    retry_kwargs["litellm_metadata"] = retry_metadata
    return retry_kwargs


def _routing_module_ref():
    from . import routing as _routing_module

    return _routing_module


def _reasoning_parameters_compat_retry_candidates(
    exception: Exception,
    request_kwargs: Any,
) -> list[tuple[str, dict]]:
    """Build the compatible replays for a thinking-configuration rejection.

    The native Google thinking shape keeps the client's requested level and is
    tried first for a Gemini-family upstream; the field-stripping replay keeps
    every other route working with the provider default thinking behavior.
    """

    routing = _routing_module_ref()
    if not isinstance(request_kwargs, dict):
        return []
    if routing._request_attempted_reasoning_parameters_compat_retry(request_kwargs):
        return []
    if not (
        routing._is_reasoning_configuration_unsupported_error(exception)
        or routing._is_reasoning_effort_unsupported_error(exception)
    ):
        return []
    candidates: list[tuple[str, dict]] = []
    model = request_kwargs.get("model")
    if isinstance(model, str) and "gemini" in model.casefold():
        google_kwargs = _with_google_thinking_level(request_kwargs)
        if google_kwargs is not None:
            candidates.append(
                (
                    _GOOGLE_THINKING_CONFIG_MODE,
                    _mark_reasoning_parameters_compat_retry(google_kwargs),
                )
            )
    stripped = _without_reasoning_parameters(request_kwargs)
    if isinstance(stripped, dict) and stripped is not request_kwargs:
        candidates.append(
            (
                _REASONING_STRIP_MODE,
                _mark_reasoning_parameters_compat_retry(dict(stripped)),
            )
        )
    return candidates


__all__ = [
    "_MODEL_LISTING_EFFORTS_KEY",
    "_is_unspecified_reasoning_effort",
    "_without_unspecified_reasoning_effort",
    "_with_model_reasoning_mapping",
    "_with_model_reasoning_parameter_support",
    "_reasoning_parameters_compat_retry_candidates",
    "_request_has_reasoning_parameters",
    "_request_reasoning_level",
    "_without_reasoning_parameters",
    "_with_google_thinking_level",
]
