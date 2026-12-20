"""Context-window metadata for the managed Codex model catalog.

The catalog is a Codex-facing policy surface, not a copy of LiteLLM's public
pricing table.  A route can expose a public alias while pointing at a
provider-qualified model, so metadata is resolved from the configured route
first.  A small bundled registry keeps the feature useful offline; the
registry can refresh from public upstream metadata and persist the latest
records privately for the next run.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import importlib.machinery
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any
import urllib.request
from urllib.parse import urlparse

from ..browser_identity import browser_request_headers
from ..public_names import display_upstream_model, public_name_key
from ..values import positive_int as _positive_int
from .persistence import PersistenceError, atomic_write_json, read_json


UNKNOWN_MODEL_CONTEXT_WINDOW = 500_000
#: The public window this app publishes for GPT-family routes that state none
#: of their own.  It is the policy the bundled GPT records below carry, and it
#: is the floor a relay route keeps when the API catalogue's entry for the same
#: id states a narrower input cap: a relay's ``openai/<id>`` names the wire, not
#: the API product, and its subscription lane can accept more than that entry.
GPT_DEFAULT_CONTEXT_WINDOW = 500_000
DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT = 95

# How far an upstream's stated window must sit from an *inferred* one before the
# inference is read as wrong rather than conservative.  Provider copies of one
# model state ceilings a few percent apart (1,000,000 beside 1,048,576), and that
# is the same window said twice; a copy stating a quarter of it is not the same
# window at all.  Deliberately far from 1.05 and far from 2: this answers "is this
# a different window", never "which of two nearby numbers wins".
_OUTLIER_RATIO = 3.0


def _same_window(left: object, right: object) -> bool:
    """Whether two stated windows are the same window said by two providers.

    Provider copies of one model state ceilings a few percent apart --
    1,000,000 beside 1,048,576 is the same model's window as two services
    publish it -- so equality would read that as disagreement.  ``_OUTLIER_RATIO``
    is the same line the contradiction test draws; this uses it in the other
    direction so the two rules cannot drift apart.
    """

    one = _positive_int(left)
    other = _positive_int(right)
    if one is None or other is None:
        return False
    return max(one, other) / min(one, other) < _OUTLIER_RATIO
DEFAULT_MODEL_CONTEXT_REFRESH_HOURS = 6
MODEL_CONTEXT_CACHE_FILE_NAME = "model-contexts.json"
# Cache spellings retired inside the Codex home.  The cache is this app's
# private metadata, so current releases keep it under the runtime root (never
# in a client directory) and migrate these copies once, newest spelling first.
PREVIOUS_MODEL_CONTEXT_CACHE_FILE_NAMES = (
    "young-router-model-contexts.json",
    "litellm-menu-model-contexts.json",
)
MODEL_CONTEXT_SOURCES = (
    "https://pi.dev/api/models",
    "https://raw.githubusercontent.com/openai/codex/main/codex-rs/models-manager/models.json",
    "https://models.dev/models.json",
    "https://openrouter.ai/api/v1/videos/models",
)
_PI_SOURCE = MODEL_CONTEXT_SOURCES[0]
_CODEX_SOURCE = MODEL_CONTEXT_SOURCES[1]
_VIDEO_SOURCE = MODEL_CONTEXT_SOURCES[3]
SEARCH_TOOL_CAPABILITY_NATIVE = "native"
SEARCH_TOOL_CAPABILITY_BRIDGE = "bridge"
SEARCH_TOOL_CAPABILITY_UNSUPPORTED = "unsupported"
_SOURCE_PRIORITIES = {
    _PI_SOURCE: 40,
    _CODEX_SOURCE: 30,
    MODEL_CONTEXT_SOURCES[2]: 20,
    _VIDEO_SOURCE: 10,
}
_UPSTREAM_MAX_BYTES = 8 * 1024 * 1024
_PI_REASONING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
REASONING_LEVELS = ("none", *_PI_REASONING_LEVELS[1:], "ultra")


def published_reasoning_levels(
    levels: Sequence[str],
    *,
    pi_spelling: bool = False,
) -> list[str]:
    """Render a declared ladder, spelling the disabled step as Pi expects."""

    return list(dict.fromkeys("off" if pi_spelling and level == "none" else level for level in levels))


@dataclass(frozen=True)
class ContextRecord:
    context_window: int
    max_context_window: int
    effective_context_window_percent: int = DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT


@dataclass(frozen=True)
class ReasoningCapability:
    """Codex-facing reasoning levels plus Pi's provider-wire mapping."""

    reasoning: bool | None
    supported_levels: tuple[str, ...]
    default_level: str | None
    thinking_level_map: Mapping[str, str | None] | None = None


