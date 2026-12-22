"""Antigravity's Enterprise Gateway catalog and model-id spelling.

Antigravity (the desktop App and the ``agy`` CLI) reads an Enterprise Gateway
from ``~/.gemini/config/config.json``.  With ``wireProtocol: "openai"`` it asks
the gateway for ``/v1/models`` and lists ``models.listSource`` when one is
stated.  The catalog it reads there is its own shape -- ``{"list": [...]}`` --
not the OpenAI listing, and the one field it does not guess is a model's
window: a model it does not know is given 200K tokens regardless of its real
context.

The App gathers a model's reasoning variants into one picker row when their
names end ``(Low)``/``(Medium)``/``(High)``/``(XHigh)``/``(Max)`` and sends the
chosen id verbatim.  Both integrations therefore spell a route as
``<public>:<level>``.  The gateway lists those rows inside its 32-entry limit
(``gateway_entries``); the native-catalog bridge lists every row without that
limit (``bridge_entries``).  The data plane strips the suffix into the
request's reasoning effort when the client did not state one.  This module owns
both halves of that spelling, so the rows a save starts on and the ids the
proxy serves cannot disagree about which levels exist.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from .core.model_catalog import route_serves_only_generation
from .core.model_contexts import ModelContextRegistry


#: The wire value Antigravity's settings state for an OpenAI-compatible
#: gateway, and the query value its remote catalog is fetched with.
GATEWAY_WIRE_PROTOCOL = "openai"
CATALOG_FORMAT = "antigravity"
CATALOG_QUERY = f"format={CATALOG_FORMAT}"
CATALOG_PATH = "/v1/models"

#: The model-id suffix Antigravity sends for one reasoning level.  Its picker
#: only recognises these five names; ``minimal``/``off`` are not a choice it
#: offers, so they never become a suffix of their own.
REASONING_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
LEVEL_NAMES = {
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra High",
    "max": "Max",
}

#: Antigravity's gateway keeps the first 32 catalog entries and drops the
#: rest.  Listing every route once, then spending the remaining places on
#: variants, is what keeps a long router's models visible instead of turning
#: them into reasoning rows.  The native-catalog bridge has no such bound.
MAX_CATALOG_ENTRIES = 32

#: The app caps output for a model it does not know at 4K tokens; a gateway
#: model that states no output limit would cut long edits there.  The Gemini
#: family's own profile is 65,535, and 32,768 is the value third-party gateway
#: guides use for models whose real output limit the catalog does not carry.
DEFAULT_MAX_OUTPUT_TOKENS = 32_768


def catalog_url(base_url: str) -> str:
    """The ``listSource`` address for one gateway origin.

    ``base_url`` is Antigravity's gateway ``url`` (no ``/v1``); the catalog is
    the proxy's own model listing, fetched with the gateway key.
    """

    origin = base_url.strip().rstrip("/")
    if origin.endswith("/v1"):
        origin = origin[:-3]
    return f"{origin}{CATALOG_PATH}?{CATALOG_QUERY}"


def gateway_origin(base_url: str) -> str:
    """The gateway ``url`` value Antigravity expects: an origin, not ``/v1``."""

    origin = base_url.strip().rstrip("/")
    return origin[:-3] if origin.endswith("/v1") else origin


def split_model_id(
    model_id: object,
    public_names: Iterable[str],
) -> tuple[str, str] | None:
    """Split ``<public>:<level>`` when ``<public>`` is a name the router serves.

    The prefix is matched against the router's own names rather than splitting
    on the last colon, because a public name may itself contain a colon (a
    provider-qualified id is a normal route name).  A name that merely looks
    suffixed but is not one of the router's routes is left untouched, exactly as
    any other unknown model is.
    """

    if not isinstance(model_id, str):
        return None
    value = model_id.strip()
    if ":" not in value:
        return None
    names = {name for name in public_names if isinstance(name, str) and name}
    if not names or value in names:
        # An exact route name wins over its reading as a suffix: a real model
        # may itself end in ``:high``, and the router already serves it.
        return None
    for level in REASONING_LEVELS:
        suffix = f":{level}"
        if len(value) > len(suffix) and value.casefold().endswith(suffix):
            base = value[: -len(suffix)]
            if base in names:
                return base, level
    return None


def _facts_for(
    facts: Mapping[str, Mapping[str, object]] | None,
    name: str,
) -> Mapping[str, object] | None:
    value = facts.get(name) if isinstance(facts, Mapping) else None
    return value if isinstance(value, Mapping) else None


def _declared_levels(
    registry: ModelContextRegistry,
    name: str,
    facts: Mapping[str, Mapping[str, object]] | None,
) -> tuple[str, ...]:
    """The levels this route offers Antigravity, weakest first.

    The authenticated OpenAI listing already carries ``supported_efforts``;
    using it keeps the picker's levels the same ones the data plane states and
    avoids a second, registry-only lookup disagreeing with the row.  A row that
    does not carry them uses the same registry policy as the listing.
    Antigravity has no ``ultra`` row.
    One level is no choice -- the App shows such a model once, by its plain
    name -- so only two or more become variants.
    """

    fact = _facts_for(facts, name)
    raw = fact.get("supported_levels") if fact is not None else None
    levels: Sequence[str]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        levels = tuple(
            str(level).strip().lower()
            for level in raw
            if isinstance(level, str) and level.strip()
        )
    else:
        try:
            levels = registry.catalog_reasoning_for(name).supported_levels
        except Exception:
            return ()
    if not levels:
        return ()
    selected = tuple(level for level in REASONING_LEVELS if level in levels)
    return selected if len(selected) >= 2 else ()


def _thinks(
    registry: ModelContextRegistry,
    name: str,
    facts: Mapping[str, Mapping[str, object]] | None,
) -> bool:
    fact = _facts_for(facts, name)
    raw = fact.get("supported_levels") if fact is not None else None
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        return any(
            isinstance(level, str) and level.strip().lower() not in {"none", "off"}
            for level in raw
        )
    try:
        capability = registry.catalog_reasoning_for(name)
    except Exception:
        return False
    if capability is None:
        return False
    return any(level not in {"none", "off"} for level in capability.supported_levels)


def _positive_int(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 0


def _entry(
    registry: ModelContextRegistry,
    name: str,
    level: str | None,
    facts: Mapping[str, Mapping[str, object]] | None = None,
) -> dict[str, object] | None:
    fact = _facts_for(facts, name)
    window = _positive_int(fact.get("context_window")) if fact is not None else 0
    if window <= 0:
        try:
            context = registry.record_for(name)
        except Exception:
            context = None
        window = _positive_int(context.context_window) if context is not None else 0
    if window <= 0:
        # A generator has no conversation to hold; the App's picker is a list
        # of conversations, so it would only offer a choice that cannot work.
        return None
    output = _positive_int(fact.get("max_output_tokens")) if fact is not None else 0
    if output <= 0:
        output = DEFAULT_MAX_OUTPUT_TOKENS
    # Antigravity reserves maxOutputTokens inside the model's context window:
    # its usable input budget is maxTokens - maxOutputTokens.  This route's
    # window is an input window, so add the output allowance back to maxTokens
    # to keep Antigravity's usable context equal to the route's own window.
    output = min(output, window)
    model_id = f"{name}:{level}" if level else name
    display = f"{name} ({LEVEL_NAMES[level]})" if level else name
    entry: dict[str, object] = {
        "modelId": model_id,
        "displayName": display,
        "maxTokens": window + output,
        "maxOutputTokens": output,
    }
    if _thinks(registry, name, facts):
        entry["supportsThinking"] = True
    vision: object = fact.get("supports_images") if fact is not None else None
    if not isinstance(vision, bool):
        try:
            vision = registry.vision_for(name)
        except Exception:
            vision = None
    if vision is True:
        entry["supportsImages"] = True
    return entry


def listing_facts(rows: Sequence[object]) -> dict[str, dict[str, object]]:
    """The per-model facts an authenticated OpenAI listing already states.

    LiteLLM's listing carries the route's context, output limit, supported
    reasoning levels and image capability.  Keeping them beside the name means
    the Antigravity catalog describes the same model the data plane routes,
    rather than asking a second cache that may not have the row.
    """

    facts: dict[str, dict[str, object]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        value = row.get("id", row.get("model_name"))
        if not isinstance(value, str):
            continue
        name = value.strip()
        if not name:
            continue
        fact: dict[str, object] = {}
        levels = row.get("supported_efforts")
        if levels is None:
            levels = row.get("supported_reasoning_levels")
        if isinstance(levels, Sequence) and not isinstance(levels, (str, bytes, bytearray)):
            cleaned: list[str] = []
            for level in levels:
                if isinstance(level, str) and level.strip():
                    spelling = level.strip().lower()
                    if spelling not in cleaned:
                        cleaned.append(spelling)
            fact["supported_levels"] = tuple(cleaned)
        window = _positive_int(row.get("context_window")) or _positive_int(
            row.get("max_input_tokens")
        ) or _positive_int(row.get("context_length"))
        if window:
            fact["context_window"] = window
        output = _positive_int(row.get("max_output_tokens"))
        if output:
            fact["max_output_tokens"] = output
        images = row.get("supports_images")
        if images is None:
            images = row.get("supports_vision")
        if isinstance(images, bool):
            fact["supports_images"] = images
        facts[name] = fact
    return facts


def gateway_entries(
    names: Sequence[str],
    *,
    registry: ModelContextRegistry | None = None,
    facts: Mapping[str, Mapping[str, object]] | None = None,
    start: str = "",
    limit: int = MAX_CATALOG_ENTRIES,
) -> list[dict[str, object]]:
    """Build the ``list`` Antigravity's catalog reads.

    The App keeps at most 32 entries.  Every model is listed once; models with
    at least two levels then get their first two levels while the budget holds,
    so a long roster cannot spend every spare place on its first few models.
    After that the start model gets its remaining levels, then the other paired
    models take one more level each, weakest first.  A model that cannot get a
    pair is listed by its plain id: a lone ``(Low)`` row would look like a menu
    but offer no choice.

    ``start`` is the model the App is set to start on (``defaultModelId``
    without a level); it gets priority for its levels and is kept in the list
    even when it falls past the 32-model boundary.
    """

    resolved = registry or ModelContextRegistry()
    try:
        from .model_list_filter import agent_model_list_filter_enabled

        hide_generators = agent_model_list_filter_enabled()
    except Exception:
        hide_generators = True
    ordered: list[str] = []
    seen: set[str] = set()
    for value in names:
        if not isinstance(value, str):
            continue
        name = value.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        if hide_generators:
            try:
                if route_serves_only_generation(name, registry=resolved):
                    continue
            except Exception:
                pass
        ordered.append(name)
    ordered.sort(key=str.casefold)
    if not ordered or limit <= 0:
        return []

    levels = {name: _declared_levels(resolved, name, facts) for name in ordered}
    models = ordered[:limit]
    start_name = start.strip() if isinstance(start, str) else ""
    split = split_model_id(start_name, ordered) if start_name else None
    if split is not None:
        start_name = split[0]
    if start_name not in ordered:
        start_name = ""
    if start_name and start_name not in models:
        # The model in use keeps its place even when it is past the boundary,
        # exactly as the App's own start id would otherwise disappear.
        models[-1] = start_name
    if not models:
        return []
    start_name = start_name or models[0]
    priority = [start_name, *(name for name in models if name != start_name)]

    picked: dict[str, list[str]] = {name: [] for name in models}
    room = limit - len(models)
    # First pass: one extra entry for every model that has a second level.
    for name in priority:
        if room <= 0:
            break
        if len(levels.get(name, ())) >= 2:
            picked[name] = list(levels[name][:2])
            room -= 1
    # The model the App starts on gets its full ladder before the rest.
    if len(picked.get(start_name, ())) >= 2:
        for level in levels.get(start_name, ())[2:]:
            if room <= 0:
                break
            picked[start_name].append(level)
            room -= 1
    # Remaining places go round-robin by level, so later models get a third
    # choice before any earlier model gets its fourth.
    for index in range(2, max((len(value) for value in levels.values()), default=0)):
        if room <= 0:
            break
        for name in priority:
            if room <= 0:
                break
            if name == start_name:
                continue
            if index < len(levels.get(name, ())) and len(picked[name]) < index + 1:
                picked[name].append(levels[name][index])
                room -= 1

    entries: list[dict[str, object]] = []
    for name in models:
        chosen = picked[name]
        if len(chosen) >= 2:
            for level in chosen:
                entry = _entry(resolved, name, level, facts)
                if entry is not None:
                    entries.append(entry)
        else:
            entry = _entry(resolved, name, None, facts)
            if entry is not None:
                entries.append(entry)
    return entries[:limit]


def bridge_entries(
    names: Sequence[str],
    *,
    registry: ModelContextRegistry | None = None,
    facts: Mapping[str, Mapping[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Build the entries the native-catalog bridge writes.

    Every conversational route is listed once; a route with at least two
    levels is listed once per level so the App groups them into one row with
    an effort menu.  A route with no level is listed by its plain id, and a
    generator is left out: its model has no conversation for the picker to
    hold.  The bridge has no 32-entry limit, so this is the full roster.
    """

    resolved = registry or ModelContextRegistry()
    try:
        from .model_list_filter import agent_model_list_filter_enabled

        hide_generators = agent_model_list_filter_enabled()
    except Exception:
        hide_generators = True
    ordered: list[str] = []
    seen: set[str] = set()
    for name in names:
        if not isinstance(name, str):
            continue
        candidate = name.strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if hide_generators:
            try:
                if route_serves_only_generation(candidate, registry=resolved):
                    continue
            except Exception:
                pass
        ordered.append(candidate)
    ordered.sort(key=str.casefold)
    if not ordered:
        return []

    entries: list[dict[str, object]] = []
    for name in ordered:
        levels = _declared_levels(resolved, name, facts)
        if len(levels) >= 2:
            for level in levels:
                entry = _entry(resolved, name, level, facts)
                if entry is not None:
                    entries.append(entry)
        else:
            entry = _entry(resolved, name, None, facts)
            if entry is not None:
                entries.append(entry)
    return entries


