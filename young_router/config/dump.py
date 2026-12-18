from __future__ import annotations

import hashlib
import math
import os
import pathlib
import re
import secrets
import tempfile
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

import yaml

from ..api_base import normalize_configured_api_base
from ..atomic_io import restrict_mode
from ..public_names import public_name_key

# PyYAML's pure-Python scanner is ~10x slower than the libyaml one, and this
# module composes the whole configuration several times per commit: once per
# ``_replace_top_level_sections``, and again for every scalar the dumper asks
# to quote.  ``schema`` already takes the C loader for the same reason on the
# read path; the write path is where the cost lands on a settings commit, so it
# takes the same bound loader.  Both loaders emit identical events and dumps
# for every document either accepts.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)

from .schema import (
    DEFAULT_API_KEY_NAME,
    MENU_ACCOUNT_REF_KEY,
    MENU_API_KEY_NAME_KEY,
    MENU_CREDENTIAL_ROUTE_KEY,
    MENU_KEY_BINDING_KEY,
    MENU_MANUAL_ORDER_KEY,
    MENU_MODEL_ENABLED_KEY,
    MENU_ORDER_MODE_KEY,
    MENU_PROVIDER_KEY_ID_KEY,
    MENU_PROVIDER_AUTH_KEY,
    MENU_PROVIDER_CHANNEL_KEY,
    MENU_PROVIDER_SOURCE_KEY,
    MENU_RELAY_CATALOG_MODE_KEY,
    MENU_RELAY_KEYS_KEY,
    MENU_RELAY_KEYS_VERSION,
    MENU_RELAY_SOURCE_MODEL_KEY,
    MENU_ROUTE_KEY,
    MODEL_CONCURRENCY_KEY,
    MODEL_CONCURRENCY_MAX,
    MODEL_NOTE_KEY,
    MODEL_NOTE_MAX_CHARS,
    MODEL_ORDER_MODES,
    PUBLIC_MODEL_CONTEXT_KEY,
    RANDOM_DEPLOYMENT_ID_RE,
    RETIRED_PROVIDER_AUTH_KINDS,
    UPSTREAM_PROTOCOL_MODE_KEY,
    UPSTREAM_URL_SURFACE_KEY,
    _as_dict,
    _as_list,
    _bool_value,
    _positive_int,
    _provider_key_id,
    _provider_auth,
    _provider_channel,
    _provider_source,
    _relay_source,
    _stable_provider_key_id,
    _string_value,
    _upstream_protocol_mode,
    _upstream_url_surface,
    canonical_litellm_model,
    default_upstream_protocol_mode,
    infer_upstream_fallback_surface,
)

_DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\Z")


def _parse_scalar(text: str) -> Any:
    """One editor scalar, without paying a YAML scan for a plain number.

    Every route states an order and many state a concurrency cap, so this ran
    once per route per document render -- and a document render happens inside
    every Apply, every save, and every validation.  A bare decimal is the case
    that dominates and it is exactly the case YAML resolves without any of its
    machinery, so it is answered directly.  Everything else still goes through
    the loader, which is what keeps ``true``, ``1e3``, ``~``, and quoted text
    meaning what the file says.
    """

    stripped = text.strip()
    if not stripped:
        return None
    if _DECIMAL_TEXT.match(stripped) is not None:
        if "." in stripped:
            try:
                value = float(stripped)
            except ValueError:
                return stripped
            return value if math.isfinite(value) else stripped
        try:
            return int(stripped)
        except ValueError:
            return stripped
    try:
        return yaml.load(stripped, Loader=_YAML_LOADER)
    except Exception:
        return stripped


def _numeric_order(value: Any) -> int | float:
    text = str(value).strip()
    if not text:
        # The app's own automatic order starts at 0: the first route of a group
        # is 0 everywhere else this app writes one (a new model, a renumbered
        # group), so a value the file states nowhere keeps that same first slot.
        return 0
    parsed = _parse_scalar(text)
    if isinstance(parsed, bool) or not isinstance(parsed, (int, float)):
        raise ValueError(f"Invalid route order: {text}")
    if isinstance(parsed, float) and not math.isfinite(parsed):
        raise ValueError(f"Invalid route order: {text}")
    return parsed


def _route_concurrency(value: Any) -> int | None:
    """One route's own concurrency cap, or ``None`` when it states none.

    Kept apart from its neighbours because ``0`` is a stated value here — the
    route is unlimited — while an absent key is the route following the
    runtime's default.  Writing one as the other would make a saved route stop
    tracking a setting the user changes later, or start capping a route the user
    deliberately left uncapped.
    """

    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    parsed = _parse_scalar(str(value).strip())
    if isinstance(parsed, bool) or not isinstance(parsed, (int, float)):
        raise ValueError(f"Invalid route concurrency: {value}")
    if isinstance(parsed, float):
        if not math.isfinite(parsed) or not parsed.is_integer():
            raise ValueError(f"Invalid route concurrency: {value}")
        parsed = int(parsed)
    if parsed < 0 or parsed > MODEL_CONCURRENCY_MAX:
        raise ValueError(f"Invalid route concurrency: {value}")
    return parsed


def _set_if_text(target: dict[str, Any], key: str, value: Any) -> None:
    if value is None:
        return
    text = str(value)
    if text != "":
        target[key] = text