def _pi_reasoning_level(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().casefold()
    if normalized == "none":
        normalized = "off"
    return normalized if normalized in _PI_REASONING_LEVELS else None


def _codex_reasoning_level(value: object) -> str | None:
    if isinstance(value, str) and value.strip().casefold() == "ultra":
        return "ultra"
    pi_level = _pi_reasoning_level(value)
    if pi_level is None:
        return None
    return "none" if pi_level == "off" else pi_level


def _thinking_level_map(value: object) -> dict[str, str | None] | None:
    if not isinstance(value, Mapping):
        return None
    result: dict[str, str | None] = {}
    for raw_level, raw_mapped in value.items():
        level = _pi_reasoning_level(raw_level)
        if level is None or (raw_mapped is not None and not isinstance(raw_mapped, str)):
            continue
        mapped = raw_mapped.strip() if isinstance(raw_mapped, str) else None
        if mapped or raw_mapped is None:
            result[level] = mapped
    return result


def _supported_levels_from_payload(value: object) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return ()
    supported: set[str] = set()
    for item in value:
        raw_level = item.get("effort") if isinstance(item, Mapping) else item
        level = _codex_reasoning_level(raw_level)
        if level is not None:
            supported.add(level)
    return tuple(level for level in REASONING_LEVELS if level in supported)


def _reasoning_fields_from_payload(value: Mapping[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    reasoning = value.get("reasoning")
    if isinstance(reasoning, bool):
        fields["reasoning"] = reasoning

    raw_map = value.get("thinking_level_map")
    if raw_map is None and "thinkingLevelMap" in value:
        raw_map = value.get("thinkingLevelMap")
    thinking_map = _thinking_level_map(raw_map)
    if thinking_map is not None:
        fields["thinking_level_map"] = thinking_map

    raw_supported = (
        value.get("supported_reasoning_levels")
        if "supported_reasoning_levels" in value
        else value.get("supportedReasoningLevels")
    )
    if isinstance(raw_supported, Sequence) and not isinstance(raw_supported, (str, bytes, bytearray)):
        fields["supported_reasoning_levels"] = list(_supported_levels_from_payload(raw_supported))

    default_level = _codex_reasoning_level(
        value.get("default_reasoning_level")
        if "default_reasoning_level" in value
        else value.get("defaultReasoningLevel")
    )
    if default_level is not None:
        fields["default_reasoning_level"] = default_level
    return fields


def _stated_reasoning_fields(value: object) -> dict[str, Any] | None:
    """The reasoning fields one upstream catalog stated, normalized for the cache.

    A catalog's reading is stored in the same shape a public profile uses, so
    ``_reasoning_capability`` reads both through one parser.  A reading with no
    ladder is not a statement about the route's levels and is left out.
    """

    if not isinstance(value, Mapping):
        return None
    fields = _reasoning_fields_from_payload(value)
    if not fields.get("supported_reasoning_levels"):
        return None
    fields["reasoning"] = True
    return fields


def _input_modalities(value: Mapping[str, Any]) -> list[Any]:
    """Pi, Codex and models.dev describe inputs separately from generation."""

    architecture = value.get("architecture")
    modalities = value.get("modalities")
    for items in (
        value.get("input_modalities"),
        architecture.get("input_modalities") if isinstance(architecture, Mapping) else None,
        modalities.get("input") if isinstance(modalities, Mapping) else None,
        value.get("input"),
    ):
        if isinstance(items, list) and items:
            return items
    return []


def _vision_from_payload(value: Mapping[str, Any]) -> bool | None:
    flags = [value.get(key) for key in ("supports_vision", "supports_responses_image_input")]
    stated = [flag for flag in flags if isinstance(flag, bool)]
    if stated:
        return all(stated)
    inputs = {item.strip().casefold() for item in _input_modalities(value) if isinstance(item, str)}
    return "image" in inputs if inputs & {"text", "image"} else None


def _image_model_metadata_from_payload(value: Mapping[str, Any]) -> dict[str, Any]:
    """Extract the bounded public image-model contract from a catalog record.

    A cache entry carries the contract the normalizer wrote, and the fields it
    was derived from (``modalities``, ``architecture``) are not part of it, so
    a reload returns that stored contract rather than deriving it again from
    fields the cache no longer holds.
    """

    stored = value.get("image_model_metadata")
    if isinstance(stored, Mapping):
        return _image_metadata_contract(stored)
    architecture = value.get("architecture")
    architecture = architecture if isinstance(architecture, Mapping) else {}
    modalities = value.get("modalities")
    modalities = modalities if isinstance(modalities, Mapping) else {}
    output_modalities = architecture.get("output_modalities", modalities.get("output"))
    if not isinstance(output_modalities, list):
        output_modalities = []
    model_type = str(value.get("type") or "").strip().lower()
    is_image = (
        model_type == "image"
        or "image" in {str(item).strip().lower() for item in output_modalities}
        or "image" in str(architecture.get("modality") or "").lower().split("->")[-1]
    )
    if not is_image:
        return {}
    return _image_metadata_contract(value)


def payload_states_video_generation(value: Mapping[str, Any]) -> bool:
    """Whether a catalog record says this model generates video.

    Video has no separate contract here; the record keeps one boolean so a
    picker filter can read the modality without re-parsing fields the cache no
    longer holds.  Both the raw catalog shape (``architecture``/``modalities``)
    and the normalized cache record (``generates_video``) answer it.
    """

    if value.get("generates_video") is True:
        return True
    if str(value.get("type") or "").strip().lower() == "video":
        return True
    architecture = value.get("architecture")
    architecture = architecture if isinstance(architecture, Mapping) else {}
    modalities = value.get("modalities")
    modalities = modalities if isinstance(modalities, Mapping) else {}
    for outputs in (architecture.get("output_modalities"), modalities.get("output"), value.get("output_modalities")):
        if not isinstance(outputs, list):
            continue
        for item in outputs:
            kind = item.get("type") if isinstance(item, Mapping) else item
            if str(kind).strip().lower() == "video":
                return True
    return "video" in str(architecture.get("modality") or "").lower().split("->")[-1]


def _image_metadata_contract(value: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one image-model contract, whether derived or already stored.

    A derived contract reads its modalities from ``architecture``/``modalities``;
    a stored one states ``input_modalities``/``output_modalities`` itself, and
    that statement is the one a reload must return.
    """

    architecture = value.get("architecture")
    architecture = architecture if isinstance(architecture, Mapping) else {}
    modalities = value.get("modalities")
    modalities = modalities if isinstance(modalities, Mapping) else {}
    input_modalities = _input_modalities(value)
    output_modalities = value.get("output_modalities", architecture.get("output_modalities", modalities.get("output")))
    if not isinstance(output_modalities, list):
        output_modalities = []
    metadata: dict[str, Any] = {"type": "image"}
    for key, items in (("input_modalities", input_modalities), ("output_modalities", output_modalities)):
        normalized = [
            str(item).strip()
            for item in items[:16]
            if isinstance(item, str) and item.strip()
        ]
        if normalized:
            metadata[key] = normalized
    supported = value.get("supported_parameters")
    if isinstance(supported, list):
        normalized = list(dict.fromkeys(
            str(item).strip()
            for item in supported[:128]
            if isinstance(item, str) and item.strip()
        ))
        if normalized:
            metadata["supported_parameters"] = normalized
    defaults = value.get("default_parameters")
    if isinstance(defaults, Mapping):
        safe_defaults = {
            str(key).strip(): item
            for key, item in list(defaults.items())[:64]
            if isinstance(key, str)
            and key.strip()
            and (isinstance(item, (str, int, float, bool)) or item is None)
        }
        if safe_defaults:
            metadata["default_parameters"] = safe_defaults
    for key in ("id", "canonical_slug", "canonical_model_id", "name", "last_updated"):
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            metadata[key] = item.strip()
    # A stored contract carries the snake-case key written below, while the
    # catalog record it was derived from states ``inputLimits``; reading only
    # one spelling drops the limits on the next cache reload.
    input_limits = value.get("input_limits")
    if input_limits is None and "inputLimits" in value:
        input_limits = value.get("inputLimits")
    if isinstance(input_limits, Mapping):
        safe_limits: dict[str, Any] = {}
        for key, item in list(input_limits.items())[:16]:
            if isinstance(key, str) and key.strip() and isinstance(item, (str, int, float, bool)):
                safe_limits[key.strip()] = item
        if safe_limits:
            metadata["input_limits"] = safe_limits
    return metadata


def _record(
    context_window: int,
    max_context_window: int | None = None,
    *,
    source: str = "bundled",
    priority: int = 10,
) -> dict[str, Any]:
    context = int(context_window)
    maximum = max(context, int(max_context_window or context))
    return {
        "context_window": context,
        "max_context_window": maximum,
        "effective_context_window_percent": DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT,
        "source": source,
        "priority": priority,
    }


# These are the policy values used when the process is offline.  GPT routes
# default to a 500k public window, which Codex's 95% effective display shows
# as about 475k; an explicit route window always wins.  A route pointed at the
# provider's own API keeps the downloaded profile, while a relay route keeps
# this policy as its floor (see ``_relay_gpt_window``).  Other current Young
# Router routes use the provider limits as their starting policy and can be
# refreshed below.
_BUNDLED_RECORDS: dict[str, dict[str, Any]] = {
    "gpt-5.6": _record(GPT_DEFAULT_CONTEXT_WINDOW, priority=25),
    "gpt-5.6-sol": _record(GPT_DEFAULT_CONTEXT_WINDOW, priority=25),
    "gpt-5.6-terra": _record(GPT_DEFAULT_CONTEXT_WINDOW, priority=25),
    "gpt-5.6-luna": _record(GPT_DEFAULT_CONTEXT_WINDOW, priority=25),
    "gpt-5.5": _record(GPT_DEFAULT_CONTEXT_WINDOW, priority=25),
    "gpt-5.2": _record(GPT_DEFAULT_CONTEXT_WINDOW, priority=25),
    "gemini-3.1-pro-preview": _record(1_048_576),
    "gemini-3.1-flash-lite": _record(1_048_576),
    "gemini-3.1-flash-lite-preview": _record(1_048_576),
    "gemini-3.1-flash-image": _record(65_536),
    "claude-fable-5": _record(1_000_000),
    "claude-sonnet-5": _record(1_000_000),
    "claude-opus-5": _record(1_000_000),
    "glm-5.3": _record(1_000_000),
    # ``glm-5.3-flash`` is served by relays that only think at the top of the
    # dial, and the ladder the registry would otherwise answer with is a
    # third party's: no record states this route, so a suffix match against
    # other providers' ``.../glm-5.3-flash`` entries is what ``high`` came
    # from.  Measured 2026-11-07 on the native Responses wire with tools, both
    # deployments of the group (api.sisct2.xyz, new.youyangai.top):
    # ``effort=high`` produced a reasoning item on 1 of 16 short turns and
    # ``effort=max`` on 19 of 21 -- and a turn without one reported
    # ``output_tokens_details.reasoning_tokens: 0``, so the upstream answered
    # without thinking and nothing was dropped on this side.  ``high`` on this
    # route is therefore stated as what it really selects.  ``low`` is kept
    # because it is where a request that asked for no thinking lands: every
    # level above it maps to ``max``, and ``off``/``minimal`` clamp onto the
    # only tier that turns thinking off.
    "glm-5.3-flash": {
        **_record(1_000_000, priority=45),
        "reasoning": True,
        "thinking_level_map": {
            "off": None,
            "minimal": None,
            "low": "low",
            "medium": None,
            "high": "max",
            "xhigh": None,
            "max": "max",
        },
    },
    "kimi-k3": _record(262_144, 1_048_576, priority=25),
    "k3-256k": _record(262_144, priority=25),
    "gpt-image-2": _record(65_536),
}
_BUNDLED_ALIASES = {
    "gemini-3.1-pro": "gemini-3.1-pro-preview",
}

_GPT_FAMILY_MODEL_RE = re.compile(r"^gpt-[0-9]", re.IGNORECASE)


def gpt_family_model_name(value: object) -> bool:
    """Return whether a model name belongs to the GPT family.

    The digit after the ``gpt-`` prefix keeps this narrow: ``gpt-5.6-sol``
    and ``gpt-4.1`` match, while image families such as ``gpt-image-2`` do
    not. Keep this aligned with ``_codex_gpt_family_model_name`` in
    ``young_router.proxy.responses_request``, which owns the request-time rule.
    """

    if not isinstance(value, str):
        return False
    return bool(_GPT_FAMILY_MODEL_RE.match(value.strip()))


def _api_base_host(value: object) -> str:
    if not isinstance(value, str):
        return ""
    parsed = urlparse(value.strip())
    return (parsed.hostname or "").strip().casefold()


def _record_from_payload(value: object, *, source: str, priority: int) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    limits = value.get("limit")
    limits = limits if isinstance(limits, Mapping) else {}
    context = (
        _positive_int(value.get("context_window"))
        or _positive_int(value.get("contextWindow"))
        or _positive_int(limits.get("context"))
    )
    maximum = _positive_int(value.get("max_context_window"))
    if maximum is None:
        maximum = _positive_int(value.get("max_input_tokens")) or _positive_int(limits.get("input"))
    if context is None:
        context = maximum
    image_metadata = _image_model_metadata_from_payload(value)
    video_generation = payload_states_video_generation(value)
    context_known = context is not None
    if context is None and not (image_metadata or video_generation):
        return None
    # A generator with no stated window has no window to publish.  The public
    # catalogs state ``limit.context: 0`` for ``gpt-image-2.5-flare`` and its
    # siblings -- they are cogs with no conversation to hold -- and folding
    # that into the unknown-model placeholder published 500,000 as if pi.dev
    # had said it, on the pane's 公开上下文 and in the catalog Codex compacts
    # against.  ``0`` is the whole statement here, so the record keeps it and
    # every surface reads "no window" instead of a number nobody declared.
    # A text record that states nothing still falls back, exactly as before.
    if (image_metadata or video_generation) and not context_known:
        record: dict[str, Any] = {
            "context_window": 0,
            "max_context_window": 0,
            "effective_context_window_percent": DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT,
            "source": source,
            "priority": 0,
            **_reasoning_fields_from_payload(value),
        }
        if image_metadata:
            record["image_model_metadata"] = image_metadata
        if video_generation:
            record["generates_video"] = True
        return record
    context = context or UNKNOWN_MODEL_CONTEXT_WINDOW
    maximum = max(context, maximum or context)
    percent = _positive_int(value.get("effective_context_window_percent"))
    if percent is None or percent > 100:
        percent = DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT
    auto_compact = _positive_int(value.get("auto_compact_token_limit"))
    result: dict[str, Any] = {
        "context_window": context,
        "max_context_window": maximum,
        "effective_context_window_percent": percent,
        "source": source,
        "priority": priority if context_known else 0,
    }
    if auto_compact is not None:
        result["auto_compact_token_limit"] = auto_compact
    if image_metadata:
        result["image_model_metadata"] = image_metadata
    if video_generation:
        result["generates_video"] = True
    vision = _vision_from_payload(value)
    if vision is not None:
        result["supports_vision"] = vision
    result.update(_reasoning_fields_from_payload(value))
    return result


def _pi_source_records(payload: object, *, source: str, priority: int) -> dict[str, dict[str, Any]]:
    """Extract Pi's provider-qualified agent profiles without conflating routes."""

    result: dict[str, dict[str, Any]] = {}
    if not isinstance(payload, Mapping):
        return result
    for raw_provider, models in payload.items():
        if not isinstance(raw_provider, str) or not raw_provider.strip():
            continue
        if not isinstance(models, Mapping):
            continue
        provider = raw_provider.strip().casefold()
        for item in models.values():
            if not isinstance(item, Mapping):
                continue
            model_id = item.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                continue
            record = _record_from_payload(item, source=source, priority=priority)
            if record is not None:
                result[f"{provider}/{model_id.strip().casefold()}"] = record
    return result


def _source_records(payload: object, *, source: str, priority: int) -> dict[str, dict[str, Any]]:
    """Extract provider-neutral or Codex model records from an upstream JSON document."""

    if source == _PI_SOURCE:
        return _pi_source_records(payload, source=source, priority=priority)
    if source == _VIDEO_SOURCE and isinstance(payload, Mapping):
        payload = {"models": payload.get("data")}
    result: dict[str, dict[str, Any]] = {}
    if isinstance(payload, Mapping):
        # models.dev/models.json is a flat ``provider/model`` map.
        # Accept the nested provider form as well for compatible mirrors.
        nested_models = any(
            isinstance(value, Mapping) and isinstance(value.get("models"), Mapping)
            for value in payload.values()
        )
        if nested_models:
            for raw_provider, provider in payload.items():
                if not isinstance(raw_provider, str) or not isinstance(provider, Mapping):
                    continue
                models = provider.get("models")
                if not isinstance(models, Mapping):
                    continue
                for raw_id, item in models.items():
                    if not isinstance(raw_id, str) or not isinstance(item, Mapping):
                        continue
                    model_id = str(item.get("id") or raw_id).strip()
                    record = _record_from_payload(item, source=source, priority=priority)
                    if record is not None:
                        result[f"{raw_provider.strip().casefold()}/{model_id.casefold()}"] = record
            return result
        if isinstance(payload.get("models"), Sequence) and not isinstance(payload.get("models"), (str, bytes, bytearray)):
            for item in payload["models"]:
                if not isinstance(item, Mapping):
                    continue
                model_id = item.get("slug") or item.get("id") or item.get("model")
                if not isinstance(model_id, str) or not model_id.strip():
                    continue
                record = _record_from_payload(item, source=source, priority=priority)
                if record is not None:
                    result[model_id.strip().casefold()] = record
            return result
        for raw_id, item in payload.items():
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            record = _record_from_payload(item, source=source, priority=priority)
            if record is not None:
                result[raw_id.strip().casefold()] = record
    return result


def _merge_records(target: dict[str, dict[str, Any]], incoming: Mapping[str, Mapping[str, Any]]) -> None:
    for raw_id, record in incoming.items():
        model_id = str(raw_id).strip().casefold()
        if not model_id:
            continue
        current = target.get(model_id)
        priority = _positive_int(record.get("priority")) or 0
        current_priority = _positive_int(current.get("priority")) if isinstance(current, Mapping) else None
        if current is None:
            target[model_id] = dict(record)
            continue

        merged = dict(current)
        if priority >= (current_priority or 0):
            merged.update(record)

        # A hard-limit source can win the context fields while carrying no
        # provider-specific policy. Keep each stated capability independently.
        for key in (
            "supports_vision",
            "reasoning",
            "thinking_level_map",
            "supported_reasoning_levels",
            "default_reasoning_level",
        ):
            if key in record and (
                key not in current or priority >= (current_priority or 0)
            ):
                merged[key] = record[key]
        current_image = current.get("image_model_metadata") if isinstance(current, Mapping) else None
        incoming_image = record.get("image_model_metadata")
        if isinstance(incoming_image, Mapping):
            merged_image = dict(current_image) if isinstance(current_image, Mapping) else {}
            for key, value in incoming_image.items():
                merged_image.setdefault(key, value)
            if merged_image:
                merged["image_model_metadata"] = merged_image
        if record.get("generates_video") is True:
            merged["generates_video"] = True
        target[model_id] = merged


def _candidate_ids(value: str) -> list[str]:
    raw = value.strip().casefold()
    if not raw:
        return []
    for separator in ("@",):
        if separator in raw:
            raw = raw.split(separator, 1)[0]
    if raw.startswith("models/"):
        raw = raw[7:]
    candidates: list[str] = [raw]
    if "." in raw and "/" not in raw:
        candidates.append(raw.split(".", 1)[1])
    parts = raw.split("/")
    for index in range(1, len(parts)):
        candidates.append("/".join(parts[index:]))
    if parts:
        candidates.append(parts[-1])
    # Bare provider aliases are common in LiteLLM model parameters.
    if raw.startswith("openai."):
        candidates.append(raw[7:])
    unique: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        candidate = candidate.strip()
        if candidate and candidate not in seen:
            seen.add(candidate)
            unique.append(candidate)
    return unique


def _modality_name_candidates(model_ids: Sequence[str] | str) -> list[str]:
    """Candidate model names with the camel-case family boundary restored.

    Providers frequently export ids such as ``MF-MuseImage2`` and
    ``MF-SeedAudio-1.5-Video``.  Lowercasing first erases the boundary which
    distinguishes ``MuseImage`` from ``MuseVideo``, so modality checks split
    it before reading either the original or its normalized spelling.
    """

    names = [model_ids] if isinstance(model_ids, str) else list(model_ids)
    candidates: list[str] = []
    for value in names:
        if not isinstance(value, str):
            continue
        split = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", value.strip())
        candidates.extend(_candidate_ids(value))
        candidates.extend(_candidate_ids(split))
    return list(dict.fromkeys(candidates))


# Video-generation product families the bundled tables may not carry yet.
# A station's model list can name a video model before LiteLLM's cost map or
# the public catalogs learn it (``MAGI-2``, ``vidu-q4``, ``gemini-omni-1.2-flash``),
# and asking its chat wires would report a working video route as unreachable.
# Only family names whose products are video-only are listed; a chat model
# that merely talks about video is not matched.
_BUNDLED_VIDEO_GENERATION_NAME_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    r"magi(?:[-_.:]|\d|$)"
    r"|vidu-q\d+(?:[-_.:]|$)"
    r"|gemini-omni(?:[-_.:]|$)"
    r"|kk-muse-\d+s(?:[-_.:]|$)"
    r"|muse-(?:video|podcast)(?:[-_.:]|\d|$)"
    r"|musevideo(?:[-_.:]|\d|$)"
    r"|minimax-h3(?:[-_.:(]|\d|$)"
    r"|omni-(?:fast|v2v)(?:[-_.:]|$)"
    r"|seedance(?:[-_.:]|\d|$)"
    r"|kling(?:[-_.:]|\d|$)"
    r"|grok-imagine-video(?:[-_.:]|\d|$)"
    r"|wan\d+(?:\.\d+)?-video(?:[-_.:]|\d|$)"
    r"|happywan(?:[-_.:]|$)"
    r"|sora(?:[-_.:]|\d|$)"
    r"|veo\d*(?:[-_.:]|\d|$)"
    r"|hailuo(?:[-_.:]|\d|$)"
    r"|cogvideo(?:[-_.:]|\d|$)"
    r")",
    re.IGNORECASE,
)
_BUNDLED_IMAGE_GENERATION_NAME_RE = re.compile(
    r"(?<![a-z0-9])(?:muse[-_]?image)(?:[-_.:(]|\d|$)",
    re.IGNORECASE,
)
_BUNDLED_AUDIO_GENERATION_NAME_RE = re.compile(
    r"(?<![a-z0-9])(?:seed[-_]?audio)(?:[-_.:(]|\d|$)",
    re.IGNORECASE,
)


def _name_states_video_generation(model_ids: Sequence[str] | str) -> bool:
    """Whether one of these ids names a bundled video-generation family."""

    names = [model_ids] if isinstance(model_ids, str) else list(model_ids)
    for model_id in names:
        for candidate in _modality_name_candidates(str(model_id)):
            if _BUNDLED_VIDEO_GENERATION_NAME_RE.search(candidate):
                return True
    return False


def _name_states_image_generation(model_ids: Sequence[str] | str) -> bool:
    """Whether one of these ids names a bundled image-generation family."""

    return any(
        _BUNDLED_IMAGE_GENERATION_NAME_RE.search(candidate)
        for candidate in _modality_name_candidates(model_ids)
    )


def _name_states_audio_generation(model_ids: Sequence[str] | str) -> bool:
    """Whether one of these ids names a bundled audio-generation family."""

    return any(
        _BUNDLED_AUDIO_GENERATION_NAME_RE.search(candidate)
        for candidate in _modality_name_candidates(model_ids)
    )


def _litellm_states_audio_generation(model_ids: Sequence[str] | str) -> bool:
    """Whether LiteLLM's cost map calls one of these ids an audio generator."""

    return litellm_mode(model_ids) == "audio_generation"


def _image_generator_keys(model_id: object) -> list[str]:
    """The identity forms one model id is remembered under.

    Deliberately *not* ``_candidate_ids``: that name list exists to find catalog
    profiles and includes a version split (``gpt-5.6`` -> ``6``) for Bedrock's
    ``provider.alias`` spelling, which would file ``gpt-image-2.6-flare`` under
    ``6-flare`` as well.  A probe finding is a statement about one model, so it
    is remembered under its own spelling with and without the adapter prefix.
    """

    if not isinstance(model_id, str):
        return []
    raw = model_id.strip().casefold()
    if not raw:
        return []
    keys = [raw]
    if "/" in raw:
        stripped = raw.split("/", 1)[1].strip()
        if stripped:
            keys.append(stripped)
    return list(dict.fromkeys(keys))


def _context_window_policy(record: Mapping[str, Any]) -> tuple[int, int, int]:
    context = int(record["context_window"])
    maximum = int(record.get("max_context_window") or context)
    percent = int(
        record.get(
            "effective_context_window_percent",
            DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT,
        )
    )
    return context, maximum, percent


def _suffix_match_keys(records: Mapping[str, Mapping[str, Any]], candidates: Sequence[str]) -> set[str]:
    """The record keys that end with one of the candidates.

    The decision is the same comparison the plain scan made: the key's last
    path segment equals a candidate, or the key ends with ``/<candidate>``.
    Every key that can satisfy either test has a last segment equal to a
    candidate or to a candidate's own last segment, so the run only looks at
    those keys instead of at every record.  The record's own tail index is
    reused when the mapping carries one, because a snapshot resolves the same
    hundreds of records once per public model.
    """

    if isinstance(records, RecordLookupIndex):
        return _suffix_match_keys_from_tails(records.record_tail_index(), candidates)
    grouped: dict[str, list[str]] = {}
    for key in records:
        grouped.setdefault(key.rsplit("/", 1)[-1], []).append(key)
    return _suffix_match_keys_from_tails(
        {tail: tuple(keys) for tail, keys in grouped.items()}, candidates
    )


def _suffix_match_keys_from_tails(
    tails: Mapping[str, Sequence[str]], candidates: Sequence[str]
) -> set[str]:
    """The keys ending with a candidate, given keys grouped by their tail."""

    matched: set[str] = set()
    for candidate in candidates:
        # The key's own tail names the candidate.
        matched.update(tails.get(candidate, ()))
        # The candidate is a path suffix of the key; a multi-segment candidate
        # keeps the same tail, so the same group answers this test.
        for key in tails.get(candidate.rsplit("/", 1)[-1], ()):
            if key.endswith(f"/{candidate}"):
                matched.add(key)
    return matched


class RecordLookupIndex(dict):
    """The record map plus the indexes its lookups reuse across calls.

    Subclassing the mapping keeps every existing reader and writer of
    ``registry._records`` working, while the indexes are rebuilt whenever the
    records change.  Every mutator below clears them, so a writer this module
    does not own -- a test, a future source -- cannot leave a lookup answering
    from records the map no longer holds; ``invalidate_tail_index`` is kept as
    the name the loader already calls.

    ``_records`` is the model catalog: the projection walks every entry, and a
    pane resolves image metadata once per route, so a lookup that scans it is a
    scan repeated hundreds of times per edit.  These indexes turn those scans
    into a few dictionary reads while keeping the answers -- including which
    record wins a tie -- exactly the ones the ordered scans produced.
    """

    tail_index: dict[str, tuple[str, ...]] | None = None
    position_index: dict[str, int] | None = None
    image_index: tuple[tuple[int, str, int], ...] | None = None
    image_tails: dict[str, tuple[tuple[int, str, int], ...]] | None = None

    # -- mutation: every index is stale as soon as the map changes -----------
    def _invalidate(self) -> None:
        self.tail_index = None
        self.position_index = None
        self.image_index = None
        self.image_tails = None

    def __setitem__(self, key: object, value: object) -> None:
        super().__setitem__(key, value)  # type: ignore[index]
        self._invalidate()

    def __delitem__(self, key: object) -> None:
        super().__delitem__(key)  # type: ignore[arg-type]
        self._invalidate()

    def update(self, *args: object, **kwargs: object) -> None:
        super().update(*args, **kwargs)  # type: ignore[arg-type]
        self._invalidate()

    def setdefault(self, key: object, default: object = None) -> object:
        present = key in self
        value = super().setdefault(key, default)  # type: ignore[arg-type]
        if not present:
            self._invalidate()
        return value

    def pop(self, key: object, *default: object) -> object:
        if key in self:
            value = super().pop(key, *default)  # type: ignore[arg-type]
            self._invalidate()
            return value
        return super().pop(key, *default)  # type: ignore[arg-type]

    def popitem(self) -> tuple[object, object]:
        item = super().popitem()
        self._invalidate()
        return item

    def clear(self) -> None:
        super().clear()
        self._invalidate()

    # -- the indexes ---------------------------------------------------------
    def record_tail_index(self) -> dict[str, tuple[str, ...]]:
        if self.tail_index is None:
            grouped: dict[str, list[str]] = {}
            for key in self:
                grouped.setdefault(key.rsplit("/", 1)[-1], []).append(key)
            self.tail_index = {tail: tuple(keys) for tail, keys in grouped.items()}
        return self.tail_index

    def invalidate_tail_index(self) -> None:
        self._invalidate()

    def record_position_index(self) -> dict[str, int]:
        """Each key's place in the records' own order, which breaks ties."""

        if self.position_index is None:
            self.position_index = {key: index for index, key in enumerate(self)}
        return self.position_index

    def records_in_order(self, keys: "set[str] | frozenset[str]") -> list[str]:
        """``keys`` as the records themselves are ordered."""

        positions = self.record_position_index()
        return sorted((key for key in keys if key in positions), key=positions.__getitem__)

    def image_records(self) -> tuple[tuple[int, str, int], ...]:
        """``(position, key, priority)`` for each record that states image metadata."""

        if self.image_index is None:
            entries: list[tuple[int, str, int]] = []
            for index, (key, record) in enumerate(self.items()):
                if not isinstance(record, Mapping):
                    continue
                if not isinstance(record.get("image_model_metadata"), Mapping):
                    continue
                entries.append((index, key, _positive_int(record.get("priority")) or 0))
            grouped: dict[str, list[tuple[int, str, int]]] = {}
            for entry in entries:
                grouped.setdefault(entry[1].rsplit("/", 1)[-1], []).append(entry)
            self.image_index = tuple(entries)
            self.image_tails = {tail: tuple(items) for tail, items in grouped.items()}
        return self.image_index

    def image_matches(self, candidates: Sequence[str]) -> dict[str, tuple[int, int]]:
        """``key -> (priority, position)`` for the image records a candidate names.

        The comparison is the one the ordered scan made -- the key equals the
        candidate, or ends with ``/<candidate>`` -- reached through the key's
        own tail.  A key that equals a multi-segment candidate has that
        candidate's last segment as its tail, and a key that ends with
        ``/<candidate>`` has the same tail, so one group answers both tests.
        """

        if not candidates:
            return {}
        self.image_records()
        tails = self.image_tails or {}
        matched: dict[str, tuple[int, int]] = {}
        for candidate in candidates:
            tail = candidate.rsplit("/", 1)[-1]
            for position, key, priority in tails.get(tail, ()):
                if key not in matched and (key == candidate or key.endswith(f"/{candidate}")):
                    matched[key] = (priority, position)
        return matched


#: The fields a record states about a route's thinking, as opposed to its
#: context window.  They travel together because a ladder is one statement:
#: taking them from different provider copies produces a surface no provider
#: describes (``_consensus_reasoning`` is the merge that keeps them honest).
_REASONING_RECORD_KEYS = (
    "reasoning",
    "thinking_level_map",
    "supported_reasoning_levels",
    "default_reasoning_level",
)


def _states_reasoning_levels(record: Mapping[str, Any]) -> bool:
    """Whether a record answers which levels a model serves.

    ``reasoning: true`` alone only says that a model thinks; ``_reasoning_capability``
    supplies Pi's default ladder for it.  A record that enumerates levels is
    answering the ladder question itself rather than leaving it to that
    inference.
    """

    return (
        "supported_reasoning_levels" in record
        or "thinking_level_map" in record
    )


def _consensus_reasoning(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Merge several provider copies of one model into the ladder they share.

    The registry's keys are provider-qualified, so one public model served by
    many providers has many records.  A route asks for the *model*, and a relay
    deployment spells it ``openai/deepseek-v4.1-flash`` -- a wire prefix that
    names no catalog provider -- so the suffix match below has several copies
    and no way to tell which one describes this route.

    Reading the first copy in the cache made that copy's restrictions the
    route's own: the copy that came first for ``deepseek-v4.1-flash`` mapped
    ``low``/``medium`` to ``null``, so the listing offered ``none, high, max``
    for a model whose own vendor (pi.dev's ``deepseek/deepseek-flash``, the same
    "DeepSeek V4.1 Flash") serves ``low``, ``high`` and ``max``.  The answer
    also moved whenever a cache refresh reordered the records.

    The copies are independent statements about the same model, so a level is
    part of the model's ladder when a strict majority of the copies that state
    levels serve it, carrying the value most of them map it to.  A copy that
    states no level map still states the default ladder
    ``_reasoning_capability`` reads for it (the standard levels through
    ``high``), so it votes with that ladder and leaves a level it serves but
    does not map as passed through.  Counting only mapped copies made the
    answer depend on which providers spelled a map out: ``step-5`` has two
    map-less copies serving the default ladder, one copy whose map nulls
    ``low``/``medium`` and one copy serving the full map; the two mapped copies
    alone split every level but ``high``, so the picker offered that one tier.
    A level the majority does not serve is stated as unsupported, so the merged
    record answers exactly the ladder a listing publishes.  Every value here
    comes from a record; nothing is inferred from the model's name or family.
    """

    capabilities = [
        capability
        for capability in (_reasoning_capability(record) for record in records)
        if capability is not None
    ]
    if not capabilities:
        return {}

    defaults = {
        capability.default_level
        for capability in capabilities
        if capability.default_level is not None
    }
    agreed_default = defaults.pop() if len(defaults) == 1 else None

    agreed: dict[str, Any] = {}
    reasoning_values = {capability.reasoning for capability in capabilities}
    if len(reasoning_values) == 1:
        reasoning = reasoning_values.pop()
        if reasoning is not None:
            agreed["reasoning"] = reasoning

    mapped = [capability for capability in capabilities if capability.thinking_level_map]
    # Every copy that states levels is a vote, not only the ones that state a
    # level map: a map-less ``reasoning: true`` copy states the same default
    # ladder a lone route publishes, and excluding it turned a provider's
    # spelled-out restriction into the whole route's ladder.
    voters = [capability for capability in capabilities if capability.supported_levels]
    if not mapped:
        # No copy states a level map; the level statements are the only ones
        # there are, and they merge the same way.
        counts = Counter(
            level for capability in voters for level in capability.supported_levels
        )
        levels = [
            level
            for level in REASONING_LEVELS
            if counts[level] * 2 > len(voters)
        ]
        if levels:
            agreed["supported_reasoning_levels"] = levels
        if agreed_default is not None and agreed_default in levels:
            agreed["default_reasoning_level"] = agreed_default
        return agreed

    ladder: dict[str, Any] = {}
    served_any = False
    served_levels: set[str] = set()
    for level in REASONING_LEVELS:
        serving = [capability for capability in voters if level in capability.supported_levels]
        if len(serving) * 2 <= len(voters):
            ladder[level] = None
            continue
        served_any = True
        served_levels.add(level)
        values = [
            (capability.thinking_level_map or {}).get(level) for capability in serving
        ]
        stated = [value for value in values if value is not None]
        if stated:
            ladder[level] = Counter(stated).most_common(1)[0][0]
        # A served level no copy states a value for stays unstated: that is how
        # a record says the level is passed through as the client sent it.
    if not served_any:
        # Every copy disagrees about every level.  Stating an empty ladder would
        # publish a reasoning control with no steps, so the caller keeps the
        # record it already selected rather than this merge.
        return {}
    agreed["thinking_level_map"] = ladder
    # The selected record's default is replaced along with its ladder, so keep
    # the one every copy agrees on when the merged ladder still serves it.
    if agreed_default is not None and agreed_default in served_levels:
        agreed["default_reasoning_level"] = agreed_default
    return agreed


def _lookup(records: Mapping[str, Mapping[str, Any]], model_id: str) -> dict[str, Any] | None:
    candidates = _candidate_ids(model_id)
    if not candidates:
        return None
    direct_matches: list[tuple[int, int, dict[str, Any]]] = []
    for index, candidate in enumerate(candidates):
        direct = records.get(candidate)
        if isinstance(direct, Mapping):
            direct_matches.append((_positive_int(direct.get("priority")) or 0, -index, dict(direct)))
    direct_match = max(direct_matches, key=lambda item: (item[0], item[1])) if direct_matches else None
    suffix_keys = _suffix_match_keys(records, candidates)
    # Walk the records in their own order so the selected record for a tie is
    # the same one the ordered scan used to produce -- but only the records
    # that can match: the index knows each key's place, so narrowing to the
    # matched keys in that order is the same list without walking the catalog.
    suffix_matches: list[tuple[int, dict[str, Any]]] = []
    ordered_keys: Iterable[str] = (
        records.records_in_order(suffix_keys)
        if isinstance(records, RecordLookupIndex)
        else (key for key in records if key in suffix_keys)
    )
    for key in ordered_keys:
        value = records[key]
        if not isinstance(value, Mapping):
            continue
        suffix_matches.append((_positive_int(value.get("priority")) or 0, dict(value)))
    if suffix_matches:
        top_priority = max(item[0] for item in suffix_matches)
        if direct_match is not None:
            direct_source = direct_match[2].get("source")
            # An exact Codex catalog entry is already a provider-neutral
            # policy decision.  Only let provider-qualified profiles replace
            # the low-confidence bundled alias that caused the lookup to
            # miss an upstream profile in the first place.
            if direct_source != "bundled" or direct_match[0] >= top_priority:
                return direct_match[2]
        top_records = [item[1] for item in suffix_matches if item[0] == top_priority]
        # Provider-qualified copies of the same public model often share a
        # family while advertising slightly different windows. Falling through
        # to the unknown default hides a known 1M-class model as 475k.
        context, maximum, percent = min(_context_window_policy(record) for record in top_records)
        selected = dict(top_records[0])
        selected["context_window"] = context
        selected["max_context_window"] = maximum
        selected["effective_context_window_percent"] = percent
        vision = [r["supports_vision"] for r in top_records if isinstance(r.get("supports_vision"), bool)]
        if vision:
            selected["supports_vision"] = all(vision)
        consensus = _consensus_reasoning(top_records)
        if consensus:
            for key in _REASONING_RECORD_KEYS:
                selected.pop(key, None)
            selected.update(consensus)
        # An empty answer is the merge declining (the copies agree on nothing):
        # the selected record keeps what it states.  Clearing its keys anyway
        # left the route with no reasoning metadata at all.
        return selected
    return direct_match[2] if direct_match is not None else None


def _default_reasoning_level(
    supported_levels: Sequence[str],
    preferred: object = None,
) -> str | None:
    supported = tuple(supported_levels)
    preferred_level = _codex_reasoning_level(preferred)
    if preferred_level in supported:
        return preferred_level
    for candidate in ("medium", "low", "minimal", "high", "xhigh", "max", "ultra", "none"):
        if candidate in supported:
            return candidate
    return None


def _reasoning_capability(record: Mapping[str, Any]) -> ReasoningCapability | None:
    has_reasoning_metadata = any(
        key in record
        for key in (
            "reasoning",
            "thinking_level_map",
            "supported_reasoning_levels",
            "default_reasoning_level",
        )
    )
    if not has_reasoning_metadata:
        return None

    reasoning = record.get("reasoning")
    reasoning = reasoning if isinstance(reasoning, bool) else None
    raw_map = record.get("thinking_level_map")
    thinking_map = _thinking_level_map(raw_map) if isinstance(raw_map, Mapping) else None
    declared = _supported_levels_from_payload(record.get("supported_reasoning_levels"))

    if reasoning is False:
        supported = ("none",)
    elif thinking_map is not None:
        supported_pi: list[str] = []
        for level in _PI_REASONING_LEVELS:
            mapped = thinking_map.get(level)
            if mapped is None and level in thinking_map:
                continue
            if level in {"xhigh", "max"} and level not in thinking_map:
                continue
            supported_pi.append(level)
        supported = tuple("none" if level == "off" else level for level in supported_pi)
        if "supported_reasoning_levels" in record:
            supported = tuple(level for level in declared if level in supported)
    else:
        if "supported_reasoning_levels" in record:
            supported = declared
        elif reasoning is True:
            # Pi's default contract exposes the standard levels through high;
            # xhigh/max require explicit map entries.
            supported = REASONING_LEVELS[:5]
        else:
            return None

    codex_map = (
        {
            ("none" if level == "off" else level): mapped
            for level, mapped in thinking_map.items()
        }
        if thinking_map is not None
        else None
    )
    return ReasoningCapability(
        reasoning=reasoning,
        supported_levels=supported,
        default_level=_default_reasoning_level(
            supported,
            record.get("default_reasoning_level"),
        ),
        thinking_level_map=codex_map,
    )


#: The file ``litellm.model_cost`` is built from, inside LiteLLM's own package.
_COST_MAP_FILE_NAME = "model_prices_and_context_window_backup.json"
#: LiteLLM reads this table from its package instead of the network under either
#: of these, which is what makes reading the file the same answer as importing.
_LOCAL_COST_MAP_ENVS = ("LITELLM_LOCAL_MODEL_COST_MAP", "LITELLM_OFFLINE_MODE")

# ``False`` means "not read yet"; ``None`` means "this install offers no local
# map", which is a fact to remember so the fallback import is not retried for
# every unknown model.
_packaged_cost_map: Mapping[str, Any] | None | bool = False


def _local_cost_map_requested() -> bool:
    return any(os.environ.get(name, "").strip().lower() == "true" for name in _LOCAL_COST_MAP_ENVS)


def _packaged_cost_map_for_this_install() -> Mapping[str, Any] | None:
    """LiteLLM's cost map, read from the file its own package ships.

    Importing LiteLLM to reach ``litellm.model_cost`` measured 2.7 s and a
    244 MB resident peak, paid by Core's first projection of a model the
    profiles do not know -- and the table it produces is this file.  Reading it
    is the same data at 0.01 s; the import stays as the fallback for the one
    install shape this file cannot describe, a map LiteLLM fetched from the
    network because nothing pinned it to the bundled copy.
    """

    global _packaged_cost_map
    cached = _packaged_cost_map
    if cached is not False:
        return cached
    loaded: Mapping[str, Any] | None = None
    if _local_cost_map_requested():
        try:
            # The path finder answers from ``sys.path`` without consulting
            # ``sys.modules``, so a host where importing LiteLLM fails (a
            # missing dependency, a broken install) still reads the table:
            # this question is about a file, not about the runtime.
            spec = importlib.machinery.PathFinder.find_spec("litellm")
        except (ImportError, ValueError):
            spec = None
        origin = getattr(spec, "origin", None)
        if isinstance(origin, str) and origin:
            path = os.path.join(os.path.dirname(origin), _COST_MAP_FILE_NAME)
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
            except (OSError, ValueError):
                payload = None
            if isinstance(payload, Mapping):
                loaded = payload
    _packaged_cost_map = loaded
    return loaded


def _cost_map() -> Mapping[str, Any] | None:
    """The cost map both readers below answer from, without importing LiteLLM.

    A LiteLLM already loaded in this process is the live map: it is what the
    proxy answers from, and it is the object a test that states a row patches.
    The file is the answer when nothing imported the runtime -- which is Core's
    normal case -- and the import stays for the one install shape the file
    cannot describe: a map LiteLLM fetched from the network unpinned.
    """

    loaded = sys.modules.get("litellm")
    if loaded is not None:
        live = getattr(loaded, "model_cost", None)
        if isinstance(live, Mapping):
            return live
    local = _packaged_cost_map_for_this_install()
    if local is not None:
        return local
    try:
        import litellm
    except Exception:
        return None
    live = getattr(litellm, "model_cost", None)
    return live if isinstance(live, Mapping) else None


def _litellm_record(model_ids: Sequence[str]) -> dict[str, Any] | None:
    # LiteLLM's provider registry is large and is not needed for the normal
    # bundled-context path. It is read only for an unknown model that actually
    # needs a provider fallback lookup.
    cost_map = _cost_map()
    if cost_map is None:
        return None

    for model_id in model_ids:
        for candidate in _candidate_ids(model_id):
            value = cost_map.get(candidate)
            if not isinstance(value, Mapping):
                continue
            # ``max_tokens`` is LiteLLM's own legacy fallback for the window, as
            # its cost map's ``sample_spec`` entry states: an entry that carries
            # only it has stated one number, not an output ceiling beside an
            # unknown window.  Read as an output cap it would be exactly the
            # context/max-output confusion, and the entries that state both keep
            # ``max_input_tokens`` first, which is the larger, real window.
            context = _positive_int(value.get("max_input_tokens")) or _positive_int(value.get("max_tokens"))
            if context is not None:
                return _record(context, source="litellm", priority=15)
    return None


#: LiteLLM's modes for a model that generates media and answers no text turn.
#: Its cost map is the one table that states a modality for a name no public
#: catalog covers yet: ``gpt-image-2.6-flare`` is in it as ``image_generation``
#: while pi.dev and models.dev have nothing under that spelling, and ``sora-2``
#: is there as ``video_generation``.  A route whose name is new is exactly the
#: one a picker must not offer as a chat model.  The table states a family, not
#: one spelling: it stops at ``gemini-nano-banana-2.1`` while the route serves
#: ``gemini-nano-banana-3``, and a released version is not a new modality, so
#: ``litellm_mode`` reads an id the map has not caught up with through the rows
#: of its family.
_IMAGE_GENERATION_MODE = "image_generation"
_VIDEO_GENERATION_MODE = "video_generation"

#: A version group in a model id: a number, optionally written as ``vN``.
_VERSION_TOKEN_RE = re.compile(r"^v?\d+$")


def _mode_family(model_id: str) -> tuple[str, ...]:
    """The family a model id names, with its version written as one wildcard.

    ``gemini-nano-banana-2.1``, ``gemini-nano-banana-3`` and
    ``gemini-nano-banana`` are one family: a table that stopped at one of them
    still describes the next edition, and a version number is not a new model.
    A run of numeric tokens becomes ``<version>``; a run at the tail is the
    edition itself and is dropped, so a base name and its numbered editions
    meet (``gemini-nano-banana`` beside ``gemini-nano-banana-2.1``).  Every
    other token stays, so a renamed edition (``-pro``, ``-flash``, ``-preview``)
    remains its own family: it is a different release, not a different version
    number of the same one.
    """

    tokens = [
        token
        for token in re.split(r"[^a-z0-9]+", model_id.strip().casefold())
        if token
    ]
    family: list[str] = []
    index = 0
    while index < len(tokens):
        if _VERSION_TOKEN_RE.match(tokens[index]):
            end = index
            while end < len(tokens) and _VERSION_TOKEN_RE.match(tokens[end]):
                end += 1
            family.append("<version>")
            index = end
            continue
        family.append(tokens[index])
        index += 1
    if family and family[-1] == "<version>":
        family.pop()
    return tuple(family)


def _mode_family_candidates(model_id: str) -> list[tuple[str, ...]]:
    """The families one id can name, as the spellings a relay may serve it under.

    The whole id answers for itself; every trailing path segment answers for a
    provider- or adapter-qualified spelling of the same model
    (``google/gemini-nano-banana-3``, ``gemini/gemini-nano-banana-3``), because
    the prefix is the transport, never the model.  A one-word tail is skipped:
    ``.../edit`` and ``.../preview`` are endpoint and edition words, not a model
    name, and indexing them would make every route named ``edit`` a generator.
    The test is the tail's own word count before the version is folded away, so
    ``fal-ai/flux-2`` still names ``flux`` while ``nano-banana-2/edit`` does not.
    A family that begins with a version -- ``v5-pro`` -- is dropped: the number
    leads because the model's name was not written, and reading such a tail as
    a family made every route named ``v5-turbo`` an image generator.
    """

    raw = model_id.strip().casefold()
    if not raw:
        return []
    raw = raw.split("@", 1)[0]
    if raw.startswith("models/"):
        raw = raw[len("models/"):]
    parts = [part for part in raw.split("/") if part]
    candidates = [_mode_family(raw)]
    for index in range(1, len(parts)):
        tail = "/".join(parts[index:])
        family = _mode_family(tail)
        if len([token for token in re.split(r"[^a-z0-9]+", tail) if token]) >= 2:
            candidates.append(family)
    return [
        family
        for family in dict.fromkeys(candidates)
        if family and family[0] != "<version>"
    ]


#: The family index and the map it was built from.  Building it walks every
#: row once; a pane asks about a family per route, so the walk is memoized and
#: re-derived when the map moves -- the proxy replaces ``litellm.model_cost``
#: after an update, and a test that states its own rows patches a new mapping.
#: The map object itself is held rather than its ``id``: a released map can be
#: reallocated at the same address with the same row count, which is exactly how
#: one test's rows would answer the next test's question.  The row count is the
#: staleness test, which is enough because the only writer -- the proxy's
#: reasoning registration -- adds or replaces a row's routing flags and never
#: rewrites a ``mode`` under an unchanged count.
_MODE_FAMILY_LOCK = threading.RLock()
_MODE_FAMILY_INDEX: tuple[
    Mapping[str, Any], int, Mapping[tuple[str, ...], frozenset[str]]
] | None = None


def _mode_family_index(cost_map: Mapping[str, Any]) -> Mapping[tuple[str, ...], frozenset[str]]:
    """Families the cost map speaks about, and every mode it states for each."""

    global _MODE_FAMILY_INDEX
    with _MODE_FAMILY_LOCK:
        cached = _MODE_FAMILY_INDEX
        if cached is not None and cached[0] is cost_map and cached[1] == len(cost_map):
            return cached[2]
        modes: dict[tuple[str, ...], set[str]] = {}
        for model_id, row in cost_map.items():
            if not isinstance(model_id, str) or not isinstance(row, Mapping):
                continue
            mode = row.get("mode")
            if not isinstance(mode, str) or not mode.strip():
                continue
            normalized = mode.strip().casefold()
            for family in _mode_family_candidates(model_id):
                modes.setdefault(family, set()).add(normalized)
        index = {family: frozenset(values) for family, values in modes.items()}
        _MODE_FAMILY_INDEX = (cost_map, len(cost_map), index)
        return index


def _exact_litellm_mode(cost_map: Mapping[str, Any], model_ids: Sequence[str] | str) -> str | None:
    """The mode the map states under one of these ids' own spellings."""

    if isinstance(model_ids, str):
        model_ids = [model_ids]
    for model_id in model_ids:
        for candidate in _candidate_ids(model_id):
            value = cost_map.get(candidate)
            if isinstance(value, Mapping) and isinstance(value.get("mode"), str):
                mode = value["mode"].strip().casefold()
                if mode:
                    return mode
    return None


def litellm_mode(model_ids: Sequence[str] | str) -> str | None:
    """The mode LiteLLM's cost map states for one of these ids, if it states one.

    Read from the cost map rather than through ``get_model_info``: that
    function raises for a name the map does not carry, and the question here is
    only whether the table speaks about this model at all.  It is the same map
    ``_litellm_record`` reads, and it is loaded lazily so a Core that resolves
    known profiles never pays for it.

    A single name is accepted as well as a list: a string is a sequence of
    characters, and iterating one here asked the cost map about ``g``, ``p``,
    ``t``... and answered ``None`` for a model it does state.

    The id's own row answers first.  When the table carries no row for this
    spelling, the model's *family* answers, because a released version is not a
    new modality: the map shipped with this install states
    ``gemini-nano-banana-2.1`` as ``image_generation`` and has no row for
    ``gemini-nano-banana-3``, and reading only the exact spelling published that
    generator as a chat route in the pane, the probe and every client picker.
    The family answer is used only when every row of that family states the same
    mode -- one row calling it a conversation and another calling it a generator
    leaves the question unanswered rather than picking a side.
    """

    cost_map = _cost_map()
    if cost_map is None:
        return None
    exact = _exact_litellm_mode(cost_map, model_ids)
    if exact is not None:
        return exact
    index = _mode_family_index(cost_map)
    names = [model_ids] if isinstance(model_ids, str) else list(model_ids)
    for model_id in names:
        for family in _mode_family_candidates(str(model_id or "")):
            modes = index.get(family)
            if modes is not None and len(modes) == 1:
                return next(iter(modes))
    return None


def _litellm_states_image_generation(model_ids: Sequence[str] | str) -> bool:
    """Whether LiteLLM's cost map calls one of these ids an image generator."""

    return litellm_mode(model_ids) == _IMAGE_GENERATION_MODE


def _litellm_states_video_generation(model_ids: Sequence[str] | str) -> bool:
    """Whether LiteLLM's cost map calls one of these ids a video generator."""

    return litellm_mode(model_ids) == _VIDEO_GENERATION_MODE


_INSTALLED_LITELLM_VERSION: list[str | None] = []


def _installed_litellm_version() -> str | None:
    """Which LiteLLM the fallback lookup would answer from, without importing it.

    Read from the installed distribution's metadata, so the answer costs a file
    read instead of the runtime this module exists to keep out of the Core's
    startup.
    """

    if _INSTALLED_LITELLM_VERSION:
        return _INSTALLED_LITELLM_VERSION[0]
    version_value: str | None = None
    try:
        from importlib.metadata import version

        version_value = version("litellm")
    except Exception:
        version_value = None
    _INSTALLED_LITELLM_VERSION.append(version_value)
    return version_value


#: Serializes remote context-source refreshes across registries.  The fetch
#: runs without Core's store lock, so this is what keeps two background lanes
#: from spending the same eight-second ceiling twice.
_CONTEXT_REFRESH_LOCK = threading.Lock()

#: Serializes the cache's read-merge-write.  ``_cache_payload`` reads what the
#: file already holds before the write replaces it, so two registries writing
#: at once can otherwise interleave those halves and lose the other's reading.
_CACHE_WRITE_LOCK = threading.Lock()


class ModelContextRegistry:
    """Resolve model context policy and periodically refresh its metadata."""

    def cache_identity(self) -> tuple[object, ...]:
        """What a memo of this registry's answers must be invalidated on.

        Catalog metadata depends on the route document as well as the context
        records. A deployment can change under the same public model name.
        """

        identity: object = id(self._records)
        if self.cache_path is not None:
            try:
                details = self.cache_path.stat()
                identity = (identity, details.st_mtime_ns, details.st_size)
            except OSError:
                pass
        return (identity, len(self._records), self._route_config_identity())

    def __init__(
        self,
        *,
        runtime_config_path: Path | str | None = None,
        runtime_settings_path: Path | str | None = None,
        cache_path: Path | str | None = None,
        legacy_cache_paths: Sequence[Path | str] | None = None,
        refresh_enabled: bool | None = None,
        fetcher: Callable[[str], object] | None = None,
        clock: Callable[[], float] | None = None,
        stated_windows: Callable[[], Mapping[str, int]] | None = None,
        stated_reasoning: Callable[[], Mapping[str, Mapping[str, Any]]] | None = None,
    ) -> None:
        self.runtime_config_path = Path(runtime_config_path).expanduser() if runtime_config_path else None
        self.runtime_settings_path = Path(runtime_settings_path).expanduser() if runtime_settings_path else None
        self.cache_path = Path(cache_path).expanduser() if cache_path else None
        self.legacy_cache_paths = tuple(
            Path(path).expanduser() for path in (legacy_cache_paths or ())
        )
        self.refresh_enabled = bool(runtime_settings_path) if refresh_enabled is None else bool(refresh_enabled)
        self._fetcher = fetcher or self._fetch_json
        self._clock = clock or time.time
        self._records: dict[str, dict[str, Any]] = RecordLookupIndex()
        self._cache_loaded = False
        # Identity of the cache file this instance's records came from.  The
        # cache has more than one writer -- this registry's own refresh, and the
        # one a refresh-less reader like a pane snapshot uses -- so records read
        # once would keep answering from a cache another writer has already
        # replaced.  That is how a public model added after a refresh was drawn
        # with the unknown-model window while pi.dev named its profile: the
        # pane's registry had read the file before the profile landed and never
        # looked again.
        self._cache_file_identity: tuple[int, int, int] | None = None
        # Every catalog entry resolves the same runtime configuration (route
        # deployments, model ids, search capability).  Parsing that document
        # once per file generation replaces the per-model re-reads that made a
        # single catalog build parse a 33 KB YAML three dozen times.
        self._route_index_key: tuple[int, int, int] | None = None
        self._route_index_cache: dict[str, list[dict[str, Any]]] = {}
        self._cache_fetched_at: float | None = None
        # The windows the routes' own upstreams stated, as the caller that
        # performed those catalog reads holds them (an id, a number).  The
        # number is the upstream's, so it is never written into the
        # configuration: a stale reading must not outlive the read that produced
        # it.  It answers one question and one question only -- the window of a
        # model this registry cannot resolve at all (``_stated_contexts``).  That
        # is what keeps a catalog's generic fallback from overriding a profile
        # the registry does know, which is the defect of 2026-11-04.
        self._stated_windows: Callable[[], Mapping[str, int]] | None = stated_windows
        # The reasoning ladders the routes' own upstream catalogs stated.  A
        # catalog entry is the authority for the tiers its route accepts, so
        # this is consulted before a public copy of the same id.  The live
        # reader is the pane that just performed the read; the stored map is
        # the same reading after a restart, and the one the proxy's registry
        # sees without owning the worker.
        self._stated_reasoning_reader: Callable[[], Mapping[str, Mapping[str, Any]]] | None = stated_reasoning
        self._stated_reasoning: dict[str, dict[str, Any]] = {}
        # The readings themselves, as the shared cache holds them.  In-memory
        # sources are not enough: the managed catalog is written by a domain
        # that never performed a catalog read, so the number has to travel
        # through the cache both domains open.
        self._stated: dict[str, int] = {}
        # Which model ids a probe measured as served by the Images wire, and
        # which it measured as a chat model.  The same travelling problem as the
        # windows above, for the same reason: no table carries a name that is
        # newer than the release this app bundles.
        self._image_generators: dict[str, bool] = {}
        # Video generators declared by provider listings or found by a probe. Kept
        # beside the Images findings for the same reason: no table carries a
        # name newer than the bundled release.
        self._video_generators: dict[str, bool] = {}
        # Answers the provider-registry fallback already gave: a model id mapped
        # to its record, or to None when LiteLLM does not know it either.  Kept
        # in the same cache as the fetched profiles so a start that resolves the
        # same routes does not import the runtime to repeat itself.
        self._provider_lookups: dict[str, dict[str, Any] | None] = {}
        self._last_refresh_attempt: float | None = None
        # Remote sources are fetched outside the Core lock.  The refresh lock
        # lives at module scope so it is not part of the instance state that a
        # transaction checkpoint deep-copies; it only keeps two refresh lanes
        # from doing the same fetch twice.  Readers never take it: the completed
        # records are swapped in as one assignment.
        self._runtime_values_key: tuple[int, int] | None = None
        self._runtime_values_cache: tuple[int, int] | None = None

    @staticmethod
    def _fetch_json(url: str) -> object:
        request = urllib.request.Request(
            url,
            headers=browser_request_headers(),
        )
        with urllib.request.urlopen(request, timeout=8) as response:
            payload = response.read(_UPSTREAM_MAX_BYTES + 1)
        if len(payload) > _UPSTREAM_MAX_BYTES:
            raise ValueError("upstream model metadata is too large")
        import json

        return json.loads(payload.decode("utf-8"))

    def _remove_legacy_caches(self) -> None:
        """Drop retired in-Codex-home copies once the private cache is current."""

        for legacy in self.legacy_cache_paths:
            if self.cache_path is not None and legacy == self.cache_path:
                continue
            try:
                legacy.unlink()
            except OSError:
                pass

    def _migrate_legacy_cache(self, payload: Mapping[str, Any]) -> None:
        """Copy a retired in-Codex-home cache to the runtime root once."""

        if self.cache_path is None:
            return
        try:
            atomic_write_json(self.cache_path, dict(payload))
        except PersistenceError:
            return
        self._remove_legacy_caches()

    def _read_cache(self) -> Mapping[str, Any]:
        """Read the private cache, importing a retired Codex-home copy once."""

        if self.cache_path is not None:
            try:
                payload = read_json(self.cache_path, default={})
            except PersistenceError:
                payload = {}
            if isinstance(payload, Mapping) and payload.get("records"):
                self._remove_legacy_caches()
                return payload
        for legacy in self.legacy_cache_paths:
            if self.cache_path is not None and legacy == self.cache_path:
                continue
            try:
                payload = read_json(legacy, default={})
            except PersistenceError:
                continue
            if isinstance(payload, Mapping) and payload.get("records"):
                self._migrate_legacy_cache(payload)
                return payload
        return {}

    def _load_provider_lookups(self, payload: Mapping[str, Any]) -> None:
        """Restore earlier fallback answers, unless LiteLLM itself changed."""

        section = payload.get("provider_lookups")
        if not isinstance(section, Mapping):
            return
        installed = _installed_litellm_version()
        if installed is None or section.get("litellm_version") != installed:
            return
        cached = section.get("records")
        if not isinstance(cached, Mapping):
            return
        self._provider_lookups = {
            model_id: dict(record) if isinstance(record, Mapping) else None
            for model_id, record in cached.items()
            if isinstance(model_id, str)
        }

    def stated_windows(self) -> dict[str, int]:
        """The windows catalog reads have reported, as the shared cache holds them.

        Written by the side that performed the read and read by every other
        answer, so the pane and the managed catalog resolve one number instead
        of one of them falling back to the unknown-model placeholder.  It is a
        *reading*: nothing here is a declaration, and the resolution rule that
        decides when it may answer lives in ``_stated_contexts``.
        """

        self._sync_cache()
        return dict(self._stated)

    def remember_stated_windows(self, windows: Mapping[str, int]) -> None:
        """Record the windows catalog reads reported.

        Merged into what the cache already holds rather than replacing it: a
        read answers for one provider's catalog, and the next read is of
        another's.  Only the ids this read actually stated are rewritten, so an
        account whose roster dropped a model keeps the other accounts' entries.
        """

        stated = {
            name: int(window)
            for name, window in windows.items()
            if isinstance(name, str)
            and name.strip()
            and isinstance(window, int)
            and not isinstance(window, bool)
            and window > 0
        }
        if not stated:
            return
        self._sync_cache()
        if all(self._stated.get(name) == window for name, window in stated.items()):
            return
        self._stated.update(stated)
        self._write_cache()

    def _load_stated_windows(self, payload: Mapping[str, Any]) -> None:
        """Restore the upstream readings another writer stored."""

        section = payload.get("stated_windows")
        if not isinstance(section, Mapping):
            return
        self._stated = {
            name: int(window)
            for name, window in section.items()
            if isinstance(name, str)
            and isinstance(window, int)
            and not isinstance(window, bool)
            and window > 0
        }

    def stated_reasoning(self) -> dict[str, dict[str, Any]]:
        """The reasoning ladders catalog reads reported, keyed by upstream id.

        Written by the side that performed the read and read by every other
        answer, so the proxy's listing, the managed Codex catalog and the
        Antigravity bridge publish one ladder instead of inferring different
        ones from public copies of the same model.
        """

        self._sync_cache()
        return {name: dict(value) for name, value in self._stated_reasoning.items()}

    def remember_stated_reasoning(
        self,
        readings: Mapping[str, Mapping[str, Any]],
    ) -> None:
        """Record the reasoning ladders catalog reads reported.

        Merged into what the cache already holds rather than replacing it: a
        read answers for one provider's catalog, and the next read is of
        another's.  Only the ids this read actually stated are rewritten, so an
        account whose roster dropped a model keeps the other accounts' entries.
        """

        stated: dict[str, dict[str, Any]] = {}
        for name, value in readings.items():
            if not isinstance(name, str) or not name.strip():
                continue
            fields = _stated_reasoning_fields(value)
            if fields is not None:
                stated[name] = fields
        if not stated:
            return
        self._sync_cache()
        if all(self._stated_reasoning.get(name) == fields for name, fields in stated.items()):
            return
        self._stated_reasoning.update(stated)
        self._write_cache()

    def _load_stated_reasoning(self, payload: Mapping[str, Any]) -> None:
        """Restore the reasoning readings another writer stored."""

        section = payload.get("stated_reasoning")
        if not isinstance(section, Mapping):
            return
        stated: dict[str, dict[str, Any]] = {}
        for name, value in section.items():
            if not isinstance(name, str):
                continue
            fields = _stated_reasoning_fields(value)
            if fields is not None:
                stated[name] = fields
        self._stated_reasoning = stated

    def _load_image_generators(self, payload: Mapping[str, Any]) -> None:
        """Restore which model ids a probe measured as image generators."""

        section = payload.get("image_generators")
        if not isinstance(section, Mapping):
            return
        self._image_generators = {
            name: bool(value)
            for name, value in section.items()
            if isinstance(name, str) and isinstance(value, bool)
        }

    def _load_video_generators(self, payload: Mapping[str, Any]) -> None:
        """Restore which model ids a probe measured as video generators."""

        section = payload.get("video_generators")
        if not isinstance(section, Mapping):
            return
        self._video_generators = {
            name: bool(value)
            for name, value in section.items()
            if isinstance(name, str) and isinstance(value, bool)
        }

    def _cache_payload(self) -> dict[str, Any]:
        """Everything the private cache holds, written by one place.

        The stated windows are merged with whatever the file already holds, and
        that merge is what makes two writers one cache.  This registry is not
        the only one in the process -- the pane's domain and the managed
        catalog's each own one -- and a writer that has not loaded the file yet
        otherwise replaced the other's readings with the empty map it holds,
        which is how a catalog read's 960,000 became the placeholder again
        between one pane refresh and the next catalog write.
        """

        stored = self._read_cache()
        return {
            "fetched_at": self._cache_fetched_at,
            "records": self._records,
            "provider_lookups": {
                "litellm_version": _installed_litellm_version(),
                "records": self._provider_lookups,
            },
            # The windows upstreams stated, keyed by their own model id.  The
            # pane's domain is the only one that performs those reads, and the
            # managed catalog is written by the other; without this they answer
            # one model with two numbers.
            "stated_windows": self._merged_stated_windows(stored),
            # The reasoning ladders those same catalogs stated.  Travels with
            # the windows because the readers are the same: the pane performed
            # the read, while the proxy's listing and the managed catalog never
            # own the worker.  Kept apart from ``records``: a public profile is
            # an inference about a name, while this is what the route's own
            # upstream says it will accept.
            "stated_reasoning": self._merged_stated_reasoning(stored),
            # What a probe measured, merged for the same reason the windows are:
            # the two domains open this file and only one of them ever probes.
            "image_generators": self._merged_image_generators(stored),
            "video_generators": self._merged_video_generators(stored),
        }

    def _merged_stated_windows(self, payload: Mapping[str, Any]) -> dict[str, int]:
        """This registry's readings merged over the ones the file already holds."""

        stored = payload.get("stated_windows")
        if not isinstance(stored, Mapping):
            return dict(self._stated)
        merged = {
            name: int(window)
            for name, window in stored.items()
            if isinstance(name, str)
            and isinstance(window, int)
            and not isinstance(window, bool)
            and window > 0
        }
        # This instance's own readings are the newer of the two, and its key set
        # is authoritative for what it just read: a model whose entry lost its
        # window must not be answered from a copy of the entry before the loss.
        merged.update(self._stated)
        return merged

    def _merged_stated_reasoning(self, payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        """This registry's readings merged over the ones the file already holds."""

        stored = payload.get("stated_reasoning")
        merged: dict[str, dict[str, Any]] = {}
        if isinstance(stored, Mapping):
            for name, value in stored.items():
                if not isinstance(name, str):
                    continue
                fields = _stated_reasoning_fields(value)
                if fields is not None:
                    merged[name] = fields
        # This instance's own readings are the newer of the two, and its key set
        # is authoritative for what it just read.
        merged.update(self._stated_reasoning)
        return merged

    def _merged_image_generators(self, payload: Mapping[str, Any]) -> dict[str, bool]:
        """This registry's findings merged over the ones the file already holds."""

        stored = payload.get("image_generators")
        if not isinstance(stored, Mapping):
            return dict(self._image_generators)
        merged = {
            name: bool(value)
            for name, value in stored.items()
            if isinstance(name, str) and isinstance(value, bool)
        }
        merged.update(self._image_generators)
        return merged

    def _merged_video_generators(self, payload: Mapping[str, Any]) -> dict[str, bool]:
        """This registry's video findings merged over the file's."""

        stored = payload.get("video_generators")
        if not isinstance(stored, Mapping):
            return dict(self._video_generators)
        merged = {
            name: bool(value)
            for name, value in stored.items()
            if isinstance(name, str) and isinstance(value, bool)
        }
        merged.update(self._video_generators)
        return merged

    def _write_cache(self) -> None:
        if self.cache_path is None:
            return
        try:
            # The lock spans the read in ``_cache_payload`` and the write, so a
            # second writer merges over what this one stored instead of over a
            # copy taken before it.
            with _CACHE_WRITE_LOCK:
                atomic_write_json(self.cache_path, self._cache_payload())
                # This instance's records are now what the file states, so the
                # next lookup must not read the write back as someone else's.
                self._cache_file_identity = self._cache_file_state()
                self._remove_legacy_caches()
        except PersistenceError:
            pass

    def _resolve_provider_record(self, model_id: str) -> dict[str, Any] | None:
        """Answer the provider-registry fallback without paying for it twice.

        ``_litellm_record`` imports the complete LiteLLM runtime to read one
        registry, and this lookup runs while the Core is starting: every route
        whose model the bundled profiles do not know used to wait for that
        import before the settings windows could be drawn.  The answer -- the
        record, or the fact that LiteLLM does not know the model either -- is
        written beside the fetched profiles and dropped when the installed
        LiteLLM changes, because that is what the answer depends on.
        """

        if model_id in self._provider_lookups:
            cached = self._provider_lookups[model_id]
            return dict(cached) if isinstance(cached, Mapping) else None
        record = _litellm_record([model_id])
        if _installed_litellm_version() is not None:
            self._provider_lookups[model_id] = dict(record) if record is not None else None
            self._write_cache()
        return record

    def _cache_file_state(self) -> tuple[int, int, int] | None:
        """The identity of the cache file as it stands on disk right now.

        ``None`` means no cache file is configured or none can be read.  The
        inode belongs to the identity because the cache is written atomically:
        a replacement arrives as a new file, and one whose size happens to
        match the previous copy must still be noticed.
        """

        if self.cache_path is None:
            return None
        try:
            details = self.cache_path.stat()
        except OSError:
            return None
        return (details.st_ino, details.st_mtime_ns, details.st_size)

    def _adopt_external_cache_write(self) -> None:
        """Re-read the cache when another writer has replaced it.

        This instance's records describe one version of that file; once a
        different one lands, answering from the copy in hand reports windows
        the file no longer states.  The provider-registry fallbacks memoized
        from that copy go with it, because they answer for the same snapshot.
        A cache that has disappeared keeps the records already in hand: the
        file going away is not evidence that a resolved window became unknown,
        and the bundled fallback may not stand in for it.

        This instance's own ``_write_cache`` refreshes the recorded identity, so
        the file it just wrote is never adopted as someone else's.
        """

        if not self._cache_loaded:
            return
        identity = self._cache_file_state()
        if identity is None or identity == self._cache_file_identity:
            return
        # Drop the copy this instance holds; ``_sync_cache`` reads the new one.
        self._cache_loaded = False
        self._provider_lookups = {}
        # The readings go with it.  They are as much that file's content as the
        # profiles are, and a copy kept across a replacement answered a window
        # the file no longer states.
        self._stated = {}
        self._image_generators = {}
        self._video_generators = {}
        self._stated_reasoning = {}

    def _sync_cache(self) -> None:
        """Answer from the cache file as it stands, adopting another's write.

        Every read path needs both halves.  The adopt only invalidates the copy
        in hand, so the read beside it is the one that reloads; neither step
        can be dropped, and neither repeats the other's work.
        """

        self._adopt_external_cache_write()
        self._load_cache()

    def _load_cache(self) -> None:
        if self._cache_loaded:
            return
        self._cache_loaded = True
        self._cache_file_identity = self._cache_file_state()
        self._records = RecordLookupIndex({key: dict(value) for key, value in _BUNDLED_RECORDS.items()})
        if self.cache_path is None:
            return
        payload = self._read_cache()
        fetched_at = payload.get("fetched_at")
        if isinstance(fetched_at, (int, float)) and not isinstance(fetched_at, bool):
            self._cache_fetched_at = float(fetched_at)
        self._load_provider_lookups(payload)
        self._load_stated_windows(payload)
        self._load_stated_reasoning(payload)
        self._load_image_generators(payload)
        self._load_video_generators(payload)
        cached = payload.get("records")
        if not isinstance(cached, Mapping):
            return
        self._records.invalidate_tail_index()
        cache_has_pi_inputs = any(
            isinstance(record, Mapping)
            and record.get("source") == _PI_SOURCE
            and isinstance(record.get("supports_vision"), bool)
            for record in cached.values()
        )
        parsed: dict[str, dict[str, Any]] = {}
        # Preserve the source and priority carried by a valid cache entry.
        for model_id, raw in cached.items():
            if not isinstance(model_id, str) or not isinstance(raw, Mapping):
                continue
            record = _record_from_payload(raw, source=str(raw.get("source", "cache")), priority=_positive_int(raw.get("priority")) or 1)
            if record is not None:
                parsed[model_id.casefold()] = record
        _merge_records(self._records, parsed)
        # Older caches discarded Pi's inputs. Let Core's next background
        # refresh backfill them without doing network I/O on listing requests.
        if self._cache_fetched_at is not None and not cache_has_pi_inputs:
            self._cache_fetched_at = None

    def _runtime_values(self) -> tuple[int, int]:
        unknown = UNKNOWN_MODEL_CONTEXT_WINDOW
        refresh_hours = DEFAULT_MODEL_CONTEXT_REFRESH_HOURS
        if self.runtime_settings_path is None:
            return unknown, refresh_hours
        # Every catalog entry and pane snapshot asks for these two values, so
        # re-parse the settings file only when it actually changed; a live
        # edit still lands on the next lookup.
        try:
            details = self.runtime_settings_path.stat()
            key: tuple[int, int] | None = (details.st_mtime_ns, details.st_size)
        except OSError:
            key = None
        if key is not None and key == self._runtime_values_key and self._runtime_values_cache is not None:
            return self._runtime_values_cache
        resolved: tuple[int, int] | None = None
        try:
            from .runtime_settings_io import load_specs, read_settings_file

            values = read_settings_file(self.runtime_settings_path, load_specs())
            unknown = int(values.get("YOUNG_ROUTER_UNKNOWN_MODEL_CONTEXT_WINDOW", unknown))
            refresh_hours = int(values.get("YOUNG_ROUTER_MODEL_CONTEXT_REFRESH_HOURS", refresh_hours))
            resolved = (max(1, unknown), max(0, refresh_hours))
        except Exception:
            # A malformed settings file is reported by the Runtime Settings
            # domain; catalog generation still has its bundled policy.
            pass
        if resolved is None:
            return max(1, unknown), max(0, refresh_hours)
        self._runtime_values_key = key
        self._runtime_values_cache = resolved
        return resolved

    def _route_index(self) -> dict[str, list[dict[str, Any]]]:
        """Return the parsed ``model_list`` of the provider config, by name.

        The index is keyed by the configuration file's (inode, mtime, size)
        identity so an edited file is picked up immediately while repeated
        lookups inside one catalog build reuse a single parse.  That identity
        is sufficient because every writer this app owns replaces the document
        atomically: a change always arrives as a new inode, even when a coarse
        timestamp cannot tell two writes apart.

        The key is the name itself (``public_name_key``), not a folded form of
        it: the name is the group, and the import already stated the one
        spelling every route of it carries.  Keying on a folded name merges two
        models the Router serves separately, so each group reads the other's
        route list and can report a window none of its own routes stated.
        """

        if self.runtime_config_path is None:
            return {}
        key = self._route_config_identity()
        if key is not None and key == self._route_index_key:
            # The identity moved with the bytes: an inode, a nanosecond mtime
            # and a size that all match the copy this index was built from.  A
            # re-read here proved the same thing and cost the read it was meant
            # to save, once per lookup.
            return self._route_index_cache
        index: dict[str, list[dict[str, Any]]] = {}
        try:
            text = self.runtime_config_path.read_text(encoding="utf-8")
            from ..config.schema import safe_load_yaml_text

            data = safe_load_yaml_text(text, self.runtime_config_path.name)
        except Exception:
            data = None
        if isinstance(data, Mapping) and isinstance(data.get("model_list"), list):
            for deployment in data["model_list"]:
                if not isinstance(deployment, Mapping):
                    continue
                if not isinstance(deployment.get("litellm_params"), Mapping):
                    continue
                name = public_name_key(deployment.get("model_name", ""))
                if name:
                    index.setdefault(name, []).append(dict(deployment))
        self._route_index_key = key
        self._route_index_cache = index
        return index

    def _route_config_identity(self) -> tuple[int, int, int] | None:
        if self.runtime_config_path is None:
            return None
        try:
            details = self.runtime_config_path.stat()
        except OSError:
            return None
        return details.st_ino, details.st_mtime_ns, details.st_size

    def public_names(self) -> list[str]:
        """The public model names this registry's route document declares.

        Ordered as the configuration states them.  A client-side view that has
        to resolve one of the router's own ids before deployment selection (the
        Antigravity catalog's ``<name>:<level>`` spelling) uses this when the
        running router is not available to answer ``public_model_names``.
        """

        return list(self._route_index())

    def _load_route_deployments(self, public_name: str) -> list[dict[str, Any]]:
        """Return full deployment mappings for every route of a public model."""

        deployments = self._route_index().get(public_name_key(public_name))
        if not deployments:
            return []
        # A fresh top-level mapping per call.  The nested ``litellm_params``/
        # ``model_info`` mappings are shared with the cached index, so callers
        # must treat the result as read-only.
        return [dict(deployment) for deployment in deployments]

    def vision_for(self, public_name: str) -> bool | None:
        """An explicit deployment setting wins over its wire model's profile.

        Public names can be arbitrary aliases. Consult the public spelling only
        if no deployment has a reading. Any known text-only sibling vetoes
        image input; unknown is not a declaration of text-only support.
        """

        self._sync_cache()
        values: list[bool] = []
        for deployment in self._load_route_deployments(public_name):
            info = deployment.get("model_info")
            vision = _vision_from_payload(info) if isinstance(info, Mapping) else None
            if vision is None:
                record = _lookup(self._records, self._deployment_model_id(deployment))
                vision = record.get("supports_vision") if record else None
            if isinstance(vision, bool):
                values.append(vision)
        if values:
            return all(values)
        record = _lookup(self._records, public_name)
        return record.get("supports_vision") if record else None

    def search_tool_capability_for(self, public_name: str) -> str | None:
        """Resolve how this public model can search the web."""

        deployments = self._load_route_deployments(public_name)
        if not deployments:
            return None
        native_search_possible = False
        function_bridge_possible = False
        for deployment in deployments:
            params = deployment.get("litellm_params")
            if not isinstance(params, Mapping):
                continue
            info = deployment.get("model_info")
            info = info if isinstance(info, Mapping) else {}
            explicit_native_false = any(
                info.get(key) is False
                for key in ("supports_responses_web_search", "supports_web_search")
            )
            provider = params.get("custom_llm_provider")
            identified_native_route = (
                isinstance(provider, str)
                and provider.strip().casefold() in {"openai", "chatgpt"}
            ) or _api_base_host(params.get("api_base")) == "api.openai.com"
            if (
                not explicit_native_false
                and (
                    identified_native_route
                    or gpt_family_model_name(public_name)
                )
            ):
                native_search_possible = True
            if info.get("supports_responses_function_tools") is not False:
                function_bridge_possible = True
        if native_search_possible:
            return SEARCH_TOOL_CAPABILITY_NATIVE
        if function_bridge_possible:
            return SEARCH_TOOL_CAPABILITY_BRIDGE
        return SEARCH_TOOL_CAPABILITY_UNSUPPORTED

    def route_model_ids(self, public_name: str) -> list[str]:
        """The deployment model ids one public route fans out to, in order.

        Empty means the name is not a route in this configuration, which is a
        different answer from "a route with no deployments": callers reading
        per-route metadata need both and must not substitute the public name
        for the first.
        """

        return self._load_route_model_ids(public_name)

    def route_responses_deployments(
        self, public_name: str,
    ) -> tuple[tuple[str, Mapping[str, Any]], ...] | None:
        """Return each upstream id and its metadata when all routes use Responses.

        An empty tuple means the group has an incompatible deployment. None
        means there is no configured group for this name.
        """

        from ..config.schema import UPSTREAM_URL_SURFACE_KEY, infer_upstream_fallback_surface

        deployments = self._load_route_deployments(public_name)
        if not deployments:
            return None
        resolved: list[tuple[str, Mapping[str, Any]]] = []
        for deployment in deployments:
            model_id = self._deployment_model_id(deployment)
            info = deployment.get("model_info")
            info = info if isinstance(info, Mapping) else {}
            surface = info.get(UPSTREAM_URL_SURFACE_KEY) or infer_upstream_fallback_surface(model_id)
            supported = info.get("supported_upstream_url_surfaces")
            if not model_id or surface != "openai/responses" or (
                isinstance(supported, list) and supported and "openai/responses" not in supported
            ):
                return ()
            resolved.append((display_upstream_model(model_id), info))
        return tuple(resolved)

    @staticmethod
    def _deployment_model_id(deployment: Mapping[str, Any]) -> str:
        """The id one route addresses, with the adapter's prefix made explicit.

        A route states ``model: claude-fable-5`` beside
        ``custom_llm_provider: anthropic``, and the record that names it is
        stored provider-qualified; the prefix is what lets an exact lookup
        find it.
        """

        params = deployment.get("litellm_params")
        if not isinstance(params, Mapping):
            return ""
        model_id = params.get("model")
        if not isinstance(model_id, str) or not model_id.strip():
            return ""
        normalized_id = model_id.strip()
        provider = params.get("custom_llm_provider")
        if (
            isinstance(provider, str)
            and provider.strip()
            and not normalized_id.casefold().startswith(
                f"{provider.strip().casefold()}/"
            )
        ):
            normalized_id = f"{provider.strip()}/{normalized_id}"
        return normalized_id

    def _load_route_model_ids(self, public_name: str) -> list[str]:
        if self.runtime_config_path is None:
            return []
        result: list[str] = []
        for deployment in self._load_route_deployments(public_name):
            model_id = self._deployment_model_id(deployment)
            if model_id:
                result.append(model_id)
        return result

    def refresh_if_due(self, *, force: bool = False, sync_cache: bool = True) -> bool:
        """Refresh the public context sources, without holding a reader's lock.

        The fetch is a network round trip to public metadata (up to eight
        seconds per source).  It used to run under Core's store lock, so the
        first window refresh after the cache aged out waited for the internet.
        The new records are merged into a private copy and swapped in with one
        assignment: a reader sees the old map or the new one, never a half-merged
        one, and never waits for the fetch.  ``sync_cache`` is for a caller that
        already holds Core's lock and therefore cannot adopt the cache file
        here; the background lane calls this outside the lock.
        """

        if sync_cache:
            self._sync_cache()
        else:
            # The cache still has to be loaded even when this caller cannot
            # adopt a replacement: the merge below starts from its records.
            self._load_cache()
        if not self.refresh_enabled:
            return False
        _, refresh_hours = self._runtime_values()
        if refresh_hours <= 0:
            return False
        now = float(self._clock())
        if not force and self._cache_fetched_at is not None and now - self._cache_fetched_at < refresh_hours * 3600:
            return False
        if not force and self._last_refresh_attempt is not None and now - self._last_refresh_attempt < 300:
            return False
        with _CONTEXT_REFRESH_LOCK:
            # A second lane may have finished while this one waited.
            now = float(self._clock())
            if not force and self._cache_fetched_at is not None and now - self._cache_fetched_at < refresh_hours * 3600:
                return False
            self._last_refresh_attempt = now
            incoming_all: dict[str, dict[str, Any]] = {}
            for source in MODEL_CONTEXT_SOURCES:
                priority = _SOURCE_PRIORITIES[source]
                try:
                    payload = self._fetcher(source)
                    incoming = _source_records(payload, source=source, priority=priority)
                except Exception:
                    continue
                if incoming:
                    _merge_records(incoming_all, incoming)
            if not incoming_all:
                return False
            merged = RecordLookupIndex(
                {key: dict(value) for key, value in self._records.items()}
            )
            _merge_records(merged, incoming_all)
            self._records = merged
            self._cache_fetched_at = now
            self._write_cache()
            return True

    @staticmethod
    def _deployment_context(deployment: Mapping[str, Any]) -> int | None:
        """The window the *user* declared for one route, if they declared one."""

        model_info = deployment.get("model_info")
        if not isinstance(model_info, Mapping):
            return None
        return _positive_int(model_info.get("max_input_tokens"))

    def _wire_context(self, deployment: Mapping[str, Any]) -> int | None:
        """The window this route's own upstream stated for the wire it calls.

        The deployment names the wire as ``openai/<id>``; every catalog read
        records it as the bare ``<id>`` the upstream publishes, so the adapter
        prefix is the only part removed.

        Two sources answer the same question, and the live one is asked first:
        the caller's own in-memory readings (a pane that just refreshed), then
        the shared cache another writer filled (the managed catalog's side, or
        this process before it restarted).

        The id is matched by identity, not by spelling.  A catalog states
        ``minimax-m3.1-flash`` while a route of the same group may address
        ``MiniMax-M3.1-Flash``, and an exact lookup left that route with no
        reading at all -- which read as "this upstream states nothing" and made
        the group look as if only half of it had answered.
        """

        params = deployment.get("litellm_params")
        if not isinstance(params, Mapping):
            return None
        wire = str(params.get("model") or "").strip()
        if "/" in wire:
            wire = wire.split("/", 1)[1].strip()
        if not wire:
            return None
        key = wire.casefold()
        for source in (self._live_stated(), self._stated):
            if not isinstance(source, Mapping):
                continue
            window = _positive_int(source.get(wire))
            if window is not None:
                return window
            for name, value in source.items():
                if isinstance(name, str) and name.casefold() == key:
                    window = _positive_int(value)
                    if window is not None:
                        return window
        return None

    def _live_stated(self) -> Mapping[str, int] | None:
        """The caller's own catalog readings, when it has any to hand over."""

        if self._stated_windows is None:
            return None
        try:
            live = self._stated_windows()
        except Exception:
            return None
        return live if isinstance(live, Mapping) else None

    def _stated_contexts(self, public_name: str) -> list[int]:
        """The windows this group's routes' upstreams stated, where the inference is not trusted.

        A route's own catalog is the authority for the window that route will
        accept, so it answers in two cases, and the rule is the same in both:
        the registry has no profile at all, or the window the registry inferred
        is contradicted by the upstream that serves the route.

        No profile at all.  ``hy4free``/``hy4std`` are in no bundled profile, no
        pi.dev record and no LiteLLM entry, and the WorkBuddy catalog states
        960,000 for both.  The unknown-model placeholder was published instead,
        on every surface at once -- the pane's 公开上下文, the 推荐上下文 beside it,
        and the catalog Codex compacts against -- so a 960,000-token model was
        compacted at 272,000.

        A contradicted inference.  A bare public name that no provider-qualified
        record states exactly is resolved by suffix match over every provider's
        copy of the id, and the copies disagree.  ``minimax-m3.1-flash`` has
        seven copies at 1,000,000 or 1,048,576 and one -- nvidia's -- at
        262,144, and ``_lookup`` takes the smallest of the top-priority set, so
        the whole group was published at a quarter of what its upstream states.
        A lone outlier among agreeing copies is what a maintenance slip looks
        like, and the upstream serving this route is the evidence that settles
        it.  Where the copies agree, the inference is taken at its word: the
        disagreement rule must not turn a catalog's guess into the answer.

        What is deliberately *not* here is the case of 2026-11-04: the free
        lane publishes its generic fallback 131,072 for an id its table does not
        carry, against a real 1,048,576.  There the copies agree on 1,048,576 and
        the route's own upstream states something far smaller, so the registry
        keeps its answer and the reading stays a reading.
        """

        contexts: list[int] = []
        for deployment in self._load_route_deployments(public_name):
            stated = self._wire_context(deployment)
            if stated is None:
                continue
            params = deployment.get("litellm_params")
            model_id = str(params.get("model") or "").strip() if isinstance(params, Mapping) else ""
            if not model_id:
                continue
            resolved = self._resolve_context_record(model_id)
            if resolved is not None and not self._inference_is_contradicted(model_id, stated):
                continue
            contexts.append(stated)
        return contexts

    def _inference_is_contradicted(
        self,
        model_id: str,
        stated: int,
    ) -> bool:
        """Whether an upstream's number shows a suffix-match inference to be wrong.

        The question is never "which of two numbers wins"; it is "did the
        inference pick a copy the upstream does not agree with?".  So both sides
        are read, and the upstream's number has to match what most of the
        provider copies state:

        * ``minimax-m3.1-flash`` -- seven copies at 1,000,000 or 1,048,576, one
          (nvidia's) at 262,144, and the upstream states 1,000,000.  The
          inference took the outlier; the upstream agrees with the majority.  A
          contradicted inference.
        * ``pulse-alpha-free`` -- one copy at 1,048,576 and the lane states its
          generic fallback 131,072.  The upstream agrees with *nobody*, so what
          it states is a reading to report in its own row and not a window to
          publish.  This is the 2026-11-04 incident and the rule keeps it.

        A record that names the id exactly is a profile this app looked up on
        purpose, so it is never overridden either -- only a suffix match is.
        """

        if self._states_id_exactly(model_id):
            return False
        resolved = _lookup(self._records, model_id)
        context = int(resolved.get("context_window") or 0) if resolved else 0
        if context <= 0 or stated <= 0:
            return False
        larger, smaller = max(context, stated), min(context, stated)
        if larger / smaller < _OUTLIER_RATIO:
            # The two sit inside one family of numbers; the inference is not an
            # outlier, so there is nothing to contradict.
            return False
        # The upstream has to agree with some other copy of the same id, so this
        # asks whether a copy states its number rather than counting copies here
        # -- ``_lookup`` already owns the question of what the registry knows.
        keys = _suffix_match_keys(self._records, _candidate_ids(model_id))
        return any(
            _same_window(self._records[key]["context_window"], stated)
            for key in keys
            if key in self._records
            and isinstance(self._records.get(key), Mapping)
            and int(self._records[key]["context_window"]) != context
        )

    def _states_id_exactly(self, model_id: str) -> bool:
        """Whether a record names this id, rather than matching it by suffix."""

        return any(candidate in self._records for candidate in _candidate_ids(model_id))

    def _custom_contexts(self, public_name: str) -> list[int]:
        """Collect the windows the *user* declared on the routes of one group.

        The group takes the smallest of them, because a group is only as usable
        as its narrowest route.

        A window an upstream advertises for a model is deliberately not one of
        these.  It is a *reading*: the model detail reports it in its own row
        (``upstream_context_window``), it changes whenever that upstream's
        catalog is read again, and nothing here decides it.  Letting a reading
        stand in for the declaration made the two numbers of one route disagree:
        the pane proposed the advertised number while the managed catalog -- the
        only surface that actually hands a window to a client -- published the
        registry's, so ``pulse-alpha-free`` read 131,072 in the pane (its lane
        states its fallback for an id its table does not know) and 1,048,576 in
        the catalog written the same minute.
        """

        contexts: list[int] = []
        for deployment in self._load_route_deployments(public_name):
            declared = self._deployment_context(deployment)
            if declared is not None:
                contexts.append(declared)
        return contexts

    def _resolved_route_records(self, public_name: str) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for model_id in self._load_route_model_ids(public_name):
            record = self._resolve_context_record(model_id)
            if record is not None:
                records.append(record)
        if not records:
            record = self._resolve_context_record(public_name)
            if record is not None:
                records.append(record)
        return records

    def _narrowest_resolved_window(self, public_name: str) -> int | None:
        """The narrowest window among the routes the registry resolved itself.

        A stated window answers for the route it was read from and replaces
        that route's answer (``_stated_contexts``); it does not answer for the
        whole group.  A reading from one unresolved route therefore cannot
        replace a window another route of the group resolved lower -- the group
        is only as usable as its narrowest route.
        """

        windows: list[int] = []
        for deployment in self._load_route_deployments(public_name):
            model_id = self._deployment_model_id(deployment)
            if not model_id:
                continue
            record = self._resolve_context_record(model_id)
            if record is None:
                continue
            stated = self._wire_context(deployment)
            if stated is not None and self._inference_is_contradicted(model_id, stated):
                # This record is the outlier the route's upstream reading
                # replaces, so it is not a floor for the group.
                continue
            windows.append(int(record["context_window"]))
        if not windows:
            return None
        # A zero states that the route holds no conversation, and it narrows
        # the group exactly as ``_context_record_from_records`` reads it.
        return min(windows) if all(window > 0 for window in windows) else 0

    @staticmethod
    def _context_record_from_records(
        records: Sequence[Mapping[str, Any]],
        *,
        unknown: int,
    ) -> ContextRecord:
        if not records:
            return ContextRecord(
                context_window=unknown,
                max_context_window=unknown,
                effective_context_window_percent=DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT,
            )
        windows = [int(record["context_window"]) for record in records]
        # A zero is a statement, not a missing value: the catalog said this
        # generator holds no conversation, and the group it belongs to answers
        # that.  Substituting ``unknown`` here would hand the placeholder back
        # to the one surface that resolved the record most precisely.
        window = min(windows) if all(value > 0 for value in windows) else 0
        if window <= 0:
            return ContextRecord(
                context_window=0,
                max_context_window=0,
                effective_context_window_percent=DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT,
            )
        return ContextRecord(
            context_window=window,
            max_context_window=min(int(record["max_context_window"]) for record in records),
            effective_context_window_percent=min(int(record.get("effective_context_window_percent", DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT)) for record in records),
        )

    def default_record_for(self, public_name: str) -> ContextRecord:
        """Resolve the window a public model falls back to.

        The model inspector shows this window as the value a public model
        falls back to when the user has not customized it; ``record_for`` is
        the effective policy the managed catalog writes.  It is not the same
        question as ``recommended_record_for``: the pane states that
        recommendation beside the field, and this answer is what an empty field
        actually publishes.  They differ where this app's own GPT policy
        replaces a narrower API entry for a relay route
        (``_relay_gpt_window``).

        A name no profile resolves has no recommendation to offer, so the
        answer in that case is the one its routes' own catalogs stated
        (``_stated_contexts``) rather than the unknown-model placeholder.  A name
        whose inferred window an upstream contradicts takes the upstream's too:
        the inference is a suffix match over provider copies that disagreed, and
        the route's own catalog is the one piece of evidence about the route.
        Where that answer belongs to only some routes of the group, the others
        keep their resolved windows: the group still reports its narrowest route.
        """

        return self._public_record_for(public_name, relay_gpt_window=True)

    def recommended_record_for(self, public_name: str) -> ContextRecord:
        """The window the public catalogues recommend, before this app's policy.

        The pane's help mark names this number; ``default_record_for`` is the
        value an empty field publishes.  Reading one through the other is how
        the mark said 272,000 beside a field that published 500,000 -- or, in
        the other direction, how a field with no declaration was reported as
        the API entry's input cap rather than the app's own policy.
        """

        return self._public_record_for(public_name, relay_gpt_window=False)

    def _public_record_for(
        self, public_name: str, *, relay_gpt_window: bool
    ) -> ContextRecord:
        """The shared resolution behind both windows, before the policy split."""

        self._sync_cache()
        unknown, _ = self._runtime_values()
        records = self._resolved_route_records(public_name)
        if not records and self._public_name_generates_images(public_name):
            # A generator no profile describes does not fall back to the
            # unknown-model placeholder; that placeholder is a guess about a
            # conversation, and this route has none.  The managed catalog and
            # the pane then state "no window" instead of 500,000 tokens of
            # memory for a model that never reads a prompt.
            return ContextRecord(
                context_window=0,
                max_context_window=0,
                effective_context_window_percent=DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT,
            )
        resolved = self._context_record_from_records(
            records,
            unknown=unknown,
        )
        stated = self._stated_contexts(public_name)
        if not stated:
            return (
                self._relay_gpt_window(public_name, resolved)
                if relay_gpt_window
                else resolved
            )
        window = min(stated)
        # The readings answer for their own routes; the routes the registry did
        # resolve keep their window in the group's minimum.
        floor = self._narrowest_resolved_window(public_name)
        if floor is not None:
            window = min(window, floor)
        return ContextRecord(
            context_window=window,
            max_context_window=window,
            effective_context_window_percent=DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT,
        )

    def _relay_gpt_window(
        self, public_name: str, record: ContextRecord
    ) -> ContextRecord:
        """Keep this app's GPT default for a relay route the API entry narrows.

        ``openai/<id>`` in a deployment names the wire, not the service: a relay
        route addresses ``openai/gpt-6.2-astra`` through the OpenAI adapter, and
        the downloaded profiles that match that spelling
        describe OpenAI's own API product.  Its input cap is not the window a
        subscription relay lane accepts -- ``gpt-6.2-astra(fast)`` routes on
        three different relays, and pi.dev's ``openai/gpt-6.2-astra`` entry
        states 272,000 while the lanes serve the model's larger subscription
        window.  The app's GPT policy is the conservative number to publish
        there; a route pointed at the provider's own address keeps the profile,
        an explicit route window still wins (``record_for``), and a reading the
        resolution already accepted is used as stated instead of being floored --
        this fills the case where no reading answered.

        The floor is a *policy*, not a capability claim: the model's own copies
        state a ceiling at or above it (Codex's gpt-6.2-astra states 872,000),
        so publishing 500,000 compacts within what the model can hold.
        """

        if not 0 < record.context_window < GPT_DEFAULT_CONTEXT_WINDOW:
            return record
        if not self._serves_relay_gpt(public_name):
            return record
        return ContextRecord(
            context_window=GPT_DEFAULT_CONTEXT_WINDOW,
            max_context_window=max(
                record.max_context_window, GPT_DEFAULT_CONTEXT_WINDOW
            ),
            effective_context_window_percent=record.effective_context_window_percent,
        )

    def _serves_relay_gpt(self, public_name: str) -> bool:
        """Whether every route is a GPT model on an address that is not OpenAI's.

        The wire's own model id has to be GPT-family: an alias named ``gpt-5.2``
        that points at ``openai/kimi-k3`` is that other model, and inheriting
        the GPT policy for it is the alias defect the route-first lookup exists
        to avoid.  Every route has to be on a relay: one official route in the
        group keeps the profile, because that route's API entry is the window
        the group's narrowest member will enforce.  An empty ``api_base`` is
        LiteLLM's default, which is the provider's own endpoint for an
        ``openai/`` route, so it keeps the profile the catalogs state.
        """

        deployments = self._load_route_deployments(public_name)
        if not deployments:
            return False
        for deployment in deployments:
            params = deployment.get("litellm_params")
            params = params if isinstance(params, Mapping) else {}
            model_id = str(params.get("model") or "").strip()
            if not gpt_family_model_name(model_id.rsplit("/", 1)[-1]):
                return False
            host = _api_base_host(params.get("api_base"))
            if not host or host == "api.openai.com":
                return False
        return True

    def _public_name_generates_images(self, public_name: str) -> bool:
        """Whether this route's model is one the app can state serves images.

        Asked of the route's wire names, and of the public name beside them: a
        group spelled one way may address an upstream under another.  The
        catalog's modality, LiteLLM's mode and a past probe all answer here, so
        the pane and the managed catalog agree with whatever the probe last
        measured on a name no bundled table carries yet.
        """

        names = [
            str(deployment.get("litellm_params", {}).get("model") or "")
            if isinstance(deployment.get("litellm_params"), Mapping)
            else ""
            for deployment in self._load_route_deployments(public_name)
        ]
        names = [name.strip() for name in names if name.strip()]
        names.append(public_name)
        try:
            return self.states_image_generation(names)
        except Exception:
            return False

    def record_for(self, public_name: str) -> ContextRecord:
        """Resolve one public model's context policy.

        An explicitly configured window wins over registry metadata: the user
        knows the relay in front of the route, so a public model whose routes
        declare ``model_info.max_input_tokens`` keeps that value even when a
        better-known upstream profile resolves a different window.  The group
        reports the smallest declared value, the same safe direction every
        inferred lookup already takes.
        """

        resolved = self.default_record_for(public_name)
        contexts = self._custom_contexts(public_name)
        if not contexts:
            return resolved
        context = min(contexts)
        return ContextRecord(
            context_window=context,
            max_context_window=context,
            effective_context_window_percent=DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT,
        )

    def declared_window_for(self, public_name: str) -> int | None:
        """The window the user declared on this group's routes, if any.

        ``record_for`` answers what the app publishes -- the declaration when
        there is one, else the registry's fallback.  A probe may only test the
        first: the fallback is this app's own policy, not a claim by the route,
        and asking a route to honour a number it never stated would spend a
        large request on a question nobody asked.  The group takes the smallest
        declaration, the same safe direction ``record_for`` takes.
        """

        contexts = self._custom_contexts(public_name)
        return min(contexts) if contexts else None

    def _resolve_context_record(self, model_id: str) -> dict[str, Any] | None:
        record = _lookup(self._records, model_id)
        if record is None:
            for candidate in [model_id.casefold(), *_candidate_ids(model_id)]:
                alias = _BUNDLED_ALIASES.get(candidate)
                if alias:
                    record = _lookup(self._records, alias)
                    if record is not None:
                        break
        if record is None:
            record = self._resolve_provider_record(model_id)
        return record

    def image_metadata_for_model_id(
        self,
        model_id: str,
        *,
        refresh: bool = False,
    ) -> dict[str, Any] | None:
        """Return public image metadata, optionally refreshing public catalogs."""

        self._sync_cache()
        if refresh:
            self.refresh_if_due()
        return self._image_metadata_for_model_id(model_id)

    def _image_metadata_for_model_id(self, model_id: str) -> dict[str, Any] | None:
        """The lookup itself, for callers that already synced the cache."""

        candidates = _candidate_ids(model_id)
        if not candidates:
            return None
        records = self._records
        if isinstance(records, RecordLookupIndex):
            matched = records.image_matches(candidates)
            if not matched:
                return None
            # Highest priority wins; equal priorities keep the record the
            # ordered scan would have seen first.
            record_id = max(matched, key=lambda key: (matched[key][0], -matched[key][1]))
            record = records.get(record_id)
        else:  # a plain mapping, as a test may hand over
            record = None
            best: tuple[int, int] | None = None
            for index, (record_id, candidate_record) in enumerate(records.items()):
                if not isinstance(candidate_record, Mapping):
                    continue
                if not isinstance(candidate_record.get("image_model_metadata"), Mapping):
                    continue
                if not any(
                    record_id == candidate or record_id.endswith(f"/{candidate}")
                    for candidate in candidates
                ):
                    continue
                rank = (_positive_int(candidate_record.get("priority")) or 0, -index)
                if best is None or rank > best:
                    best, record = rank, candidate_record
        metadata = record.get("image_model_metadata") if isinstance(record, Mapping) else None
        return dict(metadata) if isinstance(metadata, Mapping) else None

    def states_image_generation(self, model_ids: Sequence[str]) -> bool:
        """Whether this registry can say these ids are image generators.

        Three statements settle the question, in the order they are trusted:
        the public catalogs' modality, LiteLLM's cost-map ``mode``, and finally
        this app's own probe result (``remember_image_generator``), which is the
        only one that can name a model no table has caught up with yet.  The
        cost map answers for an id it states or for its family, so the next
        edition of a listed generator (``gemini-nano-banana-3`` beside
        ``gemini-nano-banana-2.1``) needs neither a refresh nor a probe.

        A name none of the three carries keeps the historical answer
        (``False``): an unreadable table is not evidence that a route generates
        images.
        """

        self._sync_cache()
        if any(self._image_metadata_for_model_id(model_id) for model_id in model_ids):
            return True
        if _litellm_states_image_generation(model_ids):
            return True
        if _name_states_image_generation(model_ids):
            return True
        return self._remembered_image_generator(model_ids)

    def states_video_generation(self, model_ids: Sequence[str]) -> bool:
        """Whether this registry can say these ids generate video.

        Use the cost map, bundled names, public records and remembered
        provider declarations or probe results.
        """

        self._sync_cache()
        if _litellm_states_video_generation(model_ids):
            return True
        if _name_states_video_generation(model_ids):
            return True
        ids = [model_ids] if isinstance(model_ids, str) else list(model_ids)
        candidates = [
            candidate
            for model_id in ids
            for candidate in _candidate_ids(str(model_id))
        ]
        if not candidates:
            return False
        for key in _suffix_match_keys(self._records, candidates):
            record = self._records.get(key)
            if isinstance(record, Mapping) and record.get("generates_video") is True:
                return True
        return self._remembered_video_generator(ids)

    def states_audio_generation(self, model_ids: Sequence[str] | str) -> bool:
        """Whether one of these ids states the audio-generation family."""

        self._sync_cache()
        return (
            _litellm_states_audio_generation(model_ids)
            or _name_states_audio_generation(model_ids)
        )

    def is_remembered_image_generator(self, model_ids: Sequence[str]) -> bool:
        """Whether a probe already established that one of these ids is a generator.

        Kept beside the stated windows for the same reason: the probe is the
        only surface that ever asks the Images question, and the pane and the
        managed catalog are written by domains that never perform it.  A
        reading, not a declaration -- the id keys it, exactly as a stated
        window does.
        """

        self._sync_cache()
        return self._remembered_image_generator(model_ids)

    def _remembered_image_generator(self, model_ids: Sequence[str]) -> bool:
        for model_id in model_ids:
            for key in _image_generator_keys(model_id):
                if self._image_generators.get(key) is True:
                    return True
        return False

    def remember_image_generator(self, model_ids: Sequence[str], *, generator: bool = True) -> None:
        """Record that a probe found these ids served (or not) by the Images wire.

        Only an answered Images endpoint records here, so this is evidence and
        not a guess; ``generator=False`` records the negative a chat-answering
        route already proved, which is what keeps a model that later appears in
        no table from being re-asked.
        """

        recorded = {
            key: bool(generator)
            for model_id in model_ids
            for key in _image_generator_keys(model_id)
        }
        if not recorded:
            return
        self._sync_cache()
        if all(self._image_generators.get(name) is value for name, value in recorded.items()):
            return
        self._image_generators.update(recorded)
        self._write_cache()

    def is_remembered_video_generator(self, model_ids: Sequence[str]) -> bool:
        """Whether a probe already established that one of these ids is video."""

        self._sync_cache()
        return self._remembered_video_generator(model_ids)

    def _remembered_video_generator(self, model_ids: Sequence[str]) -> bool:
        for model_id in model_ids:
            for key in _image_generator_keys(model_id):
                if self._video_generators.get(key) is True:
                    return True
        return False

    def remember_video_generator(self, model_ids: Sequence[str], *, generator: bool = True) -> None:
        """Record video output declared by a listing or measured by a probe."""

        recorded = {
            key: bool(generator)
            for model_id in model_ids
            for key in _image_generator_keys(model_id)
        }
        if not recorded:
            return
        self._sync_cache()
        if all(self._video_generators.get(name) is value for name, value in recorded.items()):
            return
        self._video_generators.update(recorded)
        self._write_cache()

    def image_metadata_for_model_ids(
        self,
        model_ids: Sequence[str],
        *,
        refresh: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Resolve image metadata for concrete route model ids."""

        self._sync_cache()
        if refresh:
            self.refresh_if_due()
        resolved: dict[str, dict[str, Any]] = {}
        for model_id in model_ids:
            metadata = self._image_metadata_for_model_id(model_id)
            if metadata:
                resolved[str(model_id).strip()] = metadata
        return resolved

    def _reasoning_record(self, model_id: str) -> Mapping[str, Any] | None:
        normalized_id = model_id.strip().casefold()
        if "@" in normalized_id:
            normalized_id = normalized_id.split("@", 1)[0]
        record = self._records.get(normalized_id)
        if record is None and "/" not in normalized_id:
            record = _lookup(self._records, normalized_id)
        if record is None and "/" in normalized_id:
            # A deployment states its model with the upstream's own prefix
            # (``openai/glm-5.3-flash``), and a provider-qualified id is
            # deliberately never fuzzy-matched here: inheriting whichever
            # catalogue entry ends in the same name is how a relay route was
            # handed another provider's ladder.  A policy this app declares for
            # the model itself is not that kind of guess, so the declared name
            # answers for its prefixed spellings too.
            record = _BUNDLED_RECORDS.get(normalized_id.rsplit("/", 1)[-1])
        if record is None:
            alias = _BUNDLED_ALIASES.get(normalized_id)
            if alias:
                record = _lookup(self._records, alias)
        # A provider-qualified public copy that only says a model reasons
        # states no ladder, and ``_reasoning_capability`` fills that in with
        # Pi's default levels through ``high``.  The Codex catalogue's own bare
        # entry may state the ladder for that same model, and a statement
        # outranks that inference.  A prefixed record that states its own
        # levels is kept.  Only the Codex entry is consulted: a relay policy
        # this app bundles is measured on one provider's routes and must not
        # be handed to a vendor-prefixed deployment that states its own name.
        if (
            record is not None
            and record.get("reasoning") is True
            and "/" in normalized_id
            and not _states_reasoning_levels(record)
        ):
            declared = self._records.get(normalized_id.rsplit("/", 1)[-1])
            if (
                declared is not None
                and declared.get("source") == _CODEX_SOURCE
                and _states_reasoning_levels(declared)
            ):
                merged = dict(declared)
                if isinstance(record.get("reasoning"), bool):
                    merged["reasoning"] = record["reasoning"]
                record = merged
        return record

    def reasoning_for_model_id(self, model_id: str) -> ReasoningCapability | None:
        """Return the reasoning policy stated for this exact model or alias."""

        self._sync_cache()
        record = self._wire_stated_reasoning(model_id) or self._reasoning_record(model_id)
        return _reasoning_capability(record) if record is not None else None

    def _wire_stated_reasoning(self, model_id: str) -> Mapping[str, Any] | None:
        """The reasoning ladder this route's own upstream catalog stated.

        A catalog states the bare id it publishes (``step-5``) while a relay
        deployment addresses the same model as ``openai/step-5``, so the adapter
        prefix is removed exactly as it is for a stated window.  The id is
        matched by identity, not spelling, for the same reason.

        This outranks a public copy of the same name: the catalog belongs to the
        upstream serving the route, while a public record is an inference about
        a name that several providers may spell differently.
        """

        wire = str(model_id or "").strip()
        if "@" in wire:
            wire = wire.split("@", 1)[0]
        if not wire:
            return None
        # A route states the wire id, which may be a provider-qualified name of
        # the same model (``openai/step-5``); a catalog may state either that
        # name or the bare id it publishes.  The stated spelling is asked for
        # first, because a public name can itself contain a slash.
        candidates = [wire]
        if "/" in wire:
            candidates.append(wire.split("/", 1)[1].strip())
        for candidate in candidates:
            if not candidate:
                continue
            key = candidate.casefold()
            for source in (self._live_stated_reasoning(), self._stated_reasoning):
                if not isinstance(source, Mapping):
                    continue
                value = source.get(candidate)
                if value is None:
                    for name, entry in source.items():
                        if isinstance(name, str) and name.casefold() == key:
                            value = entry
                            break
                if not isinstance(value, Mapping):
                    continue
                fields = _stated_reasoning_fields(value)
                if fields is not None:
                    return fields
        return None

    def _live_stated_reasoning(self) -> Mapping[str, Mapping[str, Any]] | None:
        """The caller's own catalog readings, when it has any to hand over."""

        reader = self._stated_reasoning_reader
        if reader is None:
            return None
        try:
            live = reader()
        except Exception:
            return None
        return live if isinstance(live, Mapping) else None

    def _wire_reasoning_record(self, model_id: str) -> Mapping[str, Any] | None:
        stated = self._wire_stated_reasoning(model_id)
        if stated is not None:
            return stated
        record = self._reasoning_record(model_id)
        if record is not None and _reasoning_capability(record) is not None:
            return record
        # A relay's OpenAI prefix names its protocol, not the model vendor.
        # Keep any concrete policy first, then resolve the same unqualified ID.
        bare = model_id.split("@", 1)[0].rpartition("/")[2]
        return (self._reasoning_record(bare) or record) if bare != model_id else record

    def reasoning_for_wire_model_id(self, model_id: str) -> ReasoningCapability | None:
        self._sync_cache()
        record = self._wire_reasoning_record(model_id)
        return _reasoning_capability(record) if record is not None else None

    def catalog_reasoning_for(self, public_name: str) -> ReasoningCapability:
        """Publish known capabilities; offer the full dial for unknown IDs only."""

        self._sync_cache()
        route_ids = self._load_route_model_ids(public_name)
        # A route's own upstream catalog is the authority for its ladder.  When
        # any deployment states one, publish the common surface of those
        # statements only: a public copy of a sibling's alias is an inference
        # about a name, and letting it shrink the group is how ``hy4flash`` --
        # whose WorkBuddy route states the full vocabulary -- was published
        # with only ``high`` because its free sibling's public record did not.
        # The request path still resolves each selected deployment's own
        # surface, so a sibling that really is narrower keeps its clamp.
        stated: list[ReasoningCapability] = []
        for model_id in route_ids:
            record = self._wire_stated_reasoning(model_id)
            capability = _reasoning_capability(record) if record is not None else None
            if capability is not None:
                stated.append(capability)
        if stated:
            return self._common_reasoning(stated)
        ids = dict.fromkeys((*route_ids, public_name))
        known = [record for model_id in ids if (record := self._wire_reasoning_record(model_id)) is not None]
        if not known:
            return ReasoningCapability(True, REASONING_LEVELS, "medium")
        # A context-only record establishes that the ID is known, but says
        # nothing about levels a provider's record explicitly declares.
        declared = [capability for record in known if (capability := _reasoning_capability(record)) is not None]
        return self._common_reasoning(declared) if declared else ReasoningCapability(None, (), None)

    def reasoning_for(self, public_name: str) -> ReasoningCapability | None:
        """Return the common safe reasoning surface for a public route group."""

        route_ids = self._load_route_model_ids(public_name)
        model_ids = route_ids or [public_name]
        capabilities = [self.reasoning_for_model_id(model_id) for model_id in model_ids]
        if not capabilities or any(capability is None for capability in capabilities):
            return None
        resolved = self._common_reasoning([capability for capability in capabilities if capability is not None])
        return resolved if resolved.supported_levels else None

    @staticmethod
    def _common_reasoning(resolved: Sequence[ReasoningCapability]) -> ReasoningCapability:
        common = set(resolved[0].supported_levels)
        for capability in resolved[1:]:
            common.intersection_update(capability.supported_levels)
        supported = tuple(level for level in REASONING_LEVELS if level in common)
        reasoning_values = {capability.reasoning for capability in resolved}
        reasoning = reasoning_values.pop() if len(reasoning_values) == 1 else None
        maps = [capability.thinking_level_map for capability in resolved]
        common_map = maps[0] if all(mapping == maps[0] for mapping in maps[1:]) else None
        preferred_defaults = [
            capability.default_level
            for capability in resolved
            if capability.default_level in supported
        ]
        preferred = preferred_defaults[0] if preferred_defaults else None
        return ReasoningCapability(
            reasoning=reasoning,
            supported_levels=supported,
            default_level=_default_reasoning_level(supported, preferred),
            thinking_level_map=dict(common_map) if common_map is not None else None,
        )


def default_context_cache_path(runtime_root: Path | str) -> Path:
    """Return the private cache path under the app's own runtime root."""

    return Path(runtime_root).expanduser() / MODEL_CONTEXT_CACHE_FILE_NAME


def legacy_context_cache_paths(codex_home: Path | str) -> tuple[Path, ...]:
    """Return retired in-Codex-home cache copies, newest spelling first."""

    home = Path(codex_home).expanduser()
    return tuple(home / name for name in PREVIOUS_MODEL_CONTEXT_CACHE_FILE_NAMES)


__all__ = [
    "ContextRecord",
    "DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT",
    "DEFAULT_MODEL_CONTEXT_REFRESH_HOURS",
    "MODEL_CONTEXT_CACHE_FILE_NAME",
    "MODEL_CONTEXT_SOURCES",
    "payload_states_video_generation",
    "PREVIOUS_MODEL_CONTEXT_CACHE_FILE_NAMES",
    "ModelContextRegistry",
    "REASONING_LEVELS",
    "ReasoningCapability",
    "SEARCH_TOOL_CAPABILITY_BRIDGE",
    "SEARCH_TOOL_CAPABILITY_NATIVE",
    "SEARCH_TOOL_CAPABILITY_UNSUPPORTED",
    "UNKNOWN_MODEL_CONTEXT_WINDOW",
    "default_context_cache_path",
    "gpt_family_model_name",
    "legacy_context_cache_paths",
    "published_reasoning_levels",
]
