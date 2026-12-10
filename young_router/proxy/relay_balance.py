"""Skip deployments whose account states a fresh non-positive balance.

Two observations reach this gate.  A relay station states an account balance,
which Core keeps in ``relay-accounts.json``; a managed account (WorkBuddy)
states a remaining credit, which Core publishes in
``account-credits.json``.  In both cases the proxy treats the observation as
authoritative for one refresh interval and stops offering the routes that
account cannot pay for.

A route the upstream prices at nothing is the exception.  A free model is still
served by an account whose balance is zero or in arrears, so a route that
follows a zero rate -- or one on a zero-multiplier relay group -- stays
eligible.  A zero rate is a stated rate, not an absent one; a route whose rate
is unknown is not treated as free.

Any malformed, missing, failed, or expired observation leaves the deployment
eligible so a transient control-plane problem cannot turn into an outage.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from ..config.schema import (
    MENU_ORDER_MODE_KEY,
    MENU_PROVIDER_AUTH_KEY,
    MENU_PROVIDER_KEY_ID_KEY,
    MENU_RELAY_KEYS_KEY,
)
from ..config_paths import provider_config_path
from ..core import account_credits
from ..core.runtime_settings_schema import (
    RELAY_NEGATIVE_BALANCE_DEFAULT_MINUTES,
    RELAY_NEGATIVE_BALANCE_INTERVAL_KEY,
    relay_balance_should_block,
)
from ..webdav.core import relay_accounts_path
from .reasoning_capability import runtime_config_path

#: Adapter prefixes ``canonical_litellm_model`` writes in front of an upstream
#: id.  A managed account's catalog names the id without one, so the gate
#: strips exactly these and leaves an unmanaged adapter prefix part of the id.
_UPSTREAM_PREFIXES = ("openai/", "anthropic/", "chatgpt/")


@dataclass(frozen=True)
class _SlotSource:
    """Where one relay-backed key slot came from."""

    account_id: str
    resource_id: str


@dataclass(frozen=True)
class _ManagedObservation:
    """One managed account's published rates, keyed by upstream model id."""

    rates: Mapping[str, float]


@dataclass(frozen=True)
class _Gate:
    """What the observations currently exclude, ready to test a deployment."""

    slots: frozenset[tuple[str, str]]
    slot_rates: Mapping[tuple[str, str], float]
    managed: Mapping[str, _ManagedObservation]
    provider_kinds: Mapping[str, str]


_EMPTY_GATE = _Gate(frozenset(), {}, {}, {})


def _config_path() -> Path:
    # The managed Core stages the worker file separately, but ownership and
    # observations belong to the editor document it names here.
    if os.environ.get("LITELLM_CONFIG_FILE", "").strip():
        return provider_config_path()
    configured = runtime_config_path()
    return Path(configured).expanduser() if configured else provider_config_path()