def _anchor_part(value: str, fallback: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_]+", "_", value.strip())
    base = re.sub(r"_+", "_", base).strip("_")
    if not base:
        base = fallback
    if not re.match(r"^[A-Za-z_]", base):
        base = f"p_{base}"
    return base


def _make_anchor_name(provider_name: str, suffix: str) -> str:
    base = _anchor_part(provider_name, "provider")
    suffix_part = _anchor_part(suffix, "value")
    return f"{base}_{suffix_part}"


def _provider_key_anchor(provider_name: str, key_name: str) -> str:
    if key_name.strip() == DEFAULT_API_KEY_NAME:
        return _make_anchor_name(provider_name, "api_key")
    return _make_anchor_name(provider_name, f"api_key_{key_name}")


def _model_order_value(model: dict[str, Any]) -> Any:
    """The order this route states, as the selector has to compare it."""

    order_mode = str(model.get("order_mode", "manual")).strip() or "manual"
    try:
        if order_mode == "relay_multiplier":
            effective = model.get("effective_order")
            if effective is None or str(effective).strip() == "":
                return None
            return _numeric_order(effective)
        return _numeric_order(model.get("manual_order", model.get("order", "")))
    except (TypeError, ValueError):
        return None


def order_tier_map(providers: Any) -> dict[tuple[str, float], int]:
    """Rank every public model's distinct orders onto integer tiers.

    LiteLLM 1.110 compares ``order`` as an integer tier and treats any
    non-integral value as *no order at all*: a group whose cheap routes carry
    relay multipliers (``0.09`` ...) then has exactly one ordered route -- the
    manual last-resort ``100`` -- and every request is pinned to it (measured
    live 2026-11-18: 53 of 69 requests on the ``order: 100`` line).

    Ranking, rather than rescaling, is what keeps the ordering exact however
    many decimal places a multiplier carries: the distinct orders of one public
    model are sorted the way the old float comparison sorted them and numbered
    from one.  ``0.091`` and ``0.094`` stay two tiers apart, ``0.09`` stays
    before ``0.5``, and a manual ``0`` stays before both.
    """

    orders: dict[str, set[float]] = {}
    for provider in providers if isinstance(providers, list) else []:
        for model in (provider.get("models") or []) if isinstance(provider, dict) else []:
            if not isinstance(model, dict):
                continue
            name = public_name_key(model.get("model_name", ""))
            value = _model_order_value(model)
            if not name or value is None:
                continue
            try:
                orders.setdefault(name, set()).add(float(value))
            except (TypeError, ValueError):
                continue
    tiers: dict[tuple[str, float], int] = {}
    for name, values in orders.items():
        for rank, value in enumerate(sorted(values)):
            tiers[(name, value)] = rank
    return tiers


def _order_tier(
    order: Any,
    model_name: str,
    tiers: Any,
) -> int | None:
    """The integer tier for one route, or ``None`` when it states no order."""

    try:
        value = float(order)
    except (TypeError, ValueError):
        return None
    if isinstance(tiers, dict):
        tier = tiers.get((public_name_key(model_name), value))
        if isinstance(tier, int):
            return tier
    return int(round(value * 100))


def _deployment_route_key(
    *,
    model_name: str = "",
    litellm_model: str,
    provider_name: str,
    api_base: str = "",
    api_key_name: str = "",
    order: Any = None,
) -> str:
    parts = []
    public_model = str(model_name).strip()
    if public_model:
        parts.append(f"model={public_model}")
    parts.extend([
        f"provider={str(provider_name).strip() or 'unknown-provider'}",
        f"upstream={str(litellm_model).strip() or 'unknown-model'}",
    ])
    host = _api_base_host(api_base)
    if host:
        parts.append(f"host={host}")
    key_part = str(api_key_name).strip()
    if key_part:
        parts.append(f"key={key_part}")
    if order is not None and str(order).strip():
        parts.append(f"order={str(order).strip()}")
    return " / ".join(parts)


def _api_base_host(api_base: str) -> str:
    if not api_base:
        return ""
    parsed = urlparse(api_base if "://" in api_base else f"https://{api_base}")
    return (parsed.hostname or "").lower()


def _random_deployment_id(seen: set[str] | None = None) -> str:
    if seen is None:
        seen = set()
    for _ in range(128):
        deployment_id = hashlib.md5(secrets.token_bytes(32), usedforsecurity=False).hexdigest()[:8]
        if deployment_id not in seen:
            seen.add(deployment_id)
            return deployment_id
    raise RuntimeError("Could not generate a unique deployment token")


def _plain_scalar(value: Any) -> str:
    text = yaml.dump(
        value,
        Dumper=_YAML_DUMPER,
        allow_unicode=True,
        default_flow_style=True,
        sort_keys=False,
        width=1000,
    ).strip()
    if text.endswith("\n..."):
        text = text[:-4].strip()
    elif text == "...":
        text = ""
    return text


def _anchor_scalar(value: Any, anchor: str) -> str:
    if isinstance(value, str) and value:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'&{anchor} "{escaped}"'
    return f"&{anchor} {_plain_scalar(value)}"


