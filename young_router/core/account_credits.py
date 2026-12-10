"""The managed account credit Core observed, shared with the proxy's gate.

A managed account (WorkBuddy) states its remaining credit only to the
Core that owns its worker.  The proxy serves the routes, so it is the process
that must stop offering an account that cannot pay for a priced model -- and it
cannot ask the worker itself: the answer is Core's observation, and a second
live read on the request path would spend an upstream round trip per attempt.

This module is the one document both sides read.  Core writes what a read
stated; the proxy treats a fresh statement of a non-positive credit as that
account being unable to serve a priced route, and the per-model rates the same
catalog stated as the reason a route on it is free.  The document is an
observation, never configuration: it is not synced, and a missing, stale,
malformed, or unstated value is "no evidence" -- routing then leaves every
route eligible, exactly as the relay balance gate does.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..webdav.core import relay_accounts_path
from .persistence import PersistenceError, atomic_write_json, read_json

#: The document revision this build writes and reads.  A version this build
#: does not know is treated as no evidence by the proxy, never guessed at.
DOCUMENT_VERSION = 1
DOCUMENT_FILENAME = "account-credits.json"

_LOCK = threading.Lock()


def account_credits_path(config_path: Path | str) -> Path:
    """The observation document beside the relay accounts it shares a reader with.

    The proxy already locates ``relay-accounts.json`` from the configuration it
    loads, so one path decision covers both observation documents.
    """

    return relay_accounts_path(Path(config_path).expanduser()).with_name(DOCUMENT_FILENAME)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _clean_credits(credits: object) -> dict[str, Any] | None:
    """The spendable facts one account read stated, or ``None`` when it stated none.

    An unreadable usage document answers ``unavailable`` without a ``total``,
    and that absence is not a zero balance: only a stated total (or the
    account's own ``unlimited`` flag) becomes an observation.  ``packages`` and
    every other display field stay in Core; the gate reads one number.
    """

    if not isinstance(credits, Mapping):
        return None
    if credits.get("unlimited") is True:
        return {"unlimited": True}
    total = credits.get("total")
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    number = float(total)
    if not math.isfinite(number):
        return None
    return {"total": number}


def _clean_rates(rates: object) -> dict[str, float] | None:
    """One catalog's stated rate per model id, or ``None`` when it states none."""

    if not isinstance(rates, Mapping):
        return None
    cleaned: dict[str, float] = {}
    for key, value in rates.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        number = float(value)
        if math.isfinite(number) and number >= 0:
            cleaned[key.strip()] = number
    return cleaned or None


def stated_credit_total(credits: object) -> float | None:
    """The spendable total a credits record states, or ``None`` when it states none.

    ``unlimited`` is not a total: an account that answers so can never be
    gated by a credit number, and folding it into ``0`` would block it.
    """

    if not isinstance(credits, Mapping) or credits.get("unlimited") is True:
        return None
    total = credits.get("total")
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    number = float(total)
    return number if math.isfinite(number) else None


def read_observations(path: Path | str) -> dict[str, dict[str, Any]]:
    """The valid per-account observations in one document, or ``{}``.

    A document this build cannot read is no evidence about any account: the
    proxy then keeps every route eligible rather than turning a broken file
    into an outage.
    """

    try:
        document = read_json(Path(path).expanduser(), default={})
    except (PersistenceError, OSError):
        return {}
    if document.get("version") != DOCUMENT_VERSION:
        return {}
    accounts = document.get("accounts")
    if not isinstance(accounts, Mapping):
        return {}
    observations: dict[str, dict[str, Any]] = {}
    for provider_id, row in accounts.items():
        if not isinstance(provider_id, str) or not provider_id.strip():
            continue
        if not isinstance(row, Mapping):
            continue
        if not isinstance(row.get("auth_kind"), str) or not row["auth_kind"].strip():
            continue
        observations[provider_id.strip()] = dict(row)
    return observations


def _read_document(path: Path) -> dict[str, Any] | None:
    """The document to merge into, ``None`` when another build owns it.

    An unreadable file is treated as the empty document this build starts
    from, so one torn write cannot stop the next observation.  A file stating
    a version this build does not know is a different fact: another build
    wrote it, and rewriting it here would silently delete what that build
    observes.
    """

    try:
        document = read_json(path, default={})
    except (PersistenceError, OSError):
        document = {}
    version = document.get("version")
    if version is not None and version != DOCUMENT_VERSION:
        return None
    document["version"] = DOCUMENT_VERSION
    if not isinstance(document.get("accounts"), dict):
        document["accounts"] = {}
    return document


def _publish(path: Path, provider_id: str, changes: Mapping[str, Any]) -> bool:
    """Merge one account's changes into the document and write only news."""

    provider = str(provider_id or "").strip()
    if not provider:
        return False
    with _LOCK:
        document = _read_document(path)
        if document is None:
            return False
        accounts = document["accounts"]
        row = accounts.get(provider)
        row = dict(row) if isinstance(row, Mapping) else {}
        if all(row.get(key) == value for key, value in changes.items()):
            return False
        row.update(changes)
        accounts[provider] = row
        try:
            atomic_write_json(path, document)
        except (PersistenceError, OSError):
            return False
    return True


def observe_credits(
    config_path: Path | str,
    *,
    provider_id: str,
    auth_kind: str,
    state: str,
    credits: object = None,
    observed_at: str | None = None,
) -> bool:
    """Publish the credit one live account read stated.

    The credit stamp is the moment the credit was stated, not the moment the
    account was read: a catalog read answers the account question without
    restating a credit, and restamping there would keep an old zero looking
    fresh for as long as a pane stayed open.
    """

    clean = _clean_credits(credits)
    changes: dict[str, Any] = {
        "auth_kind": str(auth_kind or "").strip(),
        "state": str(state or "").strip(),
    }
    if clean is not None:
        changes["credits"] = clean
        changes["credits_observed_at"] = observed_at or _utc_now()
    elif changes["state"] != "signed-in":
        # A signed-out account has no spendable credit to state, and the one
        # read before the sign-out must not keep gating its routes.
        changes["credits"] = None
        changes["credits_observed_at"] = ""
    return _publish(account_credits_path(config_path), provider_id, changes)


def observe_rates(
    config_path: Path | str,
    *,
    provider_id: str,
    rates: object,
    observed_at: str | None = None,
) -> bool:
    """Publish the per-model rate one catalog read stated for an account.

    A catalog read answers the whole roster, so it replaces the previous map:
    a model the catalog no longer lists is no longer known to be free.  The
    rates carry their own stamp because they move on a different schedule from
    the credit; the gate keeps the last published catalog rather than treating
    an older stamp as "no free models", which would exclude exactly the routes
    a zero credit still serves.
    """

    clean = _clean_rates(rates)
    if clean is None:
        return False
    return _publish(
        account_credits_path(config_path),
        provider_id,
        {"rates": clean, "rates_observed_at": observed_at or _utc_now()},
    )


__all__ = [
    "DOCUMENT_FILENAME",
    "DOCUMENT_VERSION",
    "account_credits_path",
    "observe_credits",
    "observe_rates",
    "read_observations",
    "stated_credit_total",
]