def _version(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_ino


def _interval_minutes() -> str:
    return os.environ.get(
        RELAY_NEGATIVE_BALANCE_INTERVAL_KEY,
        str(RELAY_NEGATIVE_BALANCE_DEFAULT_MINUTES),
    )


@lru_cache(maxsize=1)
def _account_observations(path: Path, version: tuple[int, int]) -> dict[str, dict[str, Any]]:
    """Each relay account's balance and the multiplier of each of its keys.

    ``resource id -> group multiplier`` is read from the same rows the station
    answered with.  A group that states nothing (sub2api normally answers an
    empty rate table) has no multiplier, and a route on it is not free.
    """

    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    rows = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {}
    observations: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        account_id = row.get("id")
        if not isinstance(account_id, str) or not account_id:
            continue
        # Keep only the fields routing needs, never the account's credentials.
        observations[account_id] = {
            "balance": row.get("balance"),
            "observed_at": row.get("balance_observed_at"),
            "rates": _resource_multipliers(row),
        }
    return observations


def _resource_multipliers(row: Mapping[str, Any]) -> dict[str, float]:
    groups: dict[str, float] = {}
    for group in row.get("groups") if isinstance(row.get("groups"), list) else ():
        if not isinstance(group, Mapping):
            continue
        group_id = group.get("id")
        multiplier = group.get("multiplier")
        if not isinstance(group_id, str) or not group_id:
            continue
        if isinstance(multiplier, bool) or not isinstance(multiplier, (int, float)):
            continue
        if math.isfinite(float(multiplier)) and float(multiplier) >= 0:
            groups[group_id] = float(multiplier)
    resources: dict[str, float] = {}
    for resource in row.get("resources") if isinstance(row.get("resources"), list) else ():
        if not isinstance(resource, Mapping):
            continue
        resource_id = resource.get("id")
        group_id = resource.get("group_id")
        if isinstance(resource_id, str) and resource_id and isinstance(group_id, str):
            if group_id in groups:
                resources[resource_id] = groups[group_id]
    return resources


@lru_cache(maxsize=1)
def _config_sources(
    path: Path, version: tuple[int, int]
) -> tuple[dict[tuple[str, str], _SlotSource], dict[str, str]]:
    """Map each relay key slot to its account, and each provider to its auth kind."""

    with path.open(encoding="utf-8") as handle:
        document = yaml.safe_load(handle)
    providers = document.get("providers") if isinstance(document, dict) else None
    sources: dict[tuple[str, str], _SlotSource] = {}
    kinds: dict[str, str] = {}
    if not isinstance(providers, dict):
        return sources, kinds
    for provider, record in providers.items():
        if not isinstance(provider, str) or not isinstance(record, dict):
            continue
        auth = record.get(MENU_PROVIDER_AUTH_KEY)
        kind = auth.get("kind") if isinstance(auth, dict) else None
        if isinstance(kind, str) and kind.strip():
            kinds[provider] = kind.strip()
        metadata = record.get(MENU_RELAY_KEYS_KEY)
        slots = metadata.get("slots") if isinstance(metadata, dict) else None
        for slot in slots if isinstance(slots, list) else ():
            if not isinstance(slot, dict):
                continue
            key_id = slot.get("id")
            source = slot.get("source")
            if not isinstance(source, dict) or source.get("kind") != "relay":
                continue
            account_id = source.get("account_id")
            resource_id = source.get("resource_id")
            if isinstance(key_id, str) and key_id and isinstance(account_id, str) and account_id:
                sources[(provider, key_id)] = _SlotSource(
                    account_id=account_id,
                    resource_id=resource_id if isinstance(resource_id, str) else "",
                )
    return sources, kinds


@lru_cache(maxsize=1)
def _managed_observations(path: Path, version: tuple[int, int]) -> dict[str, dict[str, Any]]:
    return account_credits.read_observations(path)


def _managed_gate(
    config: Path, now: datetime, interval: object
) -> dict[str, _ManagedObservation]:
    """Accounts whose fresh credit statement cannot pay for a priced route."""

    path = account_credits.account_credits_path(config)
    version = _version(path)
    if version is None:
        return {}
    managed: dict[str, _ManagedObservation] = {}
    for row in _managed_observations(path, version).values():
        if str(row.get("state") or "").strip() != "signed-in":
            continue
        total = account_credits.stated_credit_total(row.get("credits"))
        if total is None:
            continue
        if not relay_balance_should_block(total, row.get("credits_observed_at"), interval, now=now):
            continue
        auth_kind = str(row.get("auth_kind") or "").strip()
        if not auth_kind:
            continue
        rates: dict[str, float] = {}
        raw_rates = row.get("rates")
        if isinstance(raw_rates, Mapping):
            for model_id, rate in raw_rates.items():
                if not isinstance(model_id, str) or not model_id.strip():
                    continue
                if isinstance(rate, bool) or not isinstance(rate, (int, float)):
                    continue
                if math.isfinite(float(rate)) and float(rate) >= 0:
                    rates[model_id.strip()] = float(rate)
        managed[auth_kind] = _ManagedObservation(rates=rates)
    return managed


def _gate(now: datetime | None = None) -> _Gate:
    """Evaluate both observation documents once for one routing decision."""

    config = _config_path()
    config_version = _version(config)
    if config_version is None:
        return _EMPTY_GATE
    try:
        sources, provider_kinds = _config_sources(config, config_version)
    except (OSError, ValueError, yaml.YAMLError):
        return _EMPTY_GATE
    interval = _interval_minutes()
    moment = now or datetime.now(timezone.utc)
    blocked: set[tuple[str, str]] = set()
    slot_rates: dict[tuple[str, str], float] = {}
    accounts_path = relay_accounts_path(config)
    accounts_version = _version(accounts_path)
    if accounts_version is not None:
        try:
            observations = _account_observations(accounts_path, accounts_version)
        except (OSError, ValueError):
            observations = {}
        for slot, source in sources.items():
            observation = observations.get(source.account_id)
            if observation is None:
                continue
            if source.resource_id and source.resource_id in observation["rates"]:
                slot_rates[slot] = observation["rates"][source.resource_id]
            if relay_balance_should_block(
                observation["balance"],
                observation["observed_at"],
                interval,
                now=moment,
            ):
                blocked.add(slot)
    try:
        managed = _managed_gate(config, moment, interval)
    except (OSError, ValueError):
        managed = {}
    return _Gate(
        slots=frozenset(blocked),
        slot_rates=slot_rates,
        managed=managed,
        provider_kinds=provider_kinds,
    )


def blocked_slots() -> set[tuple[str, str]]:
    """Provider key slots backed by a current non-positive balance observation."""

    return set(_gate().slots)


def _deployment_slot(deployment: Mapping[str, Any]) -> tuple[str, str] | None:
    info = deployment.get("model_info")
    if not isinstance(info, Mapping):
        return None
    key_id = info.get(MENU_PROVIDER_KEY_ID_KEY)
    provider = info.get("provider")
    if not isinstance(provider, str) or not isinstance(key_id, str) or not key_id:
        return None
    return provider, key_id


def _deployment_provider(deployment: Mapping[str, Any]) -> str:
    info = deployment.get("model_info")
    provider = info.get("provider") if isinstance(info, Mapping) else None
    return provider.strip() if isinstance(provider, str) else ""


def _deployment_upstream_model(deployment: Mapping[str, Any]) -> str:
    params = deployment.get("litellm_params")
    model = params.get("model") if isinstance(params, Mapping) else None
    text = model.strip() if isinstance(model, str) else ""
    for prefix in _UPSTREAM_PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return text


def _deployment_follows_zero_rate(deployment: Mapping[str, Any]) -> bool:
    """Whether this route's order is the zero multiplier it follows.

    A route set to 跟随倍率 stores that multiplier as its order, so a zero is
    a stated free rate.  An absent order is not read as zero: the tier LiteLLM
    compares is a rank, and rank ``0`` is simply the cheapest route.
    """

    info = deployment.get("model_info")
    if not isinstance(info, Mapping):
        return False
    if str(info.get(MENU_ORDER_MODE_KEY) or "").strip() != "relay_multiplier":
        return False
    order = info.get("order")
    if order is None or str(order).strip() == "":
        return False
    try:
        value = float(order)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(value) and value == 0


def _deployment_is_free(
    deployment: Mapping[str, Any],
    slot: tuple[str, str] | None,
    gate: _Gate,
    managed: _ManagedObservation | None,
) -> bool:
    """Whether the upstream prices this route at nothing.

    Three statements say so, and each belongs to its own part of the route: the
    multiplier the route follows, the relay group its key belongs to, and the
    rate the managed account's catalog published for its upstream model.
    """

    if _deployment_follows_zero_rate(deployment):
        return True
    if slot is not None and gate.slot_rates.get(slot) == 0:
        return True
    if managed is not None:
        model_id = _deployment_upstream_model(deployment)
        return managed.rates.get(model_id) == 0
    return False


def _is_blocked(
    deployment: Mapping[str, Any],
    slot: tuple[str, str] | None,
    gate: _Gate,
    managed: _ManagedObservation | None,
) -> bool:
    if slot in gate.slots or managed is not None:
        return not _deployment_is_free(deployment, slot, gate, managed)
    return False


def _managed_for(deployment: Mapping[str, Any], gate: _Gate) -> _ManagedObservation | None:
    kind = gate.provider_kinds.get(_deployment_provider(deployment))
    return gate.managed.get(kind) if kind else None


def blocked_deployment_ids(
    deployments: Callable[[], Iterable[Mapping[str, Any]]],
) -> set[str]:
    gate = _gate()
    if not gate.slots and not gate.managed:
        return set()
    return {
        deployment_id
        for deployment in deployments()
        if isinstance(deployment, Mapping)
        and isinstance((info := deployment.get("model_info")), Mapping)
        and _is_blocked(
            deployment,
            _deployment_slot(deployment),
            gate,
            _managed_for(deployment, gate),
        )
        and isinstance((deployment_id := info.get("id")), str)
    }


def filter_deployments(deployments: list[dict]) -> list[dict]:
    """Remove only deployments whose account cannot pay for a priced route."""

    if not deployments:
        return deployments
    gate = _gate()
    if not gate.slots and not gate.managed:
        return deployments
    kept: list[dict] = []
    for deployment in deployments:
        slot = _deployment_slot(deployment)
        if _is_blocked(deployment, slot, gate, _managed_for(deployment, gate)):
            continue
        kept.append(deployment)
    return kept


def clear_cache() -> None:
    _account_observations.cache_clear()
    _config_sources.cache_clear()
    _managed_observations.cache_clear()