def _unique_anchor(anchor: str, seen: set[str]) -> str:
    """One anchor name that no earlier name in this document already uses.

    YAML requires an anchor to be unique, and the names this file derives from
    user labels are not: ``_anchor_part`` keeps only ``[A-Za-z0-9_]``, so a
    label written entirely in Chinese -- which is ordinary for a relay key --
    contributes nothing and two of them become the same anchor.  YAML then
    rejects the whole document as a duplicate anchor, which surfaced in the
    pane as its newly added key being "unavailable".  A collision is therefore
    disambiguated here, at the one place anchors are minted, instead of failing
    the write.  The first name to claim an anchor keeps it, so every document
    that already loads keeps byte-identical anchors.
    """

    if anchor not in seen:
        seen.add(anchor)
        return anchor
    suffix = 2
    while f"{anchor}_{suffix}" in seen:
        suffix += 1
    unique = f"{anchor}_{suffix}"
    seen.add(unique)
    return unique


def _alias_scalar(anchor: str) -> str:
    return f"*{anchor}"


def _normalized_api_keys(provider: dict[str, Any]) -> list[dict[str, Any]]:
    raw_keys = _as_list(provider.get("api_keys"))
    keys: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for index, item in enumerate(raw_keys, start=1):
        item_dict = _as_dict(item)
        key_name = _string_value(item_dict.get("name")).strip() or f"key-{index}"
        key_value = _string_value(item_dict.get("value"))
        if not key_value:
            continue
        if key_name in seen_names:
            raise ValueError(f"Duplicate API key label in provider {provider.get('name', '')}: {key_name}")
        keys.append({
            "id": _provider_key_id(item_dict.get("id"))
            or _stable_provider_key_id(provider.get("name"), key_name),
            "name": key_name,
            "value": key_value,
            "source": _relay_source(item_dict.get("source")),
        })
        seen_names.add(key_name)

    seen_anchors: set[str] = set()
    provider_name = str(provider.get("name", "")).strip()
    for item in keys:
        # A label that reduces to an anchor another label already claimed is
        # disambiguated rather than rejected; see ``_unique_anchor``.
        item["anchor"] = _unique_anchor(_provider_key_anchor(provider_name, item["name"]), seen_anchors)

    return keys


def _api_key_by_name(keys: list[dict[str, Any]], key_name: str) -> dict[str, Any] | None:
    """The one key this name identifies, or ``None`` when no key carries it.

    An empty name is not a lookup: a model that names no key follows the
    provider's default and the caller states that itself.  A name that matches
    nothing is a dangling reference, and resolving it to the provider's first
    key would silently move the route to another credential — the same key the
    next model switch would report as its own.
    """

    if not key_name:
        return None
    for item in keys:
        if item["name"] == key_name:
            return item
    return None


def _api_key_by_id(keys: list[dict[str, Any]], provider_key_id: str) -> dict[str, Any] | None:
    if not provider_key_id:
        return None
    for item in keys:
        if item["id"] == provider_key_id:
            return item
    return None


def _provider_key_metadata(provider: dict[str, Any]) -> dict[str, Any]:
    slots: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for index, raw_item in enumerate(_as_list(provider.get("api_keys")), start=1):
        item = _as_dict(raw_item)
        name = _string_value(item.get("name")).strip() or f"key-{index}"
        if name in seen_names:
            raise ValueError(f"Duplicate API key label in provider {provider.get('name', '')}: {name}")
        seen_names.add(name)
        slots.append({
            "id": _provider_key_id(item.get("id")) or _stable_provider_key_id(provider.get("name"), name),
            "api_key_name": name,
            "source": _relay_source(item.get("source")),
        })
    return {
        "version": MENU_RELAY_KEYS_VERSION,
        "slots": slots,
    }


def _dump_providers_section(providers: list[dict[str, Any]]) -> str:
    lines = ["providers:"]
    seen: set[str] = set()
    for provider in providers:
        name = str(provider.get("name", "")).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        provider_anchor = _make_anchor_name(name, "provider")
        base_anchor = _make_anchor_name(name, "api_base")
        keys = _normalized_api_keys(provider)
        lines.append(f"  {name}: &{provider_anchor}")
        if not _bool_value(provider.get("enabled"), True):
            lines.append("    enabled: false")
        api_base = normalize_configured_api_base(provider.get("api_base", ""))
        if api_base:
            lines.append(f"    api_base: {_anchor_scalar(api_base, base_anchor)}")
        if keys:
            lines.append("    api_keys:")
            for item in keys:
                lines.append(f"      - name: {_plain_scalar(item['name'])}")
                lines.append(f"        value: {_anchor_scalar(item['value'], item['anchor'])}")
        accounts = [
            entry
            for entry in _as_list(provider.get("auth_accounts"))
            if isinstance(entry, dict) and str(entry.get("ref", "")).strip()
        ]
        if accounts:
            # The accounts of a login-backed provider are config, exactly like
            # its keys: one row keeps every account it owns, so a reload serves
            # them all and a second sign-in needs no second provider.
            lines.append("    auth_accounts:")
            for entry in accounts:
                lines.append(f"      - ref: {_plain_scalar(str(entry.get('ref', '')).strip())}")
                label = str(entry.get("label", "") or "").strip()
                if label:
                    lines.append(f"        label: {_plain_scalar(label)}")
                if entry.get("enabled") is False:
                    lines.append("        enabled: false")
        extra = dict(_as_dict(provider.get("extra")))
        extra[MENU_RELAY_KEYS_KEY] = _provider_key_metadata(provider)
        raw_source = extra.get(MENU_PROVIDER_SOURCE_KEY)
        provider_type = _string_value(provider.get("provider_type")).strip()
        station_id = _string_value(provider.get("relay_station_id")).strip()
        if provider_type or station_id:
            raw_source = {
                "kind": provider_type or "custom",
                **({"station_id": station_id} if station_id else {}),
            }
        source = _provider_source(raw_source)
        extra[MENU_PROVIDER_SOURCE_KEY] = source
        raw_auth = extra.get(MENU_PROVIDER_AUTH_KEY)
        auth_kind = _string_value(provider.get("auth_kind")).strip()
        credential_ref = _string_value(provider.get("auth_credential_ref")).strip()
        if auth_kind or credential_ref:
            # Same vocabulary on the way out: a draft read from a document that
            # still names a retired kind must not write it back.
            stored_kind = auth_kind or "api_key"
            raw_auth = {
                "kind": RETIRED_PROVIDER_AUTH_KINDS.get(stored_kind, stored_kind),
                **({"credential_ref": credential_ref} if credential_ref else {}),
            }
        auth = _provider_auth(raw_auth)
        if auth["kind"] == "api_key":
            extra.pop(MENU_PROVIDER_AUTH_KEY, None)
        else:
            extra[MENU_PROVIDER_AUTH_KEY] = auth
        # Which channel this row is, for an integration that serves more than
        # one.  Written only when the draft states one, so a provider outside
        # such an integration keeps no key at all.
        channel = _provider_channel(provider.get("channel"))
        if channel:
            extra[MENU_PROVIDER_CHANNEL_KEY] = channel
        else:
            extra.pop(MENU_PROVIDER_CHANNEL_KEY, None)
        for key, value in extra.items():
            lines.append(f"    {key}: {_plain_scalar(value)}")
    if len(lines) == 1:
        return "providers: {}\n"
    return "\n".join(lines).rstrip() + "\n"