def default_model_id(
    names: Sequence[str],
    *,
    registry: ModelContextRegistry | None = None,
    facts: Mapping[str, Mapping[str, object]] | None = None,
    limit: int = MAX_CATALOG_ENTRIES,
    current: str = "",
) -> str:
    """The ``models.defaultModelId`` a save writes, or ``""`` when nothing fits.

    It is the first catalog entry's model, preferring that model's middle
    level, so the id always names a row the App's catalog publishes.  A model
    with levels starts at its middle level when the catalog carries it, and at
    its first listed level otherwise; both are rows the catalog states.
    """

    ids = [str(entry["modelId"]) for entry in gateway_entries(
        names, registry=registry, facts=facts, start=current, limit=limit,
    )]
    if not ids:
        return ""
    if current in ids:
        return current

    def base(model_id: str) -> str:
        variant = split_model_id(model_id, names)
        return variant[0] if variant is not None else model_id

    start = base(current) if current else base(ids[0])
    same_model = [model_id for model_id in ids if base(model_id) == start]
    choices = same_model or [model_id for model_id in ids if base(model_id) == base(ids[0])]
    medium = f"{base(choices[0])}:medium"
    return medium if medium in choices else choices[0]


__all__ = [
    "CATALOG_FORMAT",
    "CATALOG_PATH",
    "CATALOG_QUERY",
    "DEFAULT_MAX_OUTPUT_TOKENS",
    "GATEWAY_WIRE_PROTOCOL",
    "LEVEL_NAMES",
    "MAX_CATALOG_ENTRIES",
    "REASONING_LEVELS",
    "bridge_entries",
    "gateway_entries",
    "listing_facts",
    "catalog_url",
    "default_model_id",
    "gateway_origin",
    "split_model_id",
]