def _entry_from_editor(
    model: dict[str, Any],
    provider: dict[str, Any],
    index: int,
    use_provider_aliases: bool,
    effective_enabled: bool,
    seen_deployment_ids: set[str] | None = None,
    order_tiers: Any = None,
) -> tuple[bool, dict[str, Any]]:
    model_enabled = _bool_value(model.get("model_enabled"), _bool_value(model.get("enabled"), True))
    enabled = effective_enabled
    provider_name = str(provider.get("name", "")).strip()
    model_name = str(model.get("model_name", "")).strip()
    raw_upstream_url_surface = model.get("upstream_url_surface")
    upstream_url_surface = (
        _upstream_url_surface(raw_upstream_url_surface)
        if raw_upstream_url_surface is not None
        else infer_upstream_fallback_surface(model.get("litellm_model"))
    )
    upstream_protocol_mode = _upstream_protocol_mode(
        model.get("upstream_protocol_mode")
    ) if str(model.get("upstream_protocol_mode") or "").strip() else default_upstream_protocol_mode(
        upstream_url_surface, model.get("litellm_model")
    )
    auth = _provider_auth(
        {
            "kind": provider.get("auth_kind", "api_key"),
            **(
                {"credential_ref": provider.get("auth_credential_ref")}
                if provider.get("auth_credential_ref")
                else {}
            ),
        }
    )
    adapter = "chatgpt" if auth["kind"] == "openai_login" else None
    litellm_model = canonical_litellm_model(
        model.get("litellm_model", ""),
        upstream_url_surface,
        adapter,
    )

    if not provider_name:
        raise ValueError(f"Provider for model #{index + 1} has no name")
    if enabled and not model_name:
        raise ValueError(f"Model #{index + 1} is enabled but has no model_name")
    if enabled and not litellm_model:
        raise ValueError(f"Model #{index + 1} is enabled but has no provider model")

    entry = dict(_as_dict(model.get("entry_extra")))
    params = dict(_as_dict(model.get("litellm_extra")))
    model_info = dict(_as_dict(model.get("model_info_extra")))
    # The route's key binding is decided below from what the route itself says;
    # a marker read back from an earlier write must not survive as stale text.
    model_info.pop(MENU_KEY_BINDING_KEY, None)
    # Which editor row this entry was written for.  A credential-scoped entry
    # states it explicitly (see ``config.api._credential_scopes``); every other
    # entry is its own row and states the id it is about to be given.
    row_id = str(model.get(MENU_CREDENTIAL_ROUTE_KEY, "")).strip().lower()
    model_info.pop(MENU_CREDENTIAL_ROUTE_KEY, None)
    _set_if_text(entry, "model_name", model_name)
    _set_if_text(params, "model", litellm_model)
    api_base = normalize_configured_api_base(provider.get("api_base", ""))
    provider_key_id = _provider_key_id(model.get("provider_key_id"))
    key_name = str(model.get("api_key_name", "")).strip()
    keys = _normalized_api_keys(provider)
    api_key_item = (
        _api_key_by_id(keys, provider_key_id)
        if provider_key_id
        else _api_key_by_name(keys, key_name)
    )
    api_key = ""
    if api_key_item is None and (key_name or provider_key_id):
        # The model names a key — or a slot — this provider does not offer.  An
        # enabled route is refused by name instead of falling back to another
        # slot: a route that answered with the wrong credential is worse than a
        # route the pane reports as unfinished.  A disabled route is not served
        # at all, so its companion entry keeps the reference it had — re-enabling
        # it asks for that key again rather than silently borrowing another
        # slot's credential.
        if enabled:
            raise ValueError(
                f"Provider key {key_name or provider_key_id} for model {model_name or f'#{index + 1}'} is unavailable"
            )
        api_key_name = key_name
    elif not key_name and not provider_key_id:
        # A route that names no key is the pane's own “no key” choice: it answers
        # with the provider's default credential (the credential the entry
        # already carries wins, so a hand-written route keeps its own), and it
        # claims no key — neither a name nor a slot id is written.  What the pane
        # shows before Apply is then what the next read still shows: the row
        # stays where the user left it, no slot the user did not pick owns it,
        # a relay slot never adopts it, and deleting a key never deletes it.
        api_key = str(model.get("api_key", "")).strip() or (keys[0]["value"] if keys else "")
        api_key_name = ""
        provider_key_id = ""
        model_info[MENU_KEY_BINDING_KEY] = "unbound"
        # Reference the key that carries this credential when one does, so a
        # rotated credential keeps flowing into an unbound route too; a
        # credential no key carries stays literal.  The matched slot is kept as
        # ``api_key_item`` so the alias below can point at the anchor that slot
        # actually owns -- a provider whose labels collide resolves theirs here,
        # and re-deriving the anchor from the name would name the wrong one.
        api_key_item = next(
            (item for item in keys if api_key and item["value"] == api_key),
            None,
        )
    else:
        api_key = api_key_item["value"] if api_key_item else ""
        api_key_name = api_key_item["name"] if api_key_item else ""
        provider_key_id = api_key_item["id"] if api_key_item else provider_key_id
    # A route that states its own base keeps it: the provider's base is what a
    # route without one inherits, and flattening an override onto it pointed the
    # route at a different host than the file named.
    model_api_base = normalize_configured_api_base(model.get("api_base", ""))
    if model_api_base and model_api_base != api_base:
        params["api_base"] = model_api_base
    elif api_base:
        params["api_base"] = {"__alias__": _make_anchor_name(provider_name, "api_base")} if use_provider_aliases else api_base
    if auth["kind"] == "openai_login":
        # A ChatGPT account is not a key: the route states the account it
        # answers with, and the adapter reads that account's own auth file.  One
        # proxy process then serves every signed-in account, where the adapter's
        # process-global token directory allowed exactly one.
        credential_ref = str(provider.get("auth_credential_ref", "")).strip()
        if not credential_ref:
            raise ValueError(f"Provider {provider_name} has no ChatGPT credential")
        params["api_key"] = f"young-router-auth:{credential_ref}"
    elif api_key:
        params["api_key"] = (
            {"__alias__": api_key_item["anchor"]}
            if use_provider_aliases and api_key_item is not None
            else api_key
        )

    order_mode = str(model.get("order_mode", "manual")).strip() or "manual"
    if order_mode not in MODEL_ORDER_MODES:
        raise ValueError(f"Invalid route order mode: {order_mode}")
    manual_order = _numeric_order(model.get("manual_order", model.get("order", "")))
    if order_mode == "relay_multiplier":
        effective_order_value = model.get("effective_order")
        if effective_order_value is None or str(effective_order_value).strip() == "":
            raise ValueError(
                f"Relay multiplier is unavailable for model {model_name or f'#{index + 1}'}"
            )
        order = _numeric_order(effective_order_value)
    else:
        order = manual_order
    # LiteLLM compares a route's ``order`` as an integer tier and treats any
    # non-integral value as "no order": a group whose cheap routes carry relay
    # multipliers (0.09 ... 0.5) and whose last-resort route carries the manual
    # integer 100 therefore has exactly one ordered route, and every request is
    # pinned to it (live 2026-11-18: 53 of 69 requests served by the order-100
    # line while the cheap lines idled).  The ladder it compares is these
    # integers; the number a person reads stays on ``model_info.order``.
    tier = _order_tier(order, model_name, order_tiers)
    if tier is not None:
        params["order"] = tier
        # The rank is what LiteLLM compares; the number a person set stays
        # beside it so the editor reads the value it wrote.  This is written on
        # every save, not only when the rank differs from the number: a value
        # an older document left in ``model_info.order`` used to survive in the
        # entry's extras, so the pane showed an order the router never used and
        # two routes the user had separated looked tied.
        model_info["order"] = order
    # The route's transport trust is part of the entry, not of the editor's own
    # fields: the loader lifts `ssl_verify` out of the extras bucket and the
    # pane reads it, so a save has to put it back or an Apply silently
    # re-enables TLS verification for a route configured against a self-signed
    # or local upstream.  A boolean stays a boolean and any other value is the
    # CA bundle path the proxy reads.
    if model.get("ssl_verify_present") is True:
        ssl_verify = str(model.get("ssl_verify", "")).strip()
        if ssl_verify.lower() in {"true", "false"}:
            params["ssl_verify"] = ssl_verify.lower() == "true"
        elif ssl_verify:
            params["ssl_verify"] = ssl_verify
        else:
            params.pop("ssl_verify", None)

    deployment_id = str(model.get("deployment_id", "")).strip().lower()
    if not RANDOM_DEPLOYMENT_ID_RE.fullmatch(deployment_id):
        deployment_id = ""
    if deployment_id and seen_deployment_ids is not None:
        if deployment_id in seen_deployment_ids:
            deployment_id = ""
        else:
            seen_deployment_ids.add(deployment_id)
    if not deployment_id:
        deployment_id = _random_deployment_id(seen_deployment_ids)
    _set_if_text(model_info, "id", deployment_id)
    # A route row is one model, whatever number of credentials serve it: the
    # entry records the row it belongs to, so the next read folds every
    # credential's deployment back into that one row instead of appending one
    # row per deployment on every save.
    if row_id:
        if not RANDOM_DEPLOYMENT_ID_RE.fullmatch(row_id):
            row_id = ""
        else:
            model_info[MENU_CREDENTIAL_ROUTE_KEY] = row_id
    model_info["provider"] = provider_name
    model_info[MENU_ROUTE_KEY] = _deployment_route_key(
        model_name=model_name,
        litellm_model=litellm_model,
        provider_name=provider_name,
        api_base=api_base,
        api_key_name=api_key_name,
        # The tier LiteLLM compares, so a route key read back (fallback target
        # orders) names a tier the router can actually select.
        order=params["order"],
    )
    if api_key_name:
        model_info[MENU_API_KEY_NAME_KEY] = api_key_name
    if provider_key_id:
        model_info[MENU_PROVIDER_KEY_ID_KEY] = provider_key_id
    # Which account of an account-backed provider this deployment answers with.
    # An account is not one of the row's keys, so ``api_key_name`` cannot say
    # it; the entry carries the reference the read-back files it under.
    account_ref = str(model.get(MENU_ACCOUNT_REF_KEY, "")).strip()
    if account_ref:
        model_info[MENU_ACCOUNT_REF_KEY] = account_ref
    # Relay ownership is persisted once on the ProviderKey slot.  Older
    # model-level relay fields are accepted by the loader but deliberately
    # removed on the next save so they cannot drift from the selected key.
    model_info.pop(MENU_RELAY_CATALOG_MODE_KEY, None)
    model_info.pop(MENU_RELAY_SOURCE_MODEL_KEY, None)
    model_info[MENU_ORDER_MODE_KEY] = order_mode
    model_info[MENU_MANUAL_ORDER_KEY] = manual_order
    # Keep the model's own switch explicit even when the provider disables the
    # effective route. Re-enabling a provider must restore each prior model
    # state instead of treating every companion-file entry as model-disabled.
    model_info[MENU_MODEL_ENABLED_KEY] = model_enabled
    supports_responses_image_tool = bool(
        model.get("supports_responses_image_generation_tool", False)
    )
    supports_responses_image_tool_present = bool(
        model.get("supports_responses_image_generation_tool_present", False)
    )
    if supports_responses_image_tool_present or supports_responses_image_tool:
        model_info["supports_responses_image_generation_tool"] = supports_responses_image_tool
    model_info[UPSTREAM_URL_SURFACE_KEY] = upstream_url_surface
    model_info[UPSTREAM_PROTOCOL_MODE_KEY] = upstream_protocol_mode
    # The public model's custom context window is written only when the user
    # set it: an absent key keeps the metadata its client resolves, and the
    # Codex catalog falls back to the resolved default.
    limit = _positive_int(model.get("max_input_tokens"))
    if limit is None:
        model_info.pop(PUBLIC_MODEL_CONTEXT_KEY, None)
    else:
        model_info[PUBLIC_MODEL_CONTEXT_KEY] = limit
    # This route's own concurrency cap.  A route that states nothing writes
    # nothing, so it keeps following the runtime's global limit; a stated ``0``
    # is written as ``0`` because "unlimited" is a choice, not an absent one.
    route_concurrency = _route_concurrency(model.get(MODEL_CONCURRENCY_KEY))
    if route_concurrency is None:
        model_info.pop(MODEL_CONCURRENCY_KEY, None)
    else:
        model_info[MODEL_CONCURRENCY_KEY] = route_concurrency
    # The user's note about this route.  A cleared note writes nothing, so the
    # file states a note exactly while one exists; anything longer than the
    # field's ceiling is refused here as the schema does, because a truncated
    # note would be this writer editing the user's words.
    note = model.get("note", model.get(MODEL_NOTE_KEY))
    if note is None or (isinstance(note, str) and not note.strip()):
        model_info.pop(MODEL_NOTE_KEY, None)
    elif not isinstance(note, str):
        raise ValueError("Route note must be text")
    elif len(note) > MODEL_NOTE_MAX_CHARS:
        raise ValueError(
            f"Route note must be at most {MODEL_NOTE_MAX_CHARS} characters"
        )
    else:
        model_info[MODEL_NOTE_KEY] = note

    if params:
        entry["litellm_params"] = params
    if model_info:
        entry["model_info"] = model_info

    return enabled, entry


def _dump_yaml_value(value: Any, indent: int) -> list[str]:
    if isinstance(value, dict) and set(value.keys()) == {"__alias__"}:
        return [_alias_scalar(str(value["__alias__"]))]
    if not isinstance(value, (dict, list)):
        return [_plain_scalar(value)]
    dumped = yaml.dump(
        value,
        Dumper=_YAML_DUMPER,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        width=1000,
    ).rstrip().splitlines()
    if isinstance(value, list) and value:
        return [""] + [(" " * indent) + line for line in dumped]
    if len(dumped) == 1:
        return [dumped[0]]
    return [""] + [(" " * indent) + line for line in dumped]


def _dump_mapping(lines: list[str], mapping: dict[str, Any], indent: int) -> None:
    prefix = " " * indent
    for key, value in mapping.items():
        dumped = _dump_yaml_value(value, indent + 2)
        if len(dumped) == 1 and dumped[0] != "":
            lines.append(f"{prefix}{key}: {dumped[0]}")
        else:
            lines.append(f"{prefix}{key}:")
            lines.extend(dumped[1:])


def _dump_model_list_section(key: str, entries: list[dict[str, Any]]) -> str:
    lines = [f"{key}:"]
    if not entries:
        return f"{key}: []\n"

    for entry in entries:
        items = list(entry.items())
        first_key, first_value = items[0]
        first_dump = _dump_yaml_value(first_value, 4)
        if len(first_dump) == 1 and first_dump[0] != "":
            lines.append(f"  - {first_key}: {first_dump[0]}")
        else:
            lines.append(f"  - {first_key}:")
            lines.extend(first_dump[1:])

        for key_name, value in items[1:]:
            if isinstance(value, dict):
                lines.append(f"    {key_name}:")
                _dump_mapping(lines, value, 6)
            else:
                dumped = _dump_yaml_value(value, 6)
                if len(dumped) == 1 and dumped[0] != "":
                    lines.append(f"    {key_name}: {dumped[0]}")
                else:
                    lines.append(f"    {key_name}:")
                    lines.extend(dumped[1:])
    return "\n".join(lines).rstrip() + "\n"


def _dump_section(key: str, value: Any) -> str:
    return yaml.dump(
        {key: value},
        Dumper=_YAML_DUMPER,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        width=1000,
    ).rstrip() + "\n"


def _replace_top_level_sections(text: str, blocks: dict[str, str]) -> str:
    document = yaml.compose(text, Loader=_YAML_LOADER)
    if not isinstance(document, yaml.nodes.MappingNode):
        raise ValueError("config.yaml must be a YAML mapping")

    entries = document.value
    sections: dict[str, tuple[int, int]] = {}
    for index, (key_node, _value_node) in enumerate(entries):
        if not isinstance(key_node, yaml.nodes.ScalarNode):
            continue
        end = (
            entries[index + 1][0].start_mark.index
            if index + 1 < len(entries)
            else len(text)
        )
        sections[key_node.value] = (key_node.start_mark.index, end)

    blocks = dict(blocks)
    # Routes reference anchors defined by the provider block. A valid source
    # can put literal routes first, but a rewritten route must follow its new
    # anchor definitions.
    if "providers" in blocks and "model_list" in blocks and "model_list" in sections:
        provider_position = sections.get("providers", (len(text), len(text)))[0]
        if provider_position > sections["model_list"][0]:
            blocks["model_list"] = blocks["providers"].rstrip() + "\n\n" + blocks["model_list"]
            blocks["providers"] = ""
    updated = text
    replacements = [
        (sections[key][0], sections[key][1], block.rstrip() + "\n" if block else "")
        for key, block in blocks.items()
        if key in sections
    ]
    for start, end, block in sorted(replacements, reverse=True):
        updated = updated[:start] + block + updated[end:]

    missing = [block.rstrip() for key, block in blocks.items() if key not in sections and block]
    if missing:
        updated = updated.rstrip() + "\n\n" + "\n\n".join(missing) + "\n"
    return updated


#: ``router_settings`` tables that name model groups by the name a client
#: sends.  A public model is not a record of its own: renaming or deleting one
#: rewrites ``model_list`` and ``public_model_groups``, and every table here has
#: to move with it.  The Router reads these at startup and resolves them per
#: request, so a name left behind is not a stale comment -- it is a hop the
#: Router still takes.  A group that no longer exists has no deployments, so the
#: hop fails with ``There are no healthy deployments`` and LiteLLM answers the
#: client a 500 that hides the original upstream failure behind
#: ``Fallback to <gone> also failed``.
GROUP_NAME_TABLES = (
    "fallbacks",
    "context_window_fallbacks",
    "content_policy_fallbacks",
    "model_group_alias",
)

#: The key of the Router's catch-all fallback chain.  It names no group, so it is
#: never restated against the served names and never dropped for missing them.
GENERIC_FALLBACK_GROUP = "*"


def _served_spellings(renames: Mapping[str, str], served: set[str]) -> dict[str, str]:
    """Every name a stored reference may mean, by identity.

    ``renames`` reads an old public name as the one that replaced it, and
    ``served`` is what the document now serves.  Both sides are matched by the
    name itself: an import states the spelling a model is filed under, so a
    reference that states another case of it does not name that group.
    """

    spellings: dict[str, str] = {public_name_key(name): name for name in served}
    for old, new in renames.items():
        target = spellings.get(public_name_key(new)) or (new if new in served else "")
        if target:
            spellings[public_name_key(old)] = target
    return spellings


def _restated_group_name(name: object, spellings: Mapping[str, str]) -> str:
    """The served name a stored group reference means now, or ``""`` for none."""

    text = str(name).strip() if isinstance(name, str) or isinstance(name, (int, float)) else ""
    if not text:
        return ""
    if text == GENERIC_FALLBACK_GROUP:
        # ``"*"`` is not a group name: it is the key of the Router's catch-all
        # fallback chain, read for every request whose own group has none.
        return text
    return spellings.get(public_name_key(text), "")


def _joined_targets(existing: list[str], incoming: list[str]) -> list[str]:
    """One group's target list with a second entry's hops appended, once each."""

    joined = list(existing)
    for target in incoming:
        if target not in joined:
            joined.append(target)
    return joined


def _restated_fallback_list(targets: object, spellings: Mapping[str, str]) -> list[str]:
    """One fallback target list, in order, with gone targets removed."""

    values = targets if isinstance(targets, list) else ([] if targets is None else [targets])
    restated: list[str] = []
    for target in values:
        name = _restated_group_name(target, spellings)
        if name and name not in restated:
            restated.append(name)
    return restated


def _group_references_restated(
    settings: object,
    *,
    renames: dict[str, str],
    served: set[str],
) -> tuple[dict[str, Any], list[str]]:
    """Restate every group reference in one ``router_settings`` map.

    ``renames`` reads an old public name as the one that replaced it, and
    ``served`` is the set of names the configuration now serves.  A reference is
    resolved by the name it states (``_served_spellings``) and restated to that
    group's own spelling.  A reference to a name that is in neither is dropped,
    and named in the second return value: the Router would never look such a
    group up, so keeping it only makes the group's own failover list read as one
    hop longer than it is.  A differently-cased reference is one of those -- the
    spelling is the identity, and an import already settled it -- so a document
    that states a group in another case must say the same case here.

    Returns the rewritten map (a plain dict, so a caller can dump it) and the
    dropped names in document order.  The map is the input object itself when no
    reference moved, so a caller can compare identity to know whether it has
    anything to write.
    """

    if not isinstance(settings, Mapping):
        return {}, []
    spellings = _served_spellings(renames, served)
    rewritten = dict(settings)
    dropped: list[str] = []
    changed = False
    for table in GROUP_NAME_TABLES:
        if table not in rewritten:
            continue
        stored = rewritten[table]
        if table == "model_group_alias":
            restated_alias: dict[str, Any] = {}
            for alias, target in stored.items() if isinstance(stored, Mapping) else ():
                inner = target.get("model") if isinstance(target, Mapping) else target
                name = _restated_group_name(inner, spellings)
                if not name:
                    # An alias whose target no longer exists is a name the Router
                    # still accepts and then cannot place: the request fails as an
                    # unknown model over a table nothing serves.
                    if isinstance(inner, str) and inner.strip():
                        dropped.append(inner.strip())
                    continue
                next_alias = renames.get(str(alias).strip(), str(alias).strip())
                restated_alias[next_alias] = {**target, "model": name} if isinstance(target, Mapping) else name
            if restated_alias != stored:
                rewritten[table] = restated_alias
                changed = True
            continue
        if not isinstance(stored, list):
            continue
        restated_list: list[Any] = []
        # A source that already has an entry, and where that entry sits: two
        # stored entries can restate onto one group name, and their hops are
        # one group's list rather than two entries that a reader sees twice.
        restated_sources: dict[str, int] = {}
        for entry in stored:
            if not isinstance(entry, Mapping):
                restated_list.append(entry)
                continue
            restated_entry: dict[str, Any] = {}
            for source, targets in entry.items():
                restated_targets = _restated_fallback_list(targets, spellings)
                name = _restated_group_name(source, spellings)
                if not name:
                    if isinstance(source, str) and source.strip():
                        dropped.append(source.strip())
                    continue
                if not restated_targets:
                    # A from-group with every target gone names no hop at all.
                    for target in targets if isinstance(targets, list) else (targets,):
                        if isinstance(target, str) and target.strip():
                            dropped.append(target.strip())
                    continue
                for target in targets if isinstance(targets, list) else ():
                    if not _restated_group_name(target, spellings) and isinstance(target, str) and target.strip():
                        dropped.append(target.strip())
                # Two entries can restate onto one group name: a rename states
                # a name the document already served, which merges the two
                # public models.  Their failover lists are joined -- the second
                # entry is the same group's other hops, not a replacement for
                # the first -- and the order the document stated is kept.
                if name in restated_entry:
                    restated_entry[name] = _joined_targets(restated_entry[name], restated_targets)
                    continue
                earlier = restated_sources.get(name)
                if earlier is not None and isinstance(restated_list[earlier], dict):
                    prior = restated_list[earlier]
                    prior[name] = _joined_targets(prior[name], restated_targets)
                    continue
                restated_entry[name] = restated_targets
            if restated_entry:
                index = len(restated_list)
                for source in restated_entry:
                    restated_sources[source] = index
                restated_list.append(restated_entry)
        if restated_list != stored:
            rewritten[table] = restated_list
            changed = True
    return (rewritten if changed else settings), dropped


def _unique_model_groups(active_entries: list[dict[str, Any]], existing_groups: list[Any] | None = None) -> list[str]:
    """The public names this document serves, once each.

    A name is the identity (``public_names.public_name_key``): the import states
    which spelling a model is filed under, and two spellings of one name are two
    groups in the Router's deployment table, so the group table lists each one
    the document actually carries.

    Order is the existing table's, then the routes': a save never reorders a
    group table the user did not touch.  A stored entry the document no longer
    serves is dropped, because no route would answer it.
    """

    active_names: list[str] = []
    for entry in active_entries:
        name = public_name_key(entry.get("model_name", ""))
        if name and name not in active_names:
            active_names.append(name)

    groups: list[str] = []
    seen: set[str] = set()
    for group in existing_groups or []:
        name = public_name_key(group)
        if name in active_names and name not in seen:
            groups.append(name)
            seen.add(name)
    for name in active_names:
        if name not in seen:
            groups.append(name)
            seen.add(name)
    return groups


def _write_atomic(path: pathlib.Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        restrict_mode(fd, tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(text.rstrip() + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
